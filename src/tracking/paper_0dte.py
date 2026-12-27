"""Paper-only 0DTE signal logger and post-close scorer using src/logic/intraday_engine.py.

Never opens positions, never pushes notifications, and never calls any AI/LLM.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.logic import intraday_engine
from src.tracking import alert_db
from src.utils.market_calendar import ET, is_trading_day, last_closed_session, session_close_hm, to_et

logger = logging.getLogger(__name__)

M5_LOOKBACK_DAYS = 25  # 22+ calendar days to cover warmup across weekends/holidays
M5_LOOKBACK_BARS = 2000
M1_LOOKBACK_BARS = 1500
DAILY_LOOKBACK_DAYS = 300
RECENT_ALERT_DAYS = 60
M1_RETRY_INTERVAL_S = 2.5
M1_RETRY_MAX_S = 10.0
SCAN_WORKERS = 5
SCAN_START_MIN = 9 * 60 + 31   # 09:31 ET
SCAN_END_MIN = 10 * 60 + 5     # 10:05 ET
SCORE_RETRY_S = 600
MAX_SCORE_LOOKBACK_DAYS = 45  # Schwab 1m retention is ~48 days; avoid endless retries past it
MIN_M5_BARS = 2 * intraday_engine.Z + 1
MIN_DAILY_BARS = 200
COLS = ["open", "high", "low", "close", "volume"]
ALLOWED_KINDS = ("EARLY", "PRE", "ENTRY")
_PINE_CALL_ENTRY_ACTIONS = ("ENTER_CALLS", "LONG", "BUY", "CALLS")

_cache_lock = threading.Lock()
_db_init_lock = threading.Lock()
_initialized_dbs: set[str] = set()
_daily_cache: Dict[Tuple[str, str], pd.DataFrame] = {}
_prior_5m_cache: Dict[Tuple[str, str], pd.DataFrame] = {}


def _now_et() -> datetime:
    return datetime.now(ET)


def _db_path(db_path: Optional[Path] = None) -> Path:
    return Path(db_path) if db_path is not None else alert_db.DB_PATH


@contextmanager
def _connect(db_path: Optional[Path] = None):
    path = _db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path.resolve())
    need_init = key not in _initialized_dbs or not path.exists()
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=30000;")
    if need_init:
        with _db_init_lock:
            if key not in _initialized_dbs or not path.exists():
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS paper_0dte (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        ticker TEXT NOT NULL,
                        date TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        signal_time TEXT,
                        logged_time TEXT NOT NULL,
                        entry REAL,
                        stop REAL,
                        t1 REAL,
                        t2 REAL,
                        risk REAL,
                        score REAL,
                        live_quote REAL,
                        replay_r REAL,
                        quote_r REAL,
                        scored_at TEXT,
                        UNIQUE(source, ticker, date, kind)
                    )
                    """
                )
                conn.commit()
                _initialized_dbs.add(key)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def prev_trading_day(d: date) -> date:
    """Most recent NYSE trading day strictly before `d`."""
    cur = d - timedelta(days=1)
    while not is_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def is_scan_due(now_et: datetime, last_minute: Optional[str] = None) -> bool:
    """True once per minute on trading days from 09:31 through 10:05 ET inclusive."""
    cur = to_et(now_et)
    if not is_trading_day(cur.date()):
        return False
    mins = cur.hour * 60 + cur.minute
    if not (SCAN_START_MIN <= mins <= SCAN_END_MIN):
        return False
    return last_minute != cur.strftime("%Y-%m-%d %H:%M")


def _finite_float(val: Any) -> Optional[float]:
    if val in (None, "", "NaN"):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _pick_float(d: Dict[str, Any], *keys: str) -> Optional[float]:
    for k in keys:
        if k in d:
            v = _finite_float(d.get(k))
            if v is not None:
                return v
    return None


def _parse_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def is_pine_early_alert(alert: Dict[str, Any]) -> bool:
    """True when an incoming Pine alert carries event='EARLY'."""
    ev = str(alert.get("event") or "").strip().upper()
    if not ev:
        payload = _parse_json_dict(alert.get("raw_payload") or alert.get("body"))
        ev = str(payload.get("event") or "").strip().upper()
    if not ev:
        ev = str(alert.get("action") or "").strip().upper()
    return ev == "EARLY"


def _parse_ts_et_opt(raw: Any) -> Optional[pd.Timestamp]:
    if raw is None or raw == "":
        return None
    try:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            num = float(raw)
            return pd.to_datetime(num, unit="ms" if num >= 1e11 else "s", utc=True).tz_convert(ET)
        s = str(raw).strip()
        if s.isdigit():
            num = float(s)
            return pd.to_datetime(num, unit="ms" if num >= 1e11 else "s", utc=True).tz_convert(ET)
        ts = pd.Timestamp(s.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            return ts.tz_localize(ET)
        return ts.tz_convert(ET)
    except Exception:
        return None


def _parse_ts_et(raw: Any, fallback: datetime) -> pd.Timestamp:
    parsed = _parse_ts_et_opt(raw)
    return parsed if parsed is not None else pd.Timestamp(to_et(fallback))


def _live_quote(ticker: str) -> Optional[float]:
    try:
        from src.clients.price_client import get_current_price

        px = get_current_price(ticker, context="execution")
        f = _finite_float(px)
        return f if f and f > 0 else None
    except Exception as e:
        logger.debug("[paper_0dte] live quote failed for %s: %s", ticker, e)
        return None


def candles_to_et_df(
    candles: Iterable[Dict[str, Any]],
    *,
    drop_forming_1m_now: Optional[datetime] = None,
) -> pd.DataFrame:
    """Convert Schwab candle dicts to RTH-only America/New_York DataFrame indexed by bar open time."""
    rows = []
    for c in candles or []:
        ts_ms = c.get("datetime")
        if ts_ms is None:
            continue
        o, h, l, cl = _finite_float(c.get("open")), _finite_float(c.get("high")), _finite_float(c.get("low")), _finite_float(c.get("close"))
        v = _finite_float(c.get("volume"))
        if None in (o, h, l, cl):
            continue
        rows.append((int(ts_ms), o, h, l, cl, 0.0 if v is None else v))
    if not rows:
        return pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([], tz=ET))
    idx = pd.to_datetime([r[0] for r in rows], unit="ms", utc=True).tz_convert(ET)
    df = pd.DataFrame([r[1:] for r in rows], index=idx, columns=COLS)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # Keep regular session only: 09:30 up to session close (16:00 normal, 13:00 early close)
    mins = df.index.hour * 60 + df.index.minute
    close_mins = pd.Series(
        [session_close_hm(d)[0] * 60 + session_close_hm(d)[1] for d in df.index.date],
        index=df.index,
    )
    df = df[(mins >= 570) & (mins < close_mins)]
    if drop_forming_1m_now is not None and not df.empty:
        cur_min = pd.Timestamp(to_et(drop_forming_1m_now)).floor("min")
        df = df[df.index < cur_min]
    return df


def daily_to_df(rows: Iterable[Dict[str, Any]], *, before_date: date) -> pd.DataFrame:
    """Convert daily bar dicts to tz-naive midnight DatetimeIndex DataFrame, dropping `before_date` and later."""
    parsed = []
    for r in rows or []:
        ds = str(r.get("date") or "")[:10]
        if not ds:
            continue
        o, h, l, cl = _finite_float(r.get("open")), _finite_float(r.get("high")), _finite_float(r.get("low")), _finite_float(r.get("close"))
        v = _finite_float(r.get("volume"))
        if None in (o, h, l, cl):
            continue
        parsed.append((ds, o, h, l, cl, 0.0 if v is None else v))
    if not parsed:
        return pd.DataFrame(columns=COLS, index=pd.DatetimeIndex([]))
    idx = pd.to_datetime([r[0] for r in parsed])
    df = pd.DataFrame([r[1:] for r in parsed], index=idx, columns=COLS)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[df.index.date < before_date]


def rebuild_today_5m_from_1m(bars5: pd.DataFrame, bars1_today: pd.DataFrame, today: date) -> pd.DataFrame:
    """Drop any existing bars for `today` from `bars5` and rebuild today's 5m bars from completed 1m bars."""
    prior = bars5[bars5.index.date < today]
    rebuilt = bars1_today.groupby(bars1_today.index.floor("5min")).agg(intraday_engine.AGG)
    out = pd.concat([prior, rebuilt])
    return out[~out.index.duplicated(keep="last")].sort_index()


def has_paper_row(source: str, ticker: str, day: str, kind: str, db_path: Optional[Path] = None) -> bool:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM paper_0dte WHERE source = ? AND ticker = ? AND date = ? AND kind = ?",
            (source, ticker.upper(), day, kind.upper()),
        ).fetchone()
        return row is not None


def insert_paper_row(row: Dict[str, Any], db_path: Optional[Path] = None) -> bool:
    """Insert one paper_0dte row keeping the first per (source, ticker, date, kind)."""
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO paper_0dte (
                source, ticker, date, kind, signal_time, logged_time,
                entry, stop, t1, t2, risk, score, live_quote
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(row["source"]).lower(),
                str(row["ticker"]).strip().upper(),
                str(row["date"])[:10],
                str(row["kind"]).strip().upper(),
                row.get("signal_time"),
                row["logged_time"],
                _finite_float(row.get("entry")),
                _finite_float(row.get("stop")),
                _finite_float(row.get("t1")),
                _finite_float(row.get("t2")),
                _finite_float(row.get("risk")),
                _finite_float(row.get("score")),
                _finite_float(row.get("live_quote")),
            ),
        )
        conn.commit()
        return cur.rowcount > 0


def record_pine_early(
    alert: Dict[str, Any],
    *,
    now_et: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Store a Pine EARLY alert in paper_0dte (source='pine', kind='EARLY') and nothing else."""
    cur = to_et(now_et) if now_et is not None else _now_et()
    payload = _parse_json_dict(alert.get("raw_payload") or alert.get("body"))
    # Avoid letting None/"" defaults on the alert dict (e.g. alert_parser score="" or SQLite market_price=None) clobber payload values.
    merged = {**payload, **{k: v for k, v in alert.items() if v is not None and v != ""}}
    ticker = str(merged.get("symbol") or merged.get("ticker") or "").strip().upper()
    if not ticker:
        logger.warning("[paper_0dte] Skipping Pine EARLY with missing ticker")
        return False
    sig_ts = _parse_ts_et(merged.get("time") or merged.get("signal_time") or merged.get("timestamp"), cur)
    day = sig_ts.date().isoformat()
    if has_paper_row("pine", ticker, day, "EARLY", db_path=db_path):
        return False
    entry = _pick_float(merged, "entry", "entry_px", "price", "alert_price")
    stop = _pick_float(merged, "stop", "entry_stop")
    t1 = _pick_float(merged, "t1", "entry_t1", "target_1", "target")
    t2 = _pick_float(merged, "t2", "entry_t2", "target_2")
    risk = _pick_float(merged, "risk")
    if risk is None and entry is not None and stop is not None and entry > stop:
        risk = round(entry - stop, 6)
    score = _pick_float(merged, "score", "entry_score")
    live_q = _pick_float(merged, "market_price")
    if not (live_q and live_q > 0):
        live_q = _live_quote(ticker)
    logged_dt = to_et(now_et) if now_et is not None else _now_et()
    return insert_paper_row(
        {
            "source": "pine",
            "ticker": ticker,
            "date": day,
            "kind": "EARLY",
            "signal_time": sig_ts.isoformat(),
            "logged_time": logged_dt.isoformat(),
            "entry": entry,
            "stop": stop,
            "t1": t1,
            "t2": t2,
            "risk": risk,
            "score": score,
            "live_quote": live_q,
        },
        db_path=db_path,
    )


def get_recent_intraday_tickers(
    days: int = RECENT_ALERT_DAYS,
    *,
    now_et: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> List[str]:
    """Distinct tickers that sent Intraday alerts in the last `days` calendar days."""
    cutoff = (to_et(now_et).date() - timedelta(days=days)).isoformat()
    path = _db_path(db_path)
    if not path.exists():
        return []
    with _connect(path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT UPPER(TRIM(symbol)) AS sym
            FROM alerts
            WHERE strategy = 'Intraday'
              AND date >= ?
              AND symbol IS NOT NULL
              AND TRIM(symbol) != ''
            ORDER BY sym
            """,
            (cutoff,),
        ).fetchall()
    return [r["sym"] for r in rows]


def _fetch_daily_cached(ticker: str, today: date, prev_day: date) -> pd.DataFrame:
    day_key = today.isoformat()
    key = (ticker, day_key)
    with _cache_lock:
        hit = _daily_cache.get(key)
    if hit is not None:
        return hit
    from src.tracking.candle_service import _schwab_daily_candles

    daily = daily_to_df(_schwab_daily_candles(ticker, DAILY_LOOKBACK_DAYS), before_date=today)
    if len(daily) >= MIN_DAILY_BARS and daily.index[-1].date() >= prev_day:
        with _cache_lock:
            for old_key in [k for k in _daily_cache if k[1] != day_key]:
                _daily_cache.pop(old_key, None)
            _daily_cache[key] = daily
    return daily


def _fetch_prior_5m_cached(ticker: str, today: date, prev_day: date) -> pd.DataFrame:
    day_key = today.isoformat()
    key = (ticker, day_key)
    with _cache_lock:
        hit = _prior_5m_cache.get(key)
    if hit is not None:
        return hit
    raw_5m = _schwab_intraday(ticker, 5, M5_LOOKBACK_BARS, M5_LOOKBACK_DAYS)
    bars5_all = candles_to_et_df(raw_5m)
    prior_5m = bars5_all[bars5_all.index.date < today]
    if len(prior_5m) >= MIN_M5_BARS and prior_5m.index[-1].date() >= prev_day:
        with _cache_lock:
            for old_key in [k for k in _prior_5m_cache if k[1] != day_key]:
                _prior_5m_cache.pop(old_key, None)
            _prior_5m_cache[key] = prior_5m
    return prior_5m


def _schwab_intraday(sym: str, frequency: int, lookback_bars: int, lookback_days: int) -> List[Dict[str, Any]]:
    from src.clients.schwab_client import get_intraday_candles

    return get_intraday_candles(
        sym,
        frequency=frequency,
        lookback_bars=lookback_bars,
        lookback_days=lookback_days,
        need_extended_hours_data=False,
        allow_yf_fallback=False,
        timeout=12.0,
    )


def _fetch_1m_today_with_retry(sym: str, cur: datetime, today: date) -> pd.DataFrame:
    """Fetch today's completed 1m bars; if the newest completed minute is missing, retry every 2-3s up to 20s."""
    expected_1m = pd.Timestamp(cur).floor("min") - pd.Timedelta(minutes=1)
    deadline = time.monotonic() + M1_RETRY_MAX_S
    bars1_today = candles_to_et_df(_schwab_intraday(sym, 1, M1_LOOKBACK_BARS, 2), drop_forming_1m_now=cur)
    bars1_today = bars1_today[bars1_today.index.date == today]
    while expected_1m not in bars1_today.index:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(M1_RETRY_INTERVAL_S, remaining))
        bars1_today = candles_to_et_df(_schwab_intraday(sym, 1, M1_LOOKBACK_BARS, 2), drop_forming_1m_now=cur)
        bars1_today = bars1_today[bars1_today.index.date == today]
    return bars1_today


def scan_ticker(
    ticker: str,
    now_et: datetime,
    *,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run intraday_engine.signals() for one ticker and log first EARLY/PRE/ENTRY today (paper-only)."""
    sym = ticker.strip().upper()
    cur = to_et(now_et)
    today = cur.date()
    prev_day = prev_trading_day(today)
    now_ts = pd.Timestamp(cur)
    expected_1m = now_ts.floor("min") - pd.Timedelta(minutes=1)

    prior_5m = _fetch_prior_5m_cached(sym, today, prev_day)
    if len(prior_5m) < MIN_M5_BARS or prior_5m.index[-1].date() < prev_day:
        logger.warning("[paper_0dte] Skip %s: 5m data missing or stale (bars=%d)", sym, len(prior_5m))
        return {"ticker": sym, "logged": [], "skipped": "stale_or_missing_5m"}

    daily = _fetch_daily_cached(sym, today, prev_day)
    if len(daily) < MIN_DAILY_BARS or daily.index[-1].date() < prev_day:
        logger.warning("[paper_0dte] Skip %s: daily data missing or stale (bars=%d)", sym, len(daily))
        return {"ticker": sym, "logged": [], "skipped": "stale_or_missing_daily"}

    bars1_today = _fetch_1m_today_with_retry(sym, cur, today)
    if bars1_today.empty:
        logger.warning("[paper_0dte] Skip %s: today's completed 1m bars missing", sym)
        return {"ticker": sym, "logged": [], "skipped": "missing_1m"}
    if expected_1m not in bars1_today.index:
        late_min = (expected_1m - bars1_today.index[-1]).total_seconds() / 60.0
        logger.debug(
            "[paper_0dte] %s: newest completed 1m bar %s missing (last=%s, late=%.0fm); continuing with available bars",
            sym, expected_1m.strftime("%H:%M"), bars1_today.index[-1].strftime("%H:%M"), late_min,
        )

    bars5 = rebuild_today_5m_from_1m(prior_5m, bars1_today, today)
    sigs = intraday_engine.signals(bars5, daily, bars1_today)

    today_str = today.isoformat()
    logged: List[str] = []
    seen_kind: set[str] = set()
    for sig in sigs:
        kind = str(sig.get("kind") or "").upper()
        if kind not in ALLOWED_KINDS or kind in seen_kind:
            continue
        sig_ts = _parse_ts_et(sig.get("time"), cur)
        if sig_ts.date() != today or sig_ts > now_ts:
            continue
        # Only accept if today's 1m bars include the minute ending at signal_time (signal_time - 1 min).
        if (sig_ts - pd.Timedelta(minutes=1)) not in bars1_today.index:
            logger.debug(
                "[paper_0dte] Reject %s %s %s: missing 1m bar %s",
                sym, kind, sig_ts.strftime("%H:%M"), (sig_ts - pd.Timedelta(minutes=1)).strftime("%H:%M"),
            )
            continue
        seen_kind.add(kind)
        if has_paper_row("python", sym, today_str, kind, db_path=db_path):
            continue
        live_q = _live_quote(sym)
        logged_dt = _now_et()
        inserted = insert_paper_row(
            {
                "source": "python",
                "ticker": sym,
                "date": today_str,
                "kind": kind,
                "signal_time": sig_ts.isoformat(),
                "logged_time": logged_dt.isoformat(timespec="seconds"),
                "entry": sig.get("entry"),
                "stop": sig.get("stop"),
                "t1": sig.get("t1"),
                "t2": sig.get("t2"),
                "risk": sig.get("risk"),
                "score": sig.get("score"),
                "live_quote": live_q,
            },
            db_path=db_path,
        )
        if inserted:
            logged.append(kind)
            logger.info("[paper_0dte] Logged python %s %s @ %s (sig %s, logged %s)", sym, kind, sig.get("entry"), sig_ts.strftime("%H:%M"), logged_dt.strftime("%H:%M:%S"))
    return {"ticker": sym, "logged": logged, "skipped": None}


def run_paper_0dte_scan(
    now_et: Optional[datetime] = None,
    *,
    tickers: Optional[List[str]] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Scan all eligible tickers once in parallel (paper-only; skips non-trading days)."""
    cur = to_et(now_et)
    if not is_trading_day(cur.date()):
        return {"ts": cur.isoformat(timespec="seconds"), "skipped": "non_trading_day", "logged": 0, "duration_s": 0.0}
    syms = tickers if tickers is not None else get_recent_intraday_tickers(now_et=cur, db_path=db_path)
    t0 = time.monotonic()
    skipped = logged_count = 0
    if syms:
        with ThreadPoolExecutor(max_workers=min(SCAN_WORKERS, len(syms))) as pool:
            futures = {pool.submit(scan_ticker, sym, cur, db_path=db_path): sym for sym in syms}
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    r = fut.result()
                    logged_count += len(r["logged"])
                    if r["skipped"]:
                        skipped += 1
                except Exception as e:
                    skipped += 1
                    logger.warning("[paper_0dte] Scan error for %s: %s", sym, e)
    duration_s = round(time.monotonic() - t0, 2)
    logger.info(
        "[paper_0dte] Scan complete in %.2fs (tickers=%d, logged=%d, skipped=%d)",
        duration_s, len(syms), logged_count, skipped,
    )
    return {
        "ts": cur.isoformat(timespec="seconds"),
        "tickers": len(syms),
        "logged": logged_count,
        "skipped": skipped,
        "duration_s": duration_s,
    }


def has_unscored_rows(cutoff_date: str, db_path: Optional[Path] = None) -> bool:
    path = _db_path(db_path)
    if not path.exists():
        return False
    min_date = (date.fromisoformat(cutoff_date) - timedelta(days=MAX_SCORE_LOOKBACK_DAYS)).isoformat()
    with _connect(path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM paper_0dte
            WHERE date <= ?
              AND date >= ?
              AND entry > 0 AND stop IS NOT NULL AND t1 IS NOT NULL AND risk > 0
              AND scored_at IS NULL
            LIMIT 1
            """,
            (cutoff_date, min_date),
        ).fetchone()
        return row is not None


def is_score_due(now_et: datetime, last_ts: Optional[float] = None, db_path: Optional[Path] = None) -> bool:
    """True when at least one closed session (holiday- and half-day-aware) has unscored rows."""
    cur = to_et(now_et)
    if last_ts and (cur.timestamp() - float(last_ts)) < SCORE_RETRY_S:
        return False
    cutoff = last_closed_session(cur, close_pad_min=10).isoformat()
    return has_unscored_rows(cutoff, db_path=db_path)


def build_replay_bars(
    sig_time_et: pd.Timestamp,
    bars5_day: pd.DataFrame,
    bars1_day: Optional[pd.DataFrame] = None,
) -> Optional[pd.DataFrame]:
    """Session 5m bars starting at `sig_time_et` (first partial bar built from 1m if mid-bar)."""
    if bars5_day is None or bars5_day.empty:
        return None
    if sig_time_et.minute % 5 == 0 and sig_time_et.second == 0:
        out = bars5_day[bars5_day.index >= sig_time_et]
        return out if not out.empty else None
    bucket_start = sig_time_et.floor("5min")
    bucket_end = bucket_start + pd.Timedelta(minutes=5)
    if bars1_day is None or bars1_day.empty:
        return None
    m1_slice = bars1_day[(bars1_day.index >= sig_time_et) & (bars1_day.index < bucket_end)]
    if m1_slice.empty:
        return None
    first_bar = m1_slice.groupby(m1_slice.index.floor("5min")).agg(intraday_engine.AGG)
    rest = bars5_day[bars5_day.index >= bucket_end]
    out = pd.concat([first_bar, rest])
    return out[~out.index.duplicated(keep="last")].sort_index()


def score_pending_rows(
    now_et: Optional[datetime] = None,
    *,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Score closed-session paper_0dte rows with intraday_engine.replay() from signal entry and logged quote."""
    cur = to_et(now_et)
    cutoff = last_closed_session(cur, close_pad_min=10).isoformat()
    min_date = (date.fromisoformat(cutoff) - timedelta(days=MAX_SCORE_LOOKBACK_DAYS)).isoformat()
    with _connect(db_path) as conn:
        pending = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM paper_0dte
                WHERE date <= ?
                  AND date >= ?
                  AND scored_at IS NULL
                ORDER BY date ASC, ticker ASC, id ASC
                """,
                (cutoff, min_date),
            ).fetchall()
        ]
    if not pending:
        return {"scored": 0, "skipped": 0}

    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in pending:
        grouped.setdefault((row["date"], row["ticker"]), []).append(row)

    scored = skipped = 0
    scored_at = cur.isoformat(timespec="seconds")
    for (day_str, sym), rows in grouped.items():
        day_d = date.fromisoformat(day_str)
        lookback_days = max(2, (cur.date() - day_d).days + 2)
        m5_bars_n = min(10000, max(M5_LOOKBACK_BARS, lookback_days * 250))
        raw_5m = _schwab_intraday(sym, 5, m5_bars_n, lookback_days)
        bars5_all = candles_to_et_df(raw_5m)
        bars5_day = bars5_all[bars5_all.index.date == day_d]
        needs_1m = any(
            (t := _parse_ts_et(r.get("signal_time"), cur)).minute % 5 != 0
            or t.second != 0
            or (
                (lq := _finite_float(r.get("live_quote"))) is not None and lq > 0
                and _parse_ts_et(r.get("logged_time"), cur).ceil("min").minute % 5 != 0
            )
            for r in rows
        )
        bars1_day = None
        if needs_1m:
            m1_bars_n = min(20000, max(M1_LOOKBACK_BARS, lookback_days * 1000))
            raw_1m = _schwab_intraday(sym, 1, m1_bars_n, lookback_days)
            bars1_all = candles_to_et_df(raw_1m)
            bars1_day = bars1_all[bars1_all.index.date == day_d]

        updates = []
        for r in rows:
            entry, stop, t1, t2, risk = r.get("entry"), r.get("stop"), r.get("t1"), r.get("t2"), r.get("risk")
            if None in (entry, stop, t1, risk) or entry <= 0 or risk <= 0:
                logger.warning("[paper_0dte] Skip scoring id=%s (%s %s %s): incomplete levels", r["id"], sym, day_str, r["kind"])
                skipped += 1
                continue
            sig_ts = _parse_ts_et(r.get("signal_time"), cur)
            replay_bars = build_replay_bars(sig_ts, bars5_day, bars1_day)
            if replay_bars is None or replay_bars.empty:
                logger.warning("[paper_0dte] Skip scoring id=%s (%s %s %s): bars unavailable", r["id"], sym, day_str, r["kind"])
                skipped += 1
                continue
            t2_f = _finite_float(t2)
            sig = {
                "entry": float(entry),
                "stop": float(stop),
                "t1": float(t1),
                "t2": t2_f if t2_f is not None else float("inf"),
                "risk": float(risk),
            }
            replay_r = _finite_float(intraday_engine.replay(sig, replay_bars))
            quote_r = None
            live_q = _finite_float(r.get("live_quote"))
            if live_q and live_q > 0:
                quote_start = _parse_ts_et(r.get("logged_time"), cur).ceil("min")
                quote_bars = build_replay_bars(quote_start, bars5_day, bars1_day)
                if quote_bars is not None and not quote_bars.empty:
                    quote_risk = max(live_q - float(stop), 0.3 * float(risk))
                    quote_r = _finite_float(intraday_engine.replay({**sig, "entry": live_q, "risk": quote_risk}, quote_bars))
                else:
                    logger.warning("[paper_0dte] No quote replay bars for id=%s (%s %s %s) at %s", r["id"], sym, day_str, r["kind"], quote_start)
            if replay_r is None:
                logger.warning("[paper_0dte] Skip scoring id=%s (%s %s %s): non-finite replay R", r["id"], sym, day_str, r["kind"])
                skipped += 1
                continue
            updates.append((replay_r, quote_r, scored_at, r["id"]))
            scored += 1
        if updates:
            with _connect(db_path) as conn:
                conn.executemany(
                    "UPDATE paper_0dte SET replay_r = ?, quote_r = ?, scored_at = ? WHERE id = ?",
                    updates,
                )
                conn.commit()
    return {"scored": scored, "skipped": skipped}


def get_paper_summary(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Count, win rate and average R by (source, kind), plus Python vs Pine ENTRY matches per day."""
    path = _db_path(db_path)
    if not path.exists():
        return {"total_rows": 0, "by_source_kind": [], "matches_by_day": []}
    with _connect(path) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM paper_0dte ORDER BY date DESC, ticker ASC").fetchall()]
        if not rows:
            return {"total_rows": 0, "by_source_kind": [], "matches_by_day": []}

        grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        py_by_day: Dict[str, set[str]] = {}
        for r in rows:
            grouped.setdefault((r["source"], r["kind"]), []).append(r)
            if r["source"] == "python" and r["kind"] == "ENTRY":
                py_by_day.setdefault(r["date"], set()).add(r["ticker"])

        def _stats(vals: List[float]) -> Tuple[int, Optional[float], Optional[float]]:
            if not vals:
                return 0, None, None
            n = len(vals)
            wr = round(sum(1 for v in vals if v > 0) / n * 100.0, 1)
            avg = round(sum(vals) / n, 3)
            return n, wr, avg

        def _lag_seconds(sig_raw: Any, log_raw: Any) -> Optional[float]:
            st = _parse_ts_et_opt(sig_raw)
            lt = _parse_ts_et_opt(log_raw)
            if st is None or lt is None:
                return None
            val = (lt - st).total_seconds()
            return val if math.isfinite(val) else None

        by_source_kind = []
        for (src, kind), items in sorted(grouped.items()):
            r_vals = [float(x["replay_r"]) for x in items if x.get("replay_r") is not None]
            q_vals = [float(x["quote_r"]) for x in items if x.get("quote_r") is not None]
            lags = [v for x in items if (v := _lag_seconds(x.get("signal_time"), x.get("logged_time"))) is not None]
            rn, rwr, ravg = _stats(r_vals)
            qn, qwr, qavg = _stats(q_vals)
            by_source_kind.append(
                {
                    "source": src,
                    "kind": kind,
                    "count": len(items),
                    "scored_count": rn,
                    "win_rate": rwr,
                    "avg_r": ravg,
                    "quote_scored_count": qn,
                    "quote_win_rate": qwr,
                    "quote_avg_r": qavg,
                    "median_lag_s": round(float(np.percentile(lags, 50)), 1) if lags else None,
                    "p90_lag_s": round(float(np.percentile(lags, 90)), 1) if lags else None,
                }
            )

        min_date = min(r["date"] for r in rows)
        pine_by_day: Dict[str, set[str]] = {}
        has_alerts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alerts'"
        ).fetchone()
        if has_alerts:
            placeholders = ",".join("?" for _ in _PINE_CALL_ENTRY_ACTIONS)
            for ar in conn.execute(
                f"""
                SELECT DISTINCT date, UPPER(TRIM(symbol)) AS sym
                FROM alerts
                WHERE strategy = 'Intraday'
                  AND UPPER(COALESCE(event, '')) = 'ENTRY'
                  AND UPPER(COALESCE(action, '')) IN ({placeholders})
                  AND date >= ?
                  AND symbol IS NOT NULL
                  AND TRIM(symbol) != ''
                """,
                (*_PINE_CALL_ENTRY_ACTIONS, min_date),
            ).fetchall():
                pine_by_day.setdefault(ar["date"], set()).add(ar["sym"])

        all_days = sorted(set(py_by_day) | set(pine_by_day), reverse=True)
        matches_by_day = []
        for d in all_days:
            py_set = py_by_day.get(d, set())
            pine_set = pine_by_day.get(d, set())
            matched = sorted(py_set & pine_set)
            matches_by_day.append(
                {
                    "date": d,
                    "python_count": len(py_set),
                    "pine_count": len(pine_set),
                    "matched_count": len(matched),
                    "matched_tickers": matched,
                    "python_only_tickers": sorted(py_set - pine_set),
                    "pine_only_tickers": sorted(pine_set - py_set),
                }
            )

        return {"total_rows": len(rows), "by_source_kind": by_source_kind, "matches_by_day": matches_by_day}
