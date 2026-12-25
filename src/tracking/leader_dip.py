"""PAPER-only LEADER_DIP lane (frozen 2026-12-25). No real orders, no LLM veto, no backfill.

Frozen rules:
- Universe: load_constituents(). Prior close >= $10, 20-day avg dollar volume >= $20M.
- Leader: top 10% of the eligible universe by close[22 sessions ago] / close[148 sessions ago] - 1,
  using finished daily bars only (strictly before signal_date).
- Signal at 12:30 ET: live price > prior 200-day SMA and down > 2% from prior close.
  One open trade per ticker.
- Entry: live ask at the signal. Also logs next session's open as a second paper entry.
- Exit: close of the 10th session after the signal day. No stop.
- Cost: 0.1% round-trip (COST_PCT = 0.001) subtracted from stock returns; SPY is raw benchmark.
- Report gate: suppress performance stats until >= 200 closed trades across >= 30 signal days.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import statistics
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso
from src.utils.market_calendar import ET, is_trading_day, to_et

logger = logging.getLogger(__name__)

# --- FROZEN PARAMETERS (do not alter; report gate requires 200 closed trades / 30 signal days) ---
LANE = "LEADER_DIP"
FROZEN_DATE = "2026-12-25"
MIN_PRICE = 10.0
MIN_AVG_DOLLAR_VOL_20 = 20_000_000.0
TOP_PCT = 0.10
MOM_RECENT_OFFSET = 22   # bars[-22] = 22 sessions ago relative to today's signal bar
MOM_OLD_OFFSET = 148     # bars[-148] = 148 sessions ago relative to today's signal bar
SMA_PERIOD = 200
DOLLAR_VOL_PERIOD = 20
DIP_THRESHOLD = -0.02    # strictly down > 2% vs prior close
SIGNAL_TIME_ET = (12, 30)
HORIZON_5 = 5
HORIZON_10 = 10
COST_PCT = 0.001         # 0.1% round-trip cost
MIN_REPORT_TRADES = 200
MIN_REPORT_SIGNAL_DAYS = 30
BARS_LOOKBACK_DAYS = 400 # ~275 trading days -> comfortably > 200 finished bars

_COLS = {
    "ticker": "TEXT NOT NULL",
    "signal_date": "TEXT NOT NULL",
    "signal_time_et": "TEXT",
    "lane": "TEXT NOT NULL DEFAULT 'LEADER_DIP'",
    "rank": "INTEGER NOT NULL",
    "universe_size": "INTEGER NOT NULL",
    "momentum_score": "REAL NOT NULL",
    "prior_close": "REAL NOT NULL",
    "sma200": "REAL NOT NULL",
    "avg_dollar_vol_20": "REAL NOT NULL",
    "live_price": "REAL NOT NULL",
    "drop_pct": "REAL NOT NULL",
    "bid": "REAL",
    "entry_ask": "REAL NOT NULL",
    "spread": "REAL",
    "spread_pct": "REAL",
    "spy_price": "REAL NOT NULL",
    "next_open_date": "TEXT",
    "next_open_price": "REAL",
    "spy_next_open": "REAL",
    "day5_date": "TEXT",
    "day5_close": "REAL",
    "spy_day5_close": "REAL",
    "ret_5d_pct": "REAL",
    "ret_5d_vs_spy_pct": "REAL",
    "ret_5d_open_pct": "REAL",
    "ret_5d_open_vs_spy_pct": "REAL",
    "exit_date": "TEXT",
    "exit_close": "REAL",
    "spy_exit_close": "REAL",
    "ret_10d_pct": "REAL",
    "ret_10d_vs_spy_pct": "REAL",
    "ret_10d_open_pct": "REAL",
    "ret_10d_open_vs_spy_pct": "REAL",
    "bars_elapsed": "INTEGER DEFAULT 0",
    "cost_pct": "REAL NOT NULL",
    "mature": "INTEGER NOT NULL DEFAULT 0",
    "paper_only": "INTEGER NOT NULL DEFAULT 1",
    "created_at": "TEXT",
    "scored_at": "TEXT",
}


def _init_schema(conn: sqlite3.Connection) -> None:
    cols = ", ".join(f"{k} {v}" for k, v in _COLS.items())
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS leader_dip_trades ({cols}, PRIMARY KEY (ticker, signal_date))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ldt_mature ON leader_dip_trades(mature)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS leader_dip_runs (
            signal_date TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            candidates INTEGER,
            universe_size INTEGER,
            leaders INTEGER,
            source TEXT,
            error TEXT
        )
        """
    )


def is_scan_due(now_et: Optional[datetime] = None) -> bool:
    cur_et = to_et(now_et)
    return is_trading_day(cur_et.date()) and cur_et.hour == 12 and 30 <= cur_et.minute < 35


def maybe_run_scheduled_scan(
    *,
    now_et: Optional[datetime] = None,
    source: str = "manual",
    scan_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Cross-process once-per-trading-day trigger for LEADER_DIP (SQLite PK lock in leader_dip_runs)."""
    cur_et = to_et(now_et)
    if not is_scan_due(cur_et):
        return {"skipped": "outside_1230_et_window", "recorded": 0}
    signal_date = cur_et.strftime("%Y-%m-%d")
    started_at = cur_et.isoformat(timespec="seconds")
    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        cur = conn.execute(
            "INSERT OR IGNORE INTO leader_dip_runs (signal_date, started_at, source) VALUES (?, ?, ?)",
            (signal_date, started_at, source),
        )
        if cur.rowcount == 0:
            # Allow retry inside the 12:30-12:34 ET window only if an earlier attempt finished with a transient error.
            cur = conn.execute(
                "UPDATE leader_dip_runs SET started_at = ?, completed_at = NULL, error = NULL, source = ? "
                "WHERE signal_date = ? AND completed_at IS NOT NULL AND error IS NOT NULL AND COALESCE(candidates, 0) = 0",
                (started_at, source, signal_date),
            )
        conn.commit()
        if cur.rowcount == 0:
            return {"skipped": "already_claimed", "signal_date": signal_date, "recorded": 0}
    try:
        res = (scan_fn or scan_and_record)(now_et=cur_et)
        run_err = None if res.get("skipped") in (None, "all_leaders_open") else str(res.get("skipped"))
        with _db_lock, _get_connection() as conn:
            _init_schema(conn)
            conn.execute(
                "UPDATE leader_dip_runs SET completed_at = ?, candidates = ?, universe_size = ?, leaders = ?, error = ? "
                "WHERE signal_date = ?",
                (
                    _now_iso(),
                    int(res.get("recorded") or 0),
                    int(res.get("universe_size") or 0),
                    int(res.get("leaders") or 0),
                    run_err,
                    signal_date,
                ),
            )
            conn.commit()
        return res
    except Exception as e:
        with _db_lock, _get_connection() as conn:
            _init_schema(conn)
            conn.execute(
                "UPDATE leader_dip_runs SET completed_at = ?, error = ? WHERE signal_date = ?",
                (_now_iso(), str(e)[:200], signal_date),
            )
            conn.commit()
        logger.warning("[LEADER_DIP] scheduled scan failed (%s): %s", source, e)
        return {"error": str(e), "signal_date": signal_date, "recorded": 0}


def last_run_status() -> Dict[str, Any]:
    """Read-only status of the most recent LEADER_DIP run for /api/status."""
    from src.tracking.watch_manager import DB_PATH

    if not DB_PATH.exists():
        return {"last_scan_at": None, "signal_date": None, "last_candidate_count": None}
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.row_factory = sqlite3.Row
            has = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leader_dip_runs' LIMIT 1"
            ).fetchone()
            if not has:
                return {"last_scan_at": None, "signal_date": None, "last_candidate_count": None}
            row = conn.execute(
                "SELECT * FROM leader_dip_runs ORDER BY signal_date DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return {"last_scan_at": None, "signal_date": None, "last_candidate_count": None}
        return {
            "last_scan_at": row["completed_at"] or row["started_at"],
            "running": row["completed_at"] is None,
            "signal_date": row["signal_date"],
            "last_candidate_count": row["candidates"],
            "universe_size": row["universe_size"],
            "leaders": row["leaders"],
            "source": row["source"],
            "error": row["error"],
        }
    except Exception:
        return {"last_scan_at": None, "signal_date": None, "last_candidate_count": None}


def _finished_before(bars: List[Dict[str, Any]], signal_date: str) -> List[Dict[str, Any]]:
    by_date: Dict[str, Dict[str, Any]] = {}
    for b in bars:
        d = str(b.get("date") or "")[:10]
        if d and d < signal_date:
            by_date[d] = b
    return [by_date[d] for d in sorted(by_date)]


def rank_leaders(
    bars_by_ticker: Dict[str, List[Dict[str, Any]]],
    signal_date: str,
) -> Tuple[List[Dict[str, Any]], int]:
    """Filter eligible universe on finished daily bars strictly before *signal_date* and return (top_10pct_rows, universe_size)."""
    finished_map: Dict[str, List[Dict[str, Any]]] = {}
    for raw_tkr, bars in bars_by_ticker.items():
        tkr = str(raw_tkr).upper().strip()
        fin = _finished_before(bars, signal_date)
        if fin:
            finished_map[tkr] = fin
    spy_fin = finished_map.get("SPY")
    ref_date = (
        str(spy_fin[-1]["date"])[:10]
        if spy_fin
        else max((str(f[-1]["date"])[:10] for f in finished_map.values()), default=None)
    )

    eligible: List[Dict[str, Any]] = []
    for tkr, fin in finished_map.items():
        if tkr == "SPY":
            continue
        if ref_date and str(fin[-1]["date"])[:10] != ref_date:
            continue
        if len(fin) < SMA_PERIOD:
            continue
        closes = [float(b["close"]) for b in fin]
        prior_close = closes[-1]
        if prior_close < MIN_PRICE:
            continue
        dvol_20 = sum(float(b["close"]) * float(b.get("volume") or 0.0) for b in fin[-DOLLAR_VOL_PERIOD:]) / DOLLAR_VOL_PERIOD
        if dvol_20 < MIN_AVG_DOLLAR_VOL_20:
            continue
        c_recent, c_old = closes[-MOM_RECENT_OFFSET], closes[-MOM_OLD_OFFSET]
        if c_old <= 0 or c_recent <= 0:
            continue
        eligible.append({
            "ticker": tkr,
            "momentum_score": c_recent / c_old - 1.0,
            "prior_close": prior_close,
            "sma200": sum(closes[-SMA_PERIOD:]) / SMA_PERIOD,
            "avg_dollar_vol_20": dvol_20,
        })
    eligible.sort(key=lambda r: (-r["momentum_score"], r["ticker"]))
    n = len(eligible)
    if n == 0:
        return [], 0
    for idx, row in enumerate(eligible, start=1):
        row["rank"] = idx
        row["universe_size"] = n
    top_n = max(1, int(n * TOP_PCT))
    return eligible[:top_n], n


def has_open(ticker: str) -> bool:
    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        return conn.execute(
            "SELECT 1 FROM leader_dip_trades WHERE ticker = ? AND mature = 0 LIMIT 1",
            (ticker.upper().strip(),),
        ).fetchone() is not None


def pending_tickers() -> List[str]:
    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        return [r[0] for r in conn.execute("SELECT DISTINCT ticker FROM leader_dip_trades WHERE mature = 0")]


def pending_lookback_days(min_days: int = 60) -> int:
    """Calendar-day lookback covering the oldest open LEADER_DIP trade with buffer."""
    from datetime import date as _date

    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        row = conn.execute("SELECT MIN(signal_date) FROM leader_dip_trades WHERE mature = 0").fetchone()
    if not row or not row[0]:
        return min_days
    try:
        age = (_date.today() - _date.fromisoformat(str(row[0])[:10])).days + 15
        return max(min_days, age)
    except ValueError:
        return min_days


def _net_ret_pct(entry: float, exit_px: float) -> float:
    return round(((exit_px / entry - 1.0) - COST_PCT) * 100.0, 4)


def _vs_spy_pct(entry: float, exit_px: float, spy_entry: float, spy_exit: float) -> float:
    stock_net = (exit_px / entry - 1.0) - COST_PCT
    spy_ret = spy_exit / spy_entry - 1.0
    return round((stock_net - spy_ret) * 100.0, 4)


def scan_and_record(
    *,
    now_et: Optional[datetime] = None,
    bars_fetch: Optional[Callable[[List[str], int], Dict[str, List[Dict[str, Any]]]]] = None,
    quotes_fetch: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    tickers: Optional[List[str]] = None,
    force_time: bool = False,
) -> Dict[str, Any]:
    """Run the 12:30 ET PAPER-only scan and log qualifying dips into leader_dip_trades."""
    cur_et = to_et(now_et)
    if not force_time:
        if not is_trading_day(cur_et.date()):
            return {"skipped": "not_trading_day", "recorded": 0}
        if (cur_et.hour, cur_et.minute) < SIGNAL_TIME_ET or cur_et.hour > 12 or cur_et.minute >= 35:
            return {"skipped": "outside_1230_et_window", "recorded": 0}

    signal_date = cur_et.strftime("%Y-%m-%d")
    if tickers is None:
        from src.screener.universe import load_constituents

        tickers = sorted({t.replace("/", ".").upper() for t in load_constituents()})
    if bars_fetch is None:
        from src.tracking.bars_store import fetch_daily as bars_fetch
    if quotes_fetch is None:
        from src.clients.schwab_client import get_realtime_quotes_batch as quotes_fetch

    names = sorted(set(tickers) | {"SPY"})
    bars = bars_fetch(names, BARS_LOOKBACK_DAYS)
    leaders, universe_size = rank_leaders(bars, signal_date)
    if not leaders:
        return {"signal_date": signal_date, "universe_size": 0, "leaders": 0, "recorded": 0}

    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        open_tkrs = {r[0] for r in conn.execute("SELECT ticker FROM leader_dip_trades WHERE mature = 0")}

    candidates = [r for r in leaders if r["ticker"] not in open_tkrs]
    quote_syms = [r["ticker"] for r in candidates] + ["SPY"]
    quotes = quotes_fetch(quote_syms) if candidates else {}

    spy_q = quotes.get("SPY") or {}
    spy_px = float(spy_q.get("last_price") or 0.0)
    if not candidates or spy_px <= 0 or spy_q.get("price_source") == "prev_close":
        return {
            "signal_date": signal_date,
            "universe_size": universe_size,
            "leaders": len(leaders),
            "recorded": 0,
            "skipped": "no_live_spy_quote" if candidates else "all_leaders_open",
        }

    recorded: List[str] = []
    skipped_no_ask = 0
    ts_str = cur_et.isoformat(timespec="seconds")
    now_iso = _now_iso()

    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        for cand in candidates:
            tkr = cand["ticker"]
            # Schwab normalizes dot-class symbols (BRK.B -> BRK/B) as response keys.
            q = quotes.get(tkr) or quotes.get(tkr.replace(".", "/")) or {}
            if q.get("price_source") == "prev_close":
                continue
            live_px = float(q.get("last_price") or 0.0)
            if live_px <= 0:
                continue
            prior_close = cand["prior_close"]
            sma200 = cand["sma200"]
            if not (live_px > sma200 and (live_px / prior_close - 1.0) < DIP_THRESHOLD):
                continue
            ask = float(q.get("ask") or 0.0)
            if ask <= 0:
                skipped_no_ask += 1
                continue
            bid = float(q.get("bid") or 0.0)
            spread = round(ask - bid, 4) if (bid > 0 and ask >= bid) else None
            mid = (ask + bid) / 2.0 if (bid > 0 and ask >= bid) else 0.0
            spread_pct = round((ask - bid) / mid * 100.0, 4) if mid > 0 else None
            drop_pct = round((live_px / prior_close - 1.0) * 100.0, 4)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO leader_dip_trades (
                    ticker, signal_date, signal_time_et, lane, rank, universe_size, momentum_score,
                    prior_close, sma200, avg_dollar_vol_20, live_price, drop_pct,
                    bid, entry_ask, spread, spread_pct, spy_price,
                    cost_pct, mature, paper_only, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)
                """,
                (
                    tkr, signal_date, ts_str, LANE, cand["rank"], universe_size,
                    round(cand["momentum_score"], 6), round(prior_close, 4), round(sma200, 4),
                    round(cand["avg_dollar_vol_20"], 2), round(live_px, 4), drop_pct,
                    round(bid, 4) if bid > 0 else None, round(ask, 4), spread, spread_pct,
                    round(spy_px, 4), COST_PCT, now_iso,
                ),
            )
            if cur.rowcount > 0:
                recorded.append(tkr)
        conn.commit()

    logger.info(
        "[LEADER_DIP] %s universe=%d leaders=%d recorded=%d skipped_no_ask=%d",
        signal_date, universe_size, len(leaders), len(recorded), skipped_no_ask,
    )
    return {
        "signal_date": signal_date,
        "universe_size": universe_size,
        "leaders": len(leaders),
        "recorded": len(recorded),
        "tickers": recorded,
        "skipped_no_ask": skipped_no_ask,
    }


def score_pending(bars_by_ticker: Dict[str, List[Dict[str, Any]]]) -> Dict[str, int]:
    """Update open LEADER_DIP trades using completed daily bars. Exit strictly at close of 10th session after signal day."""
    counts = {"scored": 0, "matured": 0, "no_bars": 0}
    spy_by_date = {
        str(b["date"])[:10]: b
        for b in (bars_by_ticker.get("SPY") or [])
        if b.get("date")
    }
    now_iso = _now_iso()
    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM leader_dip_trades WHERE mature = 0")]
        for r in rows:
            sig_d = r["signal_date"]
            after = sorted(
                (b for b in (bars_by_ticker.get(r["ticker"]) or []) if str(b.get("date") or "")[:10] > sig_d),
                key=lambda b: str(b["date"])[:10],
            )
            if not after:
                counts["no_bars"] += 1
                continue

            entry_ask = float(r["entry_ask"])
            spy_px = float(r["spy_price"])
            updates: Dict[str, Any] = {"bars_elapsed": len(after), "scored_at": now_iso}

            b1 = after[0]
            d1 = str(b1["date"])[:10]
            next_open = float(b1["open"])
            spy_open_bar = spy_by_date.get(d1)
            spy_next_open = float(spy_open_bar["open"]) if spy_open_bar else None
            updates["next_open_date"] = d1
            updates["next_open_price"] = round(next_open, 4)
            updates["spy_next_open"] = round(spy_next_open, 4) if spy_next_open else None

            if len(after) >= HORIZON_5:
                b5 = after[HORIZON_5 - 1]
                d5 = str(b5["date"])[:10]
                c5 = float(b5["close"])
                updates["day5_date"] = d5
                updates["day5_close"] = round(c5, 4)
                updates["ret_5d_pct"] = _net_ret_pct(entry_ask, c5)
                if next_open > 0:
                    updates["ret_5d_open_pct"] = _net_ret_pct(next_open, c5)
                spy5 = spy_by_date.get(d5)
                if spy5:
                    sc5 = float(spy5["close"])
                    updates["spy_day5_close"] = round(sc5, 4)
                    updates["ret_5d_vs_spy_pct"] = _vs_spy_pct(entry_ask, c5, spy_px, sc5)
                    if next_open > 0 and spy_next_open and spy_next_open > 0:
                        updates["ret_5d_open_vs_spy_pct"] = _vs_spy_pct(next_open, c5, spy_next_open, sc5)

            if len(after) >= HORIZON_10:
                b10 = after[HORIZON_10 - 1]
                d10 = str(b10["date"])[:10]
                c10 = float(b10["close"])
                updates["exit_date"] = d10
                updates["exit_close"] = round(c10, 4)
                updates["ret_10d_pct"] = _net_ret_pct(entry_ask, c10)
                if next_open > 0:
                    updates["ret_10d_open_pct"] = _net_ret_pct(next_open, c10)
                spy10 = spy_by_date.get(d10)
                if spy10:
                    sc10 = float(spy10["close"])
                    updates["spy_exit_close"] = round(sc10, 4)
                    updates["ret_10d_vs_spy_pct"] = _vs_spy_pct(entry_ask, c10, spy_px, sc10)
                    if next_open > 0 and spy_next_open and spy_next_open > 0:
                        updates["ret_10d_open_vs_spy_pct"] = _vs_spy_pct(next_open, c10, spy_next_open, sc10)
                # Keep mature=0 until SPY benchmark bars for both next open and exit day exist.
                if spy_open_bar and spy10:
                    updates["mature"] = 1
                    counts["matured"] += 1

            conn.execute(
                f"UPDATE leader_dip_trades SET {', '.join(f'{k} = ?' for k in updates)} "
                f"WHERE ticker = ? AND signal_date = ?",
                [*updates.values(), r["ticker"], sig_d],
            )
            counts["scored"] += 1
        conn.commit()
    return counts


def _agg(xs: List[float]) -> Optional[Dict[str, float]]:
    if not xs:
        return None
    return {
        "n": len(xs),
        "mean_pct": round(statistics.fmean(xs), 4),
        "median_pct": round(statistics.median(xs), 4),
        "win_pct": round(100.0 * sum(1 for x in xs if x > 0) / len(xs), 1),
    }


def summary() -> Dict[str, Any]:
    """Suppress performance numbers until >= 200 closed trades across >= 30 signal days."""
    with _db_lock, _get_connection() as conn:
        _init_schema(conn)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM leader_dip_trades")]
    closed = [r for r in rows if r["mature"] == 1]
    open_n = len(rows) - len(closed)
    signal_days = len({r["signal_date"] for r in closed})
    ready = len(closed) >= MIN_REPORT_TRADES and signal_days >= MIN_REPORT_SIGNAL_DAYS
    base = {
        "lane": LANE,
        "paper_only": True,
        "frozen_date": FROZEN_DATE,
        "cost_pct": COST_PCT * 100.0,
        "ready": ready,
        "closed_trades": len(closed),
        "open_trades": open_n,
        "signal_days": signal_days,
        "min_trades": MIN_REPORT_TRADES,
        "min_signal_days": MIN_REPORT_SIGNAL_DAYS,
    }
    if not ready:
        base["message"] = (
            f"{LANE}: report suppressed ({len(closed)}/{MIN_REPORT_TRADES} closed trades, "
            f"{signal_days}/{MIN_REPORT_SIGNAL_DAYS} signal days)."
        )
        return base
    return {
        **base,
        "ask_5d": _agg([float(r["ret_5d_pct"]) for r in closed if r["ret_5d_pct"] is not None]),
        "ask_5d_vs_spy": _agg([float(r["ret_5d_vs_spy_pct"]) for r in closed if r["ret_5d_vs_spy_pct"] is not None]),
        "ask_10d": _agg([float(r["ret_10d_pct"]) for r in closed if r["ret_10d_pct"] is not None]),
        "ask_10d_vs_spy": _agg([float(r["ret_10d_vs_spy_pct"]) for r in closed if r["ret_10d_vs_spy_pct"] is not None]),
        "next_open_5d": _agg([float(r["ret_5d_open_pct"]) for r in closed if r["ret_5d_open_pct"] is not None]),
        "next_open_5d_vs_spy": _agg([float(r["ret_5d_open_vs_spy_pct"]) for r in closed if r["ret_5d_open_vs_spy_pct"] is not None]),
        "next_open_10d": _agg([float(r["ret_10d_open_pct"]) for r in closed if r["ret_10d_open_pct"] is not None]),
        "next_open_10d_vs_spy": _agg([float(r["ret_10d_open_vs_spy_pct"]) for r in closed if r["ret_10d_open_vs_spy_pct"] is not None]),
    }


def main() -> None:
    import json

    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    ap = argparse.ArgumentParser(description="PAPER-only LEADER_DIP lane")
    ap.add_argument("--scan", action="store_true", help="Run the 12:30 ET scan")
    ap.add_argument("--force-time", action="store_true", help="Allow --scan outside 12:30-12:34 ET")
    ap.add_argument("--score", action="store_true", help="Score open trades on completed daily bars")
    ap.add_argument("--summary", action="store_true", help="Print summary (gated at 200 trades / 30 signal days)")
    args = ap.parse_args()

    if args.scan or (not args.score and not args.summary):
        print(json.dumps(scan_and_record(force_time=args.force_time), indent=2))
    if args.score:
        from src.tracking.bars_store import fetch_daily
        from src.tracking.universe_sweep import completed

        tkrs = sorted(set(pending_tickers()) | {"SPY"})
        print(json.dumps(score_pending(completed(fetch_daily(tkrs, pending_lookback_days()))), indent=2))
    if args.summary:
        print(json.dumps(summary(), indent=2))


if __name__ == "__main__":
    main()
