"""Per-setup scoreboard for TradingView email alerts (long side only).

Each real Daily LONG email is replayed with the frozen honest-replay contract
(data-windows/scripts/honest_entry_replay._walk_trade): first-occurrence only, next-open entry, gap skips,
21 bars, 5bps per side, planned risk = signal close - stop. Email alerts carry no Data Window levels, so the
geometry is the screener proxy those emails already quote: stop = 10-bar low, target = 60-bar high. R is
reported raw and relative to the same-day mean R of the same geometry over every symbol the alert DB has seen.
UNMEASURED until n >= 200.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import sqlite3
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src import config

logger = logging.getLogger(__name__)

LONG_SETUPS = (
    "A+ Trend Long", "Early Action Long", "Coiled VCP", "Bullish Squeeze Release",
    "Early Ignition", "Research Reversal (Any Stage)",
)
MIN_N = 200
STOP_LOOKBACK = 10
TARGET_LOOKBACK = 60
CACHE_TTL_S = 6 * 3600
RETRY_S = 600

_lock = threading.Lock()
_running = False
_last_try = 0.0
_error: Optional[str] = None


def _tracking_dir() -> Path:
    d = config.tracking_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


class _BuiltinReplay:
    """Self-contained honest 21-bar next-open replay when external honest_entry_replay.py is absent."""
    HORIZON = 21
    MIN_PRICE = 5.0
    FEE = 0.0005  # 5 bps per side

    @staticmethod
    def _walk_trade(o, h, l, c, stop, tgt, i: int, min_price: float = 5.0):
        import math
        n = len(o)
        if i + 1 >= n:
            return None, "pending", 0
        sig_c, st, tg = float(c[i]), float(stop[i]), float(tgt[i])
        if any(math.isnan(x) for x in (sig_c, st, tg)) or sig_c < min_price:
            return None, "invalid", 0
        risk = sig_c - st
        if risk <= 0 or tg <= sig_c:
            return None, "invalid", 0
        entry = float(o[i + 1])
        if math.isnan(entry) or entry <= st or entry >= tg:
            return None, "gap", 0
        end = min(n, i + 1 + _BuiltinReplay.HORIZON)
        exit_px = float(c[end - 1])
        bars = end - (i + 1)
        for j in range(i + 1, end):
            if l[j] <= st:
                exit_px = st if j == i + 1 else min(float(o[j]), st)
                bars = j - i
                break
            if h[j] >= tg:
                exit_px = tg if j == i + 1 else max(float(o[j]), tg)
                bars = j - i
                break
        fee = _BuiltinReplay.FEE
        return float((exit_px * (1.0 - fee) - entry * (1.0 + fee)) / risk), None, bars


def _replay():
    here = Path(config.BASE_DIR).resolve()
    cands = [os.environ.get("HONEST_REPLAY_DIR", "")] + [str(p / "data-windows" / "scripts") for p in (here, *here.parents)]
    for c in cands:
        if c and (Path(c) / "honest_entry_replay.py").exists():
            if c not in sys.path:
                sys.path.insert(0, c)
            import honest_entry_replay
            return honest_entry_replay
    return _BuiltinReplay


def _connect_ro(path: Path) -> sqlite3.Connection:
    # Network/SMB mounts under /Volumes hang in kernel fcntl() on ?mode=ro; ?immutable=1 skips locking.
    if sys.platform == "darwin" and str(path.resolve()).startswith("/Volumes/"):
        return sqlite3.connect(f"file:{path}?immutable=1", uri=True, timeout=1)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except sqlite3.OperationalError:
        return sqlite3.connect(f"file:{path}?immutable=1", uri=True, timeout=1)


def load_alerts(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Real Daily LONG emails as {(setup, symbol): sorted dates}, plus every symbol the table has seen."""
    path = db_path or config.alerts_db_path()
    if not path.exists():
        return {"events": {}, "universe": []}
    placeholders = ",".join("?" for _ in LONG_SETUPS)
    conn = _connect_ro(path)
    try:
        rows = conn.execute(
            f"SELECT setup, symbol, date, strategy, message_id, "
            f"CASE WHEN strategy = 'Daily' AND setup IN ({placeholders}) THEN raw_payload END "
            f"FROM alerts",
            LONG_SETUPS,
        ).fetchall()
    finally:
        conn.close()
    universe: set = set()
    events: Dict[tuple, set] = {}
    for setup, sym, date, strategy, msg_id, payload in rows:
        if not sym:
            continue
        sym_u = sym.upper()
        universe.add(sym_u)
        if strategy != "Daily" or setup not in LONG_SETUPS or not date or str(msg_id or "").startswith("synth-"):
            continue
        try:
            if json.loads(payload).get("side") != "LONG":
                continue
        except (TypeError, ValueError):
            continue
        events.setdefault((setup, sym_u), set()).add(str(date)[:10])
    return {"events": {k: sorted(v) for k, v in events.items()}, "universe": sorted(universe)}


def _fetch_bars_http(symbols: List[str], start: str, last_closed: str) -> Dict[str, Any]:
    """Pure-stdlib concurrent Yahoo Chart REST fallback when yfinance is unavailable."""
    import concurrent.futures
    import urllib.request
    from datetime import timezone
    import pandas as pd

    p1 = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp())
    p2 = int((datetime.fromisoformat(last_closed).replace(tzinfo=timezone.utc) + timedelta(days=2)).timestamp())

    def _one(sym: str):
        ys = sym.replace(".", "-").replace("/", "-")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?period1={p1}&period2={p2}&interval=1d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
            res = data["chart"]["result"][0]
            ts = res.get("timestamp") or []
            q = (res.get("indicators", {}).get("quote") or [{}])[0]
            rows = []
            for t, o, h, l, c in zip(ts, q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", [])):
                if None in (o, h, l, c):
                    continue
                dt = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")
                if dt <= last_closed:
                    rows.append((float(o), float(h), float(l), float(c), dt))
            if rows:
                return sym, pd.DataFrame(rows, columns=["open", "high", "low", "close", "date"])
        except Exception:
            pass
        return sym, None

    out: Dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
        for sym, df in ex.map(_one, symbols):
            if df is not None:
                out[sym] = df
    return out


def _unpickle_compat(raw: bytes) -> Any:
    """Load pickle safely even if DataFrames were written by pandas 3 (StringDtype) and read on pandas 2."""
    try:
        return pickle.loads(raw)
    except Exception:
        import io
        import pandas as pd
        from pandas._libs.internals import _unpickle_block
        from pandas.core.indexes.base import _new_Index as _orig_new_index

        class _Wrap:
            def __setstate__(self, st):
                self.arr = st[1] if isinstance(st, tuple) else st

        class _Compat(pickle.Unpickler):
            def find_class(self, module, name):
                if name == "StringDtype":
                    return lambda *args, **kw: None
                if name == "__pyx_unpickle_NDArrayBacked":
                    return lambda cls, chk, st: _Wrap()
                if name == "_unpickle_block":
                    def _ub(vals, plc, ndim):
                        if isinstance(vals, _Wrap):
                            vals = vals.arr.reshape(1, -1) if ndim == 2 and vals.arr.ndim == 1 else vals.arr
                        return _unpickle_block(vals, plc, ndim)
                    return _ub
                if name == "_new_Index":
                    return lambda cls, d: _orig_new_index(cls, {**d, "data": d["data"].arr} if isinstance(d.get("data"), _Wrap) else d)
                return super().find_class(module, name)

        return _Compat(io.BytesIO(raw)).load()


def fetch_bars(symbols: List[str], start: str) -> Dict[str, Any]:
    """Bounded batch download of daily OHLC, cached per closed session with negative-lookup memo (`requested`)."""
    import pandas as pd
    from src.tracking.execution_validator import _get_last_closed_session_date

    last_closed = _get_last_closed_session_date()
    cache_v2 = _tracking_dir() / "alert_bars_v2.pkl"
    cache_v1 = _tracking_dir() / "alert_bars_cache.pkl"
    bars: Dict[str, Any] = {}
    attempted: set = set()

    for cp in (cache_v2, cache_v1):
        if cp.exists():
            try:
                c = _unpickle_compat(cp.read_bytes())
                if c["last_closed"] == last_closed and c["start"] <= start:
                    bars = {k: (v if hasattr(v, "sort_values") else pd.DataFrame(v)) for k, v in c["bars"].items()}
                    attempted = set(c.get("requested") or c["bars"])
                    break
            except Exception:
                pass

    to_fetch = sorted(set(symbols) - attempted)
    if not to_fetch and bars:
        return bars

    target_syms = to_fetch if bars else list(symbols)
    fetched: Dict[str, Any] = {}
    try:
        import yfinance as yf
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        raw = yf.download(target_syms, start=start, end=(datetime.fromisoformat(last_closed) + timedelta(days=1)).strftime("%Y-%m-%d"),
                          group_by="ticker", auto_adjust=False, progress=False, threads=True, timeout=60)
        for s in target_syms:
            try:
                d = (raw[s] if len(target_syms) > 1 else raw).dropna(subset=["Open", "High", "Low", "Close"])
            except Exception:
                continue
            if len(d):
                d = d.rename(columns=str.lower)[["open", "high", "low", "close"]].copy()
                d["date"] = [str(i)[:10] for i in d.index]
                fetched[s] = d.reset_index(drop=True)
    except ImportError:
        fetched = _fetch_bars_http(target_syms, start, last_closed)

    bars.update(fetched)
    serializable = {
        s: {col: [str(x)[:10] if col == "date" else float(x) for x in d[col].tolist()] for col in ("open", "high", "low", "close", "date")}
        for s, d in bars.items()
    }
    tmp = cache_v2.with_suffix(".pkl.tmp")
    tmp.write_bytes(pickle.dumps({
        "last_closed": last_closed,
        "start": start,
        "requested": sorted(attempted | set(symbols)),
        "bars": serializable,
    }))
    tmp.replace(cache_v2)
    return bars


def _geometry(d):
    return d["low"].rolling(STOP_LOOKBACK).min().to_numpy(), d["high"].rolling(TARGET_LOOKBACK).max().to_numpy()


def score(alerts: Dict[str, Any], bars: Dict[str, Any]) -> List[Dict[str, Any]]:
    import numpy as np

    rp = _replay()
    geo, pos = {}, {}
    for s, d in bars.items():
        d = d.sort_values("date").reset_index(drop=True)
        geo[s] = (*(d[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close")), *_geometry(d), len(d))
        pos[s] = {dt: i for i, dt in enumerate(d["date"])}

    def walk(s, i):
        o, h, l, c, stop, tgt, n = geo[s]
        if i >= n - rp.HORIZON - 1:
            return None, "PENDING"
        r, skip, _ = rp._walk_trade(o, h, l, c, stop, tgt, i, min_price=rp.MIN_PRICE)
        return (None, "SKIPPED") if skip else (r, "SCORED")

    out: List[Dict[str, Any]] = []
    for (setup, sym), dates in alerts["events"].items():
        if sym not in geo:
            continue
        prev_i = None
        for dt in dates:
            i = pos[sym].get(dt)
            if i is None:
                continue
            first = prev_i is None or i - prev_i > 1
            prev_i = i
            if first:
                r, status = walk(sym, i)
                out.append({"setup": setup, "tk": sym, "date": dt, "i": i, "R": r, "status": status})

    need = {r["date"] for r in out if r["status"] == "SCORED"}
    acc: Dict[str, List[float]] = {}
    for s in geo:
        for dt in need:
            i = pos[s].get(dt)
            if i is not None:
                r, st = walk(s, i)
                if st == "SCORED":
                    acc.setdefault(dt, []).append(r)
    tape = {d: float(np.mean(v)) for d, v in acc.items()}
    for r in out:
        r["R_rel"] = r["R"] - tape[r["date"]] if r["status"] == "SCORED" and r["date"] in tape else None
    return out


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for setup in LONG_SETUPS:
        mine = [r for r in rows if r["setup"] == setup]
        done = [r for r in mine if r["status"] == "SCORED"]
        rel = [r["R_rel"] for r in done if r["R_rel"] is not None]
        n = len(done)
        per: Dict[str, List[float]] = {}
        for r in done:
            if r["R_rel"] is not None:
                per.setdefault(r["tk"], []).append(r["R_rel"])
        e: Dict[str, Any] = {
            "n": n, "pending": sum(r["status"] == "PENDING" for r in mine), "skipped": sum(r["status"] == "SKIPPED" for r in mine),
            "signals": len(mine), "status": "MEASURED" if n >= MIN_N else "UNMEASURED",
        }
        if n:
            rs = [r["R"] for r in done]
            e.update({
                "mean_r": round(statistics.mean(rs), 3), "median_r": round(statistics.median(rs), 3),
                "win_pct": round(100 * sum(x > 0 for x in rs) / n, 1),
                "mean_r_rel": round(statistics.mean(rel), 3) if rel else None,
                "tickers": len(per),
                "breadth_pct": round(100 * sum(statistics.mean(v) > 0 for v in per.values()) / len(per), 1) if per else None,
            })
        out[setup] = e
    return out


def build_scoreboard(db_path: Optional[Path] = None, bars_fn: Callable[[List[str], str], Dict[str, Any]] = fetch_bars) -> Dict[str, Any]:
    alerts = load_alerts(db_path)
    dates = [d for v in alerts["events"].values() for d in v]
    if not dates:
        return {"setups": summarize([]), "as_of": None, "note": "no long email alerts"}
    start = (datetime.fromisoformat(min(dates)) - timedelta(days=110)).strftime("%Y-%m-%d")
    syms = sorted(set(alerts["universe"]) | {s for _, s in alerts["events"]})
    rows = score(alerts, bars_fn(syms, start))
    return {
        "setups": summarize(rows),
        "as_of": datetime.now().strftime("%Y-%m-%d"),
        "note": ("Real Daily LONG emails, first occurrence, honest replay (next open, 21 bars, 5bps/side) on the screener proxy "
                 "geometry (stop 10-bar low, target 60-bar high); win = net R > 0; breadth = tickers with mean R vs tape > 0. "
                 f"UNMEASURED until n>={MIN_N}. Information events, not signals."),
    }


def _cache_path() -> Path:
    return _tracking_dir() / "alert_setups.json"


def _refresh() -> None:
    global _running, _error
    try:
        built = build_scoreboard()
        p = _cache_path()
        # Never clobber a populated scoreboard with an empty-DB result unless no good cache exists.
        if built.get("as_of") is None and p.exists():
            try:
                prev = json.loads(p.read_text(encoding="utf-8"))
                if prev.get("as_of") is not None:
                    return
            except Exception:
                pass
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(built), encoding="utf-8")
        tmp.replace(p)
        _error = None
    except Exception as e:
        logger.warning("alert setup scoreboard failed: %s", e)
        _error = str(e)
    finally:
        with _lock:
            _running = False


def summary() -> Dict[str, Any]:
    """Cached scoreboard; a stale, missing, or empty-DB cache starts one background refresh and never blocks."""
    global _running, _last_try
    p = _cache_path()
    cached = None
    if p.exists():
        try:
            cached = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            cached = None
    is_empty_cache = isinstance(cached, dict) and cached.get("as_of") is None and cached.get("note") == "no long email alerts"
    if cached is None or is_empty_cache or time.time() - p.stat().st_mtime > CACHE_TTL_S:
        with _lock:
            start = not _running and time.time() - _last_try > RETRY_S
            if start:
                _running, _last_try = True, time.time()
        if start:
            threading.Thread(target=_refresh, daemon=True).start()
    if cached is not None:
        return {**cached, "error": _error} if _error else cached
    return {"computing": not _error, "error": _error}
