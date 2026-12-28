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
    monkeypatch.setattr(p0, "_prior_5m_cache", {})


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

    # Half-day (Christmas Eve 2026-12-24, closes 13:00 ET): scan window active 09:31-10:05 ET
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 30, tzinfo=ET)) is False
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 31, tzinfo=ET)) is True
    assert p0.is_scan_due(datetime(2026, 12, 24, 9, 31, tzinfo=ET), last_minute="2026-12-24 09:31") is False
    assert p0.is_scan_due(datetime(2026, 12, 24, 10, 1, tzinfo=ET)) is True
    assert p0.is_scan_due(datetime(2026, 12, 24, 10, 5, tzinfo=ET)) is True
    assert p0.is_scan_due(datetime(2026, 12, 24, 10, 6, tzinfo=ET)) is False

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
    # logged_time 09:32:05 rounds up to 09:33:00 for quote_r; quote_risk = max(100.5 - 99.0, 0.3 * 1.0) = 1.5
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
    # From 100.0 (risk=1.0): 0.5 * 1.5 + 0.5 * 3.2 = 2.35R
    # From quote 100.5 (risk=max(100.5-99.0, 0.3*1.0)=1.5): 0.5 * (1.0/1.5) + 0.5 * (2.7/1.5) = 1.2333...R
    assert row["replay_r"] == pytest.approx(2.35)
    assert row["quote_r"] == pytest.approx((0.5 * 1.0 + 0.5 * 2.7) / 1.5)


def test_stale_data_skips_and_paper_api_summary(monkeypatch):
    # Stale 1m bars -> retries up to 10s, continues with available bars, per-signal check blocks missing 1m minute
    monkeypatch.setattr(p0, "M1_RETRY_MAX_S", 0.0)
    now = datetime(2026, 12, 23, 9, 45, tzinfo=ET)
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    stale_m1 = [_candle(datetime(2026, 12, 23, 9, 30, tzinfo=ET), 100, 100, 100, 100)]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: prior5 if frequency == 5 else stale_m1)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: _daily_bars(date(2026, 12, 22), 250))
    monkeypatch.setattr(
        intraday_engine,
        "signals",
        lambda b5, dly, b1: [{"kind": "ENTRY", "time": pd.Timestamp("2026-12-23 09:35:00", tz=ET), "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 90}],
    )
    stale_res = p0.scan_ticker("MSFT", now)
    assert stale_res["skipped"] is None and stale_res["logged"] == []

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
    assert by_sk[("python", "ENTRY")]["median_lag_s"] == 5.0
    assert by_sk[("python", "ENTRY")]["p90_lag_s"] == 5.0
    assert by_sk[("pine", "EARLY")]["count"] == 1
    assert by_sk[("pine", "EARLY")]["avg_r"] is None
    assert by_sk[("pine", "EARLY")]["median_lag_s"] == 5.0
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

    # Pine EARLY without t2 IS now scoreable; missing t1 or >45d stale row must NOT trigger endless retries
    with sqlite3.connect(alert_db.DB_PATH) as conn:
        conn.execute("DELETE FROM paper_0dte")
        conn.commit()
    p0.insert_paper_row({
        "source": "pine", "ticker": "COST", "date": "2026-12-24", "kind": "EARLY",
        "signal_time": "2026-12-24T09:33:00-05:00", "logged_time": "2026-12-24T09:33:05-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": None, "risk": 1.0, "score": 88, "live_quote": 100.1,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 16, 30, tzinfo=ET)) is True

    with sqlite3.connect(alert_db.DB_PATH) as conn:
        conn.execute("DELETE FROM paper_0dte")
        conn.commit()
    p0.insert_paper_row({
        "source": "pine", "ticker": "COST", "date": "2026-12-24", "kind": "EARLY",
        "signal_time": "2026-12-24T09:33:00-05:00", "logged_time": "2026-12-24T09:33:05-05:00",
        "entry": 100.0, "stop": 99.0, "t1": None, "t2": None, "risk": 1.0, "score": 88, "live_quote": 100.1,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 16, 30, tzinfo=ET)) is False

    p0.insert_paper_row({
        "source": "python", "ticker": "SPY", "date": "2026-10-01", "kind": "ENTRY",
        "signal_time": "2026-10-01T09:35:00-04:00", "logged_time": "2026-10-01T09:35:05-04:00",
        "entry": 500.0, "stop": 499.0, "t1": 501.5, "t2": 503.0, "risk": 1.0, "score": 90, "live_quote": 500.1,
    })
    assert p0.is_score_due(datetime(2026, 12, 24, 16, 30, tzinfo=ET)) is False


def test_late_1m_candle_no_wrong_entry_retries_then_logs_right_one(monkeypatch):
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    daily = _daily_bars(date(2026, 12, 22), count=250)
    base = datetime(2026, 12, 23, 9, 30, tzinfo=ET)

    def _m1_bars(minutes):
        return [_candle(base + timedelta(minutes=m), 100.0, 101.0, 99.5, 100.5, 500) for m in minutes]

    # Fake clock + sleep so retry loop runs instantaneously and we verify <=20s total wait at 2-3s cadence
    clock = {"t": 0.0}
    sleeps = []
    monkeypatch.setattr(p0.time, "monotonic", lambda: clock["t"])

    def _fake_sleep(sec):
        sleeps.append(sec)
        clock["t"] += sec

    monkeypatch.setattr(p0.time, "sleep", _fake_sleep)

    # Track calls to verify 5m and daily are cached once per day while 1m is fetched every scan/retry
    counts = {"5m": 0, "1m": 0, "daily": 0}
    state = {"m1_mins": [0, 1, 2, 3]}  # 09:34 missing (1 min late at 09:35)

    def fake_candles(sym, frequency=5, **kw):
        if frequency == 5:
            counts["5m"] += 1
            return prior5
        counts["1m"] += 1
        return _m1_bars(state["m1_mins"])

    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", fake_candles)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: (counts.__setitem__("daily", counts["daily"] + 1) or daily))
    monkeypatch.setattr(p0, "_live_quote", lambda sym: 101.2)
    saved_wall = datetime(2026, 12, 23, 9, 37, 14, tzinfo=ET)
    monkeypatch.setattr(p0, "_now_et", lambda: saved_wall)

    # Emits ENTRY 09:35:00 only when 09:30..09:34 are all present (simulates wrong ENTRY if called on 4-bar 09:30..09:33)
    def fake_signals(bars5, dly, b1):
        return [{"kind": "ENTRY", "time": pd.Timestamp("2026-12-23 09:35:00", tz=ET), "entry": 101.0, "stop": 100.0, "t1": 102.5, "t2": 104.0, "risk": 1.0, "score": 90}]

    monkeypatch.setattr(intraday_engine, "signals", fake_signals)

    # 1 minute late at 09:35:05 (09:34 missing): retries up to 10s, continues, per-signal check blocks wrong ENTRY
    r1 = p0.scan_ticker("AAPL", datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET))
    assert r1["skipped"] is None and r1["logged"] == []
    assert p0.M1_RETRY_MAX_S == 10.0
    assert sleeps and sum(sleeps) == pytest.approx(p0.M1_RETRY_MAX_S)
    assert all(0 < s <= 3.0 for s in sleeps)
    assert _paper_rows() == []

    # 2 minutes late at 09:36:05 (09:34 & 09:35 missing): still no wrong ENTRY
    sleeps.clear()
    clock["t"] = 0.0
    r2 = p0.scan_ticker("AAPL", datetime(2026, 12, 23, 9, 36, 5, tzinfo=ET))
    assert r2["skipped"] is None and r2["logged"] == [] and _paper_rows() == []

    # Gap case at 09:36:05: 09:35 IS present (so no retry needed), but 09:34 is missing -> ENTRY 09:35 rejected
    state["m1_mins"] = [0, 1, 2, 3, 5]
    sleeps.clear()
    r_gap = p0.scan_ticker("AAPL", datetime(2026, 12, 23, 9, 36, 5, tzinfo=ET))
    assert r_gap["logged"] == [] and sleeps == [] and _paper_rows() == []

    # Once 09:34 arrives on scan at 09:37:05, ENTRY 09:35 IS logged with logged_time taken at save (09:37:14, not 09:37:05)
    state["m1_mins"] = [0, 1, 2, 3, 4, 5, 6]
    r3 = p0.scan_ticker("AAPL", datetime(2026, 12, 23, 9, 37, 5, tzinfo=ET))
    assert r3["logged"] == ["ENTRY"]
    rows = _paper_rows()
    assert len(rows) == 1
    assert rows[0]["logged_time"] == saved_wall.isoformat(timespec="seconds")
    # 5m and daily cached after first fetch
    assert counts["5m"] == 1 and counts["daily"] == 1 and counts["1m"] > 2

    # Late candle arrives during retry window on a fresh ticker -> stops retrying immediately and logs
    sleeps.clear()
    clock["t"] = 0.0
    calls_msft = {"n": 0}

    def fake_candles_msft(sym, frequency=5, **kw):
        if frequency == 5:
            return prior5
        calls_msft["n"] += 1
        return _m1_bars([0, 1, 2, 3] if calls_msft["n"] < 3 else [0, 1, 2, 3, 4])

    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", fake_candles_msft)
    r_retry = p0.scan_ticker("MSFT", datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET))
    assert r_retry["logged"] == ["ENTRY"] and len(sleeps) == 2


def test_pre_stored_once_parallel_scan_and_lag_percentiles(monkeypatch):
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    daily = _daily_bars(date(2026, 12, 22), count=250)
    base = datetime(2026, 12, 23, 9, 30, tzinfo=ET)
    m1 = [_candle(base + timedelta(minutes=m), 100.0, 101.0, 99.5, 100.5, 500) for m in range(5)]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: prior5 if frequency == 5 else m1)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: daily)
    monkeypatch.setattr(p0, "_live_quote", lambda sym: 100.9)
    monkeypatch.setattr(
        intraday_engine,
        "signals",
        lambda b5, dly, b1: [{"kind": "PRE", "time": pd.Timestamp("2026-12-23 09:34:00", tz=ET), "entry": 100.8, "stop": 99.8, "t1": 102.3, "t2": 103.8, "risk": 1.0, "score": 87}],
    )
    # 09:34:10 -> 10s lag for AAPL, 09:34:30 -> 30s lag for META
    lag_times = {"AAPL": datetime(2026, 12, 23, 9, 34, 10, tzinfo=ET), "META": datetime(2026, 12, 23, 9, 34, 30, tzinfo=ET)}
    monkeypatch.setattr(p0, "_now_et", lambda: lag_times["AAPL"])
    res1 = p0.run_paper_0dte_scan(datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET), tickers=["AAPL"])
    assert res1["logged"] == 1 and "duration_s" in res1
    # Rerun does not duplicate PRE
    res2 = p0.run_paper_0dte_scan(datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET), tickers=["AAPL"])
    assert res2["logged"] == 0
    monkeypatch.setattr(p0, "_now_et", lambda: lag_times["META"])
    res3 = p0.run_paper_0dte_scan(datetime(2026, 12, 23, 9, 35, 5, tzinfo=ET), tickers=["META"])
    assert res3["logged"] == 1

    # Also score PRE mid-bar at 09:34 from 1m bars
    m5_full = [
        _candle(datetime(2026, 12, 23, 9, 30, tzinfo=ET), 90.0, 101.0, 90.0, 100.9),
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 100.9, 102.5, 100.8, 102.0),
    ]
    m1_full = [_candle(datetime(2026, 12, 23, 9, 34, tzinfo=ET), 100.8, 101.0, 100.5, 100.9)]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: m5_full if frequency == 5 else m1_full)
    assert p0.score_pending_rows(datetime(2026, 12, 23, 16, 20, tzinfo=ET)) == {"scored": 2, "skipped": 0}

    summary = p0.get_paper_summary()
    pre = next(x for x in summary["by_source_kind"] if x["source"] == "python" and x["kind"] == "PRE")
    assert pre["count"] == 2 and pre["scored_count"] == 2
    assert pre["median_lag_s"] == 20.0
    assert pre["p90_lag_s"] == 28.0


def test_quote_replay_starts_at_logged_time_and_uses_risk_floor(monkeypatch):
    # ENTRY at 09:35:00, logged at 09:35:18 -> quote replay starts at 09:36:00 (skips 09:35 crash bar)
    p0.insert_paper_row({
        "source": "python", "ticker": "AAPL", "date": "2026-12-23", "kind": "ENTRY",
        "signal_time": "2026-12-23T09:35:00-05:00", "logged_time": "2026-12-23T09:35:18-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 90, "live_quote": 99.1,
    })
    m1 = [
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 100.0, 100.0, 90.0, 99.2),   # plunges below stop before 09:36
        _candle(datetime(2026, 12, 23, 9, 36, tzinfo=ET), 99.2, 99.6, 99.1, 99.5),
        _candle(datetime(2026, 12, 23, 9, 37, tzinfo=ET), 99.5, 100.0, 99.4, 99.9),
        _candle(datetime(2026, 12, 23, 9, 38, tzinfo=ET), 99.9, 101.6, 99.8, 101.5),  # hits t1=101.5
        _candle(datetime(2026, 12, 23, 9, 39, tzinfo=ET), 101.5, 102.0, 101.4, 101.8),
    ]
    m5 = [
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 100.0, 102.0, 90.0, 101.8),
        _candle(datetime(2026, 12, 23, 9, 40, tzinfo=ET), 101.8, 103.2, 101.7, 103.1),  # close >= t2=103.0
    ]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: m5 if frequency == 5 else m1)

    res = p0.score_pending_rows(datetime(2026, 12, 23, 16, 20, tzinfo=ET))
    assert res == {"scored": 1, "skipped": 0}
    row = _paper_rows()[0]
    # Signal replay starts at 09:35 -> hits catastrophe low 90.0 -> -1.75R
    assert row["replay_r"] == pytest.approx(-1.75)
    # Quote replay starts at 09:36 (misses 90.0 plunge!), quote=99.1, stop=99.0, orig_risk=1.0 -> risk=max(0.1, 0.3)=0.3
    # 09:36..09:39 hits t1=101.5 (0.5*(101.5-99.1)/0.3 = 4.0); 09:40 closes 103.1 >= t2 (0.5*(103.1-99.1)/0.3 = 6.6667)
    expected_q = 0.5 * (101.5 - 99.1) / 0.3 + 0.5 * (103.1 - 99.1) / 0.3
    assert row["quote_r"] == pytest.approx(expected_q)


def test_pine_early_scored_without_t2(monkeypatch):
    p0.insert_paper_row({
        "source": "pine", "ticker": "META", "date": "2026-12-23", "kind": "EARLY",
        "signal_time": "2026-12-23T09:32:00-05:00", "logged_time": "2026-12-23T09:32:00-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 102.0, "t2": None, "risk": 1.0, "score": 88, "live_quote": 100.0,
    })
    m1 = [
        _candle(datetime(2026, 12, 23, 9, 32, tzinfo=ET), 100.0, 100.5, 99.9, 100.4),
        _candle(datetime(2026, 12, 23, 9, 33, tzinfo=ET), 100.4, 100.9, 100.3, 100.8),
        _candle(datetime(2026, 12, 23, 9, 34, tzinfo=ET), 100.8, 101.2, 100.7, 101.1),
    ]
    m5 = [
        _candle(datetime(2026, 12, 23, 9, 30, tzinfo=ET), 99.0, 101.2, 99.0, 101.1),
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 101.1, 102.5, 101.0, 102.2),  # hits t1=102.0
        _candle(datetime(2026, 12, 23, 9, 40, tzinfo=ET), 102.2, 105.0, 102.1, 104.8),  # no t2 exit, keeps running
        _candle(datetime(2026, 12, 23, 15, 45, tzinfo=ET), 104.8, 105.0, 104.5, 104.6),  # exits at 15:45 ET
    ]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: m5 if frequency == 5 else m1)

    res = p0.score_pending_rows(datetime(2026, 12, 23, 16, 20, tzinfo=ET))
    assert res == {"scored": 1, "skipped": 0}
    row = _paper_rows()[0]
    # 0.5 * (102.0 - 100.0) / 1.0 + 0.5 * (104.6 - 100.0) / 1.0 = 1.0 + 2.3 = 3.3R
    assert row["replay_r"] == pytest.approx(3.3)
    assert row["quote_r"] == pytest.approx(3.3)


def test_scored_missing_quote_bars_does_not_retry_and_subsecond_logged_time_ceils(monkeypatch):
    # logged_time at 09:35:00.400 rounds up to 09:36:00 (not 09:35:00); logged after close leaves quote_r=None without infinite retry
    p0.insert_paper_row({
        "source": "python", "ticker": "AAPL", "date": "2026-12-23", "kind": "ENTRY",
        "signal_time": "2026-12-23T09:35:00-05:00", "logged_time": "2026-12-23T09:35:00.400000-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 90, "live_quote": 100.0,
    })
    p0.insert_paper_row({
        "source": "python", "ticker": "META", "date": "2026-12-23", "kind": "ENTRY",
        "signal_time": "2026-12-23T09:35:00-05:00", "logged_time": "2026-12-23T16:05:00-05:00",
        "entry": 100.0, "stop": 99.0, "t1": 101.5, "t2": 103.0, "risk": 1.0, "score": 90, "live_quote": 100.0,
    })
    m1 = [
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 100.0, 100.0, 90.0, 99.5),  # cat stop before 09:36
        _candle(datetime(2026, 12, 23, 9, 36, tzinfo=ET), 99.5, 101.6, 99.5, 101.5),
    ]
    m5 = [
        _candle(datetime(2026, 12, 23, 9, 35, tzinfo=ET), 100.0, 101.6, 90.0, 101.5),
        _candle(datetime(2026, 12, 23, 9, 40, tzinfo=ET), 101.5, 103.2, 101.4, 103.1),
    ]
    monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", lambda sym, frequency=5, **kw: m5 if frequency == 5 else m1)

    assert p0.score_pending_rows(datetime(2026, 12, 23, 16, 20, tzinfo=ET)) == {"scored": 2, "skipped": 0}
    rows = {r["ticker"]: r for r in _paper_rows()}
    # AAPL: signal replay starts 09:35 (-1.75R), quote replay starts 09:36 (misses 90.0 plunge -> wins!)
    assert rows["AAPL"]["replay_r"] == pytest.approx(-1.75)
    assert rows["AAPL"]["quote_r"] == pytest.approx(0.5 * 1.5 + 0.5 * 3.1)
    # META: quote_bars unavailable after close -> quote_r stays None, scored_at is set, no endless retry
    assert rows["META"]["quote_r"] is None and rows["META"]["scored_at"] is not None
    assert p0.is_score_due(datetime(2026, 12, 23, 16, 30, tzinfo=ET)) is False


def test_full_session_1m_always_late_matches_ontime_for_early_pre_entry(tmp_path, monkeypatch):
    # Real intraday_engine.signals() + full 09:31..10:05 ET replay comparing on-time vs always 1-minute-late 1m bars.
    prior5 = _prior_5m_candles(date(2026, 12, 22), sessions=5)
    daily = _daily_bars(date(2026, 12, 22), count=250)
    base = datetime(2026, 12, 23, 9, 30, tzinfo=ET)
    # 35 1m bars (09:30..10:04)
    full_m1 = [
        _candle(base + timedelta(minutes=m), 100.0 + m * 0.05, 100.2 + m * 0.05, 99.9 + m * 0.05, 100.1 + m * 0.05, 500 + m * 10)
        for m in range(35)
    ]

    # Deterministic step() wrapper that triggers go=True starting at 09:37 (q=2 of 09:35 bar),
    # so EARLY fires at 09:37, PRE fires at 09:39, and ENTRY fires at 09:40 — testing the real signals() loop.
    real_step = intraday_engine.step
    def _fake_step(state, r):
        t = r.Index
        mins = t.hour * 60 + t.minute
        # Distinguish partial bar close price from full bar: prices increase monotonically with minute.
        go = r.c >= 100.1 + 7 * 0.05  # >= 09:37 close (100.45)
        return state, {"go": bool(go), "entry": float(r.c), "stop": float(r.c) - 1.0, "t1": float(r.c) + 1.5, "t2": float(r.c) + 3.0, "risk": 1.0, "score": 90}

    monkeypatch.setattr(intraday_engine, "step", _fake_step)
    monkeypatch.setattr(p0, "M1_RETRY_MAX_S", 0.0)
    monkeypatch.setattr(p0, "_live_quote", lambda sym: 100.5)
    monkeypatch.setattr("src.tracking.candle_service._schwab_daily_candles", lambda sym, days: daily)

    def _run_session(db_file: Path, lag_min: int) -> dict[str, tuple[str, float]]:
        p0._daily_cache.clear()
        p0._prior_5m_cache.clear()
        cur_m = {"minute": 31}

        def fake_candles(sym, frequency=5, **kw):
            if frequency == 5:
                return prior5
            cutoff_idx = cur_m["minute"] - 30 - lag_min  # count of 1m bars available (bar opens < 09:30 + cutoff_idx)
            return full_m1[:max(0, cutoff_idx)]

        monkeypatch.setattr("src.clients.schwab_client.get_intraday_candles", fake_candles)
        for mm in range(31, 66):  # 09:31 through 10:05 ET inclusive
            cur_m["minute"] = mm
            h, mi = divmod(9 * 60 + mm, 60)
            p0.scan_ticker("AAPL", datetime(2026, 12, 23, h, mi, 5, tzinfo=ET), db_path=db_file)
        return {r["kind"]: (r["signal_time"], r["entry"]) for r in _paper_rows(db_file)}

    ontime = _run_session(tmp_path / "ontime.db", lag_min=0)
    late = _run_session(tmp_path / "late.db", lag_min=1)

    assert set(ontime.keys()) == {"EARLY", "PRE", "ENTRY"}
    assert late == ontime
    assert ontime["EARLY"][0] == "2026-12-23T09:38:00-05:00"
    assert ontime["PRE"][0] == "2026-12-23T09:39:00-05:00"
    assert ontime["ENTRY"][0] == "2026-12-23T09:40:00-05:00"
    # Verify exactly 1 row per kind (no duplicates across all 35 minutes)
    assert len(_paper_rows(tmp_path / "ontime.db")) == 3
    assert len(_paper_rows(tmp_path / "late.db")) == 3
    assert real_step is not None


def test_daily_context_uses_week_ending_dec25_after_friday_holiday():
    """With daily bars ending Thu 2026-12-24 and session Mon 2026-12-28, wbull must reflect week ending Dec 25."""
    # Build 260 weekday closes ending 2026-12-24 where the prior week (ending Dec 18) is NOT wbull,
    # and the final bar (Dec 24 -> W-FRI bucket Dec 25) jumps sharply so week ending Dec 25 IS wbull.
    idx = pd.bdate_range(end="2026-12-24", periods=260)
    # Gently rising series so w30 > w30.shift(3), keep Dec 18 below w30, then spike Dec 24 far above w30
    closes = [100.0 + 0.02 * i for i in range(len(idx))]
    # Push Dec 18 week down below its 30w MA while keeping w30 rising (> w30.shift(3))
    for i in range(len(idx) - 6, len(idx) - 1):
        closes[i] = 90.0
    closes[-1] = 130.0  # Thu Dec 24 close -> W-FRI 2026-12-25 closes at 130.0
    daily = pd.DataFrame(
        {"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1_000_000.0},
        index=idx,
    )

    # Sanity check: Dec 18 week is False, Dec 25 week is True
    w = daily.close.resample("W-FRI").last()
    w30 = w.rolling(30).mean()
    assert bool((w.iloc[-2] > w30.iloc[-2]) and (w30.iloc[-2] > w30.iloc[-5])) is False
    assert bool((w.iloc[-1] > w30.iloc[-1]) and (w30.iloc[-1] > w30.iloc[-4])) is True

    ctx_no_session = intraday_engine.daily_context(daily)
    assert ctx_no_session.index[-1] == pd.Timestamp("2026-12-25")
    assert bool(ctx_no_session["wbull"].iloc[-1]) is False  # old bug: picked Dec 18 week

    session_ts = pd.Timestamp("2026-12-28 09:30:00", tz=ET)
    ctx_mon = intraday_engine.daily_context(daily, session=session_ts)
    assert ctx_mon.index[-1] == pd.Timestamp("2026-12-28")
    assert bool(ctx_mon["wbull"].loc[pd.Timestamp("2026-12-28")]) is True

    # Verify signals() passes bars5.index[-1] to daily_context
    seen_sessions = []
    real_dc = intraday_engine.daily_context
    try:
        intraday_engine.daily_context = lambda d, session=None: (seen_sessions.append(session), real_dc(d, session))[1]
        bars5 = pd.DataFrame(
            {"open": [130.0], "high": [131.0], "low": [129.0], "close": [130.5], "volume": [1000.0]},
            index=pd.DatetimeIndex([session_ts]),
        )
        intraday_engine.signals(bars5, daily)
    finally:
        intraday_engine.daily_context = real_dc
    assert seen_sessions == [session_ts]

