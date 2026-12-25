"""Tests for PAPER-only LEADER_DIP lane (frozen 2026-12-25)."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

import pytest

from src.tracking import leader_dip as ld
from src.utils.market_calendar import ET


def _trading_dates(n: int, start: str = "2025-11-03") -> list[str]:
    out, d = [], date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_bars(dates: list[str], closes: list[float], vol: float = 1_000_000.0, opens: list[float] | None = None):
    return [
        {
            "date": d,
            "open": opens[i] if opens else c,
            "high": c * 1.01,
            "low": c * 0.99,
            "close": c,
            "volume": vol,
        }
        for i, (d, c) in enumerate(zip(dates, closes))
    ]


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    import src.tracking.watch_manager as wm

    db = tmp_path / "watch.db"
    monkeypatch.setattr(wm, "DB_PATH", db)
    return db


def test_rank_leaders_filters_universe_and_uses_finished_bars_only(isolated_db):
    dates = _trading_dates(211)
    sig_date = dates[210]  # forming today -> must be excluded from ranking
    bars = {}
    # 10 eligible tickers: T09 has strongest c[-22]/c[-148]-1 momentum
    for i in range(10):
        closes = [100.0] * 210
        # Ramp up between -148 and -22 based on i
        closes[-148] = 100.0
        closes[-22] = 100.0 + i * 10.0
        closes[-1] = 100.0
        # Add forming bar on sig_date with huge move that must be ignored
        bars[f"T{i:02d}"] = _make_bars(dates, closes + [500.0], vol=500_000.0)

    # Ineligible: price < $10
    bars["PENNY"] = _make_bars(dates, [5.0] * 210 + [5.0], vol=10_000_000.0)
    # Ineligible: 20d avg dollar volume < $20M ($100 * 100k = $10M)
    bars["ILLIQ"] = _make_bars(dates, [100.0] * 210 + [100.0], vol=100_000.0)
    # Ineligible: < 200 finished bars
    bars["SHORT"] = _make_bars(dates[:199], [100.0] * 199, vol=1_000_000.0)

    leaders, u_size = ld.rank_leaders(bars, sig_date)
    assert u_size == 10
    assert len(leaders) == 1
    assert leaders[0]["ticker"] == "T09"
    assert leaders[0]["rank"] == 1
    assert leaders[0]["momentum_score"] == pytest.approx(0.90)


def test_signal_records_ask_spread_spy_and_enforces_one_open_per_ticker(isolated_db):
    dates = _trading_dates(201)
    sig_date = dates[200]
    now_et = datetime.fromisoformat(f"{sig_date}T12:30:00").replace(tzinfo=ET)

    # 10 tickers so top 10% = 1 leader (T09). Prior close = 120, SMA200 < 115 so down > 2% still > SMA200.
    bars = {}
    for i in range(10):
        closes = [100.0] * 200
        closes[-148] = 100.0
        closes[-22] = 100.0 + i * 10.0
        closes[-1] = 120.0
        bars[f"T{i:02d}"] = _make_bars(dates[:200], closes, vol=1_000_000.0)
    bars["SPY"] = _make_bars(dates[:200], [500.0] * 200, vol=10_000_000.0)

    # Outside 12:30 ET window -> skipped
    early = ld.scan_and_record(
        now_et=datetime.fromisoformat(f"{sig_date}T12:29:00").replace(tzinfo=ET),
        bars_fetch=lambda *a: bars,
        quotes_fetch=lambda *a: {},
        tickers=[f"T{i:02d}" for i in range(10)],
    )
    assert early["skipped"] == "outside_1230_et_window"

    quotes = {
        "T09": {"last_price": 117.0, "bid": 116.95, "ask": 117.05, "price_source": "last"},
        "SPY": {"last_price": 500.0, "bid": 499.99, "ask": 500.01, "price_source": "last"},
    }
    res = ld.scan_and_record(
        now_et=now_et,
        bars_fetch=lambda *a: bars,
        quotes_fetch=lambda *a: quotes,
        tickers=[f"T{i:02d}" for i in range(10)],
    )
    assert res["recorded"] == 1 and res["tickers"] == ["T09"]

    with sqlite3.connect(str(isolated_db)) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM leader_dip_trades").fetchone())
    assert row["paper_only"] == 1
    assert row["rank"] == 1 and row["universe_size"] == 10
    assert row["live_price"] == 117.0 and row["entry_ask"] == 117.05
    assert row["spread"] == pytest.approx(0.10)
    assert row["spy_price"] == 500.0
    assert row["cost_pct"] == pytest.approx(0.001)

    # Next day while T09 is still open -> skipped (one open trade per ticker)
    next_day = dates[200]
    next_et = datetime.fromisoformat(f"{(date.fromisoformat(next_day) + timedelta(days=1)).isoformat()}T12:30:00").replace(tzinfo=ET)
    # Use a weekday safely
    while next_et.weekday() >= 5:
        next_et += timedelta(days=1)
    assert ld.has_open("T09") is True
    res2 = ld.scan_and_record(
        now_et=next_et,
        bars_fetch=lambda *a: bars,
        quotes_fetch=lambda *a: quotes,
        tickers=[f"T{i:02d}" for i in range(10)],
    )
    assert res2["recorded"] == 0 and res2["skipped"] == "all_leaders_open"


def test_score_pending_dual_entry_no_stop_and_01pct_cost(isolated_db):
    dates = _trading_dates(22)
    sig_date = dates[0]
    after_dates = dates[1:11]  # 10 sessions after signal_date

    # Insert trade: ask=100, spy_price=500
    with sqlite3.connect(str(isolated_db)) as conn:
        ld._init_schema(conn)
        conn.execute(
            """
            INSERT INTO leader_dip_trades (
                ticker, signal_date, lane, rank, universe_size, momentum_score,
                prior_close, sma200, avg_dollar_vol_20, live_price, drop_pct,
                bid, entry_ask, spread, spread_pct, spy_price, cost_pct, mature, paper_only
            ) VALUES ('NVDA', ?, 'LEADER_DIP', 1, 50, 0.4, 103.0, 90.0, 50000000, 99.95, -2.96, 99.9, 100.0, 0.1, 0.1, 500.0, 0.001, 0, 1)
            """,
            (sig_date,),
        )
        conn.commit()

    # Include a massive intraday crash (low=1.0) to prove NO stop triggers
    stock_after = _make_bars(
        after_dates,
        [95.0, 96.0, 97.0, 98.0, 105.0, 106.0, 107.0, 108.0, 109.0, 110.0],
        opens=[102.0] + [100.0] * 9,
    )
    stock_after[2]["low"] = 1.0
    spy_after = _make_bars(
        after_dates,
        [500.0, 501.0, 502.0, 503.0, 505.0, 506.0, 507.0, 508.0, 509.0, 510.0],
        opens=[500.0] * 10,
    )

    # At 5 sessions only -> still open, 5d returns populated
    c5 = ld.score_pending({"NVDA": stock_after[:5], "SPY": spy_after[:5]})
    assert c5["scored"] == 1 and c5["matured"] == 0
    with sqlite3.connect(str(isolated_db)) as conn:
        conn.row_factory = sqlite3.Row
        r5 = dict(conn.execute("SELECT * FROM leader_dip_trades").fetchone())
    assert r5["mature"] == 0
    assert r5["next_open_price"] == 102.0
    # 5d ask: (105/100 - 1 - 0.001) = +4.9%; SPY: +1.0%; vs SPY = +3.9%
    assert r5["ret_5d_pct"] == pytest.approx(4.9)
    assert r5["ret_5d_vs_spy_pct"] == pytest.approx(3.9)

    # At 10 sessions -> closed at 10th session close (no stop!)
    c10 = ld.score_pending({"NVDA": stock_after, "SPY": spy_after})
    assert c10["scored"] == 1 and c10["matured"] == 1
    with sqlite3.connect(str(isolated_db)) as conn:
        conn.row_factory = sqlite3.Row
        r10 = dict(conn.execute("SELECT * FROM leader_dip_trades").fetchone())
    assert r10["mature"] == 1
    assert r10["exit_date"] == after_dates[9]
    assert r10["exit_close"] == 110.0
    # 10d ask: (110/100 - 1 - 0.001) = +9.9%; SPY: (510/500 - 1) = +2.0%; vs SPY = +7.9%
    assert r10["ret_10d_pct"] == pytest.approx(9.9)
    assert r10["ret_10d_vs_spy_pct"] == pytest.approx(7.9)
    # 10d next open (102.0): ((110/102 - 1) - 0.001) * 100
    expected_open_10d = round(((110.0 / 102.0 - 1.0) - 0.001) * 100.0, 4)
    assert r10["ret_10d_open_pct"] == pytest.approx(expected_open_10d)


def test_summary_gated_until_200_closed_trades_and_30_signal_days(isolated_db):
    dates = _trading_dates(35)
    with sqlite3.connect(str(isolated_db)) as conn:
        ld._init_schema(conn)
        # 200 closed trades on only 29 signal days -> suppressed!
        for i in range(200):
            conn.execute(
                """
                INSERT INTO leader_dip_trades (
                    ticker, signal_date, lane, rank, universe_size, momentum_score,
                    prior_close, sma200, avg_dollar_vol_20, live_price, drop_pct,
                    entry_ask, spy_price, ret_5d_pct, ret_5d_vs_spy_pct, ret_10d_pct,
                    ret_10d_vs_spy_pct, ret_10d_open_pct, ret_10d_open_vs_spy_pct,
                    cost_pct, mature, paper_only
                ) VALUES (?, ?, 'LEADER_DIP', 1, 50, 0.3, 100, 90, 3e7, 97, -3, 97, 500, 1, 0.5, 2, 1, 1.8, 0.8, 0.001, 1, 1)
                """,
                (f"S{i:03d}", dates[i % 29]),
            )
        conn.commit()
    s1 = ld.summary()
    assert s1["ready"] is False
    assert "ask_10d" not in s1
    assert "200/200 closed trades, 29/30 signal days" in s1["message"]

    # Move one trade to day 30 -> now 200 closed trades across 30 signal days -> ready!
    with sqlite3.connect(str(isolated_db)) as conn:
        conn.execute("UPDATE leader_dip_trades SET signal_date = ? WHERE ticker = 'S199'", (dates[29],))
        conn.commit()
    s2 = ld.summary()
    assert s2["ready"] is True
    assert s2["signal_days"] == 30
    assert s2["ask_10d"]["mean_pct"] == pytest.approx(2.0)
    assert s2["ask_10d_vs_spy"]["mean_pct"] == pytest.approx(1.0)
    assert "next_open_5d" in s2 and "next_open_5d_vs_spy" in s2


def test_dual_class_quote_key_and_stale_bar_and_missing_spy(isolated_db):
    dates = _trading_dates(201)
    sig_date = dates[200]
    now_et = datetime.fromisoformat(f"{sig_date}T12:30:00").replace(tzinfo=ET)

    bars = {}
    for i in range(10):
        closes = [100.0] * 200
        closes[-148] = 100.0
        closes[-22] = 100.0 + i * 10.0
        closes[-1] = 120.0
        sym = "BRK.B" if i == 9 else f"T{i:02d}"
        bars[sym] = _make_bars(dates[:200], closes, vol=1_000_000.0)
    # Duplicate last bar date should be deduped, not double-counted
    bars["BRK.B"] = bars["BRK.B"] + [bars["BRK.B"][-1]]
    # Stale/halted ticker whose last bar is weeks behind SPY must not enter universe
    bars["HALT"] = _make_bars(dates[:180], [200.0] * 180, vol=5_000_000.0)
    bars["SPY"] = _make_bars(dates[:200], [500.0] * 200, vol=10_000_000.0)

    # Schwab returns slash form BRK/B
    quotes = {
        "BRK/B": {"last_price": 117.0, "bid": 116.95, "ask": 117.05, "price_source": "last"},
        "SPY": {"last_price": 500.0, "bid": 499.99, "ask": 500.01, "price_source": "last"},
    }
    res = ld.scan_and_record(
        now_et=now_et,
        bars_fetch=lambda *a: bars,
        quotes_fetch=lambda *a: quotes,
        tickers=["BRK.B", "HALT"] + [f"T{i:02d}" for i in range(9)],
    )
    assert res["universe_size"] == 10 and res["tickers"] == ["BRK.B"]

    # Missing SPY bar at exit day -> keep mature=0 so benchmark isn't permanently NULL
    after_dates = _trading_dates(12, start=sig_date)[1:11]
    stock_after = _make_bars(after_dates, [105.0] * 10, opens=[102.0] * 10)
    c_miss = ld.score_pending({"BRK.B": stock_after, "SPY": []})
    assert c_miss["matured"] == 0
    assert ld.has_open("BRK.B") is True
    spy_after = _make_bars(after_dates, [505.0] * 10, opens=[500.0] * 10)
    c_ok = ld.score_pending({"BRK.B": stock_after, "SPY": spy_after})
    assert c_ok["matured"] == 1
    assert ld.has_open("BRK.B") is False
