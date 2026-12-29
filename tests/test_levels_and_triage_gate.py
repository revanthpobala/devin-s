from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.logic.actionable_gate import dw_long_levels, dw_rr_at_market, level_mismatch
from src.logic.data_window_filter import datawindow_gate
from src.tracking.alert_db import get_eastern_date_str
from src.tracking.auto_triage_daemon import AutoTriageDaemon
from src.ui.services import opportunity_service as opp


def _dw(entry, stop, target, close, **extra):
    base = {
        "Long Entry": entry,
        "Long Stop Loss": stop,
        "Long Target": target,
        "close": close,
        "time": datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d"),
        "Zone RR Flags Pack": 1,
        "Signal Pack": 36,
        "Action Long Code": 1,
        "Ext Z Self Relative": 0.0,
        "atr14": 5.0,
    }
    base.update(extra)
    return base


def test_goog_levels_disagree_and_rr_derived_from_dw():
    lv = dw_long_levels(_dw(343.54, 332.32, 350.09, 343.54))
    assert dw_rr_at_market(lv) == pytest.approx(0.5837, abs=1e-3)
    reason = level_mismatch(lv, {"entry": 343.54, "stop": 326.66, "target": 381.81}, 343.54)
    assert "target 381.81 vs DW 350.09" in reason


def test_level_mismatch_none_when_close_and_missing_when_dw_incomplete():
    lv = dw_long_levels(_dw(100.0, 95.0, 115.0, 100.0))
    assert level_mismatch(lv, {"entry": 100.5, "stop": 95.5, "target": 114.0}, 100.0) is None
    assert level_mismatch(dw_long_levels({"close": 100}), {"stop": 95.0}, 100.0) == "Data Window stop/target missing"


def test_datawindow_gate_uses_dw_levels():
    with patch("src.data.datawindow_loader.load_datawindow", return_value=_dw(100.0, 95.0, 115.0, 100.0)):
        ok, fails = datawindow_gate("AAA", "2026-10-14")
    assert ok and fails == []
    with patch("src.data.datawindow_loader.load_datawindow", return_value=_dw(343.54, 332.32, 350.09, 343.54)):
        ok, fails = datawindow_gate("GOOG", "2026-10-14")
    assert not ok and any("RR@mkt" in f for f in fails)
    with patch("src.data.datawindow_loader.load_datawindow", return_value=None):
        assert datawindow_gate("NONE") == (False, ["no Data Window"])


@pytest.fixture
def coil(tmp_path, monkeypatch):
    today = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    (tmp_path / "reports").mkdir()
    raw = tmp_path / "data" / "raw" / today
    raw.mkdir(parents=True)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    def run(candidate, dw, spot):
        (raw / "survivors.json").write_text(json.dumps([candidate]), encoding="utf-8")
        with patch.object(opp, "get_current_prices_batch", return_value={candidate["Ticker"]: spot}), \
             patch("src.data.datawindow_loader.load_datawindow", return_value=dw):
            rows = opp._collect_opportunities_uncached(lookback_days=1)
        return rows[0]

    return run


def _candidate(sym, sup, stop, t1, t2, atr, price):
    return {
        "Ticker": sym, "price": price, "support_level": sup, "stop_level": stop,
        "target_level": t1, "ceiling_level": t2, "atr": atr, "weinstein_stage": 2,
        "pb_funnel": 1,
    }


def test_goog_style_coil_capped_at_watch(coil):
    row = coil(
        _candidate("GOOG", 343.54, 326.66, 381.81, 400.0, 6.0, 343.54),
        _dw(343.54, 332.32, 350.09, 343.54),
        343.54,
    )
    assert row["opportunity_state"] == "WATCH"
    assert row["is_actionable"] is False
    assert any("disagree" in r for r in row["gate_reasons"])
    assert row["live_rr"] == pytest.approx(0.58, abs=0.01)


def test_coil_with_dw_levels_missing_capped_at_watch(coil):
    dw = _dw(100.0, 93.75, 115.0, 100.0)
    del dw["Long Target"]
    row = coil(_candidate("AAA", 100.0, 93.75, 115.0, 120.0, 5.0, 100.0), dw, 100.0)
    assert row["opportunity_state"] == "WATCH"
    assert any("missing" in r for r in row["gate_reasons"])
    assert row["trade_state"]["state"] == "NO_TRADE"


def test_coil_agreeing_with_dw_is_shadow_until_deep_research(coil):
    row = coil(
        _candidate("AAA", 100.0, 93.75, 115.0, 120.0, 5.0, 100.0),
        _dw(100.0, 93.75, 115.0, 100.0),
        100.0,
    )
    assert row["opportunity_state"] == "NEEDS_DEEP_RESEARCH"
    assert row["is_actionable"] is False
    assert row["needs_deep_research"] is True
    assert any("deep research required" in r for r in row["gate_reasons"])
    assert row["trade_state"]["state"] == "NO_TRADE"


@pytest.fixture
def alerts_db(tmp_path):
    db = tmp_path / "alerts.db"
    today = get_eastern_date_str()
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            """CREATE TABLE alerts (
            message_id TEXT PRIMARY KEY, date TEXT, timestamp TEXT, symbol TEXT, action TEXT,
            strategy TEXT, raw_payload TEXT, status TEXT, llm_decision TEXT, routing_stage TEXT,
            created_at TEXT)"""
        )
        for mid, sym, strat in (("e1", "GOOG", "Swing"), ("synth-AAPL-x", "AAPL", "Swing"), ("i1", "MSFT", "Intraday")):
            conn.execute(
                "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, today, f"{today} 10:00:00", sym, "LONG", strat, "{}", "PENDING", None, None, today),
            )
    return db


def _decision(db, mid):
    with sqlite3.connect(str(db)) as conn:
        return conn.execute("SELECT llm_decision FROM alerts WHERE message_id = ?", (mid,)).fetchone()[0]


def test_daemon_skips_llm_when_gate_fails(alerts_db):
    with patch("src.tracking.alert_db.DB_PATH", alerts_db), \
         patch("src.tracking.auto_triage_daemon._data_window_gate", return_value=(False, ["not PB funnel"])), \
         patch("src.tracking.auto_triage_daemon.evaluate_alert_payload", return_value={"llm_decision": "WATCH"}) as ev:
        d = AutoTriageDaemon(batch_size=5)
        d._process_batch()
    called = {c.args[0]["message_id"] for c in ev.call_args_list}
    assert called == {"synth-AAPL-x", "i1"}
    assert _decision(alerts_db, "e1") == "SKIPPED (no LLM): Data Window gate: not PB funnel"
    assert d.total_skipped == 1


def test_daemon_runs_llm_when_gate_passes(alerts_db):
    with patch("src.tracking.alert_db.DB_PATH", alerts_db), \
         patch("src.tracking.auto_triage_daemon._data_window_gate", return_value=(True, [])), \
         patch("src.tracking.auto_triage_daemon.evaluate_alert_payload", return_value={"llm_decision": "WATCH"}) as ev:
        d = AutoTriageDaemon(batch_size=5)
        d._process_batch()
    assert ev.call_count == 3
    assert d.total_skipped == 0


def test_daemon_dispatches_scrape_on_no_chart_data(alerts_db):
    with patch("src.tracking.alert_db.DB_PATH", alerts_db), \
         patch("src.tracking.auto_triage_daemon._data_window_gate", return_value=(True, [])), \
         patch("src.tracking.auto_triage_daemon.evaluate_alert_payload", return_value={"llm_decision": "NO CHART DATA"}), \
         patch("src.tracking.auto_triage_daemon.enqueue_daily_scrape") as enq_scrape, \
         patch("src.tracking.auto_triage_daemon.update_research_status") as upd_status:
        d = AutoTriageDaemon(batch_size=5)
        d._process_batch()
    called_syms = {c.args[0] for c in enq_scrape.call_args_list}
    assert called_syms == {"GOOG", "AAPL", "MSFT"}
    upd_status.assert_not_called()


def test_completed_scrape_only_does_not_block_dispatch_or_backfill(tmp_path, monkeypatch):
    from datetime import datetime
    from src.tracking import auto_triage_daemon as atd, watch_manager as wm
    from src.ui.services import research_queue as rq

    watch_db = tmp_path / "watch.db"
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(wm, "DB_PATH", watch_db)
    monkeypatch.setenv("STOCK_DB_PATH", str(watch_db))
    monkeypatch.setattr(config, "research_watch_db_path", lambda: watch_db)
    monkeypatch.setattr(atd, "dispatch_next_queued_job", lambda: None)
    monkeypatch.setattr(atd, "needs_fresh_research", lambda *a, **k: (True, "no prior plan"))
    monkeypatch.setattr(rq, "append_log", lambda *a, **k: None)
    rq.init_db()

    today = datetime.now().strftime("%Y-%m-%d")
    with sqlite3.connect(str(watch_db)) as conn:
        conn.execute(
            "INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, target_date) "
            "VALUES ('sc-1', 'AAA', 'scrape_only', 'DONE', 'COMPLETED', ?, ?)",
            (f"{today}T16:10:00+00:00", today),
        )
        conn.commit()

    atd._dispatch_deep_research_if_needed("AAA", today)
    with sqlite3.connect(str(watch_db)) as conn:
        modes = [r[0] for r in conn.execute("SELECT mode FROM active_research_jobs WHERE ticker = 'AAA' ORDER BY rowid")]
    assert modes == ["scrape_only", "local_only"]

    # Backfill ignores both COMPLETED scrape_only and local_only once nothing is QUEUED/RUNNING.
    with sqlite3.connect(str(watch_db)) as conn:
        conn.execute("UPDATE active_research_jobs SET status = 'COMPLETED'")
        conn.commit()
    triage_aaa = tmp_path / "data" / "triage" / today / "_DEEP_RESEARCH" / "AAA"
    triage_aaa.mkdir(parents=True)
    (triage_aaa / "AAA_datawindow.json").write_text("{}", encoding="utf-8")
    added = rq.backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True)
    assert [(x["ticker"], x["mode"]) for x in added] == [("AAA", "deep_only")]

    # Once a deep_only job has completed today, backfill must not re-enqueue AAA.
    with sqlite3.connect(str(watch_db)) as conn:
        conn.execute("UPDATE active_research_jobs SET status = 'COMPLETED'")
        conn.commit()
    assert rq.backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True) == []


def test_requeue_no_chart_data_only_resets_missing_and_daemon_rerates(tmp_path):
    from src.ui.services.research_queue import _requeue_no_chart_data

    db = tmp_path / "alerts.db"
    today = get_eastern_date_str()
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            """CREATE TABLE alerts (
            message_id TEXT PRIMARY KEY, date TEXT, timestamp TEXT, symbol TEXT, action TEXT,
            strategy TEXT, raw_payload TEXT, status TEXT, llm_decision TEXT, routing_stage TEXT,
            created_at TEXT)"""
        )
        rows = [
            ("m-ncd", today, f"{today} 10:00:00", "AAA", "LONG", "Swing", "{}", "PROCESSED", "NO CHART DATA", None, today),
            ("m-pass", today, f"{today} 10:00:00", "BBB", "LONG", "Swing", "{}", "PROCESSED", "🎯 PASS (8/10)", None, today),
            ("m-watch", today, f"{today} 10:00:00", "CCC", "LONG", "Swing", "{}", "PROCESSED", "⏳ WATCH (6/10)", None, today),
            ("m-cut", today, f"{today} 10:00:00", "DDD", "LONG", "Swing", "{}", "PROCESSED", "✂️ CUT (3/10)", None, today),
        ]
        conn.executemany("INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()

    with patch("src.tracking.alert_db.DB_PATH", db):
        for sym in ("AAA", "BBB", "CCC", "DDD"):
            _requeue_no_chart_data(sym, today)

    with sqlite3.connect(str(db)) as conn:
        state = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT message_id, llm_decision, status FROM alerts")}
    assert state["m-ncd"] == (None, "PENDING")
    assert state["m-pass"] == ("🎯 PASS (8/10)", "PROCESSED")
    assert state["m-watch"] == ("⏳ WATCH (6/10)", "PROCESSED")
    assert state["m-cut"] == ("✂️ CUT (3/10)", "PROCESSED")

    with patch("src.tracking.alert_db.DB_PATH", db), \
         patch("src.tracking.auto_triage_daemon._data_window_gate", return_value=(True, [])), \
         patch("src.tracking.auto_triage_daemon.evaluate_alert_payload", return_value={"llm_decision": "WATCH"}) as ev:
        d = AutoTriageDaemon(batch_size=5)
        d._process_batch()
    assert [c.args[0]["message_id"] for c in ev.call_args_list] == ["m-ncd"]


def test_deferred_zero_priced_options_plan_does_not_reject_share_plan():
    from src.logic.level_validation import validate_levels

    plan = {"entry_type": "LIMIT", "entry_zone_low": 71.0, "entry_zone_high": 71.6, "tactical_stop": 69.3, "target_1": 76.2,
            "options_plan": {"actionable": False, "structure": "BULL_CALL_SPREAD", "max_loss": 0.0, "max_profit": 0.0}}
    _, reasons = validate_levels(plan, {"close": 72.0}, "LONG", ticker="T", date_str="2026-10-25")
    assert not any("options geometry" in r for r in reasons)


def test_stale_datawindow_cannot_validate_shadow_row(coil):
    stale_dw = _dw(100.0, 93.75, 115.0, 100.0, time="2026-01-01")
    row = coil(
        _candidate("AAA", 100.0, 93.75, 115.0, 120.0, 5.0, 100.0),
        stale_dw,
        100.0,
    )
    assert row["dw_measurement_state"] == "STALE"
    assert row["is_actionable"] is False
    assert row["opportunity_state"] == "NEEDS_DEEP_RESEARCH"
    assert any("stale Data Window" in r for r in row["gate_reasons"])
    assert row["trade_state"]["state"] == "NO_TRADE"


def test_deep_research_row_can_take_now_with_fresh_agreeing_datawindow(tmp_path, monkeypatch):
    today = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    reports = tmp_path / "reports" / today
    reports.mkdir(parents=True)
    wl = {
        "verdict": "STALK",
        "actionable": True,
        "side": "LONG",
        "shares_plan": {
            "entry_type": "LIMIT",
            "side": "LONG",
            "entry_zone_low": 100.0,
            "entry_zone_high": 105.0,
            "tactical_stop": 95.0,
            "target_1": 120.0,
            "target_2": 130.0,
        },
        "options_plan": {"structure": "NONE", "summary": "None"},
        "invalidation": {"condition": "DAILY_CLOSE_BELOW", "price_level": 95.0, "rationale": "Floor"},
    }
    (reports / "MSFT_arbitration.md").write_text(
        "## ⚖️ THE JUDGE'S FINAL RULING\n\n```json:watch_levels\n" + json.dumps(wl) + "\n```",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    dw = _dw(102.0, 95.0, 120.0, 102.0)
    with patch.object(opp, "get_current_prices_batch", return_value={"MSFT": 102.0}), \
         patch("src.data.datawindow_loader.load_datawindow", return_value=dw):
        rows = opp._collect_opportunities_uncached(lookback_days=1)

    assert rows, "deep-research arbitration row was not collected"
    row = rows[0]
    assert row["stage"] == "DEEP_RESEARCH"
    assert row["needs_deep_research"] is False
    assert row["dw_measurement_state"] == "FRESH"
    assert row["is_actionable"] is True
    assert row["opportunity_state"] == "TAKE_NOW"


def test_datawindow_freshness_counts_trading_days_not_calendar_days():
    dw = _dw(100.0, 93.75, 115.0, 100.0, time="2026-11-27")  # Friday
    state, bar_date, age, reason = opp._dw_measurement_state(dw, "2026-11-30")  # Monday
    assert (state, bar_date, age, reason) == ("FRESH", "2026-11-27", 1, None)


def test_future_datawindow_measurement_fails_closed():
    dw = _dw(100.0, 93.75, 115.0, 100.0, time="2026-12-01")
    state, bar_date, age, reason = opp._dw_measurement_state(dw, "2026-11-30")
    assert state == "UNKNOWN"
    assert bar_date == "2026-12-01"
    assert age is None
    assert "future Data Window measurement" in reason


def test_only_rr_and_zone_failures_are_price_fixable():
    f = opp._only_price_fixable_failures
    assert f(["RR@mkt 1.2 < 1.5 floor", "not in the long zone"])
    assert not f(["stop width 0.6 ATR < 1.25 floor (inside noise)"])
    assert not f(["R:R at market undefined from Data Window levels"])
    assert not f(["not PB funnel", "not in the long zone"])
    assert not f([])
