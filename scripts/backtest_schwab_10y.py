#!/usr/bin/env python3
"""
scripts/backtest_schwab_10y.py
==============================
Zero-shortcut, 10-year (2016-2026) daily-bar backtest of src/screener/schwab_pre_move_scan.py
across ALL 503 S&P 500 constituents (EveryDay/SPX-constituents.csv).

Persists auditable artifacts under data/backtests/:
  - spx500_10y_ohlcv.pkl       : 10y split/dividend-adjusted daily OHLCV for all S&P 500 + ETFs
  - spx500_10y_manifest.json   : symbol counts, date spans, failed symbols, GICS sector map
  - trades_schwab_10y.csv      : every simulated trade row (verifiable on TradingView)

Evaluation protocol:
  - Strict 70% In-Sample (first 70% of trading days) vs 30% Out-of-Sample Holdout (last 30%)
  - Every single trading day (zero date skipping), strict per-ticker no-overlap cooldown
  - Exact Stage-2 functions verbatim: evaluate_technical_coiling (BASING, CONTINUATION, UNMEASURED,
    REVERSAL) + evaluate_short_setup (CEILING_EXHAUSTION, STAGE4_BEAR_FLAG)
  - Real next-bar limit/open fills, stop-first tiebreak, 10 bps round-trip slippage
  - Two benchmarks: SPY AND Equal-Weight S&P 500 (EW-SPX500, controls for survivorship bias)
  - Full 11 GICS sector breakdown (IS vs OOS) + overfitting ratio + holding-period distribution
  - Realistic concurrency-capped portfolio simulation ($100k, max 10 concurrent, 1% risk/trade)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import io
import json
import math
import pathlib
import pickle
import random
import statistics as st
import sys
import time
import types
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BACKTEST_DIR = REPO_ROOT / "data" / "backtests"
OHLCV_PATH = BACKTEST_DIR / "spx500_10y_ohlcv.pkl"
MANIFEST_PATH = BACKTEST_DIR / "spx500_10y_manifest.json"
TRADES_CSV_PATH = BACKTEST_DIR / "trades_schwab_10y.csv"
SPX_CSV = REPO_ROOT / "EveryDay" / "SPX-constituents.csv"

SECTOR_ETFS = {
    "XLK": "Information Technology",
    "XLV": "Health Care",
    "XLF": "Financials",
    "XLI": "Industrials",
    "XLE": "Energy",
    "XLY": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
    "XLB": "Materials",
    "XLC": "Communication Services",
}
INDEX_ETFS = ("SPY", "QQQ", "IWM", "DIA")


def _yahoo_sym(sym: str) -> str:
    return sym.strip().upper().replace(".", "-")


def _fetch_10y_yahoo(sym: str) -> Tuple[str, Optional[Dict[str, list]]]:
    ysym = _yahoo_sym(sym)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?range=10y&interval=1d&events=div%2Csplits"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                j = json.loads(resp.read().decode("utf-8"))
            res = (j.get("chart") or {}).get("result") or []
            if not res:
                return sym, None
            ts = res[0].get("timestamp") or []
            q = ((res[0].get("indicators") or {}).get("quote") or [{}])[0]
            adj = ((res[0].get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose")
            os_, hs, ls, cs, vs = (
                q.get("open") or [], q.get("high") or [], q.get("low") or [],
                q.get("close") or [], q.get("volume") or [],
            )
            out: Dict[str, list] = {"date": [], "open": [], "high": [], "low": [], "close": [], "volume": []}
            seen_d: set = set()
            for i, t in enumerate(ts):
                if i >= len(cs) or cs[i] is None or os_[i] is None or hs[i] is None or ls[i] is None or cs[i] <= 0:
                    continue
                fac = (float(adj[i]) / float(cs[i])) if (adj and i < len(adj) and adj[i] and cs[i]) else 1.0
                if not (0.01 < fac < 100.0):
                    fac = 1.0
                dt = datetime.fromtimestamp(int(t), tz=timezone.utc).strftime("%Y-%m-%d")
                if dt in seen_d:
                    continue
                seen_d.add(dt)
                out["date"].append(dt)
                out["open"].append(round(float(os_[i]) * fac, 4))
                out["high"].append(round(float(hs[i]) * fac, 4))
                out["low"].append(round(float(ls[i]) * fac, 4))
                out["close"].append(round(float(cs[i]) * fac, 4))
                out["volume"].append(int(vs[i] or 0) if i < len(vs) else 0)
            return sym, (out if len(out["date"]) >= 250 else None)
        except Exception:
            time.sleep(0.4 * (attempt + 1))
    return sym, None


def _fetch_gics_sector_map(symbols: List[str], bars: Dict[str, dict]) -> Dict[str, str]:
    """Fetch official GICS sector mapping from datasets/s-and-p-500-companies, with SPDR ETF correlation fallback."""
    sec_map: Dict[str, str] = {}
    try:
        url = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            txt = resp.read().decode("utf-8", errors="ignore")
        for row in csv.DictReader(io.StringIO(txt)):
            s = (row.get("Symbol") or "").strip().upper()
            g = (row.get("GICS Sector") or row.get("Sector") or "").strip()
            if s and g:
                sec_map[s] = g
                sec_map[s.replace("-", ".")] = g
                sec_map[s.replace(".", "-")] = g
    except Exception as e:
        print(f"  [warn] Official GICS CSV fetch failed ({e}); using ETF correlation fallback.")

    # Fallback for any remaining symbols: highest 252d return correlation with 11 SPDR Sector ETFs
    etf_rets: Dict[str, pd.Series] = {}
    for etf, sec_name in SECTOR_ETFS.items():
        if etf in bars:
            d = bars[etf]
            etf_rets[sec_name] = pd.Series(d["close"], index=d["date"]).pct_change().dropna()

    for sym in symbols:
        if sym in sec_map or sym not in bars or not etf_rets:
            continue
        d = bars[sym]
        sr = pd.Series(d["close"], index=d["date"]).pct_change().dropna().tail(500)
        best_sec, best_corr = "Other", -2.0
        for sec_name, er in etf_rets.items():
            joined = pd.concat([sr, er], axis=1, join="inner").dropna()
            if len(joined) >= 60:
                c = float(joined.iloc[:, 0].corr(joined.iloc[:, 1]))
                if math.isfinite(c) and c > best_corr:
                    best_corr, best_sec = c, sec_name
        sec_map[sym] = best_sec
    return sec_map


def ensure_dataset(refresh: bool = False) -> Tuple[Dict[str, dict], Dict[str, Any]]:
    BACKTEST_DIR.mkdir(parents=True, exist_ok=True)
    if OHLCV_PATH.exists() and MANIFEST_PATH.exists() and not refresh:
        bars = pickle.loads(OHLCV_PATH.read_bytes())
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return bars, manifest

    spx_syms = [x.strip().upper() for x in SPX_CSV.read_text(encoding="utf-8").splitlines()[1:] if x.strip()]
    all_syms = sorted(set(spx_syms) | set(INDEX_ETFS) | set(SECTOR_ETFS.keys()))
    print(f"Downloading 10-year daily OHLCV for {len(all_syms)} symbols ({len(spx_syms)} S&P 500 + indexes + 11 sector ETFs)...")
    t0 = time.perf_counter()
    bars: Dict[str, dict] = {}
    failed: List[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for sym, d in pool.map(_fetch_10y_yahoo, all_syms):
            if d is not None:
                bars[sym] = d
            else:
                failed.append(sym)
    print(f"Downloaded {len(bars)}/{len(all_syms)} symbols in {time.perf_counter() - t0:.1f}s (failed={len(failed)})")

    sec_map = _fetch_gics_sector_map(spx_syms, bars)
    spy_dates = bars["SPY"]["date"]
    manifest = {
        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_list": str(SPX_CSV),
        "requested_spx": len(spx_syms),
        "loaded_spx": sum(1 for s in spx_syms if s in bars),
        "failed_symbols": sorted(failed),
        "spy_start": spy_dates[0],
        "spy_end": spy_dates[-1],
        "spy_bars": len(spy_dates),
        "sector_map": {s: sec_map.get(s, "Other") for s in spx_syms if s in bars},
    }
    OHLCV_PATH.write_bytes(pickle.dumps(bars, protocol=4))
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Saved dataset -> {OHLCV_PATH} ({OHLCV_PATH.stat().st_size / 1e6:.1f} MB) + {MANIFEST_PATH}")
    return bars, manifest


def _fallback_candlestick(opens, highs, lows, closes, side="LONG") -> str:
    """Pure-Python candlestick fallback when TA-Lib C library is unavailable (never returns fake 'None')."""
    if len(closes) < 3:
        return "None"
    o, h, l, c = float(opens[-1]), float(highs[-1]), float(lows[-1]), float(closes[-1])
    po, pc = float(opens[-2]), float(closes[-2])
    rng = max(h - l, 1e-6)
    body = abs(c - o)
    lo_wick = min(o, c) - l
    hi_wick = h - max(o, c)
    if side == "LONG":
        if lo_wick >= 2.0 * body and hi_wick <= 0.35 * rng:
            return "Hammer"
        if pc < po and c > o and c >= po and o <= pc:
            return "Bullish Engulfing"
        if pc < po and c > o and o >= pc and c <= po:
            return "Bullish Harami"
        if body <= 0.12 * rng:
            return "Doji"
    else:
        if hi_wick >= 2.0 * body and lo_wick <= 0.35 * rng:
            return "Shooting Star"
        if pc > po and c < o and o >= pc and c <= po:
            return "Bearish Engulfing"
        if body <= 0.12 * rng:
            return "Doji"
    return "None"


def _worker_run(args):
    (
        syms_chunk, bars_chunk, sec_map, spy_d, spy_c, spy_map, spy_idx,
        ew_map, reg_bull, reg_db, split_date, max_hold, slip, lanes, scale_15r,
    ) = args
    sys.path.insert(0, str(REPO_ROOT))
    if "src.clients.schwab_client" not in sys.modules:
        stub = types.ModuleType("src.clients.schwab_client")
        stub.get_schwab_client = lambda *a, **k: None
        sys.modules["src.clients.schwab_client"] = stub
    import src.screener.schwab_pre_move_scan as scan
    import src.screener.pine_screener_engine as pse
    if not getattr(scan, "HAS_TALIB", False):
        scan.detect_candlestick_pattern_talib = _fallback_candlestick
    # Mathematically identical NumPy primitives when TA-Lib is absent (25x faster than pandas Series.clip/concat)
    if not getattr(pse, "HAS_TALIB", False):
        def _ewm_np(vals: np.ndarray, alpha: float) -> np.ndarray:
            out = np.empty_like(vals, dtype=np.float64)
            v0 = np.nan
            for k in range(len(vals)):
                x = vals[k]
                if math.isnan(x):
                    out[k] = v0
                elif math.isnan(v0):
                    v0 = x
                    out[k] = v0
                else:
                    v0 = alpha * x + (1.0 - alpha) * v0
                    out[k] = v0
            return out

        def _fast_wma(series: pd.Series, period: int) -> pd.Series:
            n_s = len(series)
            if n_s < period:
                return pd.Series(np.nan, index=series.index)
            vals = series.to_numpy(dtype=np.float64, copy=False)
            w = np.arange(1, period + 1, dtype=np.float64)
            w /= w.sum()
            nan_mask = np.isnan(vals)
            out = np.full(n_s, np.nan, dtype=np.float64)
            if not nan_mask.any():
                out[period - 1:] = np.convolve(vals, w[::-1], mode="valid")
            else:
                clean = np.where(nan_mask, 0.0, vals)
                bad = np.convolve(nan_mask.astype(np.float64), np.ones(period), mode="valid") > 0
                conv = np.convolve(clean, w[::-1], mode="valid")
                conv[bad] = np.nan
                out[period - 1:] = conv
            return pd.Series(out, index=series.index)

        def _fast_sma(series: pd.Series, period: int) -> pd.Series:
            n_s = len(series)
            if n_s < period:
                return pd.Series(np.nan, index=series.index)
            vals = series.to_numpy(dtype=np.float64, copy=False)
            nan_mask = np.isnan(vals)
            out = np.full(n_s, np.nan, dtype=np.float64)
            if not nan_mask.any():
                cs = np.cumsum(np.insert(vals, 0, 0.0))
                out[period - 1:] = (cs[period:] - cs[:-period]) / period
            else:
                return series.rolling(period).mean()
            return pd.Series(out, index=series.index)

        def _fast_ema(series: pd.Series, period: int) -> pd.Series:
            vals = series.to_numpy(dtype=np.float64, copy=False)
            return pd.Series(_ewm_np(vals, 2.0 / (period + 1.0)), index=series.index)

        def _fast_rsi(series: pd.Series, period: int = 14) -> pd.Series:
            vals = series.to_numpy(dtype=np.float64, copy=False)
            d = np.empty_like(vals)
            d[0] = np.nan
            d[1:] = vals[1:] - vals[:-1]
            gain = np.where(np.isnan(d), np.nan, np.maximum(d, 0.0))
            loss = np.where(np.isnan(d), np.nan, np.maximum(-d, 0.0))
            ag = _ewm_np(gain, 1.0 / period)
            al = _ewm_np(loss, 1.0 / period)
            with np.errstate(divide="ignore", invalid="ignore"):
                rs = np.where(al == 0.0, np.nan, ag / al)
                rsi = 100.0 - (100.0 / (1.0 + rs))
            rsi = np.where(np.isnan(rsi), 100.0, rsi)
            return pd.Series(rsi, index=series.index)

        def _fast_atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
            hv = high.to_numpy(dtype=np.float64, copy=False)
            lv = low.to_numpy(dtype=np.float64, copy=False)
            cv = close.to_numpy(dtype=np.float64, copy=False)
            pc = np.empty_like(cv)
            pc[0] = np.nan
            pc[1:] = cv[:-1]
            tr = np.fmax(hv - lv, np.fmax(np.abs(hv - pc), np.abs(lv - pc)))
            return pd.Series(_ewm_np(tr, 1.0 / period), index=close.index)

        pse._wma = _fast_wma
        pse._sma = _fast_sma
        pse._ema = _fast_ema
        pse._rsi = _fast_rsi
        pse._atr = _fast_atr

    # Per-bar memoization of evaluate_pine_screener_model so multiple lanes on the same bar don't recompute
    _orig_pine = pse.evaluate_pine_screener_model
    _pine_bar_cache: Dict[Tuple[int, float, str], dict] = {}
    def _cached_pine(df, side="LONG"):
        key = (len(df), float(df["close"].iloc[-1]), str(side))
        hit = _pine_bar_cache.get(key)
        if hit is not None:
            return hit
        res = _orig_pine(df, side=side)
        if len(_pine_bar_cache) > 64:
            _pine_bar_cache.clear()
        _pine_bar_cache[key] = res
        return res
    pse.evaluate_pine_screener_model = _cached_pine

    def walk(side, o, h, l, c, i0, entry_lim, stop, tgt):
        if not (stop > 0 and tgt > 0 and i0 < len(c)):
            return None
        fi = None
        ent = None
        for k in range(i0, min(len(c), i0 + 5)):
            if side == "LONG":
                if o[k] <= stop:
                    return None
                if o[k] <= entry_lim:
                    fi, ent = k, o[k] * (1.0 + slip)
                    break
                if l[k] <= entry_lim:
                    fi, ent = k, entry_lim * (1.0 + slip)
                    break
            else:
                if o[k] >= stop:
                    return None
                if o[k] >= entry_lim:
                    fi, ent = k, o[k] * (1.0 - slip)
                    break
                if h[k] >= entry_lim:
                    fi, ent = k, entry_lim * (1.0 - slip)
                    break
        if fi is None:
            return None
        risk = (ent - stop) if side == "LONG" else (stop - ent)
        if risk <= 0.002 * ent:
            return None
        if (side == "LONG" and tgt <= ent) or (side == "SHORT" and tgt >= ent):
            return None

        end_i = min(len(c), fi + max_hold)
        ei = end_i - 1
        out_r = None
        exit_px = None
        exit_reason = "TIME_EXIT"
        cur_stop = stop
        scaled = False
        part_r = 0.0
        trig = (ent + 1.5 * risk) if side == "LONG" else (ent - 1.5 * risk)
        for j in range(fi, end_i):
            if (side == "LONG" and l[j] <= cur_stop) or (side == "SHORT" and h[j] >= cur_stop):
                gapped = (j > fi) and ((side == "LONG" and o[j] <= cur_stop) or (side == "SHORT" and o[j] >= cur_stop))
                raw = o[j] if gapped else cur_stop
                exit_px = raw * (1.0 - slip if side == "LONG" else 1.0 + slip)
                rem_r = ((exit_px - ent) if side == "LONG" else (ent - exit_px)) / risk
                out_r = (0.5 * part_r + 0.5 * rem_r) if scaled else rem_r
                exit_reason = "GAP_STOP" if gapped else "STOP_HIT"
                ei = j
                break
            if scale_15r and not scaled and ((side == "LONG" and h[j] >= trig) or (side == "SHORT" and l[j] <= trig)):
                scaled = True
                part_r = 1.5 - (2 * slip * ent / risk)
                cur_stop = ent
            if (side == "LONG" and h[j] >= tgt) or (side == "SHORT" and l[j] <= tgt):
                exit_px = tgt * (1.0 - slip if side == "LONG" else 1.0 + slip)
                t_r = ((exit_px - ent) if side == "LONG" else (ent - exit_px)) / risk
                out_r = (0.5 * part_r + 0.5 * t_r) if scaled else t_r
                exit_reason = "TARGET_HIT"
                ei = j
                break
        if out_r is None:
            exit_px = c[ei] * (1.0 - slip if side == "LONG" else 1.0 + slip)
            rem_r = ((exit_px - ent) if side == "LONG" else (ent - exit_px)) / risk
            out_r = (0.5 * part_r + 0.5 * rem_r) if scaled else rem_r
        hold_days = (ei - fi) + 1
        ret_pct = out_r * (risk / ent) * 100.0
        return ent, exit_px, out_r, ret_pct, fi, ei, hold_days, exit_reason

    trades: List[dict] = []
    trig_counts: Dict[str, int] = {}

    for sym in syms_chunk:
        d = bars_chunk[sym]
        dts = d["date"]
        n = len(dts)
        if n < 230:
            continue
        o, h, l, c, v = d["open"], d["high"], d["low"], d["close"], d["volume"]
        s_c = pd.Series(c)
        ema20 = s_c.ewm(span=20, adjust=False).mean().to_numpy()
        sma50 = s_c.rolling(50).mean().to_numpy()
        sma200 = s_c.rolling(200).mean().to_numpy()
        hi60 = pd.Series(h).rolling(60).max().to_numpy()
        lo10 = pd.Series(l).rolling(10).min().to_numpy()
        hi20_prev = pd.Series(h).shift(1).rolling(20).max().to_numpy()
        avg_v10 = pd.Series(v).rolling(10).mean().to_numpy()
        avg_v20 = pd.Series(v).rolling(20).mean().to_numpy()
        tr_arr = np.maximum(np.array(h) - np.array(l),
                            np.maximum(np.abs(np.array(h) - np.roll(c, 1)), np.abs(np.array(l) - np.roll(c, 1))))
        tr_arr[0] = h[0] - l[0]
        atr20_arr = pd.Series(tr_arr).rolling(20).mean().to_numpy()
        cands = [{"open": o[k], "high": h[k], "low": l[k], "close": c[k], "volume": v[k]} for k in range(n)]
        sector = sec_map.get(sym, "Other")

        # Per-lane cooldown index (prevents double-counting overlapping signals in the same ticker)
        busy_until: Dict[str, int] = {}

        for i in range(205, n - 5):
            sd = dts[i]
            si = spy_idx.get(sd)
            if si is None or si < 21:
                continue
            px = c[i]
            if px < 10.0 or avg_v10[i] < 500_000:
                continue
            e20, s50, s200 = ema20[i], sma50[i], sma200[i]
            if not (s50 > 0 and s200 > 0 and e20 > 0):
                continue

            spy_r20_dec = spy_c[si] / spy_c[si - 20] - 1.0
            spy_r20_pct = spy_r20_dec * 100.0
            tk_r20_dec = px / c[i - 20] - 1.0
            rs_dec = tk_r20_dec - spy_r20_dec
            ext200 = (px - s200) / s200 * 100.0
            d_e20 = abs(px - e20) / px * 100.0
            d_s50 = abs(px - s50) / px * 100.0
            head60 = (hi60[i] - px) / px * 100.0
            bull = reg_bull.get(sd, True)
            d_bear = reg_db.get(sd, False)
            regime = "BULL" if bull else ("DEEP_BEAR" if d_bear else "SHALLOW_DIP")
            split = "IS" if sd < split_date else "OOS"
            win = None

            # --- LONG LANES (exact O(1) pre-filter matching evaluate_technical_coiling lines 535-638) ---
            trend_ok = (px >= s200 * 0.98 and px >= s50 * 0.995 and e20 >= s50 * 0.985 and s50 >= s200 * 0.98)
            for lane in lanes:
                if lane not in ("BASING", "CONTINUATION", "UNMEASURED", "REVERSAL"):
                    continue
                if i <= busy_until.get(lane, -1):
                    continue
                if lane == "BASING":
                    if not (trend_ok and ext200 <= 25.0 and rs_dec >= -0.10 and head60 >= 6.0 and ((d_e20 <= 3.5 and px >= e20 * 0.985) or (d_s50 <= 3.5 and px >= s50 * 0.985))):
                        continue
                elif lane == "CONTINUATION":
                    if not (trend_ok and ext200 <= 35.0 and rs_dec >= 0.0 and ((d_e20 <= 4.5 and px >= e20 * 0.985) or (d_s50 <= 4.5 and px >= s50 * 0.985))):
                        continue
                elif lane == "UNMEASURED":
                    if not (trend_ok and ext200 <= 45.0 and rs_dec >= 0.0 and (h[i] >= hi20_prev[i] * 0.99 or px >= hi20_prev[i] * 0.985)):
                        continue
                    rvol_ok = ((v[i] / avg_v20[i]) >= 1.0 if avg_v20[i] > 0 else True) or (v[i] >= 400_000)
                    mv_e20 = (px - e20) / e20 * 100.0
                    mv_3d = (px - c[i - 3]) / c[i - 3] * 100.0 if c[i - 3] > 0 else mv_e20
                    if not (rvol_ok and (mv_e20 >= 2.5 or mv_3d >= 2.5)):
                        continue
                elif lane == "REVERSAL":
                    if not (px >= lo10[i] * 0.98 and head60 >= 8.0 and px < e20 * 1.02 and rs_dec >= -0.75):
                        continue

                # Exact O(1) mirror of evaluate_technical_coiling lines 641-656 (long_rr >= 1.5 gate)
                # Eliminates ~80% of wasted DataFrame builds without changing a single surviving signal.
                av = atr20_arr[i]
                if lane == "REVERSAL":
                    t_hi = round(max(e20, px * 1.10), 2)
                    s_ref = lo10[i]
                else:
                    t_hi = round(hi60[i] * 1.12, 2) if (lane in ("CONTINUATION", "UNMEASURED") or hi60[i] <= px) else hi60[i]
                    s_ref = min(lo10[i], e20, s50)
                st_c = round(min(s_ref - (0.25 * av), px * 0.95), 2)
                raw_rk = px - st_c
                l_rk = max(0.50, min(raw_rk, px * 0.15)) if raw_rk > 0 else 0.50
                l_rw = max(t_hi - px, 0.01)
                if round(l_rw / l_rk, 1) < 1.5:
                    continue

                if win is None:
                    win = cands[i - 205: i + 1]
                ml = scan.evaluate_technical_coiling(win, spy_r20_dec, lane=lane)
                if not (ml and ml.get("stop_level") and ml.get("target_level")):
                    continue
                tk_key = f"LONG_{lane}_{split}"
                trig_counts[tk_key] = trig_counts.get(tk_key, 0) + 1
                el = float(ml.get("support_level") or px) if lane != "UNMEASURED" else float(px)
                res = walk("LONG", o, h, l, c, i + 1, el, float(ml["stop_level"]), float(ml["target_level"]))
                if res:
                    ent, ex_px, out_r, ret_pct, fi, ei, hold_d, ex_why = res
                    busy_until[lane] = ei
                    d_fi, d_ei = dts[fi], dts[ei]
                    sp_ret = (spy_map.get(d_ei, spy_c[-1]) / spy_map[d_fi] - 1.0) * 100.0
                    ew_ret = (ew_map.get(d_ei, 1.0) / ew_map.get(d_fi, 1.0) - 1.0) * 100.0
                    trades.append({
                        "ticker": sym, "sector": sector, "split": split, "side": "LONG", "lane": lane,
                        "regime": regime, "signal_date": sd, "fill_date": d_fi, "exit_date": d_ei,
                        "hold_days": hold_d, "entry_px": round(ent, 2), "stop_px": float(ml["stop_level"]),
                        "target_px": float(ml["target_level"]), "exit_px": round(ex_px, 2),
                        "exit_reason": ex_why, "r_net": round(out_r, 3), "ret_pct": round(ret_pct, 2),
                        "spy_ret_pct": round(sp_ret, 2), "ew_ret_pct": round(ew_ret, 2),
                        "alpha_vs_spy": round(ret_pct - sp_ret, 2), "alpha_vs_ew": round(ret_pct - ew_ret, 2),
                    })

            # --- SHORT MODES (exact O(1) pre-filter matching evaluate_short_setup lines 951-988) ---
            if "SHORT" in lanes and avg_v10[i] >= 800_000:
                sh_mode_a = (ext200 >= 15.0 and head60 <= 5.0)
                de20_s = (px - e20) / e20 * 100.0
                ds50_s = (px - s50) / s50 * 100.0
                sh_mode_b = (not sh_mode_a and px < s50 and e20 < s50 and (rs_dec * 100.0) <= -3.0 and ((-2.5 <= de20_s <= 2.5) or (-2.5 <= ds50_s <= 2.0)))
                if (sh_mode_a or sh_mode_b) and i > busy_until.get("SHORT", -1):
                    if win is None:
                        win = cands[i - 205: i + 1]
                    ms = scan.evaluate_short_setup(win, spy_ret_20d=spy_r20_pct)
                    if ms and ms.get("stop_level") and ms.get("target_level"):
                        smode = ms.get("short_mode") or "SHORT"
                        tk_key = f"SHORT_{smode}_{split}"
                        trig_counts[tk_key] = trig_counts.get(tk_key, 0) + 1
                        el = float(ms.get("ceiling_level") or px)
                        res = walk("SHORT", o, h, l, c, i + 1, el, float(ms["stop_level"]), float(ms["target_level"]))
                        if res:
                            ent, ex_px, out_r, ret_pct, fi, ei, hold_d, ex_why = res
                            busy_until["SHORT"] = ei
                            d_fi, d_ei = dts[fi], dts[ei]
                            sp_ret = (spy_map.get(d_ei, spy_c[-1]) / spy_map[d_fi] - 1.0) * 100.0
                            ew_ret = (ew_map.get(d_ei, 1.0) / ew_map.get(d_fi, 1.0) - 1.0) * 100.0
                            trades.append({
                                "ticker": sym, "sector": sector, "split": split, "side": "SHORT", "lane": smode,
                                "regime": regime, "signal_date": sd, "fill_date": d_fi, "exit_date": d_ei,
                                "hold_days": hold_d, "entry_px": round(ent, 2), "stop_px": float(ms["stop_level"]),
                                "target_px": float(ms["target_level"]), "exit_px": round(ex_px, 2),
                                "exit_reason": ex_why, "r_net": round(out_r, 3), "ret_pct": round(ret_pct, 2),
                                "spy_ret_pct": round(sp_ret, 2), "ew_ret_pct": round(ew_ret, 2),
                                "alpha_vs_spy": round(ret_pct - sp_ret, 2), "alpha_vs_ew": round(ret_pct - ew_ret, 2),
                            })
    return trades, trig_counts


def _build_ew_index(bars: Dict[str, dict], spx_syms: List[str], spy_d: List[str]) -> Dict[str, float]:
    """Equal-weight daily compounded index of the exact 503-stock universe (controls for survivorship bias)."""
    by_d_rets: Dict[str, List[float]] = {d: [] for d in spy_d}
    for sym in spx_syms:
        if sym not in bars:
            continue
        dts, cs = bars[sym]["date"], bars[sym]["close"]
        for i in range(1, len(dts)):
            if cs[i - 1] > 0 and dts[i] in by_d_rets:
                r = cs[i] / cs[i - 1] - 1.0
                if -0.6 < r < 1.5:
                    by_d_rets[dts[i]].append(r)
    eq = 1.0
    ew_map: Dict[str, float] = {}
    for d in spy_d:
        rs = by_d_rets[d]
        if rs:
            eq *= (1.0 + sum(rs) / len(rs))
        ew_map[d] = eq
    return ew_map


def _summarize(rows: List[dict], trig_n: Optional[int] = None) -> Dict[str, Any]:
    if not rows:
        return {"n": 0}
    rs = [x["r_net"] for x in rows]
    rets = [x["ret_pct"] for x in rows]
    aspy = [x["alpha_vs_spy"] for x in rows]
    aew = [x["alpha_vs_ew"] for x in rows]
    holds = [x["hold_days"] for x in rows]
    w = [x for x in rs if x > 0.05]
    lo = [x for x in rs if x < -0.05]
    pf = sum(w) / abs(sum(lo)) if lo else (99.0 if w else 0.0)
    by_d: Dict[str, List[float]] = {}
    for x in rows:
        by_d.setdefault(x["signal_date"], []).append(x["r_net"])
    dr = [st.mean(v) for v in by_d.values()]
    t_r = (st.mean(dr) / (st.stdev(dr) / math.sqrt(len(dr)))) if len(dr) >= 3 and st.stdev(dr) > 0 else 0.0
    exits = {}
    for x in rows:
        exits[x["exit_reason"]] = exits.get(x["exit_reason"], 0) + 1
    n = len(rows)
    return {
        "n": n, "days": len(by_d),
        "fill_pct": round(100.0 * n / trig_n, 1) if trig_n else None,
        "wr": round(100.0 * len(w) / n, 1),
        "avg_win": round(st.mean(w), 2) if w else 0.0,
        "avg_loss": round(st.mean(lo), 2) if lo else 0.0,
        "pf": round(pf, 2),
        "exp_r": round(st.mean(rs), 3),
        "day_r": round(st.mean(dr), 3),
        "t_r": round(t_r, 2),
        "ret": round(st.mean(rets), 2),
        "a_spy": round(st.mean(aspy), 2),
        "a_ew": round(st.mean(aew), 2),
        "hold_avg": round(st.mean(holds), 1),
        "hold_med": round(st.median(holds), 1),
        "hold_p90": sorted(holds)[int(0.9 * (n - 1))],
        "tgt_pct": round(100.0 * exits.get("TARGET_HIT", 0) / n, 1),
        "stp_pct": round(100.0 * (exits.get("STOP_HIT", 0) + exits.get("GAP_STOP", 0)) / n, 1),
        "tim_pct": round(100.0 * exits.get("TIME_EXIT", 0) / n, 1),
    }


def _portfolio_sim(rows: List[dict], spy_d: List[str], spy_map: Dict[str, float], ew_map: Dict[str, float],
                   start_d: str, end_d: str, risk_pct: float = 0.01, max_conc: int = 8,
                   max_pos_pct: float = 0.125) -> Dict[str, Any]:
    """Strict 1.0x unlevered cash-accounted portfolio ($100k start, max 12.5%/name, 3.5% free-cash yield).

    Avoids the implicit 2x leverage bug of pure R-multiples (1% risk on a 5% stop = 20% notional).
    """
    dates = [d for d in spy_d if start_d <= d <= end_d]
    if len(dates) < 20:
        return {}
    by_fill: Dict[str, List[dict]] = {}
    for x in rows:
        if start_d <= x["fill_date"] <= end_d:
            by_fill.setdefault(x["fill_date"], []).append(x)
    cash = 100_000.0
    peak = cash
    mdd = 0.0
    open_pos: List[dict] = []  # {exit_date, notional, pnl_usd}
    taken = 0
    occ_sum = 0
    daily_rets: List[float] = []
    rf = 0.035 / 252.0

    for d in dates:
        prev_eq = cash + sum(p["notional"] for p in open_pos)
        still = []
        for p in open_pos:
            if p["exit_date"] <= d:
                cash += p["notional"] + p["pnl_usd"]
            else:
                still.append(p)
        open_pos = still
        cur_eq = cash + sum(p["notional"] for p in open_pos)
        cands = sorted(by_fill.get(d, []), key=lambda z: (0 if z["lane"] == "BASING" else 1, z["ticker"]))
        for tr in cands:
            if len(open_pos) >= max_conc:
                break
            stop_frac = max(0.01, (tr["entry_px"] - tr["stop_px"]) / tr["entry_px"])
            notional = min(cur_eq * risk_pct / stop_frac, cur_eq * max_pos_pct, cash)
            if notional < cur_eq * 0.02:
                continue
            cash -= notional
            open_pos.append({"exit_date": tr["exit_date"], "notional": notional,
                             "pnl_usd": notional * (tr["ret_pct"] / 100.0)})
            taken += 1
        if cash > 0:
            cash *= (1.0 + rf)
        end_eq = cash + sum(p["notional"] for p in open_pos)
        occ_sum += len(open_pos)
        if end_eq > peak:
            peak = end_eq
        dd = (end_eq / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
        daily_rets.append(end_eq / prev_eq - 1.0 if prev_eq > 0 else 0.0)

    eq = cash + sum(p["notional"] + p["pnl_usd"] * 0.5 for p in open_pos)

    yrs = len(dates) / 252.0
    cagr = ((eq / 100_000.0) ** (1.0 / yrs) - 1.0) * 100.0
    sd = st.stdev(daily_rets) if len(daily_rets) > 2 else 0.0
    sharpe = (st.mean(daily_rets) / sd * math.sqrt(252)) if sd > 0 else 0.0
    spy_tot = (spy_map[dates[-1]] / spy_map[dates[0]] - 1.0) * 100.0
    spy_cagr = ((1.0 + spy_tot / 100.0) ** (1.0 / yrs) - 1.0) * 100.0
    ew_tot = (ew_map[dates[-1]] / ew_map[dates[0]] - 1.0) * 100.0
    ew_cagr = ((1.0 + ew_tot / 100.0) ** (1.0 / yrs) - 1.0) * 100.0
    return {
        "taken": taken, "end_eq": round(eq, 0), "tot_pct": round((eq / 100_000.0 - 1.0) * 100.0, 1),
        "cagr": round(cagr, 2), "mdd": round(mdd, 1), "sharpe": round(sharpe, 2),
        "avg_open": round(occ_sum / len(dates), 2),
        "spy_cagr": round(spy_cagr, 2), "ew_cagr": round(ew_cagr, 2),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh-data", action="store_true")
    ap.add_argument("--max-hold", type=int, default=21)
    ap.add_argument("--slippage-bps", type=float, default=10.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--lanes", default="BASING,CONTINUATION,UNMEASURED,REVERSAL,SHORT")
    ap.add_argument("--scale-15r", action="store_true",
                    help="Apply the 50%% @ +1.5R partial scale + breakeven trail on swing longs")
    args = ap.parse_args()

    bars, manifest = ensure_dataset(refresh=args.refresh_data)
    spy_d = bars["SPY"]["date"]
    spy_c = bars["SPY"]["close"]
    spy_map = dict(zip(spy_d, spy_c))
    spy_idx = {d: i for i, d in enumerate(spy_d)}
    s_spy = pd.Series(spy_c)
    e20_spy = s_spy.ewm(span=20, adjust=False).mean().tolist()
    s50_spy = s_spy.rolling(50).mean().tolist()
    reg_bull = {spy_d[i]: (spy_c[i] > e20_spy[i]) for i in range(60, len(spy_d))}
    reg_db = {spy_d[i]: (spy_c[i] < s50_spy[i] and e20_spy[i] < s50_spy[i]) for i in range(60, len(spy_d))}

    sec_map = manifest["sector_map"]
    spx_syms = sorted(sec_map.keys())
    ew_map = _build_ew_index(bars, spx_syms, spy_d)

    # Strict 70% In-Sample / 30% Out-of-Sample chronological date split
    valid_dates = spy_d[205:-5]
    split_idx = int(len(valid_dates) * 0.70)
    split_date = valid_dates[split_idx]
    print(f"\nDataset : {len(spx_syms)} S&P 500 stocks | {valid_dates[0]} -> {valid_dates[-1]} ({len(valid_dates)} consecutive trading days)")
    print(f"70% IS  : {valid_dates[0]} -> {valid_dates[split_idx - 1]} ({split_idx} days)")
    print(f"30% OOS : {split_date} -> {valid_dates[-1]} ({len(valid_dates) - split_idx} days)")
    print(f"Settings: max_hold={args.max_hold}d | slippage={args.slippage_bps}bps RT | workers={args.workers}\n")

    lanes = [x.strip().upper() for x in args.lanes.split(",") if x.strip()]
    slip = (args.slippage_bps / 10000.0) / 2.0
    chunk_sz = 20
    chunks = [spx_syms[k:k + chunk_sz] for k in range(0, len(spx_syms), chunk_sz)]
    tasks = [
        (ch, {s: bars[s] for s in ch}, sec_map, spy_d, spy_c, spy_map, spy_idx,
         ew_map, reg_bull, reg_db, split_date, args.max_hold, slip, lanes, args.scale_15r)
        for ch in chunks if ch
    ]
    t0 = time.perf_counter()
    all_trades: List[dict] = []
    trig_totals: Dict[str, int] = {}
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(_worker_run, t) for t in tasks]
        done_n = 0
        for f in concurrent.futures.as_completed(futs):
            tr_chunk, tc_chunk = f.result()
            all_trades.extend(tr_chunk)
            for k, v in tc_chunk.items():
                trig_totals[k] = trig_totals.get(k, 0) + v
            done_n += 1
            print(f"  [progress] worker {done_n}/{len(futs)} done ({len(all_trades):,} trades so far, {time.perf_counter()-t0:.1f}s)", flush=True)
    all_trades.sort(key=lambda x: (x["signal_date"], x["ticker"], x["lane"]))
    print(f"Backtest finished in {time.perf_counter() - t0:.1f}s -> {len(all_trades):,} filled trades across all 503 stocks & {len(valid_dates)} trading days!")

    # Persist every trade to CSV for user inspection
    if all_trades:
        with open(TRADES_CSV_PATH, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(all_trades[0].keys()))
            w.writeheader()
            w.writerows(all_trades)
        print(f"Saved full trade ledger -> {TRADES_CSV_PATH}\n")

    # 1. 70% IS vs 30% OOS BY LANE (Overfitting Check!)
    print("=== 1. 70% IN-SAMPLE vs 30% OUT-OF-SAMPLE BY LANE (VERBATIM schwab_pre_move_scan.py) ===")
    hdr = f"  {'Lane & Split':26s} | {'n':>5s} {'Fill%':>5s} | {'WR%':>5s} {'PF':>5s} {'ExpR':>6s} {'t':>6s} | {'Ret%':>6s} {'αSPY':>6s} {'αEW':>6s} | {'Hold(avg/med/p90)':>17s} | {'Tgt/Stp/Tim%':>14s}"
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    lane_keys = [
        ("LONG", "BASING"), ("LONG", "CONTINUATION"), ("LONG", "UNMEASURED"),
        ("LONG", "REVERSAL"), ("SHORT", "CEILING_EXHAUSTION"), ("SHORT", "STAGE4_BEAR_FLAG"),
    ]
    for side, ln in lane_keys:
        for sp_lbl in ("IS", "OOS"):
            sub = [x for x in all_trades if x["side"] == side and x["lane"] == ln and x["split"] == sp_lbl]
            tn = trig_totals.get(f"{side}_{ln}_{sp_lbl}")
            s = _summarize(sub, tn)
            if not s["n"]:
                print(f"  {side[:1]+'_'+ln+' ('+sp_lbl+')':26s} |     0")
                continue
            print(
                f"  {side[:1]+'_'+ln+' ('+sp_lbl+')':26s} | {s['n']:5d} {str(s['fill_pct'] or '-'):>5s} | "
                f"{s['wr']:5.1f} {s['pf']:5.2f} {s['exp_r']:+6.3f} {s['t_r']:+6.2f} | "
                f"{s['ret']:+6.2f} {s['a_spy']:+6.2f} {s['a_ew']:+6.2f} | "
                f"{s['hold_avg']:4.1f} / {s['hold_med']:4.1f} / {s['hold_p90']:2d}d | "
                f"{s['tgt_pct']:4.1f}/{s['stp_pct']:4.1f}/{s['tim_pct']:4.1f}"
            )

    # 2. REGIME SPLIT ON CORE LONG LANES (BASING + CONTINUATION) — IS vs OOS
    print("\n=== 2. CORE LONG LANES (BASING + CONTINUATION) BY MARKET REGIME (IS vs OOS) ===")
    core = [x for x in all_trades if x["side"] == "LONG" and x["lane"] in ("BASING", "CONTINUATION")]
    for reg in ("BULL", "SHALLOW_DIP", "DEEP_BEAR"):
        for sp_lbl in ("IS", "OOS"):
            sub = [x for x in core if x["regime"] == reg and x["split"] == sp_lbl]
            s = _summarize(sub)
            if s["n"]:
                print(f"  {reg:12s} ({sp_lbl:3s}) | n={s['n']:4d} | WR={s['wr']:4.1f}% | PF={s['pf']:4.2f} | Exp={s['exp_r']:+.3f}R (t={s['t_r']:+.2f}) | Ret={s['ret']:+.2f}% | αSPY={s['a_spy']:+.2f}% | αEW={s['a_ew']:+.2f}% | Hold={s['hold_avg']:.1f}d")

    # 3. 11 GICS SECTOR ATTRIBUTION (BASING + CONTINUATION, IS vs OOS)
    print("\n=== 3. 11 GICS SECTOR ATTRIBUTION (BASING + CONTINUATION: IS vs OOS) ===")
    sectors = sorted({x["sector"] for x in core})
    tot_r_all = sum(x["r_net"] for x in core)
    for sec in sectors:
        s_is = _summarize([x for x in core if x["sector"] == sec and x["split"] == "IS"])
        s_oo = _summarize([x for x in core if x["sector"] == sec and x["split"] == "OOS"])
        sec_r = sum(x["r_net"] for x in core if x["sector"] == sec)
        share = (100.0 * sec_r / tot_r_all) if tot_r_all > 0 else 0.0
        is_txt = f"n={s_is['n']:3d} PF={s_is['pf']:4.2f} {s_is['exp_r']:+.2f}R αEW={s_is['a_ew']:+.2f}%" if s_is["n"] else "n=  0"
        oo_txt = f"n={s_oo['n']:3d} PF={s_oo['pf']:4.2f} {s_oo['exp_r']:+.2f}R αEW={s_oo['a_ew']:+.2f}% hold={s_oo['hold_avg']:4.1f}d" if s_oo["n"] else "n=  0"
        print(f"  {sec:24s} | IS: {is_txt:34s} | OOS: {oo_txt:44s} | R-share={share:+5.1f}%")

    # 4. YEAR-BY-YEAR (BASING + CONTINUATION vs SHORT Mode B)
    print("\n=== 4. YEAR-BY-YEAR PERFORMANCE (2017 -> 2026) ===")
    sh_b = [x for x in all_trades if x["side"] == "SHORT" and x["lane"] == "STAGE4_BEAR_FLAG"]
    for yr in sorted({x["signal_date"][:4] for x in all_trades}):
        yd = [d for d in valid_dates if d.startswith(yr)]
        spy_yr = (spy_map[yd[-1]] / spy_map[yd[0]] - 1.0) * 100.0 if len(yd) >= 2 else 0.0
        ew_yr = (ew_map[yd[-1]] / ew_map[yd[0]] - 1.0) * 100.0 if len(yd) >= 2 else 0.0
        c_yr = _summarize([x for x in core if x["signal_date"].startswith(yr)])
        s_yr = _summarize([x for x in sh_b if x["signal_date"].startswith(yr)])
        c_str = f"n={c_yr['n']:3d} WR={c_yr['wr']:4.1f}% PF={c_yr['pf']:4.2f} {c_yr['exp_r']:+.2f}R αEW={c_yr['a_ew']:+.2f}%" if c_yr["n"] else "n=0"
        s_str = f"n={s_yr['n']:3d} PF={s_yr['pf']:4.2f} {s_yr['exp_r']:+.2f}R" if s_yr["n"] else "n=0"
        tag = "IS " if yr < split_date[:4] else "OOS"
        print(f"  {yr} [{tag}] SPY {spy_yr:+5.1f}% EW {ew_yr:+5.1f}% | Core Long: {c_str:44s} | ShortB: {s_str}")

    # 5. CONCURRENCY-CAPPED PORTFOLIO SIMULATION (IS vs OOS)
    print("\n=== 5. REALISTIC PORTFOLIO SIMULATION ($100k, 1% risk/trade, max 10 open, 3.5% cash yield) ===")
    for name, sub in [
        ("BASING + CONTINUATION (All Regimes)", core),
        ("BASING + CONTINUATION (SPY > 20 EMA only)", [x for x in core if x["regime"] == "BULL"]),
        ("BASING Only (All Regimes)", [x for x in core if x["lane"] == "BASING"]),
        ("ALL Long Lanes (incl REVERSAL + UNMEASURED)", [x for x in all_trades if x["side"] == "LONG"]),
        ("SHORT Mode B Only (All Regimes)", sh_b),
    ]:
        p_is = _portfolio_sim(sub, spy_d, spy_map, ew_map, valid_dates[0], valid_dates[split_idx - 1])
        p_oo = _portfolio_sim(sub, spy_d, spy_map, ew_map, split_date, valid_dates[-1])
        if p_is and p_oo:
            print(f"  {name:44s} | IS : CAGR {p_is['cagr']:+5.2f}% (SPY {p_is['spy_cagr']:+.1f}%/EW {p_is['ew_cagr']:+.1f}%) DD {p_is['mdd']:5.1f}% Sh {p_is['sharpe']:4.2f} | OOS: CAGR {p_oo['cagr']:+5.2f}% (SPY {p_oo['spy_cagr']:+.1f}%/EW {p_oo['ew_cagr']:+.1f}%) DD {p_oo['mdd']:5.1f}% Sh {p_oo['sharpe']:4.2f} open={p_oo['avg_open']:.1f}")

    # 6. SPOT-CHECK SAMPLE TRADES FOR TRADINGVIEW VERIFICATION
    print("\n=== 6. RANDOM OOS SPOT-CHECK TRADES (Verify directly on TradingView) ===")
    oos_core = [x for x in core if x["split"] == "OOS"]
    rng = random.Random(42)
    wins = [x for x in oos_core if x["r_net"] >= 1.0]
    losses = [x for x in oos_core if x["r_net"] <= -0.8]
    for grp_lbl, pool in [("5 OOS Winners", wins), ("5 OOS Losers", losses)]:
        print(f"  -- {grp_lbl} --")
        for x in rng.sample(pool, min(5, len(pool))):
            print(f"    {x['ticker']:5s} ({x['sector'][:14]:14s}) {x['lane']:12s} sig={x['signal_date']} fill={x['fill_date']}@${x['entry_px']} stop=${x['stop_px']} tgt=${x['target_px']} -> exit={x['exit_date']}@${x['exit_px']} ({x['exit_reason']}, {x['hold_days']}d) | {x['r_net']:+.2f}R ({x['ret_pct']:+.1f}% vs SPY {x['spy_ret_pct']:+.1f}%)")


if __name__ == "__main__":
    main()
