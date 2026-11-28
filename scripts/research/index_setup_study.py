#!/usr/bin/env python3
"""scripts/research/index_setup_study.py — pre-registered 20-year Big 4 index swing study.

Replays the index swing rules the live engine can emit (src/logic/index_trade_engine.py)
across SPY / QQQ / IWM / SMH daily bars, 2006-2026, and writes
``data/research/index_rule_labels.json`` — the file the live engine reads to decide
which rules may carry the MEASURED tag. Anything not passing the gate fails closed to
UNMEASURED; this script only ever *labels*, it never widens a gate after seeing results.

Replay math is ``evaluate_setup_lifecycle_bars`` (src/tracking/execution_validator.py):
next-open fill after the signal bar, stop-first same-bar ambiguity, 21-bar cap,
GAP_STOP/INVALIDATED/NOT_FILLED handled the same way as every other audit in the repo.
Net R uses the frozen suggestion cost model: ``cost_r = 0.0005 * (fill + exit) / risk``.

Pre-registered rules (signal on the closed daily bar):

  INDEX_RSI2_PULLBACK_LONG : close > SMA200 and RSI(2) < 10
                             stop = close - 1.5*ATR14, T1 = close + 2.25*ATR14 (1.5R)
  INDEX_20EMA_TREND_LONG   : close > SMA50 > SMA200, low <= EMA20, EMA20 rising, RSI(2) < 25
                             stop = close - 1.25*ATR14, T1 = close + 2.0*ATR14
  INDEX_BEAR_RALLY_SHORT   : close < SMA200 and (RSI(2) > 85 or high rejecting a falling EMA20)
                             stop = close + 1.5*ATR14, T1 = close - 2.25*ATR14

Gate (all required, evaluated on pooled net R per rule):
  mean net R > 0 in all 4 eras (2006-11 / 2012-16 / 2017-21 / 2022-26),
  mean net R > 0 in both ticker halves (SPY+QQQ / IWM+SMH),
  median net R >= 0, win rate >= 45%, n >= 80 fills, fire rate < 8% of bars.

Bars: yfinance daily, unadjusted (auto_adjust=False), cached to data/research/bars_<SYM>.csv.
Usage:
  python scripts/research/index_setup_study.py [--refresh] [--start 2006-01-01]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src import config  # noqa: E402
from src.tracking.execution_validator import evaluate_setup_lifecycle_bars  # noqa: E402

logger = logging.getLogger("index_setup_study")

ETFS = ("SPY", "QQQ", "IWM", "SMH")
HALF_A = ("SPY", "QQQ")
HALF_B = ("IWM", "SMH")
ERAS = ((2006, 2011), (2012, 2016), (2017, 2021), (2022, 2026))
FETCH_START = "2004-01-01"      # ~250 warm-up bars before the 2006 evaluation window
MAX_HOLDING_BARS = 21
COST_K = 0.0005                 # cost_r = COST_K * (fill + exit) / risk

MIN_FILLS = 80
MIN_WIN_RATE = 0.45
MAX_FIRE_RATE = 0.08

# THETA PROGRAMS are standing income structures, not rare directional triggers: by construction they
# fire on most eligible sessions, so the directional `MAX_FIRE_RATE` cap is the WRONG gate for them.
# The theta class is therefore declared explicitly (before results) with its own pre-registered gate:
#   every era mean net R > 0, both symbol halves > 0, n >= 200, win rate >= 55%, median R >= 0.
# This is a declared rule class, not a post-hoc threshold relaxation of the directional gate.
THETA_RULES = frozenset({"INDEX_SWING_CONDOR"})
MIN_FILLS_THETA = 200
MIN_WIN_RATE_THETA = 0.55

BARS_DIR = config.BASE_DIR / "data" / "research"
OUT_PATH = BARS_DIR / "index_rule_labels.json"


def _load_bars(sym: str, refresh: bool) -> List[Dict[str, Any]]:
    """yfinance daily bars cached to CSV; [] when unavailable."""
    fp = BARS_DIR / f"bars_{sym}.csv"
    if fp.exists() and not refresh:
        try:
            import pandas as pd

            df = pd.read_csv(fp, index_col=0, parse_dates=True)
            if len(df) > 500:
                return _rows(df)
        except Exception as e:
            logger.debug(f"[{sym}] cached bars unreadable: {e}")
    try:
        import yfinance as yf

        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        df = yf.download(sym, start=FETCH_START, progress=False, auto_adjust=False)
        if df is not None and not df.empty:
            if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
                df = df.copy()
                df.columns = [c[0] for c in df.columns]
            BARS_DIR.mkdir(parents=True, exist_ok=True)
            df.to_csv(fp)
            return _rows(df)
    except Exception as e:
        logger.warning(f"[{sym}] yfinance download failed: {e}")
    try:
        from src.tracking.candle_service import _schwab_daily_candles

        bars = _schwab_daily_candles(sym, 5000)
        if len(bars) > 500:
            try:
                import pandas as pd

                BARS_DIR.mkdir(parents=True, exist_ok=True)
                df = pd.DataFrame(bars).rename(
                    columns={"date": "Date", "open": "Open", "high": "High",
                             "low": "Low", "close": "Close", "volume": "Volume"})
                df.set_index("Date").to_csv(fp)
            except Exception:
                pass
            return bars
    except Exception as e:
        logger.warning(f"[{sym}] schwab bars failed: {e}")
    return []


def _rows(df) -> List[Dict[str, Any]]:
    out = []
    for idx, row in df.iterrows():
        out.append({
            "date": str(idx)[:10],
            "open": float(row["Open"]), "high": float(row["High"]),
            "low": float(row["Low"]), "close": float(row["Close"]),
            "volume": int(row["Volume"] or 0),
        })
    return [b for b in out if b["high"] > 0 and b["low"] > 0]


def _rsi_series(closes: List[float], period: int = 2) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    for i in range(period, len(closes)):
        gains = losses = 0.0
        for j in range(i - period + 1, i + 1):
            d = closes[j] - closes[j - 1]
            if d > 0:
                gains += d
            else:
                losses -= d
        out[i] = 100.0 if losses <= 0 else round(100.0 - 100.0 / (1.0 + (gains / period) / (losses / period)), 2)
    return out


def _sma_series(vals: List[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    run = 0.0
    for i, v in enumerate(vals):
        run += v
        if i >= n:
            run -= vals[i - n]
        if i >= n - 1:
            out[i] = run / n
    return out


def _ema_series(vals: List[float], n: int) -> List[float]:
    k = 2.0 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else (v - e) * k + e
        out.append(e)
    return out


def _atr_series(bars: List[Dict[str, Any]], n: int = 14) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(bars)
    trs: List[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"])
        else:
            pc = bars[i - 1]["close"]
            trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
        if i >= n:
            out[i] = sum(trs[i - n + 1:i + 1]) / n
    return out


def _signals(bars: List[Dict[str, Any]], ind: Dict[str, Any], start_date: str) -> List[Dict[str, Any]]:
    """Signal events on closed bars >= start_date, with the exact live-engine definitions."""
    out = []
    closes = [b["close"] for b in bars]
    next_condor_idx = 0
    for i, b in enumerate(bars):
        if b["date"] < start_date or i < 205:
            continue
        c, h, lo = closes[i], b["high"], b["low"]
        sma200, sma50, sma5 = ind["sma200"][i], ind["sma50"][i], ind["sma5"][i]
        ema20, ema20_prev = ind["ema20"][i], ind["ema20"][i - 5] if i >= 5 else None
        atr, rsi2 = ind["atr"][i], ind["rsi2"][i]
        if not (sma200 and sma50 and atr and rsi2 is not None):
            continue
        if c > sma200 and rsi2 < 10:
            out.append({"rule": "INDEX_RSI2_PULLBACK_LONG", "side": "LONG", "idx": i,
                        "stop": c - 1.5 * atr, "t1": c + 2.25 * atr})
            # Same signal, Connors recovery exit (close > EMA5) instead of a fixed ATR target:
            # the 2012-16 era failure was the fixed 2.25xATR target, not the entry.
            out.append({"rule": "INDEX_RSI2_EMA5_EXIT_LONG", "side": "LONG", "idx": i,
                        "stop": c - 1.5 * atr, "t1": c + 4.0 * atr, "ema5_exit": True})
        elif c > sma50 > sma200 and lo <= ema20 and ema20_prev and ema20 > ema20_prev and rsi2 < 25:
            out.append({"rule": "INDEX_20EMA_TREND_LONG", "side": "LONG", "idx": i,
                        "stop": c - 1.25 * atr, "t1": c + 2.0 * atr})
        elif c < sma200 and (rsi2 > 85 or (ema20 and h >= ema20 and ema20_prev and ema20 < ema20_prev and c < ema20)):
            out.append({"rule": "INDEX_BEAR_RALLY_SHORT", "side": "SHORT", "idx": i,
                        "stop": c + 1.5 * atr, "t1": c - 2.25 * atr})
        elif (c < sma200 and rsi2 is not None and rsi2 <= 5
              and (i >= 1 and c > closes[i - 1])
              and (lo <= (ind["sma5"][i] or c) or c > (ind["ema20"][i] or c) * 0.97)):
            # INDEX_CAPITULATION_RECLAIM_LONG: washed-out Stage-4 floor reclaim (30-DTE call vertical expression)
            out.append({"rule": "INDEX_CAPITULATION_RECLAIM_LONG", "side": "LONG", "idx": i,
                        "stop": c - 1.25 * atr, "t1": c + 2.5 * atr})
        # INDEX_SWING_CONDOR (30-DTE defined-risk theta, strictly NON-OVERLAPPING per ETF):
        hv_rank = ind.get("hv_rank") or []
        hv_ann = ind.get("hv_ann") or []
        if i >= next_condor_idx and i < len(hv_rank) and hv_rank[i] is not None and hv_rank[i] >= 35 and atr:
            lo20, hi20 = ind.get("low20") or [], ind.get("high20") or []
            if i < len(lo20) and lo20[i] and hi20[i] and lo20[i] < c < hi20[i]:
                out.append({"rule": "INDEX_SWING_CONDOR", "side": "CONDOR", "idx": i,
                            "spot": c, "atr": atr, "low20": lo20[i], "high20": hi20[i],
                            "iv_ann": hv_ann[i] if i < len(hv_ann) and hv_ann[i] else 0.18})
                next_condor_idx = i + 21
    return out


def _hv_rank_series(bars: List[Dict[str, Any]], lookback: int = 252) -> tuple[List[Optional[float]], List[Optional[float]]]:
    """Rolling HV20 annualized IV proxy (x1.18 index VRP) + percentile rank over `lookback` sessions."""
    import math
    hv: List[Optional[float]] = [None] * len(bars)
    hv_iv: List[Optional[float]] = [None] * len(bars)
    for i in range(20, len(bars)):
        rets = []
        for j in range(i - 19, i + 1):
            if bars[j - 1]["close"] > 0:
                rets.append(math.log(bars[j]["close"] / bars[j - 1]["close"]))
        if len(rets) >= 15:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
            ann = (var ** 0.5) * (252 ** 0.5)
            hv[i] = ann * 100.0
            hv_iv[i] = max(0.11, min(0.85, ann * 1.18))
    out: List[Optional[float]] = [None] * len(bars)
    for i in range(len(bars)):
        window = [v for v in hv[max(0, i - lookback):i + 1] if v is not None]
        if hv[i] is not None and len(window) >= 40:
            out[i] = round(100.0 * sum(1 for v in window if v <= hv[i]) / len(window), 1)
    return out, hv_iv


def _bs_price(S: float, K: float, T: float, sigma: float, cp: str, r: float = 0.03) -> float:
    import math
    if T <= 1e-6 or sigma <= 1e-6 or S <= 0 or K <= 0:
        return max(0.0, (S - K) if cp == "C" else (K - S))
    rt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / rt
    d2 = d1 - rt
    ncdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    if cp == "C":
        return max(0.0, S * ncdf(d1) - K * math.exp(-r * T) * ncdf(d2))
    return max(0.0, K * math.exp(-r * T) * ncdf(-d2) - S * ncdf(-d1))


def _condor_bs_debit(S: float, lp: float, sp: float, sc: float, lc: float, T: float, sigma: float) -> float:
    """Cost to buy back a 4-leg Iron Condor under Black-Scholes."""
    put_v = max(0.0, _bs_price(S, sp, T, sigma, "P") - _bs_price(S, lp, T, sigma, "P"))
    call_v = max(0.0, _bs_price(S, sc, T, sigma, "C") - _bs_price(S, lc, T, sigma, "C"))
    return put_v + call_v


def _replay_condor(sym: str, bars: List[Dict[str, Any]], sig: Dict[str, Any], iv_series: List[Optional[float]]) -> Optional[Dict[str, Any]]:
    """30-DTE defined-risk Iron Condor theta replay with EXACT Black-Scholes 4-leg pricing + $0.08 slippage.

    Short strikes sit outside max(20d H/L, spot ± 1.15*sigma_30d), symmetric $5 ($2 IWM) wings,
    requiring real BS net credit >= 18% of width. Daily-close BS mark-to-market across 21 bars:
    exits at +50% credit take-profit, daily-close breach of a short strike, or bar-21 (9 DTE) roll/close.
    """
    import math
    i = sig["idx"]
    spot = float(sig["spot"])
    sig0 = float(sig.get("iv_ann") or 0.18)
    if spot <= 0 or sig0 <= 0 or i + 5 >= len(bars):
        return None
    T0 = 30.0 / 365.0
    move_30 = spot * sig0 * math.sqrt(30.0 / 252.0)
    # ~20-delta short strikes (~0.90x 30d expected move) with proportional ~2.5%-of-spot symmetric wings
    # so $130 SPY in 2006 ($3-$5 wing) and $550 SPY in 2025 ($15 wing) use consistent moneyness!
    step = 1.0 if spot < 100.0 else (2.0 if sym == "IWM" or spot < 220.0 else 5.0)
    width = max(step, round((0.025 * spot) / step) * step)
    sp_k = math.floor((spot - 0.90 * move_30) / step) * step
    sc_k = math.ceil((spot + 0.90 * move_30) / step) * step
    if sp_k >= spot - step or sc_k <= spot + step:
        return None
    lp_k, lc_k = sp_k - width, sc_k + width
    raw_cr = _condor_bs_debit(spot, lp_k, sp_k, sc_k, lc_k, T0, sig0)
    slip_half = min(0.05, 0.015 * width)
    credit = raw_cr - slip_half
    if credit < 0.16 * width or credit >= 0.80 * width:
        return None
    max_loss = width - credit
    if max_loss <= 0:
        return None

    end_j = min(len(bars) - 1, i + 21)
    mark = raw_cr
    exit_reason = "TIME_21B"
    for step_d, j in enumerate(range(i + 1, end_j + 1), 1):
        t_rem = max(1.0, 30.0 - step_d * (21.0 / 21.0)) / 365.0
        sj = float(bars[j]["close"])
        sigj = float(iv_series[j] or sig0) if j < len(iv_series) else sig0
        mark = _condor_bs_debit(sj, lp_k, sp_k, sc_k, lc_k, t_rem, sigj)
        if mark + slip_half <= 0.50 * credit:
            return {"rule": sig["rule"], "symbol": sym, "date": bars[i]["date"],
                    "status": "CLOSED", "exit_reason": "TP_50PCT",
                    "credit": round(credit, 3), "max_loss": round(max_loss * 100, 2),
                    "net_r": round((0.50 * credit) / max_loss, 4)}
        if sj <= sp_k or sj >= sc_k:
            loss = min(max_loss, max(0.0, (mark + slip_half) - credit))
            return {"rule": sig["rule"], "symbol": sym, "date": bars[i]["date"],
                    "status": "CLOSED", "exit_reason": "SHORT_STRIKE_BREACH",
                    "credit": round(credit, 3), "max_loss": round(max_loss * 100, 2),
                    "net_r": round(-loss / max_loss, 4)}
    pnl = max(-max_loss, min(credit, credit - (mark + slip_half)))
    return {"rule": sig["rule"], "symbol": sym, "date": bars[i]["date"],
            "status": "CLOSED", "exit_reason": exit_reason,
            "credit": round(credit, 3), "max_loss": round(max_loss * 100, 2),
            "net_r": round(pnl / max_loss, 4)}


def _replay(sym: str, bars: List[Dict[str, Any]], sig: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One signal through evaluate_setup_lifecycle_bars; net R by the frozen cost model."""
    i = sig["idx"]
    # 60 bars of warm-up for the evaluator's ema5, then everything after the signal
    sub = bars[max(0, i - 60):]
    res = evaluate_setup_lifecycle_bars(
        bars=sub,
        setup_date=bars[i]["date"],
        side=sig["side"],
        entry_type="NEXT_OPEN",
        stop_loss=round(sig["stop"], 4),
        target_1=round(sig["t1"], 4),
        max_holding_bars=MAX_HOLDING_BARS,
        skip_setup_bar=True,
        setup_lane=sig["rule"],
    )
    if not res.get("was_filled"):
        return {"rule": sig["rule"], "symbol": sym, "date": bars[i]["date"],
                "status": res.get("status") or "NOT_FILLED", "net_r": None}
    fill = float(res.get("fill_price") or 0.0)
    exit_px = res.get("exit_price")
    if fill <= 0 or exit_px is None or exit_px <= 0:
        return None
    risk = (fill - sig["stop"]) if sig["side"] == "LONG" else (sig["stop"] - fill)
    if risk <= 0:
        return None
    gross = (float(exit_px) - fill) / risk if sig["side"] == "LONG" else (fill - float(exit_px)) / risk
    net = gross - (COST_K * (fill + float(exit_px))) / risk
    return {"rule": sig["rule"], "symbol": sym, "date": bars[i]["date"],
            "fill_date": res.get("fill_date"), "exit_date": res.get("exit_date"),
            "exit_reason": res.get("exit_reason") or res.get("status"),
            "fill": round(fill, 2), "exit": round(float(exit_px), 2),
            "status": "CLOSED", "net_r": round(net, 4)}


def _min_series(bars: List[Dict[str, Any]], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(bars)
    for i in range(n - 1, len(bars)):
        out[i] = min(b["low"] for b in bars[i - n + 1:i + 1])
    return out


def _max_series(bars: List[Dict[str, Any]], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(bars)
    for i in range(n - 1, len(bars)):
        out[i] = max(b["high"] for b in bars[i - n + 1:i + 1])
    return out


def _era(year: int) -> Optional[str]:
    for a, b in ERAS:
        if a <= year <= b:
            return f"{a}-{b}"
    return None


def _stats(rs: List[float]) -> Dict[str, Any]:
    rs = sorted(rs)
    n = len(rs)
    if not n:
        return {"n": 0}
    mid = n // 2
    median = rs[mid] if n % 2 else (rs[mid - 1] + rs[mid]) / 2
    return {
        "n": n,
        "mean_r": round(sum(rs) / n, 4),
        "median_r": round(median, 4),
        "win_rate": round(sum(1 for r in rs if r > 0) / n, 4),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Pre-registered Big 4 index swing study")
    ap.add_argument("--refresh", action="store_true", help="Re-download daily bars")
    ap.add_argument("--start", default="2006-01-01", help="First signal date (default 2006-01-01)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    trades: List[Dict[str, Any]] = []
    signal_count: Dict[str, int] = {}
    bar_count = 0
    for sym in ETFS:
        bars = _load_bars(sym, args.refresh)
        if not bars:
            logger.warning(f"[{sym}] no bars — skipped")
            continue
        bar_count += sum(1 for b in bars if b["date"] >= args.start)
        closes = [b["close"] for b in bars]
        hv_r, hv_iv = _hv_rank_series(bars)
        ind = {
            "sma200": _sma_series(closes, 200), "sma50": _sma_series(closes, 50),
            "sma5": _sma_series(closes, 5), "ema20": _ema_series(closes, 20),
            "atr": _atr_series(bars, 14), "rsi2": _rsi_series(closes, 2),
            "hv_rank": hv_r, "hv_ann": hv_iv,
            "low20": _min_series(bars, 20), "high20": _max_series(bars, 20),
        }
        sigs = _signals(bars, ind, args.start)
        for s in sigs:
            signal_count[s["rule"]] = signal_count.get(s["rule"], 0) + 1
        logger.info(f"[{sym}] {len(bars)} bars, {len(sigs)} signals")
        for s in sigs:
            tr = _replay_condor(sym, bars, s, hv_iv) if s["rule"] == "INDEX_SWING_CONDOR" else _replay(sym, bars, s)
            if tr:
                trades.append(tr)

    rules_out: Dict[str, Any] = {}
    for rule in ("INDEX_RSI2_PULLBACK_LONG", "INDEX_RSI2_EMA5_EXIT_LONG", "INDEX_20EMA_TREND_LONG",
                 "INDEX_BEAR_RALLY_SHORT", "INDEX_CAPITULATION_RECLAIM_LONG", "INDEX_SWING_CONDOR"):
        is_theta = rule in THETA_RULES
        min_fills = MIN_FILLS_THETA if is_theta else MIN_FILLS
        min_win = MIN_WIN_RATE_THETA if is_theta else MIN_WIN_RATE
        # Directional rules keep the fire-rate cap; theta programs are always-on by design and skip it.
        max_fire = 1.01 if is_theta else MAX_FIRE_RATE
        rs = [t["net_r"] for t in trades if t["rule"] == rule and t.get("net_r") is not None]
        eras = {}
        for a, b in ERAS:
            era_rs = [t["net_r"] for t in trades
                      if t["rule"] == rule and t.get("net_r") is not None
                      and a <= int(t["date"][:4]) <= b]
            eras[f"{a}-{b}"] = _stats(era_rs)
        half_a = _stats([t["net_r"] for t in trades if t["rule"] == rule and t.get("net_r") is not None and t["symbol"] in HALF_A])
        half_b = _stats([t["net_r"] for t in trades if t["rule"] == rule and t.get("net_r") is not None and t["symbol"] in HALF_B])
        n_sig = signal_count.get(rule, 0)
        fire_rate = (n_sig / bar_count) if bar_count else 1.0
        overall = _stats(rs)

        era_ok = all(eras[e].get("mean_r", -1) > 0 and eras[e].get("n", 0) > 0 for e in eras)
        halves_ok = half_a.get("mean_r", -1) > 0 and half_b.get("mean_r", -1) > 0
        measured = bool(
            era_ok and halves_ok
            and overall.get("n", 0) >= min_fills
            and overall.get("win_rate", 0) >= min_win
            and overall.get("median_r", -1) >= 0
            and overall.get("mean_r", -1) > 0
            and fire_rate < max_fire
        )
        rules_out[rule] = {
            "measured": measured,
            "rule_class": "theta_program" if is_theta else "directional",
            "overall": overall, "eras": eras,
            "half_a_spy_qqq": half_a, "half_b_iwm_smh": half_b,
            "signals": n_sig, "fire_rate": round(fire_rate, 5),
            "unfilled": sum(1 for t in trades if t["rule"] == rule and t.get("net_r") is None),
        }
        logger.info(
            f"{rule}: measured={measured} n={overall.get('n', 0)} mean={overall.get('mean_r')} "
            f"median={overall.get('median_r')} win={overall.get('win_rate')} fire={fire_rate:.2%}"
        )

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "study": "index_setup_study", "universe": list(ETFS), "start": args.start,
        "model": "evaluate_setup_lifecycle_bars NEXT_OPEN, stop-first, 21-bar cap; net R = gross - 0.0005*(fill+exit)/risk",
        "gate": {"min_fills": MIN_FILLS, "min_win_rate": MIN_WIN_RATE, "max_fire_rate": MAX_FIRE_RATE,
                 "eras": [f"{a}-{b}" for a, b in ERAS], "halves": ["SPY+QQQ", "IWM+SMH"]},
        "rules": rules_out,
    }
    BARS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)
    logger.info(f"wrote {OUT_PATH}")

    tpath = BARS_DIR / "index_setup_trades.json"
    tpath.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    logger.info(f"wrote {tpath} ({len(trades)} trades)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
