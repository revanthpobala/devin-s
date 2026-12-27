import ast
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

import main
from src import config
from src.logic import intraday_engine
from src.tracking import alert_db, alert_evaluator, backend_tasks as bt, paper_0dte as p0
from src.tracking.auto_triage_daemon import AutoTriageDaemon
from src.tracking.position_monitor import PositionManager
from src.ui.routes import intraday as intraday_routes
from src.utils.market_calendar import ET


@pytest.fixture(autouse=True)
def _clear_daily_cache(monkeypatch):
    monkeypatch.setattr(p0, "_daily_cache", {})


def _candle(dt_et: datetime, o: float, h: float, l: float, c: float, v: float = 1000) -> dict:
    return {"datetime": int(dt_et.timestamp() * 1000), "open": o, "high": h, "low": l, "close": c, "volume": v}


def _prior_5m_candles(end_date: date, sessions: int = 5, bars_per_day: int = 78) -> list[dict]:
    out = []
    d = end_date
    days = []
    while len(days) < sessions:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    for day in reversed(days):
        base = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
        for i in range(bars_per_day):
            out.append(_candle(base + timedelta(minutes=5 * i), 100.0, 101.0, 99.5, 100.5, 1000))
    return out


def _daily_bars(end_date: date, count: int = 250) -> list[dict]:
    rows = []
    d = end_date
    while len(rows) < count:
        if d.weekday() < 5:
            rows.append({"date": d.isoformat(), "open": 99.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1_000_000})
        d -= timedelta(days=1)
    return list(reversed(rows))


def _early_alert(day: str = "2026-12-23", sym: str = "AAPL", ts: str | None = None, entry: float = 101.0) -> dict:
    ts = ts or f"{day} 09:32:00"
    payload = {
        "event": "EARLY",
        "action": "ENTER_CALLS",
        "ticker": sym,
        "strategy": "Intraday",
        "entry": entry,
        "stop": 100.0,
        "t1": 102.5,
        "t2": 104.0,
        "risk": 1.0,
        "score": 88,
        "time": f"{day}T09:32:00-05:00",
    }
    return {
        "message_id": f"early-{sym}-{day}-{entry}",
        "email_id": f"em-{sym}-{entry}",
        "date": day,
        "timestamp": ts,
        "symbol": sym,
        "strategy": "Intraday",
        "event": "EARLY",
        "action": "ENTER_CALLS",
        "alert_price": entry,
        "raw_payload": json.dumps(payload),
        "body": json.dumps(payload),
    }


def _paper_rows(db_path: Path | None = None) -> list[dict]:
    path = db_path or alert_db.DB_PATH
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM paper_0dte ORDER BY id").fetchall()]


def test_python_logger_has_no_position_push_or_ai_imports():
    src = Path(p0.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = ("position_state", "position_monitor", "llm_client", "alert_evaluator", "notify", "notification_center", "messages_db")
    assert not any(f in mod for mod in imported for f in forbidden)


def test_early_creates_no_position_no_ai_no_push_no_intraday_signals(monkeypatch):
    today = alert_db.get_eastern_date_str()
    alert = _early_alert(day=today)

    # Drain any leftover queue items
    while not main._enrichment_queue.empty():
        main._enrichment_queue.get_nowait()

    monkeypatch.setattr(p0, "_live_quote", lambda sym: 101.25)
    monkeypatch.setattr(main._position_manager, "route_alert", MagicMock(side_effect=AssertionError("must not route")))
    monkeypatch.setattr(alert_evaluator, "evaluate_alert_payload", MagicMock(side_effect=AssertionError("must not call AI")))
    monkeypatch.setattr(alert_evaluator, "notify_push", MagicMock(side_effect=AssertionError("must not push")))
    monkeypatch.setattr("src.clients.llm_client.query_local_llm", MagicMock(side_effect=AssertionError("must not call LLM")))

    # 1. Fast ingestion path
    assert main.ingest_alert_fast(alert) is True
    assert main._enrichment_queue.empty()
    assert alert_db.get_intraday_signals() == []
    rows = _paper_rows()
    assert len(rows) == 1
    assert rows[0]["source"] == "pine" and rows[0]["kind"] == "EARLY" and rows[0]["live_quote"] == 101.25
    with sqlite3.connect(alert_db.DB_PATH) as conn:
        st, stage, dec = conn.execute("SELECT status, routing_stage, llm_decision FROM alerts WHERE message_id = ?", (alert["message_id"],)).fetchone()
    assert (st, stage, dec) == ("PROCESSED", "COMPLETED", "PAPER_ONLY: Pine EARLY")

    # 2. AutoTriageDaemon checks EARLY before DW gate/AI even when row is pending & Intraday skips DW gate
    a2 = _early_alert(day=today, sym="META")
    alert_db.record_alert(a2)
    daemon = AutoTriageDaemon()
    monkeypatch.setattr("src.tracking.auto_triage_daemon.evaluate_alert_payload", MagicMock(side_effect=AssertionError("auto triage must not call AI")))
    daemon._process_batch(llm_online=True)
    with sqlite3.connect(alert_db.DB_PATH) as conn:
        st2, dec2 = conn.execute("SELECT status, llm_decision FROM alerts WHERE message_id = ?", (a2["message_id"],)).fetchone()
    assert (st2, dec2) == ("PROCESSED", "PAPER_ONLY: Pine EARLY")
    assert len(_paper_rows()) == 2

    # 3. Direct calls to evaluate_alert_gated, process_alert_enrichment, PositionManager._handle_alert
    a3 = _early_alert(day=today, sym="AMD")
    res_gate = alert_evaluator.evaluate_alert_gated(a3)
    assert res_gate["skipped"] is True and res_gate["llm_decision"] == "PAPER_ONLY: Pine EARLY"
    res_enrich = main.process_alert_enrichment(a3)
    assert res_enrich["status"] == "PAPER_ONLY"
    pm = PositionManager()
    monkeypatch.setattr("src.tracking.position_monitor.open_position", MagicMock(side_effect=AssertionError("must not open position")))
    pm._handle_alert(a3)
    assert alert_db.get_intraday_signals() == []


def test_future_dated_entry_ignored_and_no_duplicates_on_rerun(monkeypatch):
    now1 = datetime(2026, 12, 23, 9, 33, 5, tzinfo=ET)
    now2 = datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET)
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    daily = _daily_bars(date(2026, 12, 23), count=250)  # includes today's row, must be dropped

    def _m1(until_min: int) -> list[dict]:
        base = datetime(2026, 12, 23, 9, 30, tzinfo=ET)
        return [_candle(base + timedelta(minutes=i), 100.0, 101.0, 99.5, 100.5, 500) for i in range(until_min + 1)]

    captured = {}

    def fake_candles(sym, frequency=5, lookback_bars=30, lookback_days=2, **kw):
        assert kw.get("need_extended_hours_data") is False
        assert kw.get("allow_yf_fallback") is False
        captured[(frequency, lookback_bars, lookback_days)] = True
        return prior5 if frequency == 5 else _m1(5)

    quotes = iter([100.6, 101.1, 999.0])
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", fake_candles)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: daily)
    monkeypatch.setattr(p0, "_live_quote", lambda sym: next(quotes))

    seen_daily_last = []

    def fake_signals(bars5, dly, bars1):
        seen_daily_last.append(dly.index[-1].date())
        # Ensure forming 1m bar was dropped and today's 5m was rebuilt from 1m
        assert bars1.index[-1] < pd.Timestamp(now_cur).floor("min")
        assert bars5.index[-1].date() == date(2026, 12, 23)
        return [
            {"kind": "EARLY", "time": pd.Timestamp("2026-12-22 09:32:00", tz=ET), "entry": 99.0, "stop": 98.0, "t1": 100.0, "t2": 101.0, "risk": 1.0, "score": 85},
            {"kind": "EARLY", "time": pd.Timestamp("2026-12-23 09:32:00", tz=ET), "entry": 100.5, "stop": 99.5, "t1": 102.0, "t2": 103.0, "risk": 1.0, "score": 86},
            {"kind": "ENTRY", "time": pd.Timestamp("2026-12-23 09:35:00", tz=ET), "entry": 101.0, "stop": 100.0, "t1": 102.5, "t2": 104.0, "risk": 1.0, "score": 90},
        ]

    monkeypatch.setattr(intraday_engine, "signals", fake_signals)

    now_cur = now1
    r1 = p0.scan_ticker("AAPL", now1)
    assert r1["logged"] == ["EARLY"]  # prior-day EARLY and future-dated 09:35 ENTRY both ignored
    assert seen_daily_last[-1] == date(2026, 12, 22)  # today's daily row dropped
    assert any(freq == 5 and bars == 2000 and days >= 22 for freq, bars, days in captured)

    # At 09:35:05, ENTRY is now eligible; EARLY must NOT duplicate
    now_cur = now2
    r2 = p0.scan_ticker("AAPL", now2)
    assert r2["logged"] == ["ENTRY"]

    # Rerun at 09:36:05 produces zero duplicates and keeps original quotes
    now_cur = datetime(2026, 12, 23, 9, 36, 5, tzinfo=ET)
    r3 = p0.scan_ticker("AAPL", now_cur)
    assert r3["logged"] == []

    rows = _paper_rows()
    assert [(r["source"], r["ticker"], r["kind"], r["live_quote"]) for r in rows] == [
        ("python", "AAPL", "EARLY", 100.6),
        ("python", "AAPL", "ENTRY", 101.1),
    ]

    # Pine EARLY rerun also keeps first row only
    assert p0.record_pine_early(_early_alert(day="2026-12-23", sym="AAPL", entry=101.0), now_et=now1) is True
    assert p0.record_pine_early(_early_alert(day="2026-12-23", sym="AAPL", entry=109.0), now_et=now2) is False
    pine_rows = [r for r in _paper_rows() if r["source"] == "pine"]
    assert len(pine_rows) == 1 and pine_rows[0]["entry"] == 101.0


def test_holiday_and_half_day_handling():
    # Holidays & weekend: scan never runs
    assert p0.is_scan_due(datetime(2026, 12, 25, 9, 35, tzinfo=ET)) is False
    assert p0.is_scan_due(datetime(2026, 11, 26, 9, 35, tzinfo=ET)) is False
    assert p0.is_scan_due(datetime(2026, 12, 26, 9, 35, tzinfo=ET)) is False
    assert p0.run_paper_0dte_scan(datetime(2026, 12, 25, 9, 35, tzinfo=ET))["skipped"] == "non_trading_day"
    assert p0.prev_trading_day(date(2026, 12, 28)) == date(2026, 12, 24)

    # Half-day (Christmas Eve 2026-12-24, closes 13:00 ET): scan window still active 09:31-10:01 ET
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 30, tzinfo=ET)) is False
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 31, tzinfo=ET)) is True
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 31, tzinfo=ET), last_minute="2026-12-24 09:31") is False
    assert p0.is_scan_due(datetime(2026, 12, 24, 10, 1, tzinfo=ET)) is True
    assert p0.is_scan_due(datetime(2026, 12, 24, 10, 2, tzinfo=ET)) is False

    # RTH filtering on half-day drops pre-market and >=13:00 bars; normal day keeps up to 15:55 and drops 16:00
    mixed = [
        _candle(datetime(2026, 12, 23, 9, 25, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 23, 9, 30, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 23, 15, 55, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 23, 16, 0, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 24, 9, 30, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 24, 12, 55, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 24, 13, 0, tzinfo=ET), 1, 1, 1, 1),
        _candle(datetime(2026, 12, 24, 15, 55, tzinfo=ET), 1, 1, 1, 1),
    ]
    df = p0.candles_to_et_df(mixed)
    assert [ts.strftime("%Y-%m-%d %H:%M") for ts in df.index] == [
        "2026-12-23 09:30",
        "2026-12-23 15:55",
        "2026-12-24 09:30",
        "2026-12-24 12:55",
    ]

    # Half-day scoring becomes due after 13:10 ET (not 16:10 ET)
    p0.insert_paper_row({
        "source": "python", "ticker": "SPY", "date": "2026-12-24", "kind": "ENTRY",
        "signal_time": "2026-12-24T09:35:00-05:00", "logged_time": "2026-12-24T09:35:05-05:00",
        "entry": 500.0, "stop": 499.0, "t1": 501.5, "t2": 503.0, "risk": 1.0, "score": 90, "live_quote": 500.2,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 13, 5, tzinfo=ET)) is False
    assert p0.is_score_due(datetime(2026, 12, 24, 13, 15, tzinfo=ET)) is True


def test_post_close_scoring_early_midbar_and_logged_quote(monkeypatch):
    # Half-day close is 13:00 ET, score at 13:15 ET
    p0.insert_paper_row({
        "source": "python", "ticker": "AAPL", "date": "2026-12-24", "kind": "EARLY",
        "signal_time": "2026-12-24T09:32:00-05:00", "logged_time": "2026-12-24T09:32:05-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 88, "live_quote": 100.5,
    })
    # 09:30 and 09:31 dipped below stop — must NOT be included when building the 09:32..09:34 partial first bar
    m1 = [
        _candle(datetime(2026, 12, 24, 9, 30, tzinfo=ET), 90.0, 90.0, 90.0, 90.0),
        _candle(datetime(2026, 12, 24, 9, 31, tzinfo=ET), 90.0, 90.0, 90.0, 90.0),
        _candle(datetime(2026, 12, 24, 9, 32, tzinfo=ET), 100.2, 100.8, 100.0, 100.6),
        _candle(datetime(2026, 12, 24, 9, 33, tzinfo=ET), 100.6, 101.2, 100.5, 101.0),
        _candle(datetime(2026, 12, 24, 9, 34, tzinfo=ET), 101.0, 101.4, 100.8, 101.3),
    ]
    m5 = [
        _candle(datetime(2026, 12, 24, 9, 30, tzinfo=ET), 90.0, 101.4, 90.0, 101.3),
        _candle(datetime(2026, 12, 24, 9, 35, tzinfo=ET), 101.3, 102.0, 101.2, 101.8),
        _candle(datetime(2026, 12, 24, 9, 40, tzinfo=ET), 101.8, 103.5, 101.7, 103.2),
    ]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: m5 if frequency == 5 else m1)

    res = p0.score_pending_rows(datetime(2026, 12, 24, 13, 15, tzinfo=ET))
    assert res == {"scored": 1, "skipped": 0}
    row = _paper_rows()[0]
    assert row["replay_r"] is not None and row["quote_r"] is not None
    # From 100.0: 0.5 * 1.5 + 0.5 * 3.2 = 2.35R; from quote 100.5: 0.5 * 1.0 + 0.5 * 2.7 = 1.85R
    assert row["replay_r"] == pytest.approx(2.35)
    assert row["quote_r"] == pytest.approx(1.85)


def test_stale_data_skips_and_paper_api_summary(monkeypatch):
    # Stale 1m bars -> skipped
    now = datetime(2026, 12, 23, 9, 45, tzinfo=ET)
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    stale_m1 = [_candle(datetime(2026, 12, 23, 9, 30, tzinfo=ET), 100, 100, 100, 100)]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: prior5 if frequency == 5 else stale_m1)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: _daily_bars(date(2026, 12, 22), 250))
    assert p0.scan_ticker("MSFT", now)["skipped"] == "stale_1m"

    # Populate paper_0dte + Pine alerts for /api/intraday/paper
    for ticker, rr, qr in (("AAPL", 2.0, 1.5), ("META", -1.0, -1.2)):
        p0.insert_paper_row({
            "source": "python", "ticker": ticker, "date": "2026-12-23", "kind": "ENTRY",
            "signal_time": "2026-12-23T09:35:00-05:00", "logged_time": "2026-12-23T09:35:05-05:00",
            "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 90, "live_quote": 100.2,
        })
        with sqlite3.connect(alert_db.DB_PATH) as conn:
            conn.execute("UPDATE paper_0dte SET replay_r=?, quote_r=? WHERE ticker=? AND source='python'", (rr, qr, ticker))
            conn.commit()
    p0.insert_paper_row({
        "source": "pine", "ticker": "AAPL", "date": "2026-12-23", "kind": "EARLY",
        "signal_time": "2026-12-23T09:32:00-05:00", "logged_time": "2026-12-23T09:32:05-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 88, "live_quote": 100.1,
    })
    alert_db.record_alert({"message_id": "p-aapl", "date": "2026-12-23", "timestamp": "2026-12-23 09:35:05", "symbol": "AAPL", "strategy": "Intraday", "event": "ENTRY", "action": "ENTER_CALLS"})
    alert_db.record_alert({"message_id": "p-amd", "date": "2026-12-23", "timestamp": "2026-12-23 09:40:05", "symbol": "AMD", "strategy": "Intraday", "event": "ENTRY", "action": "ENTER_CALLS"})
    alert_db.record_alert({"message_id": "p-put", "date": "2026-12-23", "timestamp": "2026-12-23 09:40:05", "symbol": "META", "strategy": "Intraday", "event": "ENTRY", "action": "ENTER_PUTS"})
    alert_db.record_alert({"message_id": "p-old", "date": "2026-09-01", "timestamp": "2026-09-01 09:40:05", "symbol": "OLD", "strategy": "Intraday", "event": "ENTRY", "action": "ENTER_CALLS"})
    alert_db.record_alert({"message_id": "p-day", "date": "2026-12-23", "timestamp": "2026-12-23 16:05:00", "symbol": "DAY", "strategy": "Daily", "event": "ENTRY", "action": "LONG"})

    assert p0.get_recent_intraday_tickers(60, now_et=now) == ["AAPL", "AMD", "META"]

    monkeypatch.setattr(config, "alerts_db_path", lambda: alert_db.DB_PATH)
    out = intraday_routes.get_intraday_paper_endpoint()
    assert out["total_rows"] == 3
    by_sk = {(x["source"], x["kind"]): x for x in out["by_source_kind"]}
    assert by_sk[("python", "ENTRY")]["count"] == 2
    assert by_sk[("python", "ENTRY")]["win_rate"] == 50.0
    assert by_sk[("python", "ENTRY")]["avg_r"] == 0.5
    assert by_sk[("python", "ENTRY")]["quote_avg_r"] == 0.15
    assert by_sk[("pine", "EARLY")]["count"] == 1
    assert by_sk[("pine", "EARLY")]["avg_r"] is None
    assert out["matches_by_day"] == [{
        "date": "2026-12-23",
        "python_count": 2,
        "pine_count": 2,
        "matched_count": 1,
        "matched_tickers": ["AAPL"],
        "python_only_tickers": ["META"],
        "pine_only_tickers": ["AMD"],
    }]


def test_tick_paper_0dte_no_overlap_and_once_per_minute(monkeypatch):
    state = {}
    calls = []
    monkeypatch.setattr(bt.bc, "read", lambda: dict(state))
    monkeypatch.setattr(bt.bc, "update", lambda **kw: state.update(kw))
    monkeypatch.setattr(p0, "run_paper_0dte_scan", lambda now: calls.append(now))
    monkeypatch.setattr(p0, "is_score_due", lambda *a, **kw: False)

    bt._running.discard("paper_0dte")
    t1 = datetime(2026, 12, 23, 9, 31, 5, tzinfo=ET)
    t2 = datetime(2026, 12, 23, 9, 31, 30, tzinfo=ET)
    t3 = datetime(2026, 12, 23, 9, 32, 5, tzinfo=ET)

    class _SyncThread:
        def __init__(self, target, **kw):
            self._t = target

        def start(self):
            self._t()

    monkeypatch.setattr(bt.threading, "Thread", _SyncThread)
    bt._tick_paper_0dte(t1)
    bt._tick_paper_0dte(t2)
    assert len(calls) == 1

    # Simulated still-running scan blocks overlapping run at 09:32
    bt._running.add("paper_0dte")
    try:
        bt._tick_paper_0dte(t3)
        assert len(calls) == 1
    finally:
        bt._running.discard("paper_0dte")

    bt._tick_paper_0dte(t3)
    assert len(calls) == 2


def test_pine_early_wrapped_json_nonempty_merge_epoch_ms_and_unscoreable_no_retry_loop(monkeypatch):
    # Wrapped email body JSON + empty/None defaults on alert dict + Pine epoch-ms timestamp
    sig_dt = datetime(2026, 12, 24, 9, 32, 0, tzinfo=ET)
    epoch_ms = int(sig_dt.timestamp() * 1000)
    payload = {
        "event": "EARLY",
        "ticker": "NVDA",
        "entry": 150.5,
        "stop": 149.0,
        "t1": 152.75,
        "t2": 154.0,
        "risk": 1.5,
        "score": 91,
        "market_price": 150.6,
        "time": epoch_ms,
    }
    alert = {
        "symbol": "NVDA",
        "event": "EARLY",
        "score": "",
        "market_price": None,
        "timestamp": "2026-12-24 09:32:09",
        "raw_payload": f"TradingView Alert: {json.dumps(payload)} (end)",
    }
    monkeypatch.setattr(p0, "_live_quote", lambda sym: (_ for _ in ()).throw(AssertionError("should reuse payload market_price")))
    assert p0.record_pine_early(alert, now_et=datetime(2026, 12, 24, 9, 32, 10, tzinfo=ET)) is True
    row = _paper_rows()[0]
    assert row["signal_time"] == sig_dt.isoformat()
    assert row["entry"] == 150.5
    assert row["t2"] == 154.0
    assert row["score"] == 91.0
    assert row["live_quote"] == 150.6

    # Incomplete row (missing t2) and >45d stale row must NOT trigger endless is_score_due() retries
    with sqlite3.connect(alert_db.DB_PATH) as conn:
        conn.execute("DELETE FROM paper_0dte")
        conn.commit()
    p0.insert_paper_row({
        "source": "pine", "ticker": "COST", "date": "2026-12-24", "kind": "EARLY",
        "signal_time": "2026-12-24T09:33:00-05:00", "logged_time": "2026-12-24T09:33:05-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": None, "risk": 1.0, "score": 88, "live_quote": 100.1,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 16, 30, tzinfo=ET)) is False

    p0.insert_paper_row({
        "source": "python", "ticker": "SPY", "date": "2026-10-01", "kind": "ENTRY",
        "signal_time": "2026-10-01T09:35:00-04:00", "logged_time": "2026-10-01T09:35:05-04:00",
        "entry": 500.0, "stop": 499.0, "t1": 501.5, "t2": 503.0, "risk": 1.0, "score": 90, "live_quote": 500.1,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 16, 30, tzinfo=ET)) is False

