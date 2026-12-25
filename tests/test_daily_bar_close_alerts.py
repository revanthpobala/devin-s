"""Tests for Daily bar-close alert handling: bar-final times, fresh DW gating, scrape queueing,
shared Measured-first ordering, and late-alert weekend/holiday processing windows.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.data.datawindow_loader import load_fresh_datawindow
from src.logic import order_ticket as ot
from src.logic.deep_research.deterministic import bar_is_forming
from src.utils import market_calendar as mc

ET = mc.ET
MT = ZoneInfo("America/Denver")


def _write_dw(base_dir: Path, folder_date: str, ticker: str, bar_date: str, mtime_et: datetime, extra=None) -> Path:
    d = base_dir / "data" / "raw" / folder_date / ticker.upper()
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ticker.upper()}_datawindow.json"
    payload = {
        "ticker": ticker.upper(),
        "bar_date": bar_date,
        "close": 100.0,
        "Long Entry Zone Bot": 99.0,
        "Long Entry Zone Top": 101.0,
        "Long Stop Loss": 95.0,
        "Long Target": 115.0,
        "Long In Zone": 1.0,
        "Fade Long Flag": 0.0,
        "Action Long Code": 0,
    }
    if extra:
        payload.update(extra)
    p.write_text(json.dumps(payload), encoding="utf-8")
    ts = mtime_et.timestamp()
    os.utime(p, (ts, ts))
    return p


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    import src.tracking.alert_db as adb
    import src.tracking.watch_manager as wm
    import src.ui.services.research_queue as rq

    alerts_db = tmp_path / "alerts.db"
    watch_db = tmp_path / "watch.db"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(adb, "DB_PATH", alerts_db)
    monkeypatch.setattr(wm, "DB_PATH", watch_db)
    monkeypatch.setenv("STOCK_DB_PATH", str(watch_db))
    monkeypatch.setattr(config, "research_watch_db_path", lambda: watch_db)
    monkeypatch.setattr(rq, "dispatch_next_queued_job", lambda: None)
    import src.tracking.auto_triage_daemon as atd

    monkeypatch.setattr(atd, "dispatch_next_queued_job", lambda: None)
    adb.init_alert_db()
    rq.init_db()
    return tmp_path, alerts_db, watch_db


def _insert_alert(alerts_db: Path, msg_id: str, d_str: str, symbol: str, strategy: str = "Daily",
                  setup: str = "", raw_payload: str = "{}", status: str = "INGESTED"):
    with sqlite3.connect(str(alerts_db)) as conn:
        conn.execute(
            "INSERT INTO alerts (message_id, email_id, date, timestamp, symbol, action, strategy, "
            "setup, raw_payload, status, routing_stage, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'ALERT', ?, ?, ?, ?, 'RECORDED', ?)",
            (msg_id, msg_id, d_str, f"{d_str} 16:02:00", symbol, strategy, setup, raw_payload, status, f"{d_str}T16:02:00"),
        )
        conn.commit()


def _alert_row(alerts_db: Path, msg_id: str) -> dict:
    with sqlite3.connect(str(alerts_db)) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM alerts WHERE message_id = ?", (msg_id,)).fetchone())


# --- 1. Bar-final time ---

def test_bar_final_regular_and_early_close():
    assert not bar_is_forming("2026-12-21", datetime(2026, 12, 21, 16, 2, tzinfo=ET))
    assert bar_is_forming("2026-12-21", datetime(2026, 12, 21, 15, 59, tzinfo=ET))
    assert bar_is_forming("2026-12-21", datetime(2026, 12, 21, 16, 0, tzinfo=ET))
    # Aware MT timestamp converted to ET: 14:02 MT == 16:02 ET (final), 13:59 MT == 15:59 ET (forming)
    assert not bar_is_forming("2026-12-21", datetime(2026, 12, 21, 14, 2, tzinfo=MT))
    assert bar_is_forming("2026-12-21", datetime(2026, 12, 21, 13, 59, tzinfo=MT))
    # Early close (Christmas Eve 2026-12-24 closes 13:00 ET -> final 13:01 ET)
    assert not bar_is_forming("2026-12-24", datetime(2026, 12, 24, 13, 2, tzinfo=ET))
    assert bar_is_forming("2026-12-24", datetime(2026, 12, 24, 13, 0, tzinfo=ET))


def test_legacy_close_hm_argument_is_ignored():
    # Even if a caller passes (14, 30), real exchange close + 1 min (16:01 ET) governs.
    assert bar_is_forming("2026-11-02", datetime(2026, 11, 2, 15, 0, tzinfo=ET), (14, 30))


# --- 2. Fresh Data Window check + scrape queueing + dedupe/priority/retry/expiry ---

def test_midday_and_stale_folder_rejected_for_close_alert(isolated_env):
    tmp_path, _, _ = isolated_env
    # Older folder from previous day must NEVER be used as fallback
    _write_dw(tmp_path, "2026-12-18", "AAPL", "2026-12-18", datetime(2026, 12, 18, 16, 5, tzinfo=ET))
    dw, reason = load_fresh_datawindow("AAPL", "2026-12-21")
    assert dw is None and "2026-12-21" in reason

    # Midday scrape on alert date (captured before 16:01 ET) is rejected
    _write_dw(tmp_path, "2026-12-21", "AAPL", "2026-12-21", datetime(2026, 12, 21, 12, 0, tzinfo=ET))
    dw, reason = load_fresh_datawindow("AAPL", "2026-12-21")
    assert dw is None and "before bar final" in reason

    # Wrong last bar date captured after 16:01 ET is also rejected
    _write_dw(tmp_path, "2026-12-21", "MSFT", "2026-12-18", datetime(2026, 12, 21, 16, 5, tzinfo=ET))
    dw, reason = load_fresh_datawindow("MSFT", "2026-12-21")
    assert dw is None and "last bar date 2026-12-18 != 2026-12-21" in reason

    # Valid post-close scrape (16:02 ET regular, 13:02 ET early close) passes
    _write_dw(tmp_path, "2026-12-21", "AAPL", "2026-12-21", datetime(2026, 12, 21, 16, 2, tzinfo=ET))
    dw, reason = load_fresh_datawindow("AAPL", "2026-12-21")
    assert dw is not None and reason is None and dw["dw_bar_date"] == "2026-12-21"

    _write_dw(tmp_path, "2026-12-24", "NVDA", "2026-12-24", datetime(2026, 12, 24, 13, 2, tzinfo=ET))
    dw_ec, reason_ec = load_fresh_datawindow("NVDA", "2026-12-24")
    assert dw_ec is not None and reason_ec is None


def test_missing_dw_queues_one_scrape_promotes_measured_retries_failed_and_expires(isolated_env):
    import src.tracking.auto_triage_daemon as atd
    import src.ui.services.research_queue as rq

    _, alerts_db, watch_db = isolated_env
    _insert_alert(alerts_db, "m-reg", "2026-12-21", "AAPL", setup="Regular Daily")
    _insert_alert(alerts_db, "m-meas", "2026-12-21", "AAPL", setup="Measured Lane Check")

    now_ok = datetime(2026, 12, 21, 16, 5, tzinfo=ET)
    r1 = atd.handle_daily_alert(_alert_row(alerts_db, "m-reg"), now_et=now_ok)
    assert r1["status"] == "PENDING_SCRAPE"
    assert _alert_row(alerts_db, "m-reg")["llm_decision"] is None
    assert _alert_row(alerts_db, "m-reg")["status"] == "PENDING_SCRAPE"

    # Second alert for same ticker dedupes and promotes QUEUED job to Measured Lane Check
    r2 = atd.handle_daily_alert(_alert_row(alerts_db, "m-meas"), now_et=now_ok)
    assert r2["status"] == "PENDING_SCRAPE"
    with sqlite3.connect(str(watch_db)) as conn:
        jobs = conn.execute("SELECT job_id, mode, status, stage_detail FROM active_research_jobs").fetchall()
    assert len(jobs) == 1
    assert jobs[0][1] == "scrape_only" and jobs[0][3].startswith("Measured Lane Check")

    # Priority sort places Measured Lane Check strictly ahead of other jobs
    ordered = rq._score_and_sort_queued_jobs([
        {"ticker": "SPY", "target_date": "2026-12-21", "stage_detail": "Daily close scrape"},
        {"ticker": "AAPL", "target_date": "2026-12-21", "stage_detail": "Measured Lane Check (scrape)"},
    ])
    assert ordered[0]["ticker"] == "AAPL"

    # Marking the scrape FAILED allows retry on next check
    with sqlite3.connect(str(watch_db)) as conn:
        conn.execute("UPDATE active_research_jobs SET status = 'FAILED' WHERE job_id = ?", (jobs[0][0],))
        conn.commit()
    assert atd.enqueue_daily_scrape("AAPL", "2026-12-21", is_measured=True) is True
    with sqlite3.connect(str(watch_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM active_research_jobs").fetchone()[0] == 2

    # Still missing DW past next session open (2026-12-22 09:30 ET) -> EXPIRED_NO_DATA
    r_exp = atd.handle_daily_alert(_alert_row(alerts_db, "m-meas"), now_et=datetime(2026, 12, 22, 9, 30, tzinfo=ET))
    assert r_exp["status"] == "EXPIRED_NO_DATA"
    row = _alert_row(alerts_db, "m-meas")
    assert row["status"] == "EXPIRED_NO_DATA" and row["routing_stage"] == "ARCHIVED"
    assert row["llm_decision"].startswith("EXPIRED_NO_DATA:")


# --- 3. Ordering: maybe_measured_ticket runs FIRST in BOTH main.py and AutoTriageDaemon ---

def test_measured_alert_reaches_ticket_first_in_both_paths(isolated_env, monkeypatch):
    import main
    import src.tracking.alert_evaluator as ae
    import src.tracking.auto_triage_daemon as atd

    tmp_path, alerts_db, _ = isolated_env
    _write_dw(tmp_path, "2026-12-21", "TSLA", "2026-12-21", datetime(2026, 12, 21, 16, 2, tzinfo=ET))
    _insert_alert(alerts_db, "m-main", "2026-12-21", "TSLA", setup="Measured Lane Check")
    _insert_alert(alerts_db, "m-daemon", "2026-12-21", "TSLA", setup="Measured Lane Check")

    events = []
    monkeypatch.setattr(
        ot,
        "maybe_measured_ticket",
        lambda tkr, d, dw=None, now_et=None: events.append(("ticket", tkr, d)) or {"lane": "ZONE_RR"},
    )
    monkeypatch.setattr(
        ae,
        "evaluate_alert_gated",
        lambda a, use_tools=False: events.append(("gate", a["message_id"])) or {"llm_decision": "SKIPPED: Data Window gate"},
    )
    monkeypatch.setattr(
        atd,
        "_data_window_gate",
        lambda a: events.append(("daemon_gate", a["message_id"])) or (False, ["missing"]),
    )
    monkeypatch.setattr(atd, "evaluate_alert_payload", lambda a, use_tools=False: events.append(("llm", a["message_id"])) or {})
    monkeypatch.setattr(main, "_append_screener_candidate", lambda *a, **kw: None)
    monkeypatch.setattr(mc, "datetime", datetime)
    monkeypatch.setattr(atd, "date", __import__("datetime").date)
    monkeypatch.setattr(mc, "to_et", lambda dt=None: datetime(2026, 12, 21, 16, 5, tzinfo=ET) if dt is None else (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)))

    # Path A: main.process_alert_enrichment
    res_main = main.process_alert_enrichment(_alert_row(alerts_db, "m-main"))
    assert res_main["llm_decision"] == "MEASURED: PAPER ticket ZONE_RR"
    assert _alert_row(alerts_db, "m-main")["llm_decision"].startswith("MEASURED:")
    assert "Data Window gate" not in _alert_row(alerts_db, "m-main")["llm_decision"]

    # Path B: AutoTriageDaemon._process_batch
    import src.tracking.alert_db as adb
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: "2026-12-21")
    d = atd.AutoTriageDaemon(poll_interval=999, batch_size=10)
    d._process_batch(llm_online=True)
    assert _alert_row(alerts_db, "m-daemon")["llm_decision"] == "MEASURED: PAPER ticket ZONE_RR"
    assert events == [("ticket", "TSLA", "2026-12-21"), ("ticket", "TSLA", "2026-12-21")]


def test_evaluate_batch_pending_skips_pending_scrape_and_runs_daily_handler(isolated_env, monkeypatch):
    import src.tracking.alert_db as adb
    import src.tracking.alert_evaluator as ae
    import src.tracking.auto_triage_daemon as atd

    tmp_path, alerts_db, _ = isolated_env
    _write_dw(tmp_path, "2026-12-21", "AMD", "2026-12-21", datetime(2026, 12, 21, 16, 2, tzinfo=ET))
    _insert_alert(alerts_db, "p-scrape", "2026-12-21", "META", setup="Measured Lane Check", status="PENDING_SCRAPE")
    _insert_alert(alerts_db, "p-ready", "2026-12-21", "AMD", setup="Measured Lane Check", status="INGESTED")
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: "2026-12-21")
    monkeypatch.setattr(mc, "to_et", lambda dt=None: datetime(2026, 12, 21, 16, 5, tzinfo=ET) if dt is None else (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)))
    monkeypatch.setattr(ot, "maybe_measured_ticket", lambda tkr, d, dw=None, now_et=None: None)
    gated = []
    monkeypatch.setattr(ae, "evaluate_alert_gated", lambda a, use_tools=False: gated.append(a["message_id"]) or {})
    ae.evaluate_batch_pending(limit=10, date_str="2026-12-21")
    assert gated == []
    assert _alert_row(alerts_db, "p-scrape")["status"] == "PENDING_SCRAPE"
    assert _alert_row(alerts_db, "p-ready")["llm_decision"] == "MEASURED: no lane on Data Window"


# --- 4. Late alerts: Friday on Sunday processed; after Monday open archived / no NEXT_OPEN ticket ---

def test_friday_daily_alert_sunday_ok_monday_open_blocked(isolated_env, monkeypatch):
    import main
    import src.tracking.alert_db as adb
    import src.tracking.auto_triage_daemon as atd

    tmp_path, alerts_db, _ = isolated_env
    sunday_et = datetime(2026, 12, 20, 12, 0, tzinfo=ET)
    monday_open_et = datetime(2026, 12, 21, 9, 30, tzinfo=ET)

    assert mc.daily_alert_window_open("2026-12-18", now_et=sunday_et) is True
    assert mc.daily_alert_window_open("2026-12-18", now_et=monday_open_et) is False
    # Early close Thursday 2026-12-24 stays open through holiday weekend until Monday 2026-12-28 09:30 ET
    assert mc.daily_alert_window_open("2026-12-24", now_et=datetime(2026, 12, 26, 18, 0, tzinfo=ET)) is True
    assert mc.daily_alert_window_open("2026-12-24", now_et=datetime(2026, 12, 28, 9, 30, tzinfo=ET)) is False
    # Older Thursday 2026-12-17 read on Sunday 2026-12-20 is archived
    assert mc.daily_alert_window_open("2026-12-17", now_et=sunday_et) is False

    routed, enqueued = [], []
    monkeypatch.setattr(main, "_enrichment_queue", type("Q", (), {"put": staticmethod(enqueued.append)})())
    monkeypatch.setattr(
        main,
        "_position_manager",
        type("PM", (), {"route_alert": staticmethod(routed.append), "handle_exit_alert": staticmethod(lambda a: {"action": "NONE"})})(),
    )
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: str(ts)[:10] if ts else "2026-12-20")

    # Sunday: Friday Daily alert IS processed (enqueued), Friday Intraday alert IS archived
    monkeypatch.setattr(mc, "to_et", lambda dt=None: sunday_et if dt is None else (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)))
    main.ingest_alert_fast({
        "symbol": "FRID", "strategy": "Daily", "action": "ALERT", "side": "NEUTRAL",
        "timestamp": "2026-12-18 16:02:00", "email_id": "e-sun-d", "message_id": "m-sun-d",
        "setup": "Measured Lane Check", "body": "{}",
    })
    assert [a["message_id"] for a in enqueued] == ["m-sun-d"]
    assert _alert_row(alerts_db, "m-sun-d")["routing_stage"] != "ARCHIVED"

    main.ingest_alert_fast({
        "symbol": "FRII", "strategy": "Intraday", "action": "LONG", "side": "LONG",
        "timestamp": "2026-12-18 15:00:00", "email_id": "e-sun-i", "message_id": "m-sun-i", "body": "{}",
    })
    assert len(enqueued) == 1
    assert _alert_row(alerts_db, "m-sun-i")["routing_stage"] == "ARCHIVED"

    # Daemon counts and processes Friday Daily alert on Sunday even when LLM server is offline
    _write_dw(tmp_path, "2026-12-18", "FRID", "2026-12-18", datetime(2026, 12, 18, 16, 2, tzinfo=ET))
    assert atd.get_pending_alerts_count() == 1
    called_tk = []
    monkeypatch.setattr(ot, "maybe_measured_ticket", lambda tkr, d, dw=None, now_et=None: called_tk.append((tkr, d, now_et)) or {"lane": "ZONE_RR"})
    atd.AutoTriageDaemon(poll_interval=999, batch_size=10)._process_batch(llm_online=False)
    assert called_tk == [("FRID", "2026-12-18", sunday_et)]
    assert _alert_row(alerts_db, "m-sun-d")["llm_decision"] == "MEASURED: PAPER ticket ZONE_RR"

    # Monday 09:30 ET: same Friday alert is ARCHIVED and never enqueued
    enqueued.clear()
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: str(ts)[:10] if ts else "2026-12-21")
    monkeypatch.setattr(mc, "to_et", lambda dt=None: monday_open_et if dt is None else (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)))
    main.ingest_alert_fast({
        "symbol": "FRID", "strategy": "Daily", "action": "ALERT", "side": "NEUTRAL",
        "timestamp": "2026-12-18 16:02:00", "email_id": "e-mon-d", "message_id": "m-mon-d",
        "setup": "Measured Lane Check", "body": "{}",
    })
    assert enqueued == []
    assert _alert_row(alerts_db, "m-mon-d")["routing_stage"] == "ARCHIVED"


def test_maybe_measured_ticket_refuses_after_next_session_open(isolated_env, monkeypatch):
    dw = {
        "close": 100.0,
        "Long Entry": 99.0,
        "Long Stop Loss": 95.0,
        "Long Target": 115.0,
        "Zone RR Flags Pack": 5,
        "Signal Pack": 36,
        "Action Long Code": 10,
        "Ext Z Self Relative": 0.0,
        "atr14": 2.0,
    }
    recorded = []
    import src.tracking.ticket_paper as tp

    monkeypatch.setattr(tp, "record_ticket", lambda tk: recorded.append(tk) or True)
    monkeypatch.setattr(ot, "persist_ticket", lambda tk: None)
    monkeypatch.setattr(ot, "ticket_blocker", lambda *a, **kw: None)
    monkeypatch.setattr(ot, "_earnings_within", lambda *a, **kw: None)
    monkeypatch.setattr(tp, "has_open", lambda *a, **kw: False)

    # Sunday -> allowed
    tk_sun = ot.maybe_measured_ticket("AAPL", "2026-12-18", dw=dw, now_et=datetime(2026, 12, 20, 18, 0, tzinfo=ET))
    assert tk_sun is not None and tk_sun["entry_method"] == "NEXT_OPEN"
    # Monday 09:30 ET -> refused
    tk_mon = ot.maybe_measured_ticket("AAPL", "2026-12-18", dw=dw, now_et=datetime(2026, 12, 21, 9, 30, tzinfo=ET))
    assert tk_mon is None
    assert len(recorded) == 1


def test_gmail_thread_polls_at_startup_and_after_hours(monkeypatch):
    import main

    stop_ev = threading.Event()
    polls = []
    monkeypatch.setattr(main, "is_market_hours", lambda: False)
    monkeypatch.setattr(config, "DEBUG_FORCE_MARKET_OPEN", False, raising=False)
    thread = main.GmailIngestionThread(poll_interval=15, stop_event=stop_ev)
    monkeypatch.setattr(thread, "_poll_cycle", lambda: (polls.append(1), stop_ev.set()))
    thread.run()
    assert polls == [1]


def test_scrape_retry_cooldown_and_stuck_pending_scrape_expires(isolated_env, monkeypatch):
    import src.tracking.alert_db as adb
    import src.tracking.auto_triage_daemon as atd
    from datetime import timezone

    _, alerts_db, watch_db = isolated_env
    # Recent FAILED scrape within cooldown -> must NOT immediately re-enqueue
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(str(watch_db)) as conn:
        conn.execute(
            "INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, completed_at, target_date, stage_detail, tier) "
            "VALUES ('j-recent', 'NFLX', 'scrape_only', 'ERROR', 'FAILED', ?, ?, '2026-12-21', 'Daily close scrape', 'MID')",
            (now_iso, now_iso),
        )
        conn.commit()
    assert atd.enqueue_daily_scrape("NFLX", "2026-12-21", is_measured=False) is False

    # Prior-session PENDING_SCRAPE alert is still selected & expired after next session open
    _insert_alert(alerts_db, "old-ps", "2026-12-18", "NFLX", setup="Measured Lane Check", status="PENDING_SCRAPE")
    monkeypatch.setattr(adb, "get_eastern_date_str", lambda ts=None: "2026-12-21")
    monkeypatch.setattr(atd, "_open_daily_session_date", lambda now_et=None: None)
    monkeypatch.setattr(mc, "to_et", lambda dt=None: datetime(2026, 12, 21, 9, 35, tzinfo=ET) if dt is None else (dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)))
    assert atd.get_pending_alerts_count() == 1
    atd.AutoTriageDaemon(poll_interval=999, batch_size=10)._process_batch(llm_online=False)
    row = _alert_row(alerts_db, "old-ps")
    assert row["status"] == "EXPIRED_NO_DATA" and row["routing_stage"] == "ARCHIVED"
