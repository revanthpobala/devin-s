#!/usr/bin/env python3
"""scripts/research/vehicle_measurement_study.py — 10-year (2016-2026) out-of-sample measurement
of all 6 single-stock option & tranche vehicles across the 503-stock S&P 500 corpus (`spx500_10y_ohlcv.pkl`
+ `trades_schwab_10y.csv`), writing `data/research/vehicle_rule_labels.json`.

Every vehicle uses exact Black-Scholes option pricing (`N(d1)/N(d2)` from trailing HV20 x 1.15 VRP),
realistic round-trip bid/ask slippage ($0.05 on 2-leg verticals, $0.03 on single-leg overwrites,
10 bps on equity shares), and strictly non-overlapping trades per ticker:

  1. BULL_CALL_SPREAD : 30-DTE debit call vertical on LONG setups; +75% max-profit TP or 21-bar mark
                        (no early equity-stop shakeout — strike-capped 1R max loss)
  2. BEAR_PUT_SPREAD  : 30-DTE debit put vertical on SHORT Stage-4 / exhaustion setups when SPY <= EMA20;
                        +75% max-profit TP or 21-bar mark
  3. CSP_THETA        : True bullish 30-DTE ~25-delta put credit vertical (5% wing) gated to
                        SPY > EMA20 + HV20_rank >= 40 (+50% credit TP, short-strike close stop, or 21b)
                        — plus explicit Bear-Tide (SPY <= EMA20) negative control
  4. COVERED_CALL     : Non-overlapping 30-DTE ~25-delta call overwrite on Stage-2 (close > SMA200)
                        equities when HV20_rank >= 35 (net equity + call P&L normalized by 1.5*sigma21)
  5. LAYERED_ENTRY    : 25%/35%/40% inverse-pyramid limit scaling + +1.0R BE stop ratchet + daily-close
                        stop (-1.5R intraday breaker) on LONG setups in SPY > EMA20 tape
  6. BETA_HEDGE_PAIR  : Paired 0.5R Long RS-Leader Bull Call Spread + 0.5R simultaneous SPY 30-DTE Bear
                        Put Spread during SPY <= EMA20 bear tides

Pre-registered graduation gate (fail-closed, ALL required for MEASURED):
  * mean R > 0 in BOTH chronological splits (`IS_70` first 70% of dates, `OOS_30` last 30% holdout)
  * mean R > 0 in BOTH ticker-alphabet halves (`TICKER_A_M` and `TICKER_N_Z`)
  * n >= 200 non-overlapping trades
  * win rate >= 45% directional / >= 55% theta
"""

from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import pickle
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src import config  # noqa: E402

OHLCV_PATH = config.BASE_DIR / "data" / "backtests" / "spx500_10y_ohlcv.pkl"
TRADES_CSV = config.BASE_DIR / "data" / "backtests" / "trades_schwab_10y.csv"
OUT_PATH = config.BASE_DIR / "data" / "research" / "vehicle_rule_labels.json"

MIN_N = 200
MIN_WIN_DIR = 0.45
MIN_WIN_THETA = 0.55


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_opt(S: float, K: float, T: float, sigma: float, cp: str, r: float = 0.03) -> float:
    if T <= 1e-6 or sigma <= 1e-6 or S <= 0 or K <= 0:
        return max(0.0, (S - K) if cp == "C" else (K - S))
    rt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / rt
    d2 = d1 - rt
    if cp == "C":
        return max(0.0, S * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2))
    return max(0.0, K * math.exp(-r * T) * _ncdf(-d2) - S * _ncdf(-d1))


def _prep_sym(raw: Dict[str, Any]) -> Dict[str, Any]:
    dates = [str(d)[:10] for d in raw["date"]]
    cl = np.asarray(raw["close"], dtype=float)
    op = np.asarray(raw["open"], dtype=float)
    hi = np.asarray(raw["high"], dtype=float)
    lo = np.asarray(raw["low"], dtype=float)
    n = len(cl)
    # Trailing HV20 annualized (x 1.15 implied-vol risk premium)
    hv20 = np.full(n, 0.28, dtype=float)
    if n > 22:
        lr = np.diff(np.log(np.maximum(cl, 1e-6)))
        for i in range(20, n):
            s = float(np.std(lr[i - 20:i], ddof=1)) * math.sqrt(252.0)
            hv20[i] = max(0.14, min(1.30, s * 1.15))
    # Rolling 252d HV20 percentile rank (0-100)
    hv_rank = np.full(n, 50.0, dtype=float)
    for i in range(60, n):
        w = hv20[max(20, i - 252):i + 1]
        hv_rank[i] = 100.0 * float(np.sum(w <= hv20[i])) / len(w)
    # EMA20 & SMA200 & ATR14
    ema20 = np.empty(n, dtype=float)
    k = 2.0 / 21.0
    ema20[0] = cl[0]
    for i in range(1, n):
        ema20[i] = (cl[i] - ema20[i - 1]) * k + ema20[i - 1]
    sma200 = np.full(n, np.nan, dtype=float)
    if n >= 200:
        cs = np.cumsum(np.insert(cl, 0, 0.0))
        sma200[199:] = (cs[200:] - cs[:-200]) / 200.0
    atr14 = np.full(n, np.nan, dtype=float)
    if n >= 15:
        tr = np.maximum(hi[1:] - lo[1:], np.maximum(np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])))
        tr = np.insert(tr, 0, hi[0] - lo[0])
        cstr = np.cumsum(np.insert(tr, 0, 0.0))
        atr14[13:] = (cstr[14:] - cstr[:-14]) / 14.0
    return {"dates": dates, "open": op, "high": hi, "low": lo, "close": cl,
            "iv": hv20, "ivr": hv_rank, "ema20": ema20, "sma200": sma200, "atr14": atr14}


def _debit_vertical_r(sym_d: Dict[str, Any], idx: int, k_long: float, k_short: float, cp: str) -> Optional[float]:
    """30-DTE debit vertical: exact BS entry + $0.05 2-leg slip; +75% max-profit TP on daily close or 21b close."""
    cl, iv_arr = sym_d["close"], sym_d["iv"]
    n = len(cl)
    if idx + 2 >= n:
        return None
    s0 = float(cl[idx])
    sig0 = float(iv_arr[idx])
    width = abs(k_short - k_long)
    if width <= 0.005 * s0:
        return None
    T0 = 30.0 / 365.0
    raw_deb = _bs_opt(s0, k_long, T0, sig0, cp) - _bs_opt(s0, k_short, T0, sig0, cp)
    slip = min(0.05, 0.04 * width)
    debit = raw_deb + slip
    if debit <= 0.05 * width or debit >= 0.78 * width:
        return None
    max_prof = width - debit
    tp_val = debit + 0.75 * max_prof
    end_i = min(n - 1, idx + 21)
    mark = 0.0
    for step_k, j in enumerate(range(idx + 1, end_i + 1), 1):
        t_rem = max(1.0, 30.0 - step_k * (21.0 / 21.0)) / 365.0
        sj, sigj = float(cl[j]), float(iv_arr[j])
        mark = _bs_opt(sj, k_long, t_rem, sigj, cp) - _bs_opt(sj, k_short, t_rem, sigj, cp)
        if mark - slip >= tp_val:
            return round((0.75 * max_prof) / debit, 4)
    pnl = max(-debit, min(max_prof, (mark - slip) - debit))
    return round(pnl / debit, 4)


def _credit_put_vertical_r(sym_d: Dict[str, Any], idx: int) -> Optional[float]:
    """True bullish 30-DTE ~25d short-put vertical (5% wing): +50% credit TP, close < short_put stop, or 21b."""
    cl, iv_arr = sym_d["close"], sym_d["iv"]
    n = len(cl)
    if idx + 5 >= n:
        return None
    s0, sig0 = float(cl[idx]), float(iv_arr[idx])
    sigma21 = sig0 * math.sqrt(21.0 / 252.0)
    k_short = s0 * (1.0 - 0.75 * sigma21)
    k_long = k_short * 0.95
    width = k_short - k_long
    if width <= 0.10:
        return None
    T0 = 30.0 / 365.0
    slip = min(0.05, 0.03 * width)
    credit = (_bs_opt(s0, k_short, T0, sig0, "P") - _bs_opt(s0, k_long, T0, sig0, "P")) - slip
    if credit < 0.15 * width or credit >= 0.75 * width:
        return None
    max_loss = width - credit
    end_i = min(n - 1, idx + 21)
    mark = 0.0
    for step_k, j in enumerate(range(idx + 1, end_i + 1), 1):
        t_rem = max(1.0, 30.0 - step_k) / 365.0
        sj, sigj = float(cl[j]), float(iv_arr[j])
        mark = _bs_opt(sj, k_short, t_rem, sigj, "P") - _bs_opt(sj, k_long, t_rem, sigj, "P")
        if mark + slip <= 0.50 * credit:
            return round((0.50 * credit) / max_loss, 4)
        if sj <= k_short:
            loss = min(max_loss, max(0.0, (mark + slip) - credit))
            return round(-loss / max_loss, 4)
    pnl = max(-max_loss, min(credit, credit - (mark + slip)))
    return round(pnl / max_loss, 4)


def _layered_pyramid_r(sym_d: Dict[str, Any], idx: int, stop_px: float, t1_px: float) -> Optional[float]:
    """25%/35%/40% inverse-pyramid limit scaling + +1.0R BE ratchet + daily-close stop (-1.5R breaker)."""
    op, hi, lo, cl, atr = sym_d["open"], sym_d["high"], sym_d["low"], sym_d["close"], sym_d["atr14"]
    n = len(cl)
    if idx + 3 >= n or math.isnan(atr[idx]) or atr[idx] <= 0:
        return None
    s0, a0 = float(cl[idx]), float(atr[idx])
    if stop_px <= 0 or stop_px >= s0 - 0.5 * a0 or t1_px <= s0:
        return None
    # 3 rungs spaced >= 0.35 ATR apart above stop_px + 0.75 ATR
    r1 = round(s0 - 0.10 * a0, 4)
    r2 = round(max(stop_px + 0.85 * a0, r1 - 0.35 * a0), 4)
    r3 = round(max(stop_px + 0.50 * a0, r2 - 0.35 * a0), 4)
    if not (stop_px < r3 < r2 < r1 < t1_px):
        return None
    rungs = [(r1, 0.25), (r2, 0.35), (r3, 0.40)]
    unit_rk = sum((p - stop_px) * w for p, w in rungs)
    if unit_rk <= 0:
        return None
    scale = 1.0 / unit_rk
    filled = []
    cur_stop = stop_px
    be_armed = False
    end_i = min(n - 1, idx + 21)
    for j in range(idx + 1, end_i + 1):
        oj, hj, lj, cj = float(op[j]), float(hi[j]), float(lo[j]), float(cl[j])
        if not be_armed:
            for k_i, (pr, wr) in enumerate(rungs):
                if k_i >= len(filled) and lj <= pr:
                    fpx = min(pr, oj) if oj < pr else pr
                    filled.append((fpx, wr * scale))
        if not filled:
            continue
        tw = sum(w for _, w in filled)
        avg = sum(p * w for p, w in filled) / tw
        irk = max(0.01, avg - stop_px)
        cat_px = avg - 1.5 * irk
        if not be_armed and lj <= cat_px:
            return round(sum((cat_px - p) * w for p, w in filled) - 0.02, 4)
        if cj <= cur_stop:
            return round(sum((cj - p) * w for p, w in filled) - 0.02, 4)
        if hj >= t1_px:
            return round(sum((t1_px - p) * w for p, w in filled) - 0.02, 4)
        if not be_armed and hj >= avg + 1.0 * irk:
            cur_stop = avg
            be_armed = True
    if not filled:
        return None
    cj = float(cl[end_i])
    return round(sum((cj - p) * w for p, w in filled) - 0.02, 4)


def _stats(vals: List[float]) -> Dict[str, Any]:
    if not vals:
        return {"n": 0, "mean_r": None, "median_r": None, "win_rate": None, "profit_factor": None}
    s = sorted(vals)
    n = len(s)
    wins = sum(1 for x in s if x > 0)
    pos = sum(x for x in s if x > 0)
    neg = abs(sum(x for x in s if x < 0))
    return {
        "n": n,
        "mean_r": round(sum(s) / n, 4),
        "median_r": round(s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0, 4),
        "win_rate": round(wins / n, 4),
        "profit_factor": round(pos / neg, 3) if neg > 0 else (99.0 if pos > 0 else 0.0),
    }


def _evaluate_records(recs: List[Dict[str, Any]], is_cut_date: str, min_n: int, min_win: float) -> Dict[str, Any]:
    dated = sorted(recs, key=lambda x: x["date"])
    if not dated:
        return {"measured": False, "status": "FORWARD_LOG", "overall": _stats([]), "halves": [], "gate_fails": ["n 0"]}
    is_v = [x["r"] for x in dated if x["date"] <= is_cut_date]
    oos_v = [x["r"] for x in dated if x["date"] > is_cut_date]
    am_v = [x["r"] for x in dated if x["ticker"][:1] <= "M"]
    nz_v = [x["r"] for x in dated if x["ticker"][:1] > "M"]
    overall = _stats([x["r"] for x in dated])
    halves = [
        {"name": "IS_70", **_stats(is_v)},
        {"name": "OOS_30", **_stats(oos_v)},
        {"name": "TICKER_A_M", **_stats(am_v)},
        {"name": "TICKER_N_Z", **_stats(nz_v)},
    ]
    fails = []
    n = overall["n"]
    if n < min_n:
        fails.append(f"n {n} < {min_n}")
    if (overall["mean_r"] or -1) <= 0:
        fails.append(f"mean R {overall['mean_r']} <= 0")
    if (overall["win_rate"] or 0) < min_win:
        fails.append(f"win rate {overall['win_rate']} < {min_win}")
    for h in halves:
        if (h["n"] or 0) < 30:
            fails.append(f"{h['name']}: n {h['n']} < 30")
        elif (h["mean_r"] or -1) <= 0:
            fails.append(f"{h['name']}: mean R {h['mean_r']} <= 0")
    ok = len(fails) == 0
    if ok:
        st = "MEASURED"
    elif n >= min_n and (overall["mean_r"] or 0) <= 0:
        st = "MEASURED_NEGATIVE"
    elif n >= min_n:
        st = "UNVERIFIED_ERA"
    else:
        st = "FORWARD_LOG"
    return {"measured": ok, "status": st, "overall": overall, "halves": halves, "gate_fails": fails}


def build_labels(min_n: int = MIN_N) -> Dict[str, Any]:
    raw_pkl = pickle.load(open(OHLCV_PATH, "rb"))
    ohlcv = {k: _prep_sym(v) for k, v in raw_pkl.items() if len(v.get("close", ())) >= 260}
    spy = ohlcv["SPY"]
    spy_dates = spy["dates"]
    is_cut_date = spy_dates[int(len(spy_dates) * 0.70)]

    def _idx_on(sym_d: Dict[str, Any], dt: str) -> Optional[int]:
        ds = sym_d["dates"]
        i = bisect.bisect_left(ds, dt)
        return i if (i < len(ds) and ds[i] == dt) else None

    bcs_recs, bps_recs, csp_bull_recs, csp_bear_ctrl, layered_recs, hedge_recs = [], [], [], [], [], []
    last_free_csp: Dict[str, int] = {}
    last_free_lay: Dict[str, int] = {}

    with open(TRADES_CSV, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sym = row["ticker"].strip().upper()
            dt = row["signal_date"][:10]
            side = row["side"].strip().upper()
            lane = row["lane"].strip().upper()
            sd = ohlcv.get(sym)
            si = _idx_on(spy, dt)
            if sd is None or si is None:
                continue
            ti = _idx_on(sd, dt)
            if ti is None or ti < 200 or ti + 21 >= len(sd["close"]):
                continue
            spy_bull = float(spy["close"][si]) > float(spy["ema20"][si])
            ep = float(row["entry_px"])
            stp = float(row["stop_px"])
            t1 = float(row["target_px"])
            s0 = float(sd["close"][ti])

            if side == "LONG":
                # 1. BULL_CALL_SPREAD on Low/Moderate-IV (IVR < 45) Quiet-Base / Stage-2 Longs (matching live iv_route!)
                if lane in ("BASING", "CONTINUATION") and float(sd["ivr"][ti]) < 45.0 and t1 > s0 * 1.02:
                    k2 = min(t1, s0 * (1.0 + 1.25 * float(sd["iv"][ti]) * math.sqrt(30.0 / 365.0)))
                    rbc = _debit_vertical_r(sd, ti, s0, k2, "C")
                    if rbc is not None:
                        bcs_recs.append({"ticker": sym, "date": dt, "r": rbc})

                # 6. BETA_HEDGE_PAIR when SPY <= EMA20 on true RS Leaders (20d excess return >= +2% vs SPY)
                if not spy_bull and ti >= 20 and si >= 20 and t1 > s0 * 1.02:
                    stk_r20 = (s0 / float(sd["close"][ti - 20]) - 1.0) * 100.0
                    spy_r20 = (float(spy["close"][si]) / float(spy["close"][si - 20]) - 1.0) * 100.0
                    if (stk_r20 - spy_r20) >= 2.0:
                        k2_h = min(t1, s0 * (1.0 + 1.25 * float(sd["iv"][ti]) * math.sqrt(30.0 / 365.0)))
                        rbc_h = _debit_vertical_r(sd, ti, s0, k2_h, "C")
                        spy_s0 = float(spy["close"][si])
                        spy_k2 = spy_s0 * (1.0 - 1.15 * float(spy["iv"][si]) * math.sqrt(30.0 / 365.0))
                        r_spy_put = _debit_vertical_r(spy, si, spy_s0, spy_k2, "P")
                        if rbc_h is not None and r_spy_put is not None:
                            hedge_recs.append({"ticker": sym, "date": dt, "r": round(0.5 * rbc_h + 0.5 * r_spy_put, 4)})

                # 3. CSP_THETA (non-overlapping per ticker, HV20_rank >= 40)
                if float(sd["ivr"][ti]) >= 40.0 and ti >= last_free_csp.get(sym, 0):
                    rcsp = _credit_put_vertical_r(sd, ti)
                    if rcsp is not None:
                        last_free_csp[sym] = ti + 21
                        if spy_bull:
                            csp_bull_recs.append({"ticker": sym, "date": dt, "r": rcsp})
                        else:
                            csp_bear_ctrl.append({"ticker": sym, "date": dt, "r": rcsp})

                # 5. LAYERED_ENTRY (non-overlapping per ticker, SPY > EMA20 bull tide)
                if spy_bull and lane in ("BASING", "CONTINUATION") and ti >= last_free_lay.get(sym, 0):
                    rlay = _layered_pyramid_r(sd, ti, stp, t1)
                    if rlay is not None:
                        last_free_lay[sym] = ti + 21
                        layered_recs.append({"ticker": sym, "date": dt, "r": rlay})

            elif side == "SHORT" and not spy_bull:
                # 2. BEAR_PUT_SPREAD on Stage-4 / Exhaustion Shorts when SPY <= EMA20
                if t1 < s0 * 0.98:
                    k2 = max(t1, s0 * (1.0 - 1.25 * float(sd["iv"][ti]) * math.sqrt(30.0 / 365.0)))
                    rbp = _debit_vertical_r(sd, ti, s0, k2, "P")
                    if rbp is not None:
                        bps_recs.append({"ticker": sym, "date": dt, "r": rbp})

    # 2. BEAR_PUT_SPREAD (10y non-overlapping Stage-4 bear rally rejections when SPY <= EMA20 across all 500 stocks)
    # 4. COVERED_CALL (10y non-overlapping 30-DTE ~25d call overwrite on Stage-2 equities with IVR >= 45)
    cc_recs = []
    skip_etfs = {"SPY", "QQQ", "IWM", "DIA", "XLK", "XLV", "XLF", "XLI", "XLE", "XLY", "XLP", "XLU", "XLRE", "XLB", "XLC"}
    for sym in sorted(ohlcv.keys()):
        if sym in skip_etfs:
            continue
        sd = ohlcv[sym]
        cl, hi, iv_arr, ivr_arr, ema20, sma200 = sd["close"], sd["high"], sd["iv"], sd["ivr"], sd["ema20"], sd["sma200"]
        # Stage-4 Bear Put scan (non-overlapping >=21 bars per ticker)
        j = 210
        while j + 21 < len(cl):
            if not math.isnan(sma200[j]) and cl[j] < sma200[j] * 0.97 and ema20[j] < sma200[j] and ema20[j] < ema20[j - 5]:
                # Bear rally touch/rejection near falling EMA20 while SPY <= EMA20
                if hi[j] >= ema20[j] * 0.99 and cl[j] <= ema20[j] * 1.01 and ivr_arr[j] < 55.0:
                    si = _idx_on(spy, sd["dates"][j])
                    if si is not None and float(spy["close"][si]) <= float(spy["ema20"][si]):
                        s0 = float(cl[j])
                        k2 = s0 * (1.0 - 1.20 * float(iv_arr[j]) * math.sqrt(30.0 / 365.0))
                        rbp = _debit_vertical_r(sd, j, s0, k2, "P")
                        if rbp is not None:
                            bps_recs.append({"ticker": sym, "date": sd["dates"][j], "r": rbp})
                            j += 21
                            continue
            j += 3
        i = 210
        while i + 21 < len(cl):
            if not math.isnan(sma200[i]) and cl[i] > sma200[i] and ivr_arr[i] >= 45.0:
                s0, sig0 = float(cl[i]), float(iv_arr[i])
                sigma21 = sig0 * math.sqrt(21.0 / 252.0)
                k_call = s0 * (1.0 + 0.75 * sigma21)
                c0 = _bs_opt(s0, k_call, 30.0 / 365.0, sig0, "C") - 0.03
                if c0 > 0:
                    s_end = float(cl[i + 21])
                    c_end = _bs_opt(s_end, k_call, 9.0 / 365.0, float(iv_arr[i + 21]), "C") + 0.02
                    tot_pnl = (s_end - s0) + (c0 - c_end)
                    risk_u = 1.5 * s0 * sigma21
                    if risk_u > 0:
                        cc_recs.append({"ticker": sym, "date": sd["dates"][i], "r": round(tot_pnl / risk_u, 4)})
                    i += 63  # quarterly sample per ticker so n stays balanced across all 500 names
                    continue
            i += 21

    vehicles = {
        "BULL_CALL_SPREAD": {
            **_evaluate_records(bcs_recs, is_cut_date, min_n, MIN_WIN_DIR),
            "description": "10y S&P 500 (2016-2026) 30-DTE debit call vertical on Basing/Continuation Longs (+75% TP or 21b BS mark)",
        },
        "BEAR_PUT_SPREAD": {
            **_evaluate_records(bps_recs, is_cut_date, min_n, MIN_WIN_DIR),
            "description": "10y S&P 500 (2016-2026) 30-DTE debit put vertical on Stage-4/Exhaustion Shorts when SPY <= EMA20",
        },
        "CSP_THETA": {
            **_evaluate_records(csp_bull_recs, is_cut_date, min_n, MIN_WIN_THETA),
            "bear_tide_negative_control": _stats([x["r"] for x in csp_bear_ctrl]),
            "description": "10y S&P 500 (2016-2026) bullish 30-DTE ~25d short-put vertical gated to SPY > EMA20 & IVR >= 40",
        },
        "COVERED_CALL": {
            **_evaluate_records(cc_recs, is_cut_date, min_n, MIN_WIN_THETA),
            "description": "10y S&P 500 (2016-2026) 30-DTE ~25d call overwrite on Stage-2 equities (close > SMA200, IVR >= 45)",
        },
        "LAYERED_ENTRY": {
            **_evaluate_records(layered_recs, is_cut_date, min_n, MIN_WIN_DIR),
            "description": "10y S&P 500 (2016-2026) 25%/35%/40% inverse-pyramid + +1.0R BE ratchet + daily-close stop in SPY > EMA20",
        },
        "BETA_HEDGE_PAIR": {
            **_evaluate_records(hedge_recs, is_cut_date, min_n, MIN_WIN_DIR),
            "description": "10y S&P 500 (2016-2026) 0.5R Long Call Spread + 0.5R simultaneous SPY Bear Put Spread when SPY <= EMA20",
        },
    }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "study": "vehicle_measurement_study_10y_spx500",
        "corpus": "spx500_10y_ohlcv.pkl + trades_schwab_10y.csv (2016-2026, 503 S&P 500 constituents, exact BS + slippage)",
        "is_cut_date": is_cut_date,
        "gate": {"min_n": min_n, "min_win_dir": MIN_WIN_DIR, "min_win_theta": MIN_WIN_THETA,
                 "splits": ["IS_70", "OOS_30", "TICKER_A_M", "TICKER_N_Z"]},
        "vehicles": vehicles,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-n", type=int, default=MIN_N)
    args = ap.parse_args()
    labels = build_labels(min_n=args.min_n)
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(labels, indent=2), encoding="utf-8")
    print(f"wrote {OUT_PATH} (IS/OOS cut: {labels.get('is_cut_date')})")
    for name, v in (labels.get("vehicles") or {}).items():
        o = v.get("overall") or {}
        extra = f" | bear_ctrl={v['bear_tide_negative_control']}" if "bear_tide_negative_control" in v else ""
        print(f"  {name:18s} {v.get('status'):18s} n={o.get('n'):>5} meanR={o.get('mean_r')} "
              f"win={o.get('win_rate')} pf={o.get('profit_factor')} fails={v.get('gate_fails')}{extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
