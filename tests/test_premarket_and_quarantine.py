"""Tests for Pre-Market Game Plan service and quarantined watch-target status preservation."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.ui.services import premarket_service as pm


def test_ema_sma_and_gap_flags():
    vals = [float(i) for i in range(1, 205)]
    assert pm._sma(vals, 50) == round(sum(vals[-50:]) / 50, 2)
    assert pm._sma(vals, 200) == round(sum(vals[-200:]) / 200, 2)
    assert pm._sma(vals[:10], 20) is None
    assert pm._ema(vals, 20) is not None and pm._ema(vals, 20) > pm._sma(vals, 50)

    long_stalk = {
        "ticker": "OMC", "side": "LONG", "status": "STALKING",
        "entry_zone_low": 85.0, "entry_zone_high": 86.0,
        "tactical_stop": 82.0, "target_1": 95.0,
    }
    assert pm._gap_flag(long_stalk, 85.5, 87.0)["flag"] == "GAPPING_INTO_ZONE"
    assert pm._gap_flag(long_stalk, 83.5, 87.0)["flag"] == "GAP_PAST_ZONE"
    assert pm._gap_flag(long_stalk, 81.5, 86.5)["flag"] == "GAP_THROUGH_STOP"

    long_held = {**long_stalk, "status": "IN_TRADE"}
    assert pm._gap_flag(long_held, 95.5, 92.0)["flag"] == "GAP_THROUGH_T1"
    assert pm._gap_flag(long_held, 90.0, 87.0)["flag"] == "BIG_GAP"
    assert pm._gap_flag(long_held, 88.0, 87.5) is None

    short_held = {
        "ticker": "XEL", "side": "SHORT", "status": "IN_TRADE",
        "entry_zone_low": 80.0, "entry_zone_high": 80.5,
        "tactical_stop": 82.0, "target_1": 76.0,
    }
    assert pm._gap_flag(short_held, 82.5, 80.0)["flag"] == "GAP_THROUGH_STOP"
    assert pm._gap_flag(short_held, 75.5, 78.0)["flag"] == "GAP_THROUGH_T1"
    assert pm._gap_flag({**short_held, "status": "STALKING"}, 81.2, 79.8)["flag"] == "GAP_PAST_ZONE"

    # Session modes (ET): premarket, RTH, closed/weekend
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    assert pm._session_mode(datetime(2026, 12, 21, 8, 15, tzinfo=et)) == "PREMARKET"
    assert pm._session_mode(datetime(2026, 12, 21, 11, 0, tzinfo=et)) == "RTH"
    assert pm._session_mode(datetime(2026, 12, 20, 12, 0, tzinfo=et)) == "CLOSED"


def test_extract_earnings_soon_window():
    rows = [
        {"ticker": "A", "status": "IN_TRADE", "side": "LONG", "raw_json": json.dumps({"next_earnings_date": "2026-12-23"})},
        {"ticker": "B", "status": "STALKING", "side": "LONG", "raw_json": json.dumps({"next_earnings_date": "2026-12-21"})},
        {"ticker": "C", "status": "STALKING", "side": "LONG", "raw_json": json.dumps({"next_earnings_date": "2027-02-17"})},
    ]
    res = pm._extract_earnings_soon(rows, date(2026, 12, 20))
    assert [x["ticker"] for x in res] == ["B", "A"]
    assert res[0]["days_away"] == 1
    assert res[1]["days_away"] == 3


def test_build_premarket_game_plan_uses_existing_sources(monkeypatch):
    monkeypatch.setattr(pm, "_PAYLOAD_CACHE", None)
    monkeypatch.setattr(pm, "_load_etf_matrix", lambda: {
        "as_of_et": "2026-12-20 19:00 ET",
        "master_regime": "RANGE",
        "etfs": {
            "SPY": {
                "spot": 727.39,
                "gex": {"regime": "LONG_GAMMA", "gamma_flip": 711.52, "put_wall": 700.0, "call_wall": 750.0},
                "index_setup": {"pdh": 728.45, "pdl": 714.69, "pdc": 727.39, "iv_rank": 30.9,
                                "em": {"dollar": 4.85, "low": 722.54, "high": 732.24, "dte": 1}},
            }
        },
    })
    monkeypatch.setattr(pm, "_load_active_rows", lambda: [
        {"ticker": "OMC", "side": "LONG", "verdict": "STALK", "status": "STALKING",
         "entry_zone_low": 85.26, "entry_zone_high": 85.90, "tactical_stop": 82.08,
         "target_1": 95.59, "last_price": 86.21, "raw_json": json.dumps({"next_earnings_date": "2027-02-17"})},
        {"ticker": "ORLY", "side": "LONG", "verdict": "CASH_SKIP", "status": "STALKING",
         "entry_zone_low": 83.27, "entry_zone_high": 83.27, "tactical_stop": 80.45,
         "target_1": 88.91, "last_price": 86.28, "raw_json": "{}"},
    ])
    monkeypatch.setattr(pm, "_get_index_mas", lambda: {
        "SPY": {"ema20": 720.0, "sma50": 710.0, "sma200": 680.0,
                "last_bar_date": "2026-12-18", "last_bar_close": 728.00, "prev_bar_close": 719.14}
    })
    from src.clients.quote_router import quote_router as qr
    monkeypatch.setattr(
        qr,
        "get_watchlist_quotes_batch",
        lambda syms: {
            "SPY": SimpleNamespace(last_price=724.0, close=719.14, bid=723.9, ask=724.1, is_extended_hours=True, source="ALPACA"),
            "OMC": SimpleNamespace(last_price=85.5, close=86.21, bid=85.4, ask=85.6, is_extended_hours=True, source="TASTYTRADE"),
            "GOOGL": SimpleNamespace(last_price=290.1, close=282.49, bid=0.0, ask=0.0, is_extended_hours=True, source="TASTYTRADE"),
        },
    )
    # Add GOOGL row with zero-sided off-hours print; must be ignored (no false BIG_GAP)
    orig_rows = pm._load_active_rows
    monkeypatch.setattr(pm, "_load_active_rows", lambda: orig_rows() + [
        {"ticker": "GOOGL", "side": "LONG", "verdict": "STALK", "status": "IN_TRADE",
         "entry_zone_low": 272.11, "entry_zone_high": 272.11, "tactical_stop": 259.54,
         "target_1": 297.25, "last_price": 284.84, "raw_json": "{}"},
    ])

    out = pm.build_premarket_game_plan(force=True)
    spy = next(x for x in out["indexes"] if x["symbol"] == "SPY")
    assert spy["spot"] == 724.0
    assert spy["pdc"] == 728.00  # completed daily bar close beats lagging Alpaca close (719.14) and stale matrix pdc (727.39)
    assert spy["gap_pct"] == round(((724.0 - 728.00) / 728.00) * 100, 2)
    assert spy["put_wall"] == 700.0 and spy["call_wall"] == 750.0 and spy["ema20"] == 720.0
    assert [g["ticker"] for g in out["gap_watch"]] == ["OMC"]  # CASH_SKIP ORLY + zero-bid GOOGL excluded
    assert out["status"] if "status" in out else True
    assert out["gap_watch"][0]["flag"] == "GAPPING_INTO_ZONE"
    assert out["gap_watch"][0]["gap_to_zone_pct"] == 0.0


def test_cross_asset_prev_close_multilot_and_ticket_cancel(monkeypatch):
    # Live bar matches last_px -> previous completed bar is closes[-2]
    assert pm._prev_close_from_bars(7384.25, [7196.25, 7215.06, 7384.25]) == 7215.06
    # Last bar differs from last_px -> closes[-1] is already prior close
    assert pm._prev_close_from_bars(7384.25, [7196.25, 7215.06]) == 7215.06

    # Multi-lot aggregation + short-call proximity
    monkeypatch.setattr("src.tracking.schwab_portfolio_manager.get_portfolio_positions", lambda: [
        {"symbol": "GOOGL", "asset_type": "EQUITY", "quantity": 176.87, "market_value": 51642.0, "average_price": 161.12, "current_price": 291.98},
        {"symbol": "GOOGL", "asset_type": "EQUITY", "quantity": 17.10, "market_value": 4992.5, "average_price": 176.05, "current_price": 291.98},
        {"symbol": "GOOGL_C", "asset_type": "OPTION", "quantity": -1, "market_value": -200.0, "put_call": "CALL", "underlying": "GOOGL", "strike": 295.0, "underlying_price": 291.98, "expiration": "2026-12-26"},
    ])
    monkeypatch.setattr("src.logic.order_ticket.open_tickets", lambda days=10: [
        {"ticker": "OMC", "side": "BUY", "order_type": "LAYERED", "qty": 97, "limit_price": 85.90, "max_chase_price": 86.58, "stop": 82.08, "target_1": 95.59, "layers": {"tranches": []}},
    ])
    tks, held, syms, sc = pm._load_tickets_and_held([{"ticker": "GOOGL", "tactical_stop": 259.54}])
    assert "GOOGL" in syms
    assert len(held) == 1 and held[0]["lots"] == 2 and round(held[0]["qty"], 2) == 193.97
    assert held[0]["stop_buf_pct"] is not None and held[0]["stop_buf_pct"] > 10.0
    assert len(sc) == 1 and sc[0]["strike"] == 295.0
    assert tks[0]["max_chase_price"] == 86.58

    # End-to-end ticket open_action flags
    monkeypatch.setattr(pm, "_PAYLOAD_CACHE", None)
    monkeypatch.setattr(pm, "_get_cross_assets", lambda: [{"label": "/ES", "symbol": "ES=F", "unit": "pct", "price": 7384.0, "change_pct": 2.34}])
    monkeypatch.setattr(pm, "_load_etf_matrix", lambda: {"etfs": {}})
    monkeypatch.setattr(pm, "_load_active_rows", lambda: [])
    monkeypatch.setattr(pm, "_get_index_mas", lambda: {})
    monkeypatch.setattr(pm, "_trigger_memo_async", lambda ctx, force_brief=False: ({"text": "ok", "source": "deterministic"}, False))
    from src.clients.quote_router import quote_router as qr
    monkeypatch.setattr(qr, "get_watchlist_quotes_batch", lambda syms: {
        "OMC": SimpleNamespace(last_price=87.50, close=86.21, bid=87.45, ask=87.55, is_extended_hours=True, volume=50000, source="ALPACA"),
    })
    p = pm.build_premarket_game_plan(force=True)
    assert p["tickets"][0]["open_action"] == "CANCEL_ABOVE_CHASE"
    assert p["tickets"][0]["premarket_vol"] == 50000
    assert p["cross_assets"][0]["label"] == "/ES"


def test_evaluate_watch_cycle_preserves_long_term_watch(isolated_databases, monkeypatch):
    import run_watch_alerts as rwa
    from src.tracking import watch_manager as wm

    wm.init_watch_db()
    wm.upsert_watch_target({
        "ticker": "ORLY", "date": "2026-12-20", "verdict": "CASH_SKIP", "conviction": 4,
        "actionable": False, "side": "LONG", "status": "LONG_TERM_WATCH",
        "shares_plan": {
            "side": "LONG", "entry_type": "LIMIT", "entry_zone_low": 83.27,
            "entry_zone_high": 83.27, "tactical_stop": 80.45, "target_1": 88.91, "target_2": 92.59,
        },
    })
    monkeypatch.setattr(rwa, "sync_active_suggestions_to_watch_targets", lambda **kw: 0)
    monkeypatch.setattr(rwa, "sweep_expired_watch_targets", lambda **kw: 0)
    monkeypatch.setattr(rwa, "_collect_armed_coverage", lambda _seen: [])
    monkeypatch.setattr(rwa, "get_current_price", lambda _s: 86.28)
    from src.clients.quote_router import quote_router as qr
    monkeypatch.setattr(
        qr,
        "get_watchlist_quotes_batch",
        lambda syms, **_kw: {"ORLY": SimpleNamespace(last_price=95.0, close=86.28, is_extended_hours=False, volume=0)},
    )
    monkeypatch.setattr(qr, "quote_triggerable", lambda qd: True)
    monkeypatch.setattr(rwa, "_apply_running_rescore", MagicMock(side_effect=AssertionError("must not rescore quarantined")))
    monkeypatch.setattr(rwa, "get_active_watch_targets", lambda: wm.get_all_watch_targets())

    # Even above T2 ($92.59) and T1 ($88.91), quarantined LONG_TERM_WATCH must stay untouched
    rwa.evaluate_watch_cycle(sync_sheets=False, ticker_filter="ORLY")
    with wm._get_connection() as conn:
        row = dict(conn.execute("SELECT status, evaluation_verdict, actionable FROM watch_targets WHERE ticker='ORLY'").fetchone())
    assert row["status"] == "LONG_TERM_WATCH"
    assert row["evaluation_verdict"] == "LONG_TERM_WATCH"
    assert row["actionable"] == 0
