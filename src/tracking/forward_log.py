"""
forward_log.py — Forward logging registry for unmeasured trading lanes and mover triggers.

Enforces repo rule: No new threshold or lane ships as 'measured' without an empirical
corpus replay. Unmeasured lanes ship labeled UNMEASURED and get forward-logged with a frozen
ship date and require n >= 200 observed live instances before any edge claim.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import config

logger = logging.getLogger(__name__)

SHIP_DATE = "2026-10-08"
# The runaway lane shipped later than the Catch Movers set; its ship date is frozen
# at its own ship, not backdated onto the first set's.
RUNAWAY_SHIP_DATE = "2026-10-12"
MIN_FORWARD_OBSERVATIONS = 200

# Index ETFs trade in continuous arb-tightened ticks: a 0.4% structural stop is a real intraday level,
# not the single-name tick noise the 0.75% stop-width floor exists to reject.
_INDEX_MICRO_FLOOR_EXEMPT = frozenset({"SPY", "QQQ", "IWM", "DIA", "SMH", "SPX", "NDX", "RSP", "MDY"})

# Registered unmeasured rules
UNMEASURED_RULES = {
    "MOMENTUM_BREAKOUT": {
        "ship_date": SHIP_DATE,
        "description": "Stage 2 momentum breakout above entry zone with momentum_rr >= 2.0 using tight_stop",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "COIL": {
        "ship_date": SHIP_DATE,
        "description": "Stage 1/2 base compression with low IV rank + squeeze + tight range (VST-type coil)",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "MA_RECLAIM": {
        "ship_date": SHIP_DATE,
        "description": "V-shaped recovery reclaiming 50 SMA / 150 MA above a rising 200 SMA",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "MOVER_TRIGGER": {
        "ship_date": SHIP_DATE,
        "description": "Live move >= 5.0% from dossier spot (placeholder) or zone-top break",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "LAYERED_ENTRY": {
        "ship_date": "2026-10-28",
        "description": "Deep-research plan scaled in: 1/3 at market when R:R at market >= 1.5 and no earnings in the block window, rest as limits at the zone; sized so risk if all fill = budget. In-sample n=67 (+0.41R mean, +0.15R median) is too small to claim an edge.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "EARNINGS_DRIFT": {
        "ship_date": "2026-11-01",
        "description": "Earnings-drift scan: 8-K 2.02 reaction day gapped >=5% on 2x volume and held through day 3; buy next open, 2 ATR stop, 21-bar exit. PEAD in-sample n=1,144 +0.61% vs universe (gate PASS); survivorship and no-hold variant caveats apply.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "RUNAWAY_AT_MARKET": {
        "ship_date": RUNAWAY_SHIP_DATE,
        "description": "At-market re-score after a level cross: price running above the plan, gates cleared, R:R at market >= floor. Not the in-zone PB lane, so it cannot claim that lane's edge until the honest replay measures it.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_INTRADAY_STRUCT": {
        "ship_date": SHIP_DATE,
        "description": "Big 4 ETF intraday structure trigger (SPY/QQQ/IWM/SMH): ORH/ORL break or VWAP reclaim/reject on RVOL >= 1.2, defined stop, T1 inside the session expected move, R:R >= 1.5, execution_timing_gates windows enforced. No multi-year 5m corpus replay exists in this repo, so it ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_SWING_UNMEASURED": {
        "ship_date": SHIP_DATE,
        "description": "Big 4 ETF daily-bar swing setup (RSI2 pullback / 20EMA trend / bear-rally short) that did not pass the 4-era 2006-2026 replay gate in data/research/index_rule_labels.json -> forward-logged UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "CATALYST_1W": {
        "ship_date": "2026-11-20",
        "description": "Day-0 symmetric catalyst swing: overnight/8-K gap >= 4% on 1.8x volume holding the top/bottom 40% of the reaction range; 5-bar expected-move target, 1.25 ATR stop, 14-21 DTE defined-risk spread. Day-1 entry beat the 3-day hold in pead_study (+0.90% vs +0.61%), but the live lane is UNMEASURED until 200 forward observations.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "CATALYST_0DTE": {
        "ship_date": "2026-11-20",
        "description": "9:45 AM confluence 0DTE: Deep-Research 1W stance or macro surprise side must agree with the 15m Opening-Range break, VWAP alignment and RVOL >= 1.2x. No multi-year 5m corpus replay exists, so the lane ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_0DTE_CONDOR": {
        "ship_date": "2026-11-23",
        "description": "Big 4 ETF 0DTE/1DTE symmetric 4-leg Iron Condor: 09:45-14:00 ET RTH, 0-1 DTE LONG_GAMMA inside Opening Range & <85% session EM, short strikes anchored strictly outside Walls + OR, >=20% credit/width, 50% credit take-profit or 15:30 ET exit. Ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_SWING_CONDOR": {
        "ship_date": "2026-11-23",
        "description": "Big 4 ETF 14-45 DTE symmetric 4-leg Iron Condor: range-bound inside 20d H/L with IVR >= 40%, short strikes anchored outside swing walls, 20d range & +-1.25 ATR14, >=20% credit/width. Ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_CAPITULATION_RECLAIM_LONG": {
        "ship_date": "2026-11-23",
        "description": "Big 4 ETF V-shaped capitulation reclaim: daily RSI(2) <= 5 washout below SMA200 actively reclaiming prior low & prior close -> 30-DTE convex BULL_CALL_SPREAD toward EMA20. Ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "OPTIONS_FLOW_0DTE": {
        "ship_date": "2026-11-30",
        "description": "Options-flow 0DTE reference card: first actionable CALL/PUT/CONDOR per ticker-day, underlying reference-level R (5m close through the published invalidation, published wall target, flat at 15:45 ET). Underlying R, not option P&L.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "LEADER_DIP": {
        "ship_date": "2026-12-25",
        "description": "PAPER-only lane: top 10% universe (price >= $10, 20d avg $ vol >= $20M) by close[22 ago]/close[148 ago]-1 on finished bars; at 12:30 ET live price > prior SMA200 and down > 2% vs prior close; enter live ask (also log next open), exit 10th session close, no stop, 0.1% cost. Report gated at 200 closed trades / 30 signal days.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
}


def get_forward_log_path() -> Path:
    log_dir = config.tracking_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "forward_log_ledger.json"


def _is_test_ticker(tk: str) -> bool:
    u = str(tk or "").upper().strip()
    return not u or "_" in u or u in {"TEST", "FAKE", "TST", "AAA", "BBB"}


_LEDGER_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _ledger_file_lock(path: Path):
    """Serialize ledger read-modify-write across threads and processes.

    Best-effort: if the OS lock cannot be taken (e.g. a Windows share), recording
    still proceeds because _write_ledger's atomic replace prevents truncation.
    """
    lock_path = path.with_name(path.name + ".lock")
    with _LEDGER_THREAD_LOCK:
        fh = None
        locked = False
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+b")
            try:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except ImportError:  # Windows
                import msvcrt

                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        except Exception as e:
            logger.warning(f"Forward ledger lock unavailable ({e}); using atomic write only")
        try:
            yield
        finally:
            if fh is not None:
                if locked:
                    try:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except ImportError:
                        try:
                            import msvcrt

                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        except Exception:
                            pass
                    except Exception:
                        pass
                fh.close()


def _read_ledger(path: Path) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """Read the ledger; return None when it exists but cannot be parsed.

    None means "do not write": a partial/concurrent read must never be treated as
    an empty ledger, or one writer would erase every prior observation.
    """
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"Forward ledger unreadable at {path}; preserving it and skipping write: {e}")
        return None
    return data if isinstance(data, dict) else None


def _write_ledger(path: Path, ledger: Dict[str, List[Dict[str, Any]]]) -> None:
    """Atomic replace so a concurrent reader never sees a truncated JSON file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(ledger, indent=2), encoding="utf-8")
    for attempt in range(3):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.01)


def record_forward_observation(rule_name: str, ticker: str, data: Dict[str, Any]) -> None:
    """Record a live observation of an unmeasured lane or mover trigger (deduped per rule+ticker+day)."""
    rule_name = rule_name.upper()
    ticker_u = str(ticker or "").upper().strip()
    path = get_forward_log_path()
    default_path = config.tracking_dir() / "forward_log_ledger.json"
    if os.getenv("PYTEST_CURRENT_TEST") and path == default_path:
        return
    if path == default_path and _is_test_ticker(ticker_u):
        return
    if not ticker_u:
        return

    with _ledger_file_lock(path):
        ledger = _read_ledger(path)
        if ledger is None:
            return

        if rule_name not in ledger:
            ledger[rule_name] = []

        now_iso = datetime.now().isoformat()
        obs_day = str((data or {}).get("date") or (data or {}).get("signal_date") or now_iso)[:10]
        if any(
            str(x.get("ticker") or "").upper() == ticker_u
            and str((x.get("data") or {}).get("date") or (x.get("data") or {}).get("signal_date") or x.get("timestamp") or "")[:10] == obs_day
            for x in ledger[rule_name]
        ):
            return

        rule_meta = UNMEASURED_RULES.get(rule_name, {})
        observation = {
            "ticker": ticker_u,
            "timestamp": now_iso,
            "rule": rule_name,
            # Frozen at the rule's own ship date: a rule registered later keeps its own
            # date so the observation window is honest about when the lane went live.
            "ship_date": rule_meta.get("ship_date", SHIP_DATE),
            "data": data,
        }
        ledger[rule_name].append(observation)

        try:
            _write_ledger(path, ledger)
        except Exception as e:
            logger.debug(f"Failed to persist forward observation for {ticker}: {e}")


def sanitize_forward_log_ledger() -> int:
    """Purge synthetic test symbols, empty tickers, and intra-day poll duplicates from forward_log_ledger.json."""
    path = get_forward_log_path()
    if not path.exists():
        return 0
    default_path = config.tracking_dir() / "forward_log_ledger.json"
    with _ledger_file_lock(path):
        ledger = _read_ledger(path)
        if ledger is None:
            return 0
        removed = 0
        cleaned: Dict[str, List[Dict[str, Any]]] = {}
        for rname, obs_list in ledger.items():
            seen = set()
            kept = []
            for o in (obs_list or []):
                tk = str(o.get("ticker") or "").upper().strip()
                if not tk or (path == default_path and _is_test_ticker(tk)):
                    removed += 1
                    continue
                d = o.get("data") or {}
                dt = str(d.get("date") or d.get("signal_date") or o.get("timestamp") or "")[:10]
                if (tk, dt) in seen:
                    removed += 1
                    continue
                seen.add((tk, dt))
                kept.append(o)
            cleaned[rname] = kept
        if removed > 0:
            try:
                _write_ledger(path, cleaned)
            except Exception:
                pass
        return removed


def get_rule_forward_stats(rule_name: str) -> Dict[str, Any]:
    """Get deduplicated observation count and qualification status for a rule."""
    rule_name = rule_name.upper()
    path = get_forward_log_path()
    default_path = config.tracking_dir() / "forward_log_ledger.json"
    count = 0

    if path.exists():
        try:
            ledger = json.loads(path.read_text(encoding="utf-8"))
            seen = set()
            if rule_name.endswith("_SPX"):
                base_rule = rule_name[:-4]
                items = [
                    o for o in (ledger.get(base_rule) or [])
                    if str(o.get("ticker") or "").upper().strip() == "SPX"
                ] + list(ledger.get(rule_name) or [])
            else:
                items = [
                    o for o in (ledger.get(rule_name) or [])
                    if str(o.get("ticker") or "").upper().strip() != "SPX"
                ]
            for o in items:
                tk = str(o.get("ticker") or "").upper().strip()
                if not tk or (path == default_path and _is_test_ticker(tk)):
                    continue
                d = o.get("data") or {}
                dt = str(d.get("date") or d.get("signal_date") or o.get("timestamp") or "")[:10]
                seen.add((tk, dt))
            count = len(seen)
        except Exception:
            count = 0

    return {
        "rule": rule_name,
        "ship_date": UNMEASURED_RULES.get(rule_name, {}).get("ship_date", SHIP_DATE),
        "observations": count,
        "required": MIN_FORWARD_OBSERVATIONS,
        "is_measured": False,
        "tag": "UNMEASURED",
        "status": "UNMEASURED",
        "edge_claim_allowed": count >= MIN_FORWARD_OBSERVATIONS,
    }


def get_forward_summary() -> Dict[str, Any]:
    """Get forward log summary for all unmeasured rules."""
    return {
        "rules": {name: get_rule_forward_stats(name) for name in UNMEASURED_RULES},
        "ship_date": SHIP_DATE,
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    }


def get_scorecard_path() -> Path:
    return config.BASE_DIR / "data" / "research" / "forward_lane_scorecard.json"


_VEHICLE_LABELS_PATH = config.BASE_DIR / "data" / "research" / "vehicle_rule_labels.json"
_INDEX_LABELS_PATH = config.BASE_DIR / "data" / "research" / "index_rule_labels.json"
_LANE_MEASUREMENT_CACHE: List[Any] = [0.0, {}]
_LANE_MEASUREMENT_TTL_SEC = 60.0

# Descriptive context widgets (GEX walls, dark-pool shelves, raw P/C ratio) are never trade triggers.
CONTEXT_ONLY_RULES = frozenset({
    "CONTEXT", "GEX_CONTEXT", "DARK_POOL", "PUT_CALL_RATIO", "OPTIONS_FLOW_SENTIMENT",
    "VOLATILITY_CONTEXT", "DEALER_GAMMA_BIAS",
})


def _load_labels_file(path: Path) -> Dict[str, Any]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        logger.debug(f"[measurement] {path.name} unreadable: {e}")
    return {}


def _fmt_badge(status: str, n: Optional[int], win: Optional[float], mean_r: Optional[float]) -> str:
    if status == "MEASURED":
        parts = ["MEASURED"]
        if win is not None:
            parts.append(f"{round(win * 100)}%W")
        if mean_r is not None:
            parts.append(f"{mean_r:+.2f}R")
        if n:
            parts.append(f"n={n}")
        return " · ".join(parts)
    if status == "UNVERIFIED_ERA":
        parts = ["MIXED ERA"]
        if win is not None:
            parts.append(f"{round(win * 100)}%W")
        if mean_r is not None:
            parts.append(f"{mean_r:+.2f}R")
        if n:
            parts.append(f"n={n}")
        return " · ".join(parts)
    if status == "MEASURED_NEGATIVE":
        return f"BLOCKED (NEG EV · {mean_r:+.2f}R)" if mean_r is not None else "BLOCKED (NEG EV)"
    if status == "CONTEXT":
        return "CONTEXT"
    if status == "FORWARD_LOG":
        return f"FWD LOG · n={n or 0}/{MIN_FORWARD_OBSERVATIONS}"
    return "UNMEASURED"


def get_lane_measurement(rule: str) -> Dict[str, Any]:
    """Unified empirical verdict for one rule / vehicle name across every labels file.

    Resolution order (first hit wins):
      1. `data/research/index_rule_labels.json`  (20-year + 2-year Big-4 index replays)
      2. `data/research/vehicle_rule_labels.json` (single-stock option vehicles)
      3. `forward_lane_scorecard.json`           (live forward-log accumulation)

    Returns `{status, label, badge, n, win_rate, mean_r, profit_factor, source, detail}` where
    status is one of MEASURED | MEASURED_NEGATIVE | FORWARD_LOG | CONTEXT | UNMEASURED.
    """
    name = str(rule or "").upper().strip()
    now_t = time.time()
    ts, cached = _LANE_MEASUREMENT_CACHE
    if not cached or (now_t - ts) >= _LANE_MEASUREMENT_TTL_SEC:
        cached = {}
        _LANE_MEASUREMENT_CACHE[0], _LANE_MEASUREMENT_CACHE[1] = now_t, cached
    elif name in cached:
        return cached[name]

    out: Dict[str, Any] = {"status": "UNMEASURED", "label": "UNMEASURED", "badge": "UNMEASURED",
                           "n": 0, "win_rate": None, "mean_r": None, "profit_factor": None,
                           "source": "absent", "detail": None}
    if not name:
        return out
    if name in CONTEXT_ONLY_RULES:
        out.update(status="CONTEXT", label="CONTEXT", badge="CONTEXT", source="context_widget")
        cached[name] = out
        return out

    idx_labels = _load_labels_file(_INDEX_LABELS_PATH)
    veh_labels = _load_labels_file(_VEHICLE_LABELS_PATH)

    blk = ((idx_labels.get("rules") or {}).get(name)) or ((veh_labels.get("vehicles") or {}).get(name))
    if isinstance(blk, dict) and blk:
        ov = blk.get("overall") or {}
        n = int(ov.get("n") or 0)
        win = ov.get("win_rate")
        mean_r = ov.get("mean_r")
        measured = bool(blk.get("measured")) and not blk.get("synthetic_proxy")
        neg_ev = n >= 200 and (mean_r is not None and float(mean_r) <= 0)
        if not (blk.get("synthetic_proxy") and not neg_ev):
            if measured:
                status = "MEASURED"
            elif neg_ev:
                status = "MEASURED_NEGATIVE"
            elif n >= 200 and (mean_r is not None and float(mean_r) > 0):
                status = "UNVERIFIED_ERA"
            else:
                status = "FORWARD_LOG"
            out.update({
                "status": status, "label": status, "n": n, "win_rate": win, "mean_r": mean_r,
                "profit_factor": ov.get("profit_factor"),
                "source": "index_rule_labels" if name in (idx_labels.get("rules") or {}) else "vehicle_rule_labels",
                "detail": blk.get("description"),
            })
            out["badge"] = _fmt_badge(status, n, win, mean_r)
            cached[name] = out
            return out

    score = load_forward_lane_scorecard() or {}
    lane = (score.get("lanes") or {}).get(name) or {}
    if lane:
        n = int(lane.get("scored_n") or lane.get("observations") or 0)
        win = lane.get("win_rate_pct")
        mean_r = lane.get("avg_r")
        status = ("MEASURED" if (n >= MIN_FORWARD_OBSERVATIONS and (mean_r or 0) > 0)
                  else ("MEASURED_NEGATIVE" if (n >= MIN_FORWARD_OBSERVATIONS and (mean_r or 0) <= 0) else "FORWARD_LOG"))
        out.update({
            "status": status, "label": status, "n": n,
            "win_rate": (win / 100.0) if win is not None else None,
            "mean_r": mean_r, "profit_factor": lane.get("profit_factor"),
            "source": "forward_lane_scorecard",
        })
        out["badge"] = _fmt_badge(status, n, out["win_rate"], mean_r)
        cached[name] = out
        return out

    # Registered but unobserved lane -> honest forward-log progress (0/200)
    if name in UNMEASURED_RULES:
        obs = get_rule_forward_stats(name).get("observations") or 0
        out.update({"status": "FORWARD_LOG", "label": "FORWARD_LOG", "n": obs,
                    "source": "forward_log_registry", "detail": UNMEASURED_RULES[name].get("description")})
        out["badge"] = _fmt_badge("FORWARD_LOG", obs, None, None)
    cached[name] = out
    return out


def measurement_badge(rule: str) -> str:
    """Short UI string: `MEASURED · 65%W · +0.86R · n=822` / `FWD LOG · n=48/200` / `CONTEXT`."""
    return str(get_lane_measurement(rule).get("badge") or "UNMEASURED")


# Lanes whose prior is a measured Pine/Data-Window base rate (LANE_PRIORS in data_window_filter).
# They are MEASURED by construction; the forward-log registry does not track them.
_MEASURED_PRIOR_LANES = frozenset({"RR_SETUP", "RR_SETUP_STRONG", "CODE20", "RSI2", "OVERSOLD", "QUALITY_BOTTOM_FISH"})


def lane_label(lane: str) -> str:
    """Honest one-line measurement label for a lane, from the live registry -- never a hardcoded tuple.

    COIL crossed n=403 at -0.31R, so it reads MEASURED NEGATIVE rather than a blanket UNMEASURED;
    MOMENTUM_BREAKOUT reports its real forward-log progress (n=126/200) instead of pretending either way.
    """
    lu = str(lane or "").upper().strip()
    if not lu:
        return "UNMEASURED"
    if lu in _MEASURED_PRIOR_LANES:
        return "MEASURED"
    m = get_lane_measurement(lu)
    st = str(m.get("status") or "UNMEASURED")
    n = int(m.get("n") or 0)
    if st == "MEASURED":
        return "MEASURED"
    if st == "MEASURED_NEGATIVE":
        return "MEASURED NEGATIVE"
    if st == "FORWARD_LOG":
        return f"UNMEASURED (n={n}/{MIN_FORWARD_OBSERVATIONS})"
    if st == "CONTEXT":
        return "CONTEXT"
    if st == "UNVERIFIED_ERA":
        return "UNVERIFIED ERA"
    return "UNMEASURED"


ALL_TRACKED_EMPIRICAL_RULES = (
    "INDEX_0DTE_CONDOR",
    "INDEX_SWING_CONDOR",
    "INDEX_INTRADAY_STRUCT",
    "INDEX_RSI2_PULLBACK_LONG",
    "INDEX_20EMA_TREND_LONG",
    "INDEX_BEAR_RALLY_SHORT",
    "INDEX_CAPITULATION_RECLAIM_LONG",
    "BULL_CALL_SPREAD",
    "BEAR_PUT_SPREAD",
    "CSP_THETA",
    "COVERED_CALL",
    "LAYERED_ENTRY",
    "BETA_HEDGE_PAIR",
    "MOMENTUM_BREAKOUT",
    "MA_RECLAIM",
    "EARNINGS_DRIFT",
    "RUNAWAY_AT_MARKET",
)


def sync_empirical_registry_to_db(conn: Optional[Any] = None) -> int:
    """Persist all rule & vehicle empirical verdicts into SQLite `empirical_rule_registry` inside research_watch.db."""
    import sqlite3

    now_iso = datetime.now().isoformat(timespec="seconds")
    rows_to_write = []
    for rname in ALL_TRACKED_EMPIRICAL_RULES:
        m = get_lane_measurement(rname)
        cat = "INDEX" if rname.startswith("INDEX_") else ("VEHICLE" if m.get("source") == "vehicle_rule_labels" else "FORWARD_LANE")
        rows_to_write.append((
            rname, cat, str(m.get("status") or "UNMEASURED"),
            1 if m.get("status") == "MEASURED" else 0,
            str(m.get("badge") or "UNMEASURED"),
            int(m.get("n") or 0),
            float(m["win_rate"]) if m.get("win_rate") is not None else None,
            float(m["mean_r"]) if m.get("mean_r") is not None else None,
            float(m["profit_factor"]) if m.get("profit_factor") is not None else None,
            str(m.get("source") or ""),
            str(m.get("detail") or ""),
            now_iso,
        ))

    def _write(c: Any) -> int:
        cur = c.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS empirical_rule_registry (
                rule_name TEXT PRIMARY KEY,
                category TEXT,
                status TEXT,
                measured INTEGER DEFAULT 0,
                badge TEXT,
                sample_n INTEGER DEFAULT 0,
                win_rate REAL,
                mean_r REAL,
                profit_factor REAL,
                source TEXT,
                detail TEXT,
                updated_at TEXT
            )
            """
        )
        cur.executemany(
            """
            INSERT INTO empirical_rule_registry (
                rule_name, category, status, measured, badge, sample_n, win_rate, mean_r, profit_factor, source, detail, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rule_name) DO UPDATE SET
                category = excluded.category,
                status = excluded.status,
                measured = excluded.measured,
                badge = excluded.badge,
                sample_n = excluded.sample_n,
                win_rate = excluded.win_rate,
                mean_r = excluded.mean_r,
                profit_factor = excluded.profit_factor,
                source = excluded.source,
                detail = excluded.detail,
                updated_at = excluded.updated_at
            """,
            rows_to_write,
        )
        return len(rows_to_write)

    if conn is not None:
        return _write(conn)
    try:
        from src.tracking.watch_manager import _db_lock, _get_connection
        with _db_lock:
            with _get_connection() as c_db:
                n_w = _write(c_db)
                c_db.commit()
                return n_w
    except sqlite3.Error as e:
        logger.debug(f"sync_empirical_registry_to_db skipped: {e}")
        return 0


def load_forward_lane_scorecard() -> Optional[Dict[str, Any]]:
    """Read-only, non-blocking load of the latest nightly forward-lane & GEX scorecard."""
    p = get_scorecard_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


_M5_BARS_CACHE: Dict[str, List[Dict[str, Any]]] = {}


def _score_flow_0dte(ticker: str, d: Dict[str, Any]) -> Optional[float]:
    """Grade one OPTIONS_FLOW_0DTE card on 5m bars (underlying R, not option P&L).

    Rule is fixed at log time: entry = published reference spot, stop = 5m close
    through the published invalidation, target = published wall, flat at 15:45 ET.
    """
    from src.tracking.candle_service import get_m5_candles

    sym = str(ticker or "").upper().strip()
    date_et = str(d.get("date") or d.get("date_et") or "")[:10]
    time_et = str(d.get("time_et") or "09:30:00")[:5]
    if not sym or len(date_et) != 10:
        return None

    if sym not in _M5_BARS_CACHE:
        _M5_BARS_CACHE[sym] = get_m5_candles(sym, lookback_bars=400) or []
    bars = [
        b for b in _M5_BARS_CACHE[sym]
        if str(b.get("date") or "") == date_et
        and time_et <= str(b.get("ts") or "")[11:16] <= "15:40"
    ]
    if not bars:
        return None
    bars.sort(key=lambda b: str(b.get("ts") or ""))

    side = str(d.get("side") or "").upper()
    if side == "CONDOR" or str(d.get("verdict") or "").upper() == "TAKE_CONDOR":
        opt = d.get("option") or {}
        sp = float(opt.get("put_short_strike") or 0.0)
        sc = float(opt.get("call_short_strike") or 0.0)
        lp = float(opt.get("put_long_strike") or 0.0)
        lc = float(opt.get("call_long_strike") or 0.0)
        credit = float(opt.get("mid_credit") or 0.0)
        max_loss = float(opt.get("max_loss") or 0.0)
        if not (sp > 0 and sc > sp and credit > 0 and max_loss > 0):
            return None
        exp_date = str(opt.get("expiration") or date_et)[:10]
        if exp_date and exp_date != date_et:
            exp_bars = [
                b for b in _M5_BARS_CACHE[sym]
                if str(b.get("date") or "") == exp_date and str(b.get("ts") or "")[11:16] <= "15:40"
            ]
            if not exp_bars:
                return None
            end_c = float(sorted(exp_bars, key=lambda b: str(b.get("ts") or ""))[-1]["close"])
        else:
            end_c = float(bars[-1]["close"])
        payoff = credit
        payoff -= max(0.0, sp - end_c) - max(0.0, lp - end_c)
        payoff -= max(0.0, end_c - sc) - max(0.0, end_c - lc)
        return round(payoff * 100.0 / max_loss, 2)

    entry = float(d.get("entry_px") or 0.0)
    stop = float(d.get("stop_px") or 0.0)
    target = float(d.get("target_px") or 0.0)
    if side == "CALL":
        risk = entry - stop
        if entry <= 0 or risk <= 0 or target <= entry:
            return None
        for b in bars:
            if float(b["close"]) <= stop:
                return -1.0
            if float(b["high"]) >= target:
                return round((target - entry) / risk, 2)
        return round((float(bars[-1]["close"]) - entry) / risk, 2)
    if side == "PUT":
        risk = stop - entry
        if entry <= 0 or risk <= 0 or target >= entry:
            return None
        for b in bars:
            if float(b["close"]) >= stop:
                return -1.0
            if float(b["low"]) <= target:
                return round((entry - target) / risk, 2)
        return round((entry - float(bars[-1]["close"])) / risk, 2)
    return None


_AUDIT_CONDOR_RULES = ("INDEX_0DTE_CONDOR", "INDEX_SWING_CONDOR")
_AUDIT_TERMINAL = ("TARGET_HIT", "STOP_BREACHED", "STOPPED", "GAP_STOP", "TIME_EXIT", "COMPLETED")


def _audit_condor_results() -> Dict[str, Dict[tuple, float]]:
    """{rule: {(ticker, date): R}} for settled condors in `suggested_trades_audit`.

    The audit row is the trade as first triggered and settled on the expiry-day close; a forward-ledger
    observation can be a later re-trigger with different strikes, so the audit R wins per (ticker, date)."""
    out: Dict[str, Dict[tuple, float]] = {r: {} for r in _AUDIT_CONDOR_RULES}
    if os.getenv("PYTEST_CURRENT_TEST"):
        return out  # never leak the live audit DB into unrelated lane tests
    try:
        from src.tracking.watch_manager import _get_connection, _db_lock

        with _db_lock:
            with _get_connection() as conn:
                rows = conn.cursor().execute(
                    "SELECT ticker, date, trade_structure, r_multiple, status, mark_provider FROM suggested_trades_audit "
                    "WHERE trade_structure LIKE 'IRON_CONDOR__%' AND r_multiple IS NOT NULL"
                ).fetchall()
    except Exception as e:
        logger.debug(f"audit condor results unavailable: {e}")
        return out
    for tk, dt, struct, r, status, mark_prov in rows:
        tk_u = str(tk).upper()
        rule = str(struct).split("__", 1)[-1].upper()
        if rule not in _AUDIT_CONDOR_RULES or str(status).upper() not in _AUDIT_TERMINAL:
            continue
        if rule == "INDEX_0DTE_CONDOR" and str(mark_prov or "").lower() != "condor_live":
            continue
        bucket = f"{rule}_SPX" if tk_u == "SPX" else rule
        out.setdefault(bucket, {})[(tk_u, str(dt)[:10])] = float(r)
    return out


def score_forward_lanes(write_output: bool = True) -> Dict[str, Any]:
    """Replay forward_log_ledger.json & data/gex_ledger.jsonl against daily OHLC bars
    fetched via fast batch Alpaca REST (`prefetch_bars_batch`), grading win rate, avg R,
    GEX wall-containment accuracy, and graduation readiness (n >= 200 for MEASURED)."""
    from datetime import timedelta
    from src.tracking.execution_validator import prefetch_bars_batch, get_bars_since_date

    if write_output:
        sanitize_forward_log_ledger()
    _M5_BARS_CACHE.clear()
    ledger_path = get_forward_log_path()
    ledger = _read_ledger(ledger_path)
    if ledger is None:
        logger.warning("Forward ledger unreadable; scoring with an empty ledger (file preserved)")
        ledger = {}
    gex_path = config.BASE_DIR / "data" / "gex_ledger.jsonl"

    # Collect unique (ticker, date) universe across both ledgers for a single fast batch fetch
    all_syms = set()
    earliest_date = "2099-12-31"
    for obs_list in ledger.values():
        for o in (obs_list or []):
            tk = str(o.get("ticker") or "").upper().strip()
            d_obj = o.get("data") or {}
            dt = str(d_obj.get("date") or d_obj.get("signal_date") or o.get("timestamp") or "")[:10]
            if tk and len(dt) == 10:
                all_syms.add(tk)
                if dt < earliest_date:
                    earliest_date = dt

    # Sample one latest-RTH snapshot per (ticker, date) from gex_ledger.jsonl
    gex_snaps: Dict[tuple, Dict[str, Any]] = {}
    if gex_path.exists():
        try:
            with open(gex_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    tk = str(rec.get("ticker") or "").upper().strip()
                    dt = str(rec.get("recorded_utc") or "")[:10]
                    if tk and len(dt) == 10:
                        gex_snaps[(tk, dt)] = rec
                        if tk in ("SPY", "QQQ", "IWM", "SMH") or len(all_syms) < 250:
                            all_syms.add(tk)
                        if dt < earliest_date:
                            earliest_date = dt
        except Exception as e_g:
            logger.debug(f"gex_ledger read notice: {e_g}")

    if all_syms and earliest_date < "2099-12-31":
        try:
            syms_sorted = sorted(all_syms)
            for idx_b in range(0, len(syms_sorted), 350):
                prefetch_bars_batch(syms_sorted[idx_b:idx_b + 350], earliest_date)
        except Exception:
            pass

    from src.tracking.execution_validator import _BARS_CACHE

    def _bar_series(sym: str, dt: str):
        hit = _BARS_CACHE.get(sym.upper())
        df = hit[1] if hit else None
        if df is None or df.empty:
            df = get_bars_since_date(sym, dt, allow_network=False)
        if df is None or df.empty:
            return None
        return df

    # 1. Grade forward_log_ledger rules (bucket SPX per rule as <RULE>_SPX so SPX+SPY never double-count)
    lanes_out: Dict[str, Any] = {}
    audit_r = _audit_condor_results()
    grouped_ledger: Dict[str, List[tuple]] = {}
    for src_rule, obs_list in ledger.items():
        if src_rule.endswith("_SPX"):
            base_rule = src_rule[:-4]
            for o in (obs_list or []):
                grouped_ledger.setdefault(src_rule, []).append((str(o.get("rule") or base_rule).upper(), o))
            continue
        for o in (obs_list or []):
            tk_o = str(o.get("ticker") or "").upper().strip()
            target = f"{src_rule}_SPX" if tk_o == "SPX" else src_rule
            grouped_ledger.setdefault(target, []).append((str(o.get("rule") or src_rule).upper(), o))
        grouped_ledger.setdefault(src_rule, [])
    for _cr, _vals in audit_r.items():
        if _vals:
            grouped_ledger.setdefault(_cr, [])
    for rule_name, obs_list in grouped_ledger.items():
        r_vals: List[float] = []
        wins = losses = 0
        seen = set()
        audit_keys = set(audit_r.get(rule_name) or {})
        for _k, _r in (audit_r.get(rule_name) or {}).items():
            r_vals.append(_r)
            wins += 1 if _r >= 0.1 else 0
            losses += 1 if _r <= -0.1 else 0
        for orig_rule, o in (obs_list or []):
            tk = str(o.get("ticker") or "").upper().strip()
            d = o.get("data") or {}
            dt = str(d.get("date") or d.get("signal_date") or o.get("timestamp") or "")[:10]
            if not tk or len(dt) != 10 or (tk, dt) in seen:
                continue
            seen.add((tk, dt))
            if (tk, dt) in audit_keys:
                continue
            if orig_rule == "OPTIONS_FLOW_0DTE":
                r_v = _score_flow_0dte(tk, d)
                if r_v is not None:
                    r_vals.append(r_v)
                    wins += 1 if r_v >= 0.1 else 0
                    losses += 1 if r_v <= -0.1 else 0
                continue
            df = _bar_series(tk, dt)
            if df is None or len(df) < 2:
                continue
            # Forward bars strictly after observation date (or same-day for 0DTE condor)
            post = df[df.index >= dt] if "0DTE" in orig_rule else df[df.index > dt]
            if post.empty:
                continue
            o_col = next((c for c in post.columns if str(c).lower() == "open"), None)
            c_col = next((c for c in post.columns if str(c).lower() == "close"), None)
            h_col = next((c for c in post.columns if str(c).lower() == "high"), None)
            l_col = next((c for c in post.columns if str(c).lower() == "low"), None)
            if not (c_col and h_col and l_col):
                continue
            if orig_rule.startswith("INDEX_0DTE_CONDOR"):
                continue
            if "CONDOR" in orig_rule:
                opt_d = d.get("option") or {}
                sp_k = float(d.get("short_put") or opt_d.get("put_short_strike") or d.get("stop_low") or 0.0)
                sc_k = float(d.get("short_call") or opt_d.get("call_short_strike") or d.get("stop_high") or 0.0)
                lp_k = float(opt_d.get("put_long_strike") or 0.0)
                lc_k = float(opt_d.get("call_long_strike") or 0.0)
                credit = float(opt_d.get("mid_credit") or 0.0)
                max_loss = float(opt_d.get("max_loss") or 0.0)
                if sp_k > 0 and sc_k > sp_k and credit > 0 and max_loss > 0:
                    if "0DTE" in orig_rule:
                        if "1DTE" in str(d.get("horizon") or ""):
                            after = post[post.index.astype(str).str[:10] > dt]
                            end_c = float((after if len(after) else post)[c_col].iloc[0])
                        else:
                            end_c = float(post[c_col].iloc[0])
                    else:
                        end_c = float(post[c_col].iloc[min(len(post) - 1, 20)])
                    # Expiry intrinsic payoff per share, divided by the per-contract max loss.
                    payoff = credit
                    payoff -= max(0.0, sp_k - end_c) - max(0.0, lp_k - end_c)
                    payoff -= max(0.0, end_c - sc_k) - max(0.0, end_c - lc_k)
                    r_v = round(payoff * 100.0 / max_loss, 2)
                    r_vals.append(r_v)
                    wins += 1 if r_v >= 0.1 else 0
                    losses += 1 if r_v <= -0.1 else 0
            else:
                spot_e = float(d.get("spot") or d.get("entry") or d.get("price") or d.get("signal_close") or 0.0)
                try:
                    st = float(d.get("stop") or d.get("tight_stop") or d.get("tactical_stop") or 0.0)
                except (TypeError, ValueError):
                    st = 0.0
                try:
                    t1 = float(d.get("target_1") or d.get("target") or 0.0)
                except (TypeError, ValueError):
                    t1 = 0.0
                if spot_e <= 0 and o_col and orig_rule == "EARNINGS_DRIFT":
                    spot_e = float(post[o_col].iloc[0] or 0.0)
                if spot_e <= 0 and st > 0 and t1 > st and d.get("rr_at_market"):
                    rr_m = float(d["rr_at_market"])
                    if rr_m > 0:
                        spot_e = (t1 + rr_m * st) / (1.0 + rr_m)
                is_short_obs = str(d.get("side") or "").upper() == "SHORT" or (st > spot_e > t1 > 0)
                # Stop-width floor: a 1-cent single-stock stop (TDG $1185.82->$1185.76) makes R an
                # artifact of the denominator. Index ETFs are exempt -- a 0.4% SPY/QQQ structural stop
                # is a legitimate intraday level, not single-name tick noise.
                tiny_stop = (
                    tk not in _INDEX_MICRO_FLOOR_EXEMPT
                    and spot_e > 0
                    and (spot_e - st if not is_short_obs else st - spot_e) < 0.0075 * spot_e
                )
                if tiny_stop:
                    continue
                if not is_short_obs and spot_e > 0 and st > 0 and (t1 > spot_e > st or (orig_rule == "EARNINGS_DRIFT" and spot_e > st)):
                    rk = spot_e - st
                    r_v = None
                    for _, b in post.head(21).iterrows():
                        if float(b[c_col]) <= st or float(b[l_col]) <= spot_e - 1.5 * rk:
                            r_v = -1.0
                            break
                        if t1 > spot_e and float(b[h_col]) >= t1:
                            r_v = round((t1 - spot_e) / rk, 2)
                            break
                    if r_v is None and (t1 > spot_e or len(post) >= 21):
                        r_v = round((float(post[c_col].iloc[min(len(post) - 1, 20)]) - spot_e) / rk, 2)
                    if r_v is not None:
                        r_vals.append(r_v)
                        wins += 1 if r_v >= 0.1 else 0
                        losses += 1 if r_v <= -0.1 else 0
                elif is_short_obs and spot_e > 0 and st > spot_e > t1 > 0:
                    rk = st - spot_e
                    r_v = None
                    for _, b in post.head(21).iterrows():
                        if float(b[c_col]) >= st or float(b[h_col]) >= spot_e + 1.5 * rk:
                            r_v = -1.0
                            break
                        if float(b[l_col]) <= t1:
                            r_v = round((spot_e - t1) / rk, 2)
                            break
                    if r_v is None:
                        r_v = round((spot_e - float(post[c_col].iloc[min(len(post) - 1, 20)])) / rk, 2)
                    r_vals.append(r_v)
                    wins += 1 if r_v >= 0.1 else 0
                    losses += 1 if r_v <= -0.1 else 0
                elif spot_e > 0 and orig_rule == "COIL" and len(post) >= 5:
                    # COIL observations log entry price without stop: grade 10-bar forward % return (scaled in 5% R-units)
                    end_c = float(post[c_col].iloc[min(len(post) - 1, 9)])
                    ret_r = round(((end_c - spot_e) / spot_e) / 0.05, 2)
                    r_vals.append(ret_r)
                    wins += 1 if end_c > spot_e else 0
                    losses += 1 if end_c < spot_e else 0
        n_scored = len(r_vals)
        pos_sum = sum(x for x in r_vals if x > 0)
        neg_sum = abs(sum(x for x in r_vals if x < 0))
        pf = round(pos_sum / neg_sum, 2) if neg_sum > 0 else (99.0 if pos_sum > 0 else 0.0)
        avg_r = round(sum(r_vals) / n_scored, 3) if n_scored else None
        status = ("GRADUATION_ELIGIBLE" if (n_scored >= MIN_FORWARD_OBSERVATIONS and (avg_r or 0) > 0)
                  else ("MEASURED_NEGATIVE" if (n_scored >= MIN_FORWARD_OBSERVATIONS and (avg_r or 0) <= 0)
                        else ("PRELIMINARY" if n_scored >= 30 else "INSUFFICIENT_N")))
        lanes_out[rule_name] = {
            "observations": len(obs_list or []),
            "scored_n": n_scored,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(100.0 * wins / max(wins + losses, 1), 1) if (wins + losses) else None,
            "avg_r": avg_r,
            "profit_factor": pf if n_scored else None,
            "status": status,
            **({"audit_settled_n": len(audit_keys)} if audit_keys else {}),
        }

    # 2. Grade gex_ledger.jsonl: LONG_GAMMA wall containment & next-day range vs SHORT_GAMMA
    gex_stats: Dict[str, Dict[str, Any]] = {
        "LONG_GAMMA": {"n": 0, "in_walls": 0, "ranges_pct": []},
        "SHORT_GAMMA": {"n": 0, "in_walls": 0, "ranges_pct": []},
    }
    for (tk, dt), rec in gex_snaps.items():
        part = rec.get("intraday") or rec.get("swing") or {}
        reg = str(part.get("regime") or "").upper()
        if reg not in gex_stats:
            continue
        df = _bar_series(tk, dt)
        if df is None:
            continue
        nxt = df[df.index > dt]
        if nxt.empty:
            continue
        c_col = next((c for c in nxt.columns if str(c).lower() == "close"), None)
        h_col = next((c for c in nxt.columns if str(c).lower() == "high"), None)
        l_col = next((c for c in nxt.columns if str(c).lower() == "low"), None)
        o_col = next((c for c in nxt.columns if str(c).lower() == "open"), None)
        if not (c_col and h_col and l_col and o_col):
            continue
        b0 = nxt.iloc[0]
        o_px = float(b0[o_col] or b0[c_col] or 0.0)
        if o_px <= 0:
            continue
        rng_pct = (float(b0[h_col]) - float(b0[l_col])) / o_px * 100.0
        gex_stats[reg]["n"] += 1
        gex_stats[reg]["ranges_pct"].append(rng_pct)
        pw, cw = part.get("put_gex_wall"), part.get("call_gex_wall")
        if pw and cw and float(pw) <= float(b0[c_col]) <= float(cw):
            gex_stats[reg]["in_walls"] += 1

    gex_summary = {}
    for reg, st in gex_stats.items():
        n = st["n"]
        gex_summary[reg] = {
            "n": n,
            "wall_containment_pct": round(100.0 * st["in_walls"] / n, 1) if n else None,
            "avg_next_day_range_pct": round(sum(st["ranges_pct"]) / n, 2) if n else None,
        }

    out = {
        "scored_at": datetime.now().isoformat(timespec="seconds"),
        "lanes": lanes_out,
        "gex_validation": gex_summary,
    }

    # Preserve the last good measurement for any lane the reset ledger cannot reproduce,
    # while still writing new lanes (e.g. OPTIONS_FLOW_0DTE) and their live progress.
    prev = load_forward_lane_scorecard() or {}
    prev_lanes = prev.get("lanes") or {}
    for name, lane in lanes_out.items():
        old = prev_lanes.get(name) or {}
        old_n = int(old.get("scored_n") or 0)
        new_n = int(lane.get("scored_n") or 0)
        if old_n >= 30 and new_n < old_n * 0.5:
            lane["current_ledger"] = {
                k: lane.get(k) for k in
                ("observations", "scored_n", "wins", "losses", "win_rate_pct", "avg_r", "profit_factor", "status")
            }
            lane.update({
                k: old.get(k) for k in
                ("observations", "scored_n", "wins", "losses", "win_rate_pct", "avg_r", "profit_factor", "status")
            })
            lane["stale_from"] = prev.get("scored_at")
            lane["stale_reason"] = "ledger reset; last good measurement preserved"
    for name, old in prev_lanes.items():
        if name not in lanes_out:
            lanes_out[name] = dict(old)
            lanes_out[name]["stale_from"] = prev.get("scored_at")
            lanes_out[name]["stale_reason"] = "absent from current ledger; last good measurement preserved"

    if write_output:
        p = get_scorecard_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            try:
                p.with_name(p.name + ".prev").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
            except Exception:
                pass
        p.write_text(json.dumps(out, indent=2), encoding="utf-8")
        try:
            from src.tracking import structure_ledger

            structure_ledger.settle()
            structure_ledger.scorecard()
        except Exception as e_sl:
            logger.debug(f"structure ledger settle skipped: {e_sl}")
    return out
