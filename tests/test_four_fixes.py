"""Regression tests for the 4 fixes on top of d56ec48."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.utils import market_calendar as mc

ET = mc.ET
MT = ZoneInfo("America/Denver")


# --- 1. Alert queue rotation: 40 PENDING_SCRAPE alerts all get checked ---

def test_auto_triage_rotates_through_all_40_pending_scrape_alerts(tmp_path, monkeypatch):
    import src.tracking.alert_db as adb
    import src.tracking.auto_triage_daemon as atd

    alerts_db = tmp_path / "alerts.db"
    monkeypatch.setattr(adb, "DB_PATH", alerts_db)
    adb.init_alert_db()

    today = "2026-12-21"
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: today)
    monkeypatch.setattr(atd, "_open_daily_session_date", lambda now_et=None: None)

    with sqlite3.connect(str(alerts_db)) as conn:
        for i in range(40):
            ts = f"{today} 16:02:{i % 60:02d}"
            conn.execute(
                "INSERT INTO alerts (message_id, email_id, date, timestamp, symbol, action, strategy, "
                "setup, raw_payload, status, routing_stage, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'ALERT', 'Daily', 'Measured Lane Check', '{}', 'PENDING_SCRAPE', 'PENDING_SCRAPE', ?)",
                (f"m-{i:02d}", f"e-{i:02d}", today, ts, f"T{i:02d}", ts),
            )
        conn.commit()

    checked = []
    monkeypatch.setattr(
        atd,
        "handle_daily_alert",
        lambda a: (checked.append(a["message_id"]), {"handled": True, "status": "PENDING_SCRAPE"})[1],
    )
    daemon = atd.AutoTriageDaemon(poll_interval=999, batch_size=15)
    daemon._checked_seq = {"stale-id-from-yesterday": 99}
    for _ in range(3):
        daemon._process_batch(llm_online=False)
    assert len(set(checked)) == 40, f"only checked {len(set(checked))}/40"
    assert "stale-id-from-yesterday" not in daemon._checked_seq


# --- 2. Gate and ticket both use the 16:20 raw file, never the 12:40 triage copy ---

def test_gate_and_ticket_use_fresh_1620_raw_not_1240_triage(tmp_path, monkeypatch):
    import src.data.datawindow_loader as dwl
    import src.logic.data_window_filter as dwf
    import src.logic.order_ticket as ot
    import src.tracking.alert_db as adb
    import src.tracking.auto_triage_daemon as atd
    import src.tracking.ticket_paper as tp
    import src.tracking.watch_manager as wm

    d_str = "2026-12-21"
    alerts_db = tmp_path / "alerts.db"
    watch_db = tmp_path / "watch.db"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(adb, "DB_PATH", alerts_db)
    monkeypatch.setattr(wm, "DB_PATH", watch_db)
    monkeypatch.setenv("STOCK_DB_PATH", str(watch_db))
    monkeypatch.setattr(config, "research_watch_db_path", lambda: watch_db)
    adb.init_alert_db()

    # Stale 12:40 triage file with BAD R:R (stop=99, target=101 -> R:R 1.0, fails gate)
    tri_dir = tmp_path / "data" / "triage" / d_str / "_DEEP_RESEARCH" / "XYZ"
    tri_dir.mkdir(parents=True)
    tri_file = tri_dir / "XYZ_datawindow.json"
    tri_file.write_text(json.dumps({
        "ticker": "XYZ", "bar_date": d_str, "close": 100.0,
        "Long Entry": 100.0, "Long Stop Loss": 99.0, "Long Target": 101.0,
        "Zone RR Flags Pack": 0, "Signal Pack": 0, "Action Long Code": 0,
    }), encoding="utf-8")
    t_mid = datetime(2026, 12, 21, 12, 40, tzinfo=ET).timestamp()
    os.utime(tri_file, (t_mid, t_mid))

    # Fresh 16:20 raw file with GOOD measured levels (entry=99, stop=95, target=115 -> R:R 3.0)
    raw_dir = tmp_path / "data" / "raw" / d_str / "XYZ"
    raw_dir.mkdir(parents=True)
    raw_file = raw_dir / "XYZ_datawindow.json"
    raw_file.write_text(json.dumps({
        "ticker": "XYZ", "bar_date": d_str, "close": 100.0,
        "Long Entry": 99.0, "Long Stop Loss": 95.0, "Long Target": 115.0,
        "Zone RR Flags Pack": 5, "Signal Pack": 36, "Action Long Code": 10,
        "Ext Z Self Relative": 0.0, "atr14": 2.0,
    }), encoding="utf-8")
    t_post = datetime(2026, 12, 21, 16, 20, tzinfo=ET).timestamp()
    os.utime(raw_file, (t_post, t_post))

    # Sanity: load_datawindow prefers the 12:40 triage copy; load_fresh_datawindow picks the 16:20 raw copy
    assert dwl.load_datawindow("XYZ", d_str)["Long Stop Loss"] == 99.0
    fresh, reason = dwl.load_fresh_datawindow("XYZ", d_str)
    assert reason is None and fresh["Long Stop Loss"] == 95.0

    # Ensure datawindow_gate never reloads from load_datawindow when dw is passed
    seen_stops = []
    monkeypatch.setattr(tp, "record_ticket", lambda tk: seen_stops.append(tk["stop"]) or False)
    monkeypatch.setattr(ot, "ticket_blocker", lambda *a, **kw: None)
    monkeypatch.setattr(ot, "_earnings_within", lambda *a, **kw: None)
    monkeypatch.setattr(tp, "has_open", lambda *a, **kw: False)

    alert = {"message_id": "m-xyz", "symbol": "XYZ", "date": d_str, "strategy": "Daily", "setup": "Regular", "raw_payload": "{}"}
    res = atd.handle_daily_alert(alert, now_et=datetime(2026, 12, 21, 16, 25, tzinfo=ET))
    assert res["handled"] is False and res["dw"]["Long Stop Loss"] == 95.0
    assert seen_stops == [95.0], "ticket must use the 16:20 raw levels"

    monkeypatch.setattr(dwl, "load_datawindow", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not reload stale DW")))
    ok, fails = dwf.datawindow_gate("XYZ", d_str, dw=res["dw"])
    assert ok is True or all("no Data Window" not in f for f in fails)
    # Also confirm evaluate_alert_gated passes fresh dw through without reloading
    gate_seen = []
    monkeypatch.setattr(atd, "_data_window_gate", lambda a, dw=None: gate_seen.append(dw["Long Stop Loss"]) or (True, []))
    import src.tracking.alert_evaluator as ae
    monkeypatch.setattr(ae, "evaluate_alert_payload", lambda a, use_tools=False: {"llm_decision": "WATCH"})
    ae.evaluate_alert_gated(alert, use_tools=False, dw=res["dw"])
    assert gate_seen == [95.0]


# --- 3. Holidays (2026-12-25 closed all day) and early close (2026-12-24 regular ends 13:00 ET) ---

def test_holidays_and_early_closes_across_status_pulse_and_market_hours(monkeypatch):
    import main
    import run_market_orchestrator as rmo
    from src.clients import quote_router as qr, schwab_client as sc
    from src.screener import continuous_screener_daemon as csd
    from src.ui.routes import status as st_route
    from src.ui.services import opportunity_service as opp

    class _FakeDT(datetime):
        _now_map = {}
        @classmethod
        def now(cls, tz=None):
            base = cls._now_map["et"]
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)

    def _set_et(dt_et):
        _FakeDT._now_map["et"] = dt_et
        for mod in (st_route, opp, main, rmo, csd, qr, sc):
            monkeypatch.setattr(mod, "datetime", _FakeDT, raising=False)

    monkeypatch.setattr(st_route, "_slow_probes", lambda: {
        "llm_online": False, "llm_status": "offline", "tracker_pid": None, "gpu_stats": [],
        "active_procs": [], "vix_price": None, "tasty_count": 0, "tasty_auth": False, "schwab_status": None,
    })
    monkeypatch.setattr(opp, "get_current_prices_batch", lambda *a, **kw: {})

    # 2026-12-25 11:00 ET (Christmas Day) -> closed everywhere
    _set_et(datetime(2026, 12, 25, 11, 0, tzinfo=ET))
    st = st_route.get_system_status()
    assert st["market_open"] is False and st["market_phase"] == "HOLIDAY_CLOSED"
    pulse = opp.get_live_market_pulse()
    assert pulse["market_open"] is False and pulse["market_phase"] == "HOLIDAY_CLOSED"
    assert main.is_market_hours() is False
    assert rmo.is_market_hours() is False
    assert csd.ContinuousScreenerDaemon.__new__(csd.ContinuousScreenerDaemon).is_market_hours() is False
    assert qr.QuoteRouter.__new__(qr.QuoteRouter).is_market_hours() is False
    assert sc._market_hours_now() is False
    from src.tracking import ops_alerts as oa
    assert oa._in_market_hours(datetime(2026, 12, 25, 9, 0, tzinfo=MT)) is False
    assert oa._in_market_hours(datetime(2026, 12, 24, 9, 0, tzinfo=MT)) is True

    # 2026-12-24 12:59 ET (early close) -> REGULAR_OPEN; 13:01 ET -> AFTER_HOURS (closed)
    _set_et(datetime(2026, 12, 24, 12, 59, tzinfo=ET))
    assert st_route.get_system_status()["market_phase"] == "REGULAR_OPEN"
    assert opp.get_live_market_pulse()["market_open"] is True
    assert sc._market_hours_now() is True

    _set_et(datetime(2026, 12, 24, 13, 1, tzinfo=ET))
    st_after = st_route.get_system_status()
    assert st_after["market_open"] is False and st_after["market_phase"] == "AFTER_HOURS"
    pulse_after = opp.get_live_market_pulse()
    assert pulse_after["market_open"] is False and pulse_after["market_phase"] == "AFTER_HOURS"
    # Configured extended hours on a trading day remain active
    assert main.is_market_hours() is True
    assert rmo.is_market_hours() is True
    assert sc._market_hours_now() is True  # within 13:30 ET chain TTL window

    _set_et(datetime(2026, 12, 24, 13, 35, tzinfo=ET))
    assert sc._market_hours_now() is False
    from src.tracking import ops_alerts as oa
    assert oa._in_market_hours(datetime(2026, 12, 25, 9, 0, tzinfo=MT)) is False
    assert oa._in_market_hours(datetime(2026, 12, 24, 9, 0, tzinfo=MT)) is True


# --- 4. LEADER_DIP cross-process once-per-day lock + /api/status telemetry ---

def test_leader_dip_runs_once_per_day_across_sources_and_shows_in_status(tmp_path, monkeypatch):
    from src.tracking import leader_dip as ld, watch_manager as wm
    from src.ui.routes import status as st_route

    watch_db = tmp_path / "watch.db"
    monkeypatch.setattr(wm, "DB_PATH", watch_db)
    monkeypatch.setenv("STOCK_DB_PATH", str(watch_db))
    monkeypatch.setattr(config, "research_watch_db_path", lambda: watch_db)

    calls = []
    fake_scan = lambda now_et=None: (
        calls.append(now_et),
        {"recorded": 3, "universe_size": 500, "leaders": 50},
    )[1]
    t_et = datetime(2026, 12, 21, 12, 30, tzinfo=ET)

    r1 = ld.maybe_run_scheduled_scan(now_et=t_et, source="main_loop", scan_fn=fake_scan)
    r2 = ld.maybe_run_scheduled_scan(now_et=t_et, source="backend", scan_fn=fake_scan)
    r3 = ld.maybe_run_scheduled_scan(now_et=t_et, source="orchestrator", scan_fn=fake_scan)
    assert r1["recorded"] == 3
    assert r2["skipped"] == "already_claimed"
    assert r3["skipped"] == "already_claimed"
    assert len(calls) == 1

    monkeypatch.setattr(st_route, "_slow_probes", lambda: {
        "llm_online": False, "llm_status": "offline", "tracker_pid": None, "gpu_stats": [],
        "active_procs": [], "vix_price": None, "tasty_count": 0, "tasty_auth": False, "schwab_status": None,
    })
    st = st_route.get_system_status()
    assert st["leader_dip"]["signal_date"] == "2026-12-21"
    assert st["leader_dip"]["last_candidate_count"] == 3
    assert st["leader_dip"]["last_scan_at"] is not None
    assert st["leader_dip"]["running"] is False
    assert st["leader_dip"]["source"] == "main_loop"

    # Transient error on a new day must NOT permanently lock out retries inside 12:30-12:34 ET
    t2 = datetime(2026, 12, 22, 12, 30, tzinfo=ET)
    attempts = []

    def _flaky(now_et=None):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("transient timeout")
        if len(attempts) == 2:
            return {"recorded": 0, "universe_size": 500, "leaders": 50, "skipped": "no_live_spy_quote"}
        return {"recorded": 2, "universe_size": 500, "leaders": 50}

    assert "error" in ld.maybe_run_scheduled_scan(now_et=t2, source="main_loop", scan_fn=_flaky)
    assert ld.maybe_run_scheduled_scan(now_et=t2, source="backend", scan_fn=_flaky)["skipped"] == "no_live_spy_quote"
    assert ld.maybe_run_scheduled_scan(now_et=t2, source="orchestrator", scan_fn=_flaky)["recorded"] == 2
    assert ld.maybe_run_scheduled_scan(now_et=t2, source="orchestrator", scan_fn=_flaky)["skipped"] == "already_claimed"
    assert len(attempts) == 3
