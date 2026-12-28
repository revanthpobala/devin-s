import ast
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from src.tracking import spy_daily_dip as sdd
from src.utils.market_calendar import ET


def _trading_dates(end_d: date, count: int) -> list[str]:
    out = []
    d = end_d
    while len(out) < count:
        if d.weekday() < 5 and d.isoformat() != "2026-12-25":
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return list(reversed(out))


def _bars_from_closes(dates: list[str], closes: list[float], opens: list[float] | None = None) -> list[dict]:
    opens = opens or closes
    return [{"date": d, "open": float(o), "close": float(c)} for d, o, c in zip(dates, opens, closes)]


def _make_buy_series(end_d: date, *, drop_tail: list[float], count: int = 230) -> tuple[list[str], list[dict]]:
    dates = _trading_dates(end_d, count)
    # Gentle uptrend well above SMA200, then custom tail to dial exact RSI(2)
    head_n = count - len(drop_tail)
    closes = [100.0 + i * 0.5 for i in range(head_n)] + drop_tail
    return dates, _bars_from_closes(dates, closes)


def test_notification_only_no_position_alert_or_ai_imports():
    tree = ast.parse(Path(sdd.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = ("position_state", "position_monitor", "alert_db", "llm_client", "alert_evaluator")
    assert not any(f in mod for mod in imported for f in forbidden)


def test_buy_and_strong_variants_and_missing_index_fallback(tmp_path):
    # Tail [-1.5, +0.2, -0.3] or similar: tune until RSI(2) lands strictly in [5, 10)
    end_d = date(2026, 12, 23)
    base_tail = [210.0, 209.0, 209.5, 209.1]
    dates, spy_bars = _make_buy_series(end_d, drop_tail=base_tail)
    r = sdd.wilder_rsi([b["close"] for b in spy_bars])[-1]
    # Search simple 2-bar tail to place SPY RSI(2) reliably in [5, 10)
    if not (5.0 <= r < 10.0):
        for step_dn in (1.0, 2.0, 3.0, 4.0, 5.0):
            dates, spy_bars = _make_buy_series(end_d, drop_tail=[210.0, 211.0, 211.0 - step_dn, 211.0 - step_dn - 0.5])
            r = sdd.wilder_rsi([b["close"] for b in spy_bars])[-1]
            if 5.0 <= r < 10.0:
                break
        else:
            # Explicit 1-up, 1-down with controlled magnitude: check exact RSI(2)
            dates, spy_bars = _make_buy_series(end_d, drop_tail=[210.0, 211.0, 210.0, 209.0, 206.0])
            r = sdd.wilder_rsi([b["close"] for b in spy_bars])[-1]
    assert r is not None and 5.0 <= r < 10.0, f"expected RSI(2) in [5,10), got {r}"

    # 1. All four indices RSI(2) < 10 -> STRONG
    _, idx_low = _make_buy_series(end_d, drop_tail=[210.0, 205.0, 200.0, 195.0])
    assert sdd.wilder_rsi([b["close"] for b in idx_low])[-1] < 10.0
    events = []
    res = sdd.check_and_notify(
        now_et=datetime(2026, 12, 23, 16, 10, tzinfo=ET),
        fetch_daily=lambda s, d: spy_bars if s == "SPY" else idx_low,
        emit_fn=events.append,
        path=tmp_path / "s1.json",
    )
    assert res["status"] == "notified" and events[0]["title"] == "SPY STRONG DAILY DIP"

    # 2. One index missing -> fall back to RSI(2) < 5 only -> plain BUY
    events2 = []
    res2 = sdd.check_and_notify(
        now_et=datetime(2026, 12, 23, 16, 10, tzinfo=ET),
        fetch_daily=lambda s, d: spy_bars if s == "SPY" else ([] if s == "DJI" else idx_low),
        emit_fn=events2.append,
        path=tmp_path / "s2.json",
    )
    assert res2["status"] == "notified" and events2[0]["title"] == "SPY DAILY DIP: buy shares at the next open"

    # 3. SPY RSI(2) < 5 directly -> STRONG even if indices missing
    _, spy_deep = _make_buy_series(end_d, drop_tail=[210.0, 204.0, 198.0, 192.0])
    assert sdd.wilder_rsi([b["close"] for b in spy_deep])[-1] < 5.0
    events3 = []
    res3 = sdd.check_and_notify(
        now_et=datetime(2026, 12, 23, 16, 10, tzinfo=ET),
        fetch_daily=lambda s, d: spy_deep if s == "SPY" else [],
        emit_fn=events3.append,
        path=tmp_path / "s3.json",
    )
    assert res3["status"] == "notified" and events3[0]["title"] == "SPY STRONG DAILY DIP"


def test_sell_on_ema5_and_no_duplicate_after_restart(tmp_path):
    st_file = tmp_path / "state.json"
    sig_d = date(2026, 12, 22)
    next_d = date(2026, 12, 23)
    _, spy_buy = _make_buy_series(sig_d, drop_tail=[210.0, 204.0, 198.0, 192.0])
    events = []

    # Day 0: BUY
    r0 = sdd.check_and_notify(
        now_et=datetime(2026, 12, 22, 16, 10, tzinfo=ET),
        fetch_daily=lambda s, d: spy_buy if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r0["status"] == "notified" and len(events) == 1

    # Restart on same evening -> NO duplicate
    r0_dup = sdd.check_and_notify(
        now_et=datetime(2026, 12, 22, 16, 20, tzinfo=ET),
        fetch_daily=lambda s, d: spy_buy if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r0_dup["status"] == "already_checked" and len(events) == 1

    # Day 1: bounce strongly above EMA5 -> SELL
    spy_day1 = spy_buy + [{"date": next_d.isoformat(), "open": 193.5, "close": 212.0}]
    r1 = sdd.check_and_notify(
        now_et=datetime(2026, 12, 23, 16, 10, tzinfo=ET),
        fetch_daily=lambda s, d: spy_day1 if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r1["status"] == "notified"
    assert events[-1]["title"] == "SPY DAILY DIP: sell at the next open"
    st = sdd.load_state(st_file)
    assert st["active"] is None
    assert st["history"][-1]["entry_open"] == 193.5
    assert st["history"][-1]["exit_reason"] == "EMA5"
    assert st["history"][-1]["days_held"] == 1

    # Restart after sell -> NO duplicate
    r1_dup = sdd.check_and_notify(
        now_et=datetime(2026, 12, 23, 17, 0, tzinfo=ET),
        fetch_daily=lambda s, d: spy_day1 if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r1_dup["status"] == "already_checked" and len(events) == 2

    # Next day bar fills exit_open + return_pct in persisted history
    spy_day2 = spy_day1 + [{"date": "2026-12-24", "open": 213.0, "close": 213.5}]
    sdd.check_and_notify(
        now_et=datetime(2026, 12, 24, 13, 10, tzinfo=ET),  # early close half-day!
        fetch_daily=lambda s, d: spy_day2 if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    hist = sdd.load_state(st_file)["history"][-1]
    assert hist["exit_open"] == 213.0 and hist["return_pct"] == pytest.approx((213.0 / 193.5 - 1.0) * 100.0, abs=0.01)


def test_sell_on_day_10_below_ema5(tmp_path):
    st_file = tmp_path / "d10.json"
    # Build 220 bars ending on a trading day, then simulate holding 10 trading days strictly falling (always < EMA5)
    dates = _trading_dates(date(2026, 12, 23), 220)
    closes = [200.0] * 210 + [200.0 - 2.0 * (i + 1) for i in range(10)]
    bars = _bars_from_closes(dates, closes)
    sig_date = dates[209]
    sdd.save_state({
        "active": {"signal_date": sig_date, "kind": "BUY", "entry_date": None, "entry_open": None, "days_held": 0},
        "history": [], "last_checked_session": sig_date, "last_notified_key": f"SPY_DAILY_DIP:BUY:{sig_date}",
    }, st_file)
    events = []
    # At day 9, still no sell
    res9 = sdd.check_and_notify(
        now_et=datetime.fromisoformat(f"{dates[218]}T16:10:00-05:00"),
        fetch_daily=lambda s, d: bars[:219],
        emit_fn=events.append,
        path=st_file,
    )
    assert res9["status"] == "checked_no_signal" and not events
    # At day 10, sells on DAY10 even though close < EMA5
    res10 = sdd.check_and_notify(
        now_et=datetime.fromisoformat(f"{dates[219]}T16:10:00-05:00"),
        fetch_daily=lambda s, d: bars,
        emit_fn=events.append,
        path=st_file,
    )
    assert res10["status"] == "notified"
    assert events[0]["title"] == "SPY DAILY DIP: sell at the next open"
    assert sdd.load_state(st_file)["history"][-1]["exit_reason"] == "DAY10"
    assert sdd.load_state(st_file)["history"][-1]["days_held"] == 10


def test_missing_candle_holiday_early_close_and_catchup_cutoff(tmp_path):
    st_file = tmp_path / "cal.json"
    # Holiday (Christmas 2026-12-25) resolves to 2026-12-24
    assert sdd.due_session(datetime(2026, 12, 25, 16, 30, tzinfo=ET)) == "2026-12-24"
    # Early close (2026-12-24 closes 13:00 ET): at 13:05 ET due session is 2026-12-24
    assert sdd.due_session(datetime(2026, 12, 24, 13, 5, tzinfo=ET)) == "2026-12-24"
    # Catch-up before next open (Monday 2026-12-28 09:15 ET) still catches up 2026-12-24
    assert sdd.due_session(datetime(2026, 12, 28, 9, 15, tzinfo=ET)) == "2026-12-24"
    # At/after next open (Monday 2026-12-28 09:30 ET) refuses stale catch-up
    assert sdd.due_session(datetime(2026, 12, 28, 9, 30, tzinfo=ET)) is None

    # Missing candle for 2026-12-24 -> waiting_candle, state NOT marked checked
    _, spy_23 = _make_buy_series(date(2026, 12, 23), drop_tail=[210.0, 204.0, 198.0, 192.0])
    events = []
    r_wait = sdd.check_and_notify(
        now_et=datetime(2026, 12, 25, 16, 30, tzinfo=ET),
        fetch_daily=lambda s, d: spy_23 if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r_wait["status"] == "waiting_candle" and not events
    assert sdd.load_state(st_file)["last_checked_session"] is None

    # Once 2026-12-24 candle appears before next open, catch-up fires cleanly
    spy_24 = spy_23 + [{"date": "2026-12-24", "open": 191.0, "close": 190.0}]
    r_ok = sdd.check_and_notify(
        now_et=datetime(2026, 12, 28, 9, 15, tzinfo=ET),
        fetch_daily=lambda s, d: spy_24 if s == "SPY" else [],
        emit_fn=events.append,
        path=st_file,
    )
    assert r_ok["status"] == "notified" and events[0]["title"] == "SPY STRONG DAILY DIP"
