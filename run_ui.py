"""
Unified Stock Trading Operations Cockpit UI Server.
Modular entry point delegating to src.ui application package.
"""

from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import socket
import sys
import threading
import webbrowser
import uvicorn

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    _log_dir = Path(__file__).resolve().parent / "logs"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _fh = RotatingFileHandler(_log_dir / "ui_server.log", maxBytes=10_000_000, backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger().addHandler(_fh)
except Exception:
    pass

from src.ui.app import create_app
from src.ui.state import init_db as _init_db, get_db as _get_db
from src.ui.routes.research import (
    ResearchRequest,
    trigger_research,
    get_research_queue,
    extract_report_card as _extract_report_card,
    find_chart_path as _find_chart_path,
)
from src.ui.routes.copilot import (
    CopilotChatRequest,
    SaveChatMessageRequest,
    ExecutePythonRequest,
    _save_chat_turn,
    get_copilot_chat_sessions_endpoint,
    get_copilot_chat_history_endpoint,
    delete_copilot_chat_session_endpoint,
    copilot_execute_python_endpoint,
)
from src.ui.services.copilot_context import (
    _build_copilot_context_and_tools,
    _build_single_ticker_context,
    _extract_targeted_schwab_strikes,
    _detect_tickers_from_prompt,
    _detect_ticker_metadata,
    _get_company_name,
)

app = create_app()


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stock Trading Operations Cockpit UI")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host to bind the UI server to (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8050, help="Port to run the UI server on (default 8050)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open web browser")
    parser.add_argument("--reload", action="store_true", help="Enable live reloading for development")
    args = parser.parse_args()

    lan_ip = _get_lan_ip()
    local_url = f"http://127.0.0.1:{args.port}"
    network_url = f"http://{lan_ip}:{args.port}"

    try:
        print(f"\n=======================================================")
        print(f"STOCK TRADING OPERATIONS COCKPIT LIVE AT:")
        print(f">> Local:   {local_url}")
        if lan_ip != "127.0.0.1":
            print(f">> Network: {network_url}")
        print(f"=======================================================\n")
    except OSError:
        pass

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(local_url)).start()

    uvicorn.run("run_ui:app", host=args.host, port=args.port, reload=args.reload,
                log_level="warning", timeout_keep_alive=15)
