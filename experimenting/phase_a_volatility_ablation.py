"""Phase A read-only 5m ablation study (experimenting/volatility_trade_lessons_and_plan.md).

RESULT (2026-12-26, 2028 ETF-sessions 2024-11-13..2026-11-23, gate @ 2 bps RT):
  ALL VARIANTS FAIL — ship nothing. Even at 0 bps RT, no 95% day-clustered CI is above 0.
  V0       (n=924):  -0.0321 R   CI [-0.1271, +0.0655]  FAIL (neg overall, y1, y2, both pairs)
  V1       (n=921):  -0.0472 R   CI [-0.1628, +0.0746]  FAIL (neg overall, y1, y2, both pairs)
  V1_trail (n=921):  +0.0008 R   CI [-0.0904, +0.0946]  FAIL (y2=-0.0131, SPY+QQQ=-0.0224)
  V2       (n=1713): -0.09 bps   CI [-4.80, +5.17]      FAIL (y1=-0.25, IWM+SMH=-1.52)
  V3       (n=670):  +0.79 bps   CI [-9.46, +12.98]     FAIL (IWM+SMH=-1.20, R=-0.0197)
  V0 @ 10 bps RT reproduced index_rule_labels.json exactly (n=924, mean_r=-0.2340).

Variants (zero live changes, zero tuning, no writes to index_rule_labels.json):
  V0: Current INDEX_INTRADAY_STRUCT (reuses scripts/research/index_intraday_study._replay_day).
  V1: Same trigger/stop as V0, next-bar open fill, no 2R target (flat 15:45 ET).
      Also prints V1_trail (1R-activated trail) as a reference row.
  V2: Time-of-day usual-move band (mean |close_t/open - 1| over prior 14 sessions):
        upper = max(today_open, prior_close) * (1 + usual_move)
        lower = min(today_open, prior_close) * (1 - usual_move)
      Check every 30 min (10:00..15:30 ET close). Enter next open if beyond band and on the
      right side of VWAP. Exit next open when a check closes back inside the band or across
      VWAP. Flat at session close.
  V3: V2 entries only when realized vol so far today >= 1.25x its 14-day average at the same
      time of day (fixed 1.25; never tuned).

Reports 0, 1, 2, 5, and 10 bps round-trip side by side, per ticker, per year (midpoint
year_1/year_2 + calendar year), long vs short, exit reasons, MFE giveback, and 95%
day-clustered bootstrap CIs. Pass gate at 2 bps RT:
  n > 200, positive in both years and both ETF pairs (SPY+QQQ, IWM+SMH), 95% CI low > 0.
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.research import index_intraday_study as v0mod  # noqa: E402

ET = ZoneInfo("America/New_York")
BARS_DIR = ROOT / "data" / "research"
ETFS = ("SPY", "QQQ", "IWM", "SMH")
HALF_A = ("SPY", "QQQ")
HALF_B = ("IWM", "SMH")
BPS_GRID = (0, 1, 2, 5, 10)
GATE_BPS = 2
MIN_FILLS = 200  # strict n > 200 per prompt
LOOKBACK_SESSIONS = 14
RV_MULT = 1.25   # fixed; do not tune
CHECK_HMS = frozenset(595 + 30 * k for k in range(12))  # 09:55..15:25 bar opens -> 10:00..15:30 closes
BOOT_N = 5000
BOOT_SEED = 42


def load_bars_by_date(sym: str) -> Tuple[List[str], Dict[str, List[Dict[str, Any]]]]:
    """Fast vectorized loader matching index_intraday_study._load_5m_bars."""
    fp = BARS_DIR / f"bars5m_{sym}_2y.csv"
    df = pd.read_csv(fp)
    ts = pd.to_datetime(df["t"], utc=True).dt.tz_convert(ET)
    df = df.assign(
        wd=ts.dt.weekday,
        hm=ts.dt.hour * 60 + ts.dt.minute,
        day=ts.dt.strftime("%Y-%m-%d"),
        ts_str=ts.dt.strftime("%Y-%m-%d %H:%M"),
    )
    df = df[(df["wd"] < 5) & (df["hm"] >= 570) & (df["hm"] < 960) & (df["h"] > 0) & (df["l"] > 0)]
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in df.itertuples(index=False):
        by_date[row.day].append({
            "ts": row.ts_str,
            "date": row.day,
            "hm": int(row.hm),
            "open": float(row.o),
            "high": float(row.h),
            "low": float(row.l),
            "close": float(row.c),
            "volume": int(row.v) if row.v == row.v else 0,
        })
    dates = sorted(by_date)
    return dates, by_date


def _add_vwap(bars: List[Dict[str, Any]]) -> List[Optional[float]]:
    pv = vv = 0.0
    out: List[Optional[float]] = []
    for b in bars:
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        pv += tp * b["volume"]
        vv += b["volume"]
        out.append(pv / vv if vv > 0 else None)
    return out


def _mfe_r(bars: List[Dict[str, Any]], side: str, entry: float, risk: float) -> float:
    sign = 1.0 if side == "LONG" else -1.0
    if risk <= 0:
        return 0.0
    best = 0.0
    for b in bars:
        fav = (b["high"] - entry) if sign > 0 else (entry - b["low"])
        best = max(best, fav / risk)
    return best


def _trade_metrics(
    symbol: str,
    day: str,
    side: str,
    entry: float,
    exit_px: float,
    risk: float,
    exit_why: str,
    entry_ts: str,
    exit_ts: str,
    held_bars: List[Dict[str, Any]],
) -> Dict[str, Any]:
    sign = 1.0 if side == "LONG" else -1.0
    gross_ret = sign * (exit_px / entry - 1.0)
    gross_bps = gross_ret * 10_000.0
    gross_r = (sign * (exit_px - entry)) / risk if risk > 0 else 0.0
    # Cost per side = (bps_rt / 10_000) / 2, matching index_intraday_study COST_K=0.0005 at 10 bps RT.
    net_bps = {bps: gross_bps - bps for bps in BPS_GRID}
    net_r = {bps: gross_r - ((bps / 20_000.0) * (entry + exit_px)) / risk for bps in BPS_GRID}
    mfe = _mfe_r(held_bars, side, entry, risk)
    return {
        "symbol": symbol,
        "date": day,
        "year": day[:4],
        "side": side,
        "entry_ts": entry_ts,
        "exit_ts": exit_ts,
        "entry": entry,
        "exit": exit_px,
        "risk": risk,
        "exit_why": exit_why,
        "gross_bps": gross_bps,
        "gross_r": gross_r,
        "net_bps": net_bps,
        "net_r": net_r,
        "mfe_r": mfe,
    }


def run_v0(sym: str, dates: List[str], by_date: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    for di, d in enumerate(dates):
        day_bars = by_date[d]
        prev_bars = by_date[dates[di - 1]] if di else []
        tr = v0mod._replay_day(day_bars, prev_bars)
        if not tr or tr.get("status") != "CLOSED":
            continue
        risk = abs(tr["entry"] - tr["stop"])
        idx_map = {b["ts"]: idx for idx, b in enumerate(day_bars)}
        i0 = idx_map.get(tr["entry_ts"], 0)
        # Estimate held bars up to exit_px touch or 15:45 for MFE diagnostic
        held: List[Dict[str, Any]] = []
        for f in day_bars[i0 + 1:]:
            held.append(f)
            if tr["exit_why"] == "stop" and ((tr["side"] == "LONG" and f["low"] <= tr["stop"]) or (tr["side"] == "SHORT" and f["high"] >= tr["stop"])):
                break
            if tr["exit_why"] == "target" and ((tr["side"] == "LONG" and f["high"] >= tr["t1"]) or (tr["side"] == "SHORT" and f["low"] <= tr["t1"])):
                break
            if tr["exit_why"] == "flat 15:45" and f["hm"] >= v0mod.FLAT_BY_MIN:
                break
        m = _trade_metrics(
            sym, d, tr["side"], tr["entry"], tr["exit"], risk, tr["exit_why"],
            tr["entry_ts"], held[-1]["ts"] if held else tr["entry_ts"], held,
        )
        m["v0_ref_net_r_10bps"] = tr["net_r"]
        trades.append(m)
    return trades


def run_v1(
    sym: str,
    dates: List[str],
    by_date: Dict[str, List[Dict[str, Any]]],
    *,
    use_trail: bool = False,
) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    for di, d in enumerate(dates):
        day_bars = by_date[d]
        prev_bars = by_date[dates[di - 1]] if di else []
        if len(day_bars) < 10:
            continue
        or_bars = day_bars[:3]
        orh = max(b["high"] for b in or_bars)
        orl = min(b["low"] for b in or_bars)
        if orl >= orh:
            continue
        or_mid = (orh + orl) / 2.0
        vwaps = _add_vwap(day_bars)
        cum_vol = 0
        for i, b in enumerate(day_bars):
            cum_vol += b["volume"]
            if i < 3:
                continue
            vwap = vwaps[i]
            code, allowed, min_rvol, _ = v0mod._gate_code(b["hm"], False, False)
            if code == "POWER":
                closes = [x["close"] for x in day_bars[:i + 1]]
                drift = closes[-1] - closes[-4] if len(closes) >= 4 else 0.0
                trend = "UP" if drift > 0 and vwap and closes[-1] > vwap else (
                    "DOWN" if drift < 0 and vwap and closes[-1] < vwap else "FLAT"
                )
                recent = sum(x["volume"] for x in day_bars[i - 6:i - 1]) / 5.0 if i >= 6 else 0.0
                vol_exp = recent > 0 and day_bars[i - 1]["volume"] > 1.2 * recent if i >= 6 else False
                code, allowed, min_rvol, _ = v0mod._gate_code(b["hm"], trend in ("UP", "DOWN"), vol_exp)
            if not allowed or vwap is None:
                continue
            prev_vol = sum(x["volume"] for x in prev_bars[:i + 1])
            rvol = (cum_vol / prev_vol) if prev_vol > 0 else None
            if rvol is None or rvol < min_rvol:
                continue
            spot = b["close"]
            if orl < spot <= orh:
                continue
            side = "LONG" if spot > orh else "SHORT"
            if (side == "LONG" and spot <= vwap) or (side == "SHORT" and spot >= vwap):
                continue
            # Next-bar open fill
            if i + 1 >= len(day_bars):
                break
            entry_bar = day_bars[i + 1]
            if entry_bar["hm"] >= v0mod.FLAT_BY_MIN:
                break
            entry = entry_bar["open"]
            stop = min(vwap, or_mid) if side == "LONG" else max(vwap, or_mid)
            sign = 1.0 if side == "LONG" else -1.0
            risk = sign * (entry - stop)
            if risk <= 0 or risk < v0mod.MIN_STOP_PCT * entry:
                break

            active_stop = stop
            best_r = 0.0
            exit_px = None
            exit_why = "eod_close"
            exit_ts = day_bars[-1]["ts"]
            held: List[Dict[str, Any]] = []
            for f in day_bars[i + 1:]:
                if f["hm"] >= v0mod.FLAT_BY_MIN:
                    exit_px, exit_why, exit_ts = f["open"], "flat 15:45", f["ts"]
                    break
                held.append(f)
                # Conservative gap-through check at open, then intrabar stop touch
                if sign > 0:
                    if f["open"] <= active_stop:
                        exit_px, exit_why, exit_ts = f["open"], ("trail" if active_stop > stop else "stop"), f["ts"]
                        break
                    if f["low"] <= active_stop:
                        exit_px, exit_why, exit_ts = active_stop, ("trail" if active_stop > stop else "stop"), f["ts"]
                        break
                    best_r = max(best_r, (f["high"] - entry) / risk)
                    if use_trail and best_r >= 1.0:
                        active_stop = max(active_stop, entry + (best_r - 1.0) * risk)
                else:
                    if f["open"] >= active_stop:
                        exit_px, exit_why, exit_ts = f["open"], ("trail" if active_stop < stop else "stop"), f["ts"]
                        break
                    if f["high"] >= active_stop:
                        exit_px, exit_why, exit_ts = active_stop, ("trail" if active_stop < stop else "stop"), f["ts"]
                        break
                    best_r = max(best_r, (entry - f["low"]) / risk)
                    if use_trail and best_r >= 1.0:
                        active_stop = min(active_stop, entry - (best_r - 1.0) * risk)
            if exit_px is None:
                exit_px = day_bars[-1]["close"]
            trades.append(_trade_metrics(sym, d, side, entry, exit_px, risk, exit_why, entry_bar["ts"], exit_ts, held))
            break
    return trades


def _session_tod_stats(bars: List[Dict[str, Any]]) -> Tuple[Dict[int, float], Dict[int, float]]:
    """Per-bar-hm abs(close/open - 1) and realized vol so far today (RMS/sqrt-sum of 5m log returns)."""
    day_open = bars[0]["open"]
    moves: Dict[int, float] = {}
    rvs: Dict[int, float] = {}
    sum_sq = 0.0
    prev_c = day_open
    for k, b in enumerate(bars):
        if k > 0 and prev_c > 0 and b["close"] > 0:
            lr = math.log(b["close"] / prev_c)
            sum_sq += lr * lr
        prev_c = b["close"]
        if b["hm"] in CHECK_HMS:
            moves[b["hm"]] = abs(b["close"] / day_open - 1.0)
            rvs[b["hm"]] = math.sqrt(sum_sq)
    return moves, rvs


def run_v2_or_v3(
    sym: str,
    dates: List[str],
    by_date: Dict[str, List[Dict[str, Any]]],
    *,
    rv_filter: bool = False,
) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    hist_moves: Dict[int, List[float]] = defaultdict(list)
    hist_rvs: Dict[int, List[float]] = defaultdict(list)

    for di, d in enumerate(dates):
        day_bars = by_date[d]
        moves_today, rvs_today = _session_tod_stats(day_bars)
        if di >= LOOKBACK_SESSIONS and len(day_bars) >= 8:
            prior_close = by_date[dates[di - 1]][-1]["close"]
            day_open = day_bars[0]["open"]
            vwaps = _add_vwap(day_bars)

            pos: Optional[Dict[str, Any]] = None
            for i, b in enumerate(day_bars):
                if pos is not None:
                    pos["held"].append(b)
                hm = b["hm"]
                if hm not in CHECK_HMS or i + 1 >= len(day_bars):
                    continue
                vwap = vwaps[i]
                m_hist = hist_moves[hm][-LOOKBACK_SESSIONS:]
                r_hist = hist_rvs[hm][-LOOKBACK_SESSIONS:]
                if vwap is None or len(m_hist) < LOOKBACK_SESSIONS:
                    continue
                usual = float(np.mean(m_hist))
                upper = max(day_open, prior_close) * (1.0 + usual)
                lower = min(day_open, prior_close) * (1.0 - usual)
                c = b["close"]
                next_open = day_bars[i + 1]["open"]
                next_ts = day_bars[i + 1]["ts"]

                if pos is not None:
                    if (pos["side"] == "LONG" and (c <= upper or c <= vwap)) or (
                        pos["side"] == "SHORT" and (c >= lower or c >= vwap)
                    ):
                        why = "band" if ((pos["side"] == "LONG" and c <= upper) or (pos["side"] == "SHORT" and c >= lower)) else "vwap"
                        trades.append(_trade_metrics(
                            sym, d, pos["side"], pos["entry"], next_open, pos["risk"],
                            why, pos["entry_ts"], next_ts, pos["held"],
                        ))
                        pos = None
                    continue

                if rv_filter:
                    if len(r_hist) < LOOKBACK_SESSIONS:
                        continue
                    avg_rv = float(np.mean(r_hist))
                    if avg_rv <= 0 or rvs_today.get(hm, 0.0) < RV_MULT * avg_rv:
                        continue

                risk_unit = max(day_open * usual, 1e-6)
                if c > upper and c > vwap:
                    pos = {"side": "LONG", "entry": next_open, "risk": risk_unit, "entry_ts": next_ts, "held": []}
                elif c < lower and c < vwap:
                    pos = {"side": "SHORT", "entry": next_open, "risk": risk_unit, "entry_ts": next_ts, "held": []}

            if pos is not None:
                trades.append(_trade_metrics(
                    sym, d, pos["side"], pos["entry"], day_bars[-1]["close"], pos["risk"],
                    "eod_close", pos["entry_ts"], day_bars[-1]["ts"], pos["held"],
                ))

        for hm, mv in moves_today.items():
            hist_moves[hm].append(mv)
        for hm, rv in rvs_today.items():
            hist_rvs[hm].append(rv)
    return trades


def bootstrap_ci_by_day(trades: List[Dict[str, Any]], key_fn, n_boot: int = BOOT_N, seed: int = BOOT_SEED) -> Tuple[float, float]:
    """95% day-clustered bootstrap CI for trade-weighted mean across correlated ETFs."""
    if not trades:
        return (float("nan"), float("nan"))
    by_day_sum: Dict[str, float] = defaultdict(float)
    by_day_n: Dict[str, int] = defaultdict(int)
    for t in trades:
        d = t["date"]
        by_day_sum[d] += key_fn(t)
        by_day_n[d] += 1
    days = sorted(by_day_sum)
    sums = np.array([by_day_sum[d] for d in days], dtype=float)
    cnts = np.array([by_day_n[d] for d in days], dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(days), size=(n_boot, len(days)))
    boot_means = sums[idx].sum(axis=1) / cnts[idx].sum(axis=1)
    lo, hi = np.percentile(boot_means, [2.5, 97.5])
    return (float(lo), float(hi))


def summarize(trades: List[Dict[str, Any]], bps: int, unit: str = "bps") -> Dict[str, Any]:
    if not trades:
        return {"n": 0, "mean": None, "median": None, "wr": None, "pf": None, "max_dd": None, "ci": (None, None)}
    key = (lambda t: t["net_bps"][bps]) if unit == "bps" else (lambda t: t["net_r"][bps])
    vals = [key(t) for t in trades]
    arr = np.array(vals, dtype=float)
    pos_sum = float(arr[arr > 0].sum())
    neg_sum = float(-arr[arr < 0].sum())
    pf = (pos_sum / neg_sum) if neg_sum > 0 else float("inf")
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
    max_dd = float(np.max(peak - eq))
    ci = bootstrap_ci_by_day(trades, key)
    return {
        "n": len(vals),
        "mean": round(float(arr.mean()), 4),
        "median": round(float(np.median(arr)), 4),
        "wr": round(float((arr > 0).mean() * 100.0), 1),
        "pf": round(pf, 2) if math.isfinite(pf) else None,
        "max_dd": round(max_dd, 2),
        "ci": (round(ci[0], 4), round(ci[1], 4)),
    }


def mfe_giveback(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not trades:
        return {"reached_1r_pct": 0.0, "giveback_lt50_pct": 0.0}
    r1 = [t for t in trades if t["mfe_r"] >= 1.0]
    gb = [t for t in r1 if t["gross_r"] < 0.5 * t["mfe_r"]]
    return {
        "reached_1r_pct": round(len(r1) / len(trades) * 100.0, 1),
        "giveback_lt50_pct": round(len(gb) / len(r1) * 100.0, 1) if r1 else 0.0,
    }


def evaluate_gate(name: str, trades: List[Dict[str, Any]], cut_d: str, unit: str) -> Tuple[bool, List[str]]:
    overall = summarize(trades, GATE_BPS, unit)
    y1 = summarize([t for t in trades if t["date"] < cut_d], GATE_BPS, unit)
    y2 = summarize([t for t in trades if t["date"] >= cut_d], GATE_BPS, unit)
    ha = summarize([t for t in trades if t["symbol"] in HALF_A], GATE_BPS, unit)
    hb = summarize([t for t in trades if t["symbol"] in HALF_B], GATE_BPS, unit)
    fails = []
    if overall["n"] <= MIN_FILLS:
        fails.append(f"n={overall['n']} <= {MIN_FILLS}")
    if (overall["mean"] or -1) <= 0:
        fails.append(f"overall={overall['mean']} <= 0")
    if (y1["mean"] or -1) <= 0:
        fails.append(f"year_1={y1['mean']} <= 0")
    if (y2["mean"] or -1) <= 0:
        fails.append(f"year_2={y2['mean']} <= 0")
    if (ha["mean"] or -1) <= 0:
        fails.append(f"SPY+QQQ={ha['mean']} <= 0")
    if (hb["mean"] or -1) <= 0:
        fails.append(f"IWM+SMH={hb['mean']} <= 0")
    if overall["ci"][0] is None or overall["ci"][0] <= 0:
        fails.append(f"95%_CI_lo={overall['ci'][0]} <= 0")
    return (len(fails) == 0, fails)


def print_variant(name: str, trades: List[Dict[str, Any]], sessions_total: int, cut_d: str, primary_unit: str) -> Dict[str, Any]:
    other_unit = "r" if primary_unit == "bps" else "bps"
    print(f"\n{'=' * 92}")
    print(f"{name} | n={len(trades)} | sessions={sessions_total} | fire={len(trades)/sessions_total:.1%} | primary={primary_unit.upper()}")
    print(f"{'=' * 92}")
    print(f"{'RT bps':>6} | {'Mean '+primary_unit:>10} | {'Med '+primary_unit:>9} | {'WR%':>5} | {'PF':>5} | {'MaxDD':>8} | {'95% Day-Boot CI':>20} | {'Mean '+other_unit:>10}")
    print("-" * 92)
    cost_rows = {}
    for bps in BPS_GRID:
        s = summarize(trades, bps, primary_unit)
        o = summarize(trades, bps, other_unit)
        cost_rows[bps] = {"primary": s, "other": o}
        ci_txt = f"[{s['ci'][0]:+.4f}, {s['ci'][1]:+.4f}]"
        pf_txt = f"{s['pf']:.2f}" if s["pf"] is not None else "inf"
        print(f"{bps:>6} | {s['mean']:>+10.4f} | {s['median']:>+9.4f} | {s['wr']:>5.1f} | {pf_txt:>5} | {s['max_dd']:>8.2f} | {ci_txt:>20} | {o['mean']:>+10.4f}")

    def _split_line(label: str, sub: List[Dict[str, Any]]):
        s = summarize(sub, GATE_BPS, primary_unit)
        if not s["n"]:
            print(f"  {label:<12}: n=0")
            return
        print(f"  {label:<12}: n={s['n']:>4}  mean={s['mean']:>+8.4f} {primary_unit}  med={s['median']:>+8.4f}  WR={s['wr']:>5.1f}%  PF={s['pf']}  CI=[{s['ci'][0]:+.4f}, {s['ci'][1]:+.4f}]")

    print(f"\nSplits @ {GATE_BPS} bps RT ({primary_unit}):")
    for sym in ETFS:
        _split_line(sym, [t for t in trades if t["symbol"] == sym])
    _split_line("SPY+QQQ", [t for t in trades if t["symbol"] in HALF_A])
    _split_line("IWM+SMH", [t for t in trades if t["symbol"] in HALF_B])
    _split_line(f"year_1 (<{cut_d})", [t for t in trades if t["date"] < cut_d])
    _split_line(f"year_2 (>={cut_d})", [t for t in trades if t["date"] >= cut_d])
    for yr in sorted({t["year"] for t in trades}):
        _split_line(f"cal {yr}", [t for t in trades if t["year"] == yr])
    _split_line("LONG", [t for t in trades if t["side"] == "LONG"])
    _split_line("SHORT", [t for t in trades if t["side"] == "SHORT"])

    reasons: Dict[str, int] = defaultdict(int)
    for t in trades:
        reasons[t["exit_why"]] += 1
    gb = mfe_giveback(trades)
    print(f"\nExits: {dict(sorted(reasons.items()))} | MFE >= 1R: {gb['reached_1r_pct']}% | gave back >50%: {gb['giveback_lt50_pct']}%")

    passed, fails = evaluate_gate(name, trades, cut_d, primary_unit)
    passed_alt, fails_alt = evaluate_gate(name, trades, cut_d, other_unit)
    print(f"GATE @ 2 bps RT ({primary_unit}): {'PASS' if passed else 'FAIL'} {'' if passed else '— ' + '; '.join(fails)}")
    if passed != passed_alt:
        print(f"GATE @ 2 bps RT ({other_unit}): {'PASS' if passed_alt else 'FAIL'} {'' if passed_alt else '— ' + '; '.join(fails_alt)}")
    return {"n": len(trades), "primary_unit": primary_unit, "costs": cost_rows, "gate_pass": passed, "gate_fails": fails, "mfe": gb, "exits": dict(reasons)}


def main() -> int:
    data = {sym: load_bars_by_date(sym) for sym in ETFS}
    sessions_total = sum(len(dates) for dates, _ in data.values())
    all_dates_set = sorted({d for dates, _ in data.values() for d in dates})
    print(f"Loaded {sessions_total} ETF-sessions ({all_dates_set[0]}..{all_dates_set[-1]}) across {ETFS}")

    v0: List[Dict[str, Any]] = []
    v1: List[Dict[str, Any]] = []
    v1_tr: List[Dict[str, Any]] = []
    v2: List[Dict[str, Any]] = []
    v3: List[Dict[str, Any]] = []
    for sym in ETFS:
        dates, by_date = data[sym]
        v0.extend(run_v0(sym, dates, by_date))
        v1.extend(run_v1(sym, dates, by_date, use_trail=False))
        v1_tr.extend(run_v1(sym, dates, by_date, use_trail=True))
        v2.extend(run_v2_or_v3(sym, dates, by_date, rv_filter=False))
        v3.extend(run_v2_or_v3(sym, dates, by_date, rv_filter=True))

    # Reproduce index_intraday_study midpoint date cut (based on V0 trade dates)
    v0_dates = sorted({t["date"] for t in v0})
    cut_d = v0_dates[len(v0_dates) // 2]
    v0_ref_10 = summarize(v0, 10, "r")
    print(f"\nV0 baseline check @ 10 bps RT: n={v0_ref_10['n']} mean_r={v0_ref_10['mean']} (index_rule_labels.json: n=924 mean_r=-0.234)")
    max_diff = max(abs(t["net_r"][10] - t["v0_ref_net_r_10bps"]) for t in v0)
    print(f"V0 per-trade max |diff| vs _replay_day: {max_diff:.6f} R | midpoint cut_d={cut_d}")

    summary = {}
    summary["V0"] = print_variant("V0 (OR break, close fill, 2R target)", v0, sessions_total, cut_d, "r")
    summary["V1"] = print_variant("V1 (OR break, next-open fill, no 2R target, 15:45 flat)", v1, sessions_total, cut_d, "r")
    summary["V1_trail"] = print_variant("V1_trail (OR break, next-open, no 2R, 1R trail + 15:45)", v1_tr, sessions_total, cut_d, "r")
    # V2/V3 skip the first 14 sessions per ticker for warmup
    eff_sessions = sum(max(0, len(dates) - LOOKBACK_SESSIONS) for dates, _ in data.values())
    summary["V2"] = print_variant("V2 (14d usual-move band + VWAP, 30m check, next-open)", v2, eff_sessions, cut_d, "bps")
    summary["V3"] = print_variant("V3 (V2 + RV >= 1.25x 14d avg at same TOD)", v3, eff_sessions, cut_d, "bps")

    # Save read-only JSON artifact inside experimenting/ (never touches data/research/index_rule_labels.json)
    out = Path(__file__).with_suffix(".json")
    out.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved read-only results to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
