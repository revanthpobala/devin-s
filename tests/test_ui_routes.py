"""
Unit and integration tests for decomposed FastAPI Cockpit UI routes.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.ui.app import create_app


@pytest.fixture(scope="module")
def client(monkeypatch_module=None):
    import src.ui.services.daemon_manager as dm

    # Mock daemon lifecycle to avoid starting long-running background threads/subprocesses in unit tests
    orig_start = dm.start_all_daemons
    orig_stop = dm.stop_all_daemons
    dm.start_all_daemons = lambda: None
    dm.stop_all_daemons = lambda: None

    try:
        app = create_app()
        with TestClient(app, raise_server_exceptions=True) as c:
            yield c
    finally:
        dm.start_all_daemons = orig_start
        dm.stop_all_daemons = orig_stop


def test_index_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_api_status(client, monkeypatch):
    import src.ui.routes.status as status_mod
    monkeypatch.setattr(status_mod, "_get_live_vix", lambda: 15.0)
    monkeypatch.setattr(status_mod, "_get_active_processes", lambda: [])
    import src.clients.tastytrade_client as tt
    monkeypatch.setattr(tt.TastytradeClient, "get_quote_alerts", lambda self: [])
    response = client.get("/api/status")
    assert response.status_code == 200
    data = response.json()
    assert "market_phase" in data
    assert "active_processes" in data
    assert "gpu_stats" in data


def test_schwab_status(client):
    response = client.get("/api/schwab/status")
    assert response.status_code == 200
    data = response.json()
    assert "valid" in data and "configured" in data


def test_portfolio_summary(client):
    response = client.get("/api/schwab/portfolio/summary")
    assert response.status_code == 200
    data = response.json()
    assert "accounts" in data


def test_screener_status(client):
    response = client.get("/api/screener/continuous-status")
    assert response.status_code == 200
    data = response.json()
    assert "running" in data


def test_watch_targets(client, monkeypatch):
    import src.clients.schwab_client as sc
    monkeypatch.setattr(sc, "get_realtime_quotes_batch", lambda syms: {})
    response = client.get("/api/watch-targets")
    assert response.status_code == 200
    data = response.json()
    assert "targets" in data


def test_alerts_history(client):
    response = client.get("/api/alerts/history?limit=5")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"
    assert "alerts" in data


def test_jobs_queue(client):
    response = client.get("/api/jobs")
    assert response.status_code == 200
    data = response.json()
    assert "jobs" in data
    assert "max_concurrent" in data


def test_reports_list(client):
    response = client.get("/api/reports")
    assert response.status_code == 200
    data = response.json()
    assert "dates" in data


def test_tickers_list(client):
    response = client.get("/api/tickers")
    assert response.status_code == 200
    data = response.json()
    assert "tickers" in data
    assert len(data["tickers"]) > 0


def test_company_names(client):
    response = client.get("/api/company-names")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, dict)


def test_logs_buffer(client):
    response = client.get("/api/logs")
    assert response.status_code == 200
    data = response.json()
    assert "logs" in data


def test_sync_ticker_tastytrade_alerts_not_indexed(client, monkeypatch):
    from run_watch_alerts import SyncResult
    import run_watch_alerts

    monkeypatch.setattr(
        run_watch_alerts,
        "sync_reports_to_watchlist",
        lambda **kwargs: SyncResult(0),
    )

    response = client.post("/api/tastytrade-alerts/sync-ticker", json={"ticker": "NONEXISTENT", "date": "2026-09-23"})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert data["indexed_count"] == 0
    assert "No research reports or watch levels found" in data["message"]


def test_sync_ticker_tastytrade_alerts_gate_rejected(client, monkeypatch):
    from run_watch_alerts import SyncResult
    import run_watch_alerts

    monkeypatch.setattr(
        run_watch_alerts,
        "sync_reports_to_watchlist",
        lambda **kwargs: SyncResult(
            1,
            indexed=["BADTICKER"],
            rejected=[{"ticker": "BADTICKER", "reasons": ["stop $110.00 >= entry_low $100.00"]}],
        ),
    )

    response = client.post("/api/tastytrade-alerts/sync-ticker", json={"ticker": "BADTICKER", "date": "2026-09-23"})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert data["indexed_count"] == 1
    assert "rejected by validation gate" in data["message"]


def test_sync_ticker_tastytrade_alerts_success(client, monkeypatch):
    from run_watch_alerts import SyncResult
    import run_watch_alerts

    monkeypatch.setattr(
        run_watch_alerts,
        "sync_reports_to_watchlist",
        lambda **kwargs: SyncResult(1, indexed=["AAPL"], tt_alerts_count=3, tt_synced=["AAPL"]),
    )

    response = client.post("/api/tastytrade-alerts/sync-ticker", json={"ticker": "AAPL", "date": "2026-09-23"})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["indexed_count"] == 1
    assert data["tt_alerts_count"] == 3
    assert "Successfully synced 3 Tastytrade cloud quote alert(s)" in data["message"]


def test_research_ticker_standalone_page(client):
    """Verify /research/{ticker} serves the standalone research HTML page."""
    response = client.get("/research/CAT")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Deep Research Dossier" in response.text
    assert "REV COPILOT" in response.text


def test_research_ticker_with_date_page(client):
    """Verify /research/{ticker}/{date} serves the standalone research page."""
    response = client.get("/research/CAT/2026-10-01")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Deep Research Dossier" in response.text


def test_research_ticker_cockpit_view(client):
    """Verify /research/{ticker}?view=cockpit serves index.html for auto-opening modal."""
    response = client.get("/research/CAT?view=cockpit")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "REV TERMINAL" in response.text


def test_research_hub_page(client):
    """Verify /research serves the standalone research page."""
    response = client.get("/research")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Deep Research Dossier" in response.text


def test_research_ticker_trades_page(client):
    """Verify /research/{ticker}/trades serves the research HTML page with trades view."""
    response = client.get("/research/CAT/trades")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Prior Executed Trades" in response.text or "Prior Trades" in response.text or "Suggested Trades" in response.text


def test_api_research_ticker_trades(client):
    """Verify /api/research/{ticker}/trades returns JSON list of trades taken."""
    response = client.get("/api/research/AMD/trades")
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["ticker"] == "AMD"
    assert "trades" in data
    assert isinstance(data["trades"], list)
    assert "summary" in data
    assert "total_suggestions" in data["summary"]


def test_api_report_bundle_markdown_loading(client):
    """Verify /api/report/latest/{ticker} loads markdown dossiers from disk."""
    from src import config
    rep_dir = config.BASE_DIR / "reports" / "2026-09-30"
    rep_dir.mkdir(parents=True, exist_ok=True)
    summary_p = rep_dir / "XYZ_summary.md"
    arb_p = rep_dir / "XYZ_arbitration.md"
    if not summary_p.exists() or len(summary_p.read_text(encoding="utf-8")) < 100:
        summary_p.write_text("# XYZ Summary Report\n" + "x" * 150, encoding="utf-8")
    if not arb_p.exists() or len(arb_p.read_text(encoding="utf-8")) < 100:
        arb_p.write_text("# XYZ Arbitration Report\n" + "y" * 150, encoding="utf-8")

    response = client.get("/api/report/latest/XYZ")
    assert response.status_code == 200
    data = response.json()
    assert data["ticker"] == "XYZ"
    assert data["date"] != ""
    assert data["has_deep_research"] is True
    assert len(data.get("summary_md") or "") > 100
    assert len(data.get("arbitration_md") or "") > 100


def test_api_research_timings(client):
    """Verify /api/research/timings returns structured timing records."""
    response = client.get("/api/research/timings?ticker=GOOGL")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "count" in data
    assert "timings" in data
    assert isinstance(data["timings"], list)


def test_api_research_run_tier_support(client, monkeypatch):
    """Verify /api/research/run handles tiers (LITE, MID, FULL) and shortcut modes."""
    import src.ui.routes.research as res_mod
    monkeypatch.setattr(res_mod, "run_research_worker", lambda *args, **kwargs: None)

    # 1. Explicit LITE tier
    res = client.post("/api/research/run", json={"ticker": "TESTL", "mode": "full", "tier": "LITE", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "LITE"
    assert data["ticker"] == "TESTL"

    # 2. Shortcut mode lite_only -> deep_only + LITE
    res = client.post("/api/research/run", json={"ticker": "TESTO", "mode": "lite_only", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "LITE"
    assert data["mode"] == "deep_only"

    # 3. Shortcut mode mid_only -> deep_only + MID
    res = client.post("/api/research/run", json={"ticker": "TESTM", "mode": "mid_only", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "MID"
    assert data["mode"] == "deep_only"

    # 4. Shortcut mode deep_full -> deep_only + FULL
    res = client.post("/api/research/run", json={"ticker": "TESTF", "mode": "deep_full", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "FULL"
    assert data["mode"] == "deep_only"

    # 5. CLOUD tier is a provider switch: full mode collapses to deep_only
    res = client.post("/api/research/run", json={"ticker": "TESTC", "mode": "full", "tier": "CLOUD", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "CLOUD"
    assert data["mode"] == "deep_only"

    # 6. Shortcut mode cloud_only -> deep_only + CLOUD
    res = client.post("/api/research/run", json={"ticker": "TESTD", "mode": "cloud_only", "force": True})
    assert res.status_code == 200
    data = res.json()
    assert data["tier"] == "CLOUD"
    assert data["mode"] == "deep_only"


def test_api_indexes_endpoint(client, monkeypatch):
    """Verify /api/indexes returns structured quotes for key market indexes."""
    import src.ui.routes.research as res_mod

    # Reset cache to test live path
    monkeypatch.setattr(res_mod, "_INDEX_CACHE", {"data": None, "ts": 0.0})

    res = client.get("/api/indexes")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert "indexes" in data
    assert len(data["indexes"]) >= 6

    symbols = [idx["symbol"] for idx in data["indexes"]]
    for expected in ["SPY", "QQQ", "IWM", "DIA", "SMH", "VIX"]:
        assert expected in symbols


def test_quote_router_get_quote_method():
    """Verify QuoteRouter.get_quote returns QuoteData for stocks and indices."""
    import time
    from src.clients.quote_router import get_quote_router, QuoteData
    qr = get_quote_router()
    assert hasattr(qr, "get_quote")

    # Seed in-memory cache to guarantee deterministic test execution without external network dependency
    with qr._cache_lock:
        qr._cache_index["VIX"] = (time.time(), QuoteData(symbol="VIX", last_price=15.5, source="CACHE"))
        qr._cache_surveillance["AAPL"] = (time.time(), QuoteData(symbol="AAPL", last_price=225.0, source="CACHE"))

    # Index symbol test
    q_idx = qr.get_quote("VIX")
    assert q_idx is not None
    assert q_idx.symbol in ("VIX", "^VIX")

    # Regular ticker test (mocked execution or watchlist quote)
    q_stock = qr.get_quote("AAPL")
    assert q_stock is not None
    assert q_stock.symbol == "AAPL"


def test_api_indexes_error_resilience(client, monkeypatch):
    """Verify /api/indexes safely falls back to cache on internal exception."""
    import src.ui.routes.research as res_mod

    cached = {
        "status": "ok",
        "timestamp": "12:00:00 PM",
        "indexes": [{"symbol": "SPY", "name": "S&P 500", "price": 500.0, "change": 1.0, "change_pct": 0.2, "volume": 100}]
    }
    monkeypatch.setattr(res_mod, "_INDEX_CACHE", {"data": cached, "ts": 1.0})

    # Monkeypatch get_realtime_quotes_batch to raise
    def _mock_raise(*args, **kwargs):
        raise RuntimeError("Simulated broker network outage")

    monkeypatch.setattr("src.clients.schwab_client.get_realtime_quotes_batch", _mock_raise)

    # Calling with refresh=True to force bypassing cache check before lock
    res = client.get("/api/indexes?refresh=true")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["indexes"][0]["symbol"] == "SPY"


def test_options_flow_verification_is_context_only():
    """Flow bias / GEX walls / 0DTE card must never be presented as measured trade signals."""
    from src.ui.routes.research import _build_options_flow_verification

    ver = _build_options_flow_verification({
        "data_source": "Schwab test chain",
        "as_of": "14:05:00",
        "days_out": 45,
    })
    assert ver["flow_bias"]["status"] == "CONTEXT"
    assert ver["gex_walls"]["status"] == "CONTEXT"
    assert ver["zero_dte_card"]["status"] in ("UNMEASURED", "FORWARD_LOG")
    assert "FWD LOG" in ver["zero_dte_card"]["badge"]
    assert ver["zero_dte_card"]["observations"] >= 0
    assert ver["source"] == "Schwab test chain"
    assert ver["as_of_et"] == "14:05:00"
    assert ver["chain_days"] == 45
    assert "prior-session" in ver["oi_note"]
    assert "last print" in ver["side_note"]
    assert isinstance(ver["gex_walls"]["validation"], dict)


def test_options_flow_verification_reports_0dte_forward_log_progress(tmp_path, monkeypatch):
    from src.tracking import forward_log as fl
    from src.ui.routes.research import _build_options_flow_verification

    ledger = tmp_path / "fwd_0dte.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: ledger)
    fl.record_forward_observation("OPTIONS_FLOW_0DTE", "SPY", {
        "date": "2026-11-30", "time_et": "13:41:00", "side": "CALL",
        "verdict": "TAKE_CALLS", "entry_px": 100.0, "stop_px": 99.0, "target_px": 102.0,
    })

    ver = _build_options_flow_verification({"data_source": "test", "as_of": "13:41:09", "days_out": 45})
    assert ver["zero_dte_card"]["observations"] == 1
    assert "n=1/200" in ver["zero_dte_card"]["badge"]






