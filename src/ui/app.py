"""
FastAPI Application Factory & Service Orchestration.
Integrates all APIRouters, static mounts, middlewares, and lifecycle event handlers.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from src import config
from src.ui.routes import (
    alerts,
    copilot,
    intraday,
    notifications,
    portfolio,
    research,
    screener,
    status,
    trades,
    views,
    watchlist,
    desk,
)
from src.ui.services.daemon_manager import start_all_daemons, stop_all_daemons
from src.ui.services.research_queue import dispatch_next_queued_job, rehydrate_active_jobs
from src.ui.state import init_db

logger = logging.getLogger("ui_server")


def create_app() -> FastAPI:
    """Create and configure the central FastAPI trading cockpit application."""
    app = FastAPI(title="Stock Trading Cockpit", version="2.5.0")

    # 1. GZip Compression Middleware (Compress JSON/JS/CSS payloads > 1KB)
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    # 2. CORS Middleware (Explicit origins - no wildcard with credentials)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8050",
            "http://localhost:8050",
            "http://127.0.0.1:8000",
            "http://localhost:8000",
        ],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # 2. Non-loopback Auth Middleware (enforced only if COCKPIT_TOKEN is set)
    @app.middleware("http")
    async def auth_middleware(request, call_next):
        import os
        expected_token = os.getenv("COCKPIT_TOKEN")
        if expected_token:
            client_host = request.client.host if request.client else "127.0.0.1"
            if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
                auth_header = request.headers.get("Authorization", "")
                token = (
                    request.headers.get("X-Cockpit-Token")
                    or request.headers.get("COCKPIT_TOKEN")
                    or (auth_header[7:] if auth_header.startswith("Bearer ") else auth_header)
                    or request.query_params.get("token")
                    or request.query_params.get("cockpit_token")
                )
                if not token or token != expected_token:
                    from fastapi.responses import JSONResponse
                    return JSONResponse(
                        status_code=401,
                        content={"error": "Unauthorized: valid COCKPIT_TOKEN required for non-loopback access."},
                    )
        return await call_next(request)

    # 4. Cache-Control Header Middleware (API no-cache, Static assets cacheable)
    @app.middleware("http")
    async def add_no_cache_header(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static"):
            if request.url.path.startswith("/static/vendor") or request.query_params.get("v"):
                response.headers["Cache-Control"] = "public, max-age=86400, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"
            for hdr in ("Pragma", "Expires"):
                if hdr in response.headers:
                    del response.headers[hdr]
        else:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # 3. Static Files Mounts (/data mount removed for security)
    web_dir = config.BASE_DIR / "web"
    static_dir = web_dir / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # 4. Include Domain APIRouters
    app.include_router(views.router)
    app.include_router(status.router)
    app.include_router(portfolio.router)
    app.include_router(screener.router)
    app.include_router(intraday.router)
    app.include_router(watchlist.router)
    app.include_router(trades.router)
    app.include_router(alerts.router)
    app.include_router(research.router)
    app.include_router(copilot.router)
    app.include_router(desk.router)
    app.include_router(notifications.router)

    # 5. Lifecycle Event Handlers — never touch live daemons or research subprocesses inside pytest.
    @app.on_event("startup")
    def on_startup():
        import os as _os
        import sys as _sys
        init_db()
        if "pytest" in _sys.modules or _os.environ.get("PYTEST_CURRENT_TEST"):
            return
        rehydrate_active_jobs()
        dispatch_next_queued_job()
        start_all_daemons()
        # Warm RS-Core cache in background so Chat's cache_only=True regime block is populated from turn 1.
        import threading as _th
        def _warm_rs():
            try:
                from src.tracking.watch_manager import backfill_watch_target_identity, ensure_universe_prepopulated
                backfill_watch_target_identity()
                ensure_universe_prepopulated()
            except Exception:
                pass
            try:
                from src.screener.rs_core_engine import compute_rs_core_portfolio
                compute_rs_core_portfolio()
            except Exception:
                pass
        _th.Thread(target=_warm_rs, daemon=True, name="WarmRSCore").start()

    @app.on_event("shutdown")
    def on_shutdown():
        import os as _os
        import sys as _sys
        if "pytest" in _sys.modules or _os.environ.get("PYTEST_CURRENT_TEST"):
            return
        stop_all_daemons()

    return app
