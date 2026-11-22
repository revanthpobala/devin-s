"""Survivorship-free pattern lab: every researched name, long and short, scored against the market.

Ingests the artifacts the pipeline already paid for -- ``data/raw/<date>/<TICKER>_triage.json``,
``reports/<date>/<TICKER>_report.json`` and ``data/triage/**/<TICKER>_debate_v2.json`` -- including
the rows the old long-only gate dropped (``chosen_side=short``, ``CUT``, ``news_negative``,
``EVENT_RISK``, Stage 3/4, parabolic exhaustion). Every row is scored at 5/10/21 bars against SPY
and the sector ETFs, and the plan's own short geometry is replayed.

Every report cut prints ``n_dates`` and a DATE-EQUAL-WEIGHTED mean next to the raw mean, so a single
day's cluster (the Nov 2 EVENT_RISK batch) cannot masquerade as a repeatable edge.

Run:
    python -m src.tracking.pattern_miner --mine            # ingest + score everything on disk
    python -m src.tracking.pattern_miner --report          # ranked pattern cuts
    python -m src.tracking.pattern_miner --mine --report
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import math
import os
import statistics as st
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso

logger = logging.getLogger(__name__)

HORIZON = 21
LIMIT_GOOD_BARS = 10
MIN_READ = 20
BENCH = ("SPY", "QQQ", "SMH", "IWM")
# A defined-risk vertical's debit is approximated as this fraction of the distance to the target:
# the ATM long leg carries roughly a third of the move as extrinsic at 30-50 DTE.
SPREAD_DEBIT_FRAC = 0.35
BEAR_KW = ("guidance cut", "cut guidance", "downgrade", "dilution", "offering", "sec ", "investigation",
           "lawsuit", "margin compression", "inventory", "slowdown", "layoff", "fraud", "miss", "recall")

_COLS = """
    ticker TEXT NOT NULL, date TEXT NOT NULL,
    chosen_side TEXT, triage TEXT, cut_reason TEXT, setup_lane TEXT, mode TEXT,
    stage INTEGER, action_long INTEGER, action_short INTEGER, news_negative INTEGER,
    veto TEXT, verdict TEXT, ext_pct REAL, fade REAL, iv_rank REAL, exp_move_pct REAL,
    ret_10d REAL, rel10_pre REAL, run_bucket TEXT,
    bear_score REAL, bear_kw INTEGER,
    spot REAL, zone_low REAL, zone_high REAL, stop REAL, target REAL,
    h5 REAL, h10 REAL, h21 REAL, spy5 REAL, spy10 REAL, spy21 REAL,
    qqq10 REAL, smh10 REAL, iwm10 REAL,
    r_short_market REAL, r_short_limit REAL, r_bull_call REAL, r_bear_put REAL,
    bars INTEGER, mined_at TEXT,
    stance_1w TEXT, stance_1m TEXT, stance_3m TEXT, stance_1y TEXT, dec_code TEXT, stage4_dineg INTEGER,
    mc_p_target REAL, mc_p_stop REAL,
    PRIMARY KEY (ticker, date)
"""


def _init(conn) -> None:
    conn.execute(f"CREATE TABLE IF NOT EXISTS research_pattern_lab ({_COLS})")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(research_pattern_lab)")}
    for col, typ in (("stance_1w", "TEXT"), ("stance_1m", "TEXT"), ("stance_3m", "TEXT"),
                     ("stance_1y", "TEXT"), ("dec_code", "TEXT"), ("stage4_dineg", "INTEGER"),
                     ("mc_p_target", "REAL"), ("mc_p_stop", "REAL")):
        if col not in cols:
            conn.execute(f"ALTER TABLE research_pattern_lab ADD COLUMN {col} {typ}")
    conn.commit()


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x
    except (TypeError, ValueError):
        return None


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    return (a / b - 1.0) if a and b else None


def _bars(ticker: str, start: str) -> List[Dict[str, Any]]:
    from src.tracking.research_scorecard import _bars as rc_bars

    return rc_bars(ticker, start)


def _debate_features(d: Dict[str, Any]) -> Tuple[Optional[float], int]:
    """Bear score in [0, 1] from the debate's own text: length share plus hard-catalyst keywords."""
    def _txt(key: str) -> str:
        v = d.get(key)
        if isinstance(v, list):
            return " ".join(str(x) for x in v)
        return str(v or "")

    bear = (_txt("bear_case") + " " + _txt("bear_rebuttal")).lower()
    bull = (_txt("bull_case") + " " + _txt("bull_rebuttal")).lower()
    if not bear and not bull:
        return None, 0
    kw = sum(1 for k in BEAR_KW if k in bear)
    ratio = len(bear) / (len(bear) + len(bull)) if (len(bear) + len(bull)) else 0.5
    return round(min(1.0, ratio + 0.05 * kw), 3), kw


def _walk_short(after: List[Dict[str, Any]], entry: float, stop: float, target: float) -> Optional[float]:
    """Short R from a fill: stop first on a shared bar, a gap through the stop exits at the open."""
    if not (target < entry < stop) or not after:
        return None
    risk = stop - entry
    if risk <= 0:
        return None
    for i, x in enumerate(after[:HORIZON]):
        if x["high"] >= stop:
            exit_px = max(x["open"], stop) if i > 0 else stop
            return round((entry - exit_px) / risk, 3)
        if x["low"] <= target:
            return round((entry - target) / risk, 3)
    return round((entry - after[min(len(after), HORIZON) - 1]["close"]) / risk, 3)


def _short_market(after: List[Dict[str, Any]], stop: float, target: float) -> Optional[float]:
    if not after:
        return None
    o = after[0]["open"]
    return _walk_short(after, o, stop, target) if target < o < stop else None


def _short_limit(after: List[Dict[str, Any]], zone_hi: float, stop: float, target: float) -> Optional[float]:
    """None = never filled within LIMIT_GOOD_BARS (or the target printed first)."""
    for i, x in enumerate(after[:min(LIMIT_GOOD_BARS, HORIZON)]):
        if x["high"] >= zone_hi:
            fill = max(zone_hi, x["open"])
            return _walk_short(after[i:], fill, stop, target) if fill < stop else None
        if x["low"] <= target:
            return None
    return None


def _defined_risk_r(after: List[Dict[str, Any]], entry: float, target: float, bearish: bool,
                    min_bars: int = 10) -> Optional[float]:
    """Path-accurate debit vertical R: requires >= min_bars so a 2-day-old trade is never scored as
    expired worthless, and takes full width if price reached the target along the path."""
    if not after or len(after) < min_bars or not entry or not target:
        return None
    if (bearish and target >= entry) or (not bearish and target <= entry):
        return None
    width = abs(target - entry)
    debit = round(SPREAD_DEBIT_FRAC * width, 2)
    if debit <= 0:
        return None
    win = after[:HORIZON]
    hit_t1 = any((x["low"] <= target) if bearish else (x["high"] >= target) for x in win)
    if hit_t1:
        payoff = width
    else:
        close = win[-1]["close"]
        intrinsic = max(0.0, (entry - close) if bearish else (close - entry))
        payoff = min(width, intrinsic)
    return round((payoff - debit) / debit, 3)


def _rel_bucket(rel: Optional[float]) -> Optional[str]:
    if rel is None:
        return None
    return "RAN" if rel >= 0.05 else ("FELL" if rel <= -0.05 else "MIDDLE")


def _index_benchmarks(start: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for sym in BENCH:
        bars = _bars(sym, start)
        out[sym] = {"bars": bars, "close": {b["date"]: b["close"] for b in bars}, "dates": [b["date"] for b in bars]}
    return out


def _bench_ret(bench: Dict[str, Any], d: str, after_date: str) -> Optional[float]:
    dates, close = bench["dates"], bench["close"]
    d0 = max((x for x in dates if x <= d), default=None)
    d1 = max((x for x in dates if x <= after_date), default=None)
    return _pct(close.get(d1), close.get(d0)) if d0 and d1 else None


def _load_reports() -> Dict[Tuple[str, str], Dict[str, Any]]:
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for fp in glob.glob(os.path.join("reports", "*", "*_report.json")):
        parts = fp.replace("\\", "/").split("/")
        date_str, name = parts[-2], parts[-1]
        out[(name.replace("_report.json", "").upper(), date_str)] = fp  # type: ignore[assignment]
    return out


def _load_debates() -> Dict[Tuple[str, str], str]:
    out: Dict[Tuple[str, str], str] = {}
    for fp in glob.glob(os.path.join("data", "triage", "*", "**", "*_debate_v2.json"), recursive=True):
        parts = fp.replace("\\", "/").split("/")
        if len(parts) < 4:
            continue
        out[(parts[-1].replace("_debate_v2.json", "").upper(), parts[2])] = fp
    return out


def mine(days: Optional[int] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Ingest every triage/report/debate artifact and score it vs SPY and the sector ETFs."""
    triage_files = sorted(glob.glob(os.path.join("data", "raw", "*", "*_triage.json")))
    if days:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        triage_files = [p for p in triage_files if p.replace("\\", "/").split("/")[-2] >= cutoff]
    reports = _load_reports()
    debates = _load_debates()
    if not triage_files:
        return {"mined": 0, "reason": "no triage artifacts"}

    dates = sorted({p.replace("\\", "/").split("/")[-2] for p in triage_files})
    start = (datetime.strptime(dates[0][:10], "%Y-%m-%d") - timedelta(days=60)).strftime("%Y-%m-%d")
    bench = _index_benchmarks(start)
    bar_cache: Dict[str, List[Dict[str, Any]]] = {}
    # Prefetch every ticker's daily bars in parallel; the ingest loop below stays sequential.
    import concurrent.futures

    all_tickers = sorted({p.replace("\\", "/").split("/")[-1].replace("_triage.json", "").upper() for p in triage_files})
    if all_tickers:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for tk, bars_tk in zip(all_tickers, pool.map(lambda s: _bars(s, start), all_tickers)):
                bar_cache[tk] = bars_tk

    rows: List[Tuple[Any, ...]] = []
    for fp in triage_files:
        parts = fp.replace("\\", "/").split("/")
        date_str, name = parts[-2], parts[-1]
        ticker = name.replace("_triage.json", "").upper()
        try:
            tr = json.load(open(fp, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(tr, dict):
            continue
        chosen = str(tr.get("chosen_side") or "").lower() or None
        plan = (tr.get("short_plan") if chosen == "short" else tr.get("long_plan")) or {}
        zone = plan.get("zone") or [None, None]
        z_lo = _f(zone[0]) if len(zone) > 0 else None
        z_hi = _f(zone[1]) if len(zone) > 1 else None
        stop = _f(plan.get("stop"))
        target = _f(plan.get("target"))
        spot = _f(tr.get("live_spot")) or _f(tr.get("spot"))

        rep: Dict[str, Any] = {}
        rp = reports.get((ticker, date_str))
        if rp:
            try:
                rep = json.load(open(rp, encoding="utf-8"))  # type: ignore[arg-type]
            except Exception:
                rep = {}
            if not plan and isinstance(rep.get("plan"), dict):
                p = rep["plan"]
                z_lo = _f(p.get("entry_zone_low"))
                z_hi = _f(p.get("entry_zone_high"))
                stop = _f(p.get("tactical_stop"))
                target = _f(p.get("target_1"))
                chosen = str(rep.get("side") or chosen or "").lower() or None

        bear_score, bear_kw = None, 0
        dp = debates.get((ticker, date_str))
        if dp:
            try:
                bear_score, bear_kw = _debate_features(json.load(open(dp, encoding="utf-8")))
            except Exception:
                pass

        if ticker not in bar_cache:
            bar_cache[ticker] = _bars(ticker, start)
        bars = bar_cache[ticker]
        before = [b for b in bars if b["date"] <= date_str]
        after = [b for b in bars if b["date"] > date_str]
        if spot is None and before:
            spot = before[-1]["close"]
        if not spot or not after:
            continue

        h: Dict[int, Optional[float]] = {}
        for k in (5, 10, 21):
            h[k] = _pct(after[k - 1]["close"], spot) if len(after) >= k else None
        spy = {k: (_bench_ret(bench["SPY"], date_str, after[k - 1]["date"]) if len(after) >= k else None) for k in (5, 10, 21)}
        qqq10 = _bench_ret(bench["QQQ"], date_str, after[9]["date"]) if len(after) >= 10 else None
        smh10 = _bench_ret(bench["SMH"], date_str, after[9]["date"]) if len(after) >= 10 else None
        iwm10 = _bench_ret(bench["IWM"], date_str, after[9]["date"]) if len(after) >= 10 else None
        rel10_pre = None
        if len(before) >= 11:
            s_pre = _pct(before[-1]["close"], before[-11]["close"])
            m_pre = _bench_ret(bench["SPY"], before[-11]["date"], before[-1]["date"])
            if s_pre is not None and m_pre is not None:
                rel10_pre = s_pre - m_pre

        r_short_m = r_short_l = r_bull = r_bear = None
        long_p = tr.get("long_plan") or {}
        short_p = tr.get("short_plan") or {}
        em = max((_f(tr.get("exp_move_pct")) or 8.0) / 100.0, 0.04)
        s_stop, s_tgt = _f(short_p.get("stop")) or stop, _f(short_p.get("target")) or target
        s_zhi = _f((short_p.get("zone") or [None, None])[1]) if short_p.get("zone") else z_hi
        if s_stop and s_tgt and s_tgt < spot < s_stop:
            r_short_m = _short_market(after, s_stop, s_tgt)
            r_short_l = _short_limit(after, s_zhi or spot, s_stop, s_tgt)
        up_t1 = _f(long_p.get("target"))
        if not (up_t1 and up_t1 > spot):
            up_t1 = round(spot * (1.0 + em), 2)
        dn_t1 = _f(short_p.get("target"))
        if not (dn_t1 and 0 < dn_t1 < spot):
            # Symmetric expected-move distance (never long_plan.stop, which is ~3-4% close and inflates put hit rate).
            dn_t1 = round(spot * (1.0 - em), 2)
        r_bull = _defined_risk_r(after, spot, up_t1, bearish=False)
        r_bear = _defined_risk_r(after, spot, dn_t1, bearish=True)

        hz_rep = rep.get("horizons") or {}
        st_1w = (hz_rep.get("1W") or {}).get("stance")
        st_1m = (hz_rep.get("1M") or {}).get("stance")
        st_3m = (hz_rep.get("3M") or {}).get("stance")
        st_1y = (hz_rep.get("1Y") or {}).get("stance")
        dec_code = (rep.get("decision") or {}).get("code")
        ca_txt = " ".join(str(x) for x in (rep.get("case_against") or [])).lower()
        st4_di = 1 if (("stage 4" in ca_txt or "stage-4" in ca_txt or "declining stage" in ca_txt)
                       and ("di-" in ca_txt or "di minus" in ca_txt)) else 0

        mt_rep = (rep.get("quant") or {}).get("model_touch") or {}
        mc_pt = _f((mt_rep.get("PINE_TARGET") or mt_rep.get("TARGET_1") or {}).get("p_touch_21b"))
        mc_ps = _f((mt_rep.get("PINE_STOP") or mt_rep.get("ATR_FLOOR_STOP") or {}).get("p_touch_21b"))

        rows.append((
            ticker, date_str, chosen, tr.get("triage"), tr.get("cut_reason"), tr.get("setup_lane"),
            tr.get("mode"), int(round(_f(tr.get("stage")) or 0)) or None,
            int(round(_f(tr.get("action_long")))) if _f(tr.get("action_long")) is not None else None,
            int(round(_f(tr.get("action_short")))) if _f(tr.get("action_short")) is not None else None,
            1 if tr.get("news_negative") else 0,
            (rep.get("audit") or {}).get("veto") or rep.get("veto") or tr.get("veto"),
            (rep.get("audit") or {}).get("verdict") or rep.get("verdict") or tr.get("verdict"),
            _f(tr.get("ext_pct")), _f(tr.get("fade_long")), _f(tr.get("iv_rank")), _f(tr.get("exp_move_pct")),
            _f(tr.get("ret_10d")), rel10_pre, _rel_bucket(rel10_pre),
            bear_score, bear_kw, spot, z_lo, z_hi, stop, target,
            h[5], h[10], h[21], spy[5], spy[10], spy[21], qqq10, smh10, iwm10,
            r_short_m, r_short_l, r_bull, r_bear, len(after), _now_iso(),
            st_1w, st_1m, st_3m, st_1y, dec_code, st4_di, mc_pt, mc_ps,
        ))

    with _db_lock:
        with _get_connection() as conn:
            _init(conn)
            ph = ",".join("?" * len(rows[0]))
            conn.executemany(f"INSERT OR REPLACE INTO research_pattern_lab VALUES ({ph})", rows)
            conn.commit()
    logger.info("pattern lab: mined %d rows across %d sessions", len(rows), len(dates))
    return {"mined": len(rows), "dates": len(dates)}


def _agg(vals: Iterable[Tuple[str, float]]) -> Optional[Dict[str, Any]]:
    """Raw mean plus the date-equal-weighted mean: one cluster day cannot fake an edge."""
    pairs = [(d, v) for d, v in vals if v is not None and math.isfinite(v)]
    if not pairs:
        return None
    raw = st.mean(v for _, v in pairs)
    by_date: Dict[str, List[float]] = {}
    for d, v in pairs:
        by_date.setdefault(d, []).append(v)
    dew = st.mean(st.mean(vs) for vs in by_date.values())
    return {"n": len(pairs), "n_dates": len(by_date), "raw": round(raw, 4), "dew": round(dew, 4),
            "median": round(st.median(v for _, v in pairs), 4),
            "hit_pct": round(100.0 * sum(1 for _, v in pairs if v < 0) / len(pairs), 1)}


def _cuts(rows: List[Dict[str, Any]]) -> List[Tuple[str, List[Tuple[str, float]]]]:
    for r in rows:
        r["rel5"] = (r["h5"] - r["spy5"]) if (r.get("h5") is not None and r.get("spy5") is not None) else None
        r["rel10"] = (r["h10"] - r["spy10"]) if (r.get("h10") is not None and r.get("spy10") is not None) else None
        r["short_a5"] = (r["spy5"] - r["h5"]) if (r.get("h5") is not None and r.get("spy5") is not None) else None

    def sel(pred, col):
        return [(r["date"], r.get(col)) for r in rows if pred(r)]

    c: List[Tuple[str, List[Tuple[str, float]]]] = []
    # Deep-Research validated short cuts (short_a5 > 0 means short beat SPY over 5 sessions)
    c.append(("DR SHORT: 1M=UNFAVORABLE (5d alpha)", sel(lambda r: r.get("stance_1m") == "UNFAVORABLE", "short_a5")))
    c.append(("DR SHORT: Stage4 + DI- (5d alpha)", sel(lambda r: r.get("stage4_dineg") == 1, "short_a5")))
    c.append(("SHORT: Extended parabola>=30% (5d)", sel(lambda r: (r.get("ext_pct") or 0) >= 30, "short_a5")))
    c.append(("SHORT: High-IV>=10% & CUT (5d)", sel(
        lambda r: (r.get("exp_move_pct") or 0) >= 10 and (r.get("triage") or "") == "CUT", "short_a5")))
    c.append(("DR SHORT: (1M=UNFAV|3M!=FAV)+AVOID", sel(
        lambda r: (r.get("stance_1m") == "UNFAVORABLE" or (r.get("stance_3m") and r.get("stance_3m") != "FAVORABLE"))
        and r.get("dec_code") == "AVOID", "short_a5")))
    c.append(("DR SHORT: 1Y!=FAVORABLE (5d alpha)", sel(
        lambda r: bool(r.get("stance_1y")) and r.get("stance_1y") != "FAVORABLE", "short_a5")))
    c.append(("DR TRAP: 1W=UNFAV only (squeeze)", sel(
        lambda r: r.get("stance_1w") == "UNFAVORABLE" and r.get("stance_1m") != "UNFAVORABLE", "short_a5")))
    # 5d market-relative cuts (broadest mature coverage) + 10d cuts
    for hz, col in (("5d", "rel5"), ("10d", "rel10")):
        c.append((f"ALL ({hz} vs SPY)", sel(lambda r: True, col)))
        c.append((f"chosen_side=short ({hz})", sel(lambda r: (r.get("chosen_side") or "") == "short", col)))
        c.append((f"CUT ({hz})", sel(lambda r: (r.get("triage") or "") == "CUT", col)))
        c.append((f"CUT:toxic_geometry ({hz})", sel(lambda r: str(r.get("cut_reason") or "").startswith("toxic"), col)))
        c.append((f"news_negative ({hz})", sel(lambda r: r.get("news_negative") == 1, col)))
        c.append((f"veto=EVENT_RISK ({hz})", sel(lambda r: (r.get("veto") or "") == "EVENT_RISK", col)))
        c.append((f"exhaustion (17,18) ({hz})", sel(lambda r: r.get("action_long") in (17, 18), col)))
        c.append((f"Stage 3/4 ({hz})", sel(lambda r: r.get("stage") in (3, 4), col)))
        c.append((f"Stage 1/2 ({hz})", sel(lambda r: r.get("stage") in (1, 2), col)))
        c.append((f"bear_score >= 0.6 ({hz})", sel(lambda r: (r.get("bear_score") or 0) >= 0.6, col)))
        c.append((f"Stage 3/4 + news_neg ({hz})", sel(lambda r: r.get("stage") in (3, 4) and r.get("news_negative") == 1, col)))
    c.append(("run_bucket=FELL (10d)", sel(lambda r: r.get("run_bucket") == "FELL", "rel10")))
    c.append(("run_bucket=RAN (10d)", sel(lambda r: r.get("run_bucket") == "RAN", "rel10")))
    c.append(("short chosen: r_short_market", sel(lambda r: (r.get("chosen_side") or "") == "short", "r_short_market")))
    c.append(("short chosen: r_short_limit", sel(lambda r: (r.get("chosen_side") or "") == "short", "r_short_limit")))
    c.append(("ALL mature (>=10b): r_bull_call", sel(lambda r: r.get("r_bull_call") is not None, "r_bull_call")))
    c.append(("ALL mature (>=10b): r_bear_put", sel(lambda r: r.get("r_bear_put") is not None, "r_bear_put")))
    c.append(("PASS/ENTER: r_bull_call", sel(lambda r: (r.get("triage") or "") == "PASS", "r_bull_call")))
    c.append(("CUT: r_bear_put", sel(lambda r: (r.get("triage") or "") == "CUT", "r_bear_put")))
    c.append(("chosen_side=short: r_bear_put", sel(lambda r: (r.get("chosen_side") or "") == "short", "r_bear_put")))
    c.append(("news_negative: r_bear_put", sel(lambda r: r.get("news_negative") == 1, "r_bear_put")))
    c.append(("EVENT_RISK: r_bull_call", sel(lambda r: (r.get("veto") or "") == "EVENT_RISK", "r_bull_call")))
    c.append(("EVENT_RISK: r_bear_put", sel(lambda r: (r.get("veto") or "") == "EVENT_RISK", "r_bear_put")))
    c.append(("MC P(T1 21d)>=40%: r_bull_call", sel(lambda r: (r.get("mc_p_target") or 0) >= 40, "r_bull_call")))
    c.append(("MC P(T1 21d)<40%: r_bull_call", sel(lambda r: r.get("mc_p_target") is not None and r["mc_p_target"] < 40, "r_bull_call")))
    return c


def report(limit: int = 40, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with _db_lock:
        with _get_connection() as conn:
            _init(conn)
            conn.row_factory = None
            cols = [r[1] for r in conn.execute("PRAGMA table_info(research_pattern_lab)")]
            rows = [dict(zip(cols, r)) for r in conn.execute("SELECT * FROM research_pattern_lab").fetchall()]
    out: List[Dict[str, Any]] = []
    for name, vals in _cuts(rows):
        a = _agg(vals)
        if a and a["n"] >= MIN_READ:
            out.append({"cut": name, **a})
    out.sort(key=lambda x: x["dew"])
    for r in out[:limit]:
        print(f"  {r['cut']:<38} n={r['n']:<4} dates={r['n_dates']:<3} raw={r['raw']:+.3f} dew={r['dew']:+.3f} "
              f"median={r['median']:+.3f} %neg={r['hit_pct']:.1f}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Survivorship-free research pattern lab")
    ap.add_argument("--mine", action="store_true", help="ingest and score every artifact on disk")
    ap.add_argument("--report", action="store_true", help="print ranked pattern cuts")
    ap.add_argument("--days", type=int, default=None, help="only mine the last N days")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] (PatternLab) %(message)s")
    if args.mine:
        print(json.dumps(mine(days=args.days), indent=2))
    if args.report or not args.mine:
        print("\n== PATTERN LAB: date-equal-weighted cuts (dew) vs raw mean ==")
        report()


if __name__ == "__main__":
    main()
