"""
src/screener/schwab_pre_move_scan.py

High-Speed Pre-Move Compression Screener for the Schwab 1000 Index (SCHK ETF).
Identifies stocks coiling at support BEFORE the multi-day expansion begins:
  1. Market Tide Gate: SPY / QQQ macro trend check (no fighting the tide).
  2. Relative Strength Gate: Outperforming SPY over the last 20 trading days.
  3. Sector Safety Gate: Excludes clinical-stage biotechs & binary pharma gambles.
  4. Earnings Blackout Gate: Excludes tickers with earnings in the next 14 days.
  5. Volatility Squeeze (Bollinger Bands inside Keltner Channels) or NR7 Compression.
  6. Volume Dry-Up: Supply exhaustion at the rising 20 EMA / 50 SMA.
  7. Automated Handoff: Saves to survivors.json and triggers the research & alert pipeline.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Ensure project root is in sys.path
BASE_DIR = Path(__file__).resolve().parents[2]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_orig_print = print

def print(*args, **kwargs):
    try:
        _orig_print(*args, **kwargs)
    except UnicodeEncodeError:
        try:
            enc = getattr(sys.stdout, "encoding", "ascii") or "ascii"
            safe_args = [
                str(a).encode(enc, errors="replace").decode(enc)
                for a in args
            ]
            _orig_print(*safe_args, **kwargs)
        except Exception:
            pass

import numpy as np
import pandas as pd

try:
    import talib
    HAS_TALIB = True
except ImportError:
    talib = None
    HAS_TALIB = False

from src import config
from src.clients.schwab_client import get_schwab_client
from src.screener.universe import price_band_reject


def _get_python_exe() -> str:
    """Return absolute path to virtualenv python executable if available."""
    base = config.BASE_DIR / ".venv"
    win_py = base / "Scripts" / "python.exe"
    nix_py = base / "bin" / "python"
    if win_py.exists():
        return str(win_py)
    elif nix_py.exists():
        return str(nix_py)
    return sys.executable


def detect_candlestick_pattern_talib(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    side: str = "SHORT",
) -> str:
    """
    Detects high-conviction candlestick reversal and compression patterns
    using official C-based TA-Lib routines across trailing daily bars.
    Prioritizes bar -1 (today's close), then bar -2 (yesterday's setup).
    """
    opens = np.ascontiguousarray(opens, dtype=np.float64)
    highs = np.ascontiguousarray(highs, dtype=np.float64)
    lows = np.ascontiguousarray(lows, dtype=np.float64)
    closes = np.ascontiguousarray(closes, dtype=np.float64)

    if len(closes) < 10 or not HAS_TALIB:
        if side == "SHORT":
            return "Ceiling Stall"
        return "Support Coil"

    if side == "SHORT":
        bearish_funcs = [
            ("Shooting Star", talib.CDLSHOOTINGSTAR, lambda r: r < 0),
            ("Evening Star", talib.CDLEVENINGSTAR, lambda r: r < 0),
            ("Evening Doji Star", talib.CDLEVENINGDOJISTAR, lambda r: r < 0),
            ("Bearish Engulfing", talib.CDLENGULFING, lambda r: r < 0),
            ("Dark Cloud Cover", talib.CDLDARKCLOUDCOVER, lambda r: r < 0),
            ("Hanging Man", talib.CDLHANGINGMAN, lambda r: r < 0),
            ("Gravestone Doji", talib.CDLGRAVESTONEDOJI, lambda r: r != 0),
            ("Bearish Harami", talib.CDLHARAMI, lambda r: r < 0),
            ("Three Black Crows", talib.CDL3BLACKCROWS, lambda r: r < 0),
            ("Two Crows", talib.CDL2CROWS, lambda r: r < 0),
            ("Bearish Belt Hold", talib.CDLBELTHOLD, lambda r: r < 0),
            ("Bearish Hikkake", talib.CDLHIKKAKE, lambda r: r < 0),
            ("Doji Stall", talib.CDLDOJI, lambda r: r != 0),
            ("Spinning Top Stall", talib.CDLSPINNINGTOP, lambda r: r != 0),
        ]

        # Check bar -1 (latest closed bar) first, then bar -2 (prior rejection)
        for bar_idx in [-1, -2]:
            for name, fn, cond in bearish_funcs:
                try:
                    res = fn(opens, highs, lows, closes)
                    if cond(res[bar_idx]):
                        bar_label = "" if bar_idx == -1 else " (Prior Bar)"
                        return f"{name}{bar_label}"
                except Exception:
                    pass

        # Fallback heuristics
        recent_ranges = highs[-7:] - lows[-7:]
        if (highs[-1] - lows[-1]) <= np.min(recent_ranges):
            return "NR7 Ceiling Stall"
        elif closes[-1] < opens[-1]:
            return "Bearish Reversal Red"
        return "Ceiling Stall"

    else:
        # side == "LONG"
        bullish_funcs = [
            ("Hammer", talib.CDLHAMMER, lambda r: r > 0),
            ("Inverted Hammer", talib.CDLINVERTEDHAMMER, lambda r: r > 0),
            ("Morning Star", talib.CDLMORNINGSTAR, lambda r: r > 0),
            ("Morning Doji Star", talib.CDLMORNINGDOJISTAR, lambda r: r > 0),
            ("Bullish Engulfing", talib.CDLENGULFING, lambda r: r > 0),
            ("Piercing Pattern", talib.CDLPIERCING, lambda r: r > 0),
            ("Dragonfly Doji", talib.CDLDRAGONFLYDOJI, lambda r: r != 0),
            ("Bullish Harami", talib.CDLHARAMI, lambda r: r > 0),
            ("Three White Soldiers", talib.CDL3WHITESOLDIERS, lambda r: r > 0),
            ("Bullish Belt Hold", talib.CDLBELTHOLD, lambda r: r > 0),
            ("Bullish Hikkake", talib.CDLHIKKAKE, lambda r: r > 0),
            ("Doji Base", talib.CDLDOJI, lambda r: r != 0),
            ("Spinning Top Coil", talib.CDLSPINNINGTOP, lambda r: r != 0),
        ]

        for bar_idx in [-1, -2]:
            for name, fn, cond in bullish_funcs:
                try:
                    res = fn(opens, highs, lows, closes)
                    if cond(res[bar_idx]):
                        bar_label = "" if bar_idx == -1 else " (Prior Bar)"
                        return f"{name}{bar_label}"
                except Exception:
                    pass

        recent_ranges = highs[-7:] - lows[-7:]
        if (highs[-1] - lows[-1]) <= np.min(recent_ranges):
            return "NR7 Compression"
        return "Support Coil"


logger = logging.getLogger("schwab_screener")

SCHWAB_1000_CSV = config.BASE_DIR / "All_tickrs" / "Schwab_1000_Index®_Index_Constituents.csv"
SP500_CSV = config.BASE_DIR / "data" / "SP500.csv"


def load_schwab_1000_tickers() -> List[str]:
    """Screener universe: Schwab 1000 plus S&P 400/600 ETF holdings (see src/screener/universe.py)."""
    from src.screener.universe import load_tickers

    tickers = load_tickers()
    logger.info(f"Loaded {len(tickers)} tickers (Schwab 1000 + S&P 400/600 holdings).")
    return tickers


def load_biotech_exclusion_set() -> set[str]:
    """Build a set of symbols classified as Biotechnology or Clinical Pharma."""
    excluded = set()
    if SP500_CSV.exists():
        try:
            df = pd.read_csv(SP500_CSV)
            for _, r in df.iterrows():
                sub = str(r.get("GICS Sub-Industry", "")).lower()
                sym = str(r.get("Symbol", "")).upper().strip()
                if "biotechnology" in sub or "biotech" in sub:
                    excluded.add(sym)
        except Exception:
            pass

    # Known binary trial biotechs in midcaps
    known_biotechs = {"RVMD", "JAZZ", "ARGX", "BIIB", "ALNY", "ROIV", "INSM", "MRNA", "BNTX", "VRTX", "CRNX", "KRYS"}
    excluded.update(known_biotechs)
    return excluded


def check_market_tide(client) -> Dict[str, Any]:
    """
    Gate 1: Checks macro market tide on SPY.
    Computes SPY 20 EMA and 50 SMA.
    """
    logger.info("Evaluating Market Tide Gate (SPY)...")
    for attempt in range(2):
        try:
            r = client.get_price_history_every_day("SPY")
            if r.status_code == 200:
                candles = r.json().get("candles") or []
                if len(candles) >= 50:
                    closes = pd.Series([float(c["close"]) for c in candles])
                    last_px = float(closes.iloc[-1])
                    ema20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
                    sma50 = float(closes.rolling(50).mean().iloc[-1])

                    is_bullish = last_px >= ema20 and ema20 >= sma50
                    is_neutral = last_px >= sma50
                    trend_str = "BULLISH (TIDE ON)" if is_bullish else ("NEUTRAL / CONSOLIDATION" if is_neutral else "DEFENSIVE / BEARISH")

                    spy_20d_return = (last_px - float(closes.iloc[-21])) / float(closes.iloc[-21]) if len(closes) >= 21 else 0.0

                    logger.info(f"SPY: ${last_px:.2f} | 20 EMA: ${ema20:.2f} | 50 SMA: ${sma50:.2f} -> {trend_str}")
                    return {
                        "last_px": last_px,
                        "ema20": ema20,
                        "sma50": sma50,
                        "is_bullish": is_bullish,
                        "is_neutral": is_neutral,
                        "available": True,
                        "trend_str": trend_str,
                        "spy_20d_return": spy_20d_return,
                    }
            elif r.status_code != 200 and attempt == 0:
                time.sleep(1.0)
                continue
        except Exception as e:
            if attempt == 0:
                time.sleep(1.0)
                continue
            logger.warning(f"Failed to check SPY market tide: {e}")

    # The failure path must keep the SAME key set as the success path: callers f-format last_px/ema20/
    # sma50 unconditionally, so a partial dict raises TypeError instead of degrading to "UNKNOWN".
    # Unknown is not bullish -- a blind bullish default is how a bearish tide gets reported as a
    # confirmed uptrend (see check_market_tide consumers).
    return {
        "last_px": 0.0,
        "ema20": 0.0,
        "sma50": 0.0,
        "is_bullish": False,
        "is_neutral": False,
        "available": False,
        "trend_str": "UNKNOWN",
        "spy_20d_return": 0.0,
    }


def fetch_all_quotes_batch(client, tickers: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetch comprehensive quote + fundamental data for all tickers in chunks of 50."""
    results = {}
    total = len(tickers)
    chunk_size = 500

    logger.info(f"Fetching Schwab batch quotes for {total} constituents in chunks of {chunk_size}...")
    t0 = time.time()

    for i in range(0, total, chunk_size):
        chunk = tickers[i : i + chunk_size]
        try:
            resp = client.get_quotes(chunk)
            if resp.status_code == 401:
                client = get_schwab_client(force_new=True)
                resp = client.get_quotes(chunk)

            if resp.status_code == 200:
                data = resp.json()
                for sym, val in data.items():
                    if isinstance(val, dict):
                        results[sym] = val
        except Exception as e:
            logger.warning(f"Error fetching chunk {i//chunk_size + 1}: {e}")

    t1 = time.time()
    logger.info(f"Successfully fetched {len(results)}/{total} quotes in {t1 - t0:.2f} seconds.")
    return results


def stage1_fast_filter(
    raw_quotes: Dict[str, Dict[str, Any]],
    biotech_set: set[str],
    funnel_tracker: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Stage 1 Filter across the universe with multi-lane discovery:
      - Common: Price $10-$500 (above $500 only if large cap), 10d Vol >= 800k, non-clinical biotech.
      - Lane A (Basing): pos_52w between 18% and 68%, headroom_52w >= 15%, -4.5% <= pct_chg <= 2.0%
      - Lane B (Continuation): pos_52w > 68%, headroom_52w < 15% (near-high leaders), -4.5% <= pct_chg <= 3.5%
    """
    candidates = []

    for sym, val in raw_quotes.items():
        clean_sym = sym.replace("/", ".")
        if clean_sym.upper() in biotech_set:
            if funnel_tracker:
                funnel_tracker["rejections"]["biotech_exclusion"] = funnel_tracker["rejections"].get("biotech_exclusion", 0) + 1
            continue

        quote = val.get("quote") or {}
        fund = val.get("fundamental") or {}

        last_px = (
            quote.get("lastPrice")
            or quote.get("closePrice")
            or val.get("regular", {}).get("regularMarketLastPrice")
            or 0.0
        )
        band = price_band_reject(sym, last_px)
        if band:
            if funnel_tracker:
                funnel_tracker["rejections"][band] = funnel_tracker["rejections"].get(band, 0) + 1
            continue

        high_52 = quote.get("52WeekHigh") or 0.0
        low_52 = quote.get("52WeekLow") or 0.0
        if high_52 <= 0 or low_52 <= 0 or high_52 <= low_52:
            if funnel_tracker:
                funnel_tracker["rejections"]["missing_52w_data"] = funnel_tracker["rejections"].get("missing_52w_data", 0) + 1
            continue

        avg_10d_vol = fund.get("avg10DaysVolume") or fund.get("avg1YearVolume") or 0.0
        if avg_10d_vol < 500_000:
            if funnel_tracker:
                funnel_tracker["rejections"]["low_volume"] = funnel_tracker["rejections"].get("low_volume", 0) + 1
            continue

        tot_vol = quote.get("totalVolume") or 0
        pct_chg = quote.get("netPercentChange") or 0.0

        range_span_52w = high_52 - low_52
        pos_52w = ((last_px - low_52) / range_span_52w) * 100
        headroom_52w = (high_52 - last_px) / last_px * 100
        vol_ratio = tot_vol / avg_10d_vol if avg_10d_vol > 0 else 1.0

        lane = None
        if (
            (pct_chg >= 1.5 or (pct_chg >= 0.8 and vol_ratio >= 1.15))
            and pos_52w >= 45.0
            and -2.5 <= pct_chg <= 18.0
        ):
            # Mover and Breakout Lane (VST, NRG, momentum runners breaking out above zone)
            lane = "UNMEASURED"
        elif pos_52w < 25.0 or (pct_chg <= -3.0 and vol_ratio >= 1.15) or (pct_chg >= 1.5 and pos_52w <= 35.0):
            # Reversal & V-Bottom Recovery Lane: Deep discount (pos_52w < 25%), capitulation volume selloff, or sharp bounce off bottom
            lane = "REVERSAL"
        elif headroom_52w >= 15.0 and 18.0 <= pos_52w <= 68.0 and -4.5 <= pct_chg <= 2.5:
            lane = "BASING"
        elif pos_52w > 68.0 and headroom_52w < 15.0 and -4.5 <= pct_chg <= 3.5:
            lane = "CONTINUATION"
        elif pos_52w >= 40.0 and -4.5 <= pct_chg <= 6.0:
            lane = "CONTINUATION"

        if not lane:
            if funnel_tracker:
                funnel_tracker["rejections"]["out_of_bounds_or_excess_chg"] = funnel_tracker["rejections"].get("out_of_bounds_or_excess_chg", 0) + 1
            continue

        if funnel_tracker:
            lane_key = lane.lower()
            funnel_tracker["stage1_passed"][lane_key] = funnel_tracker["stage1_passed"].get(lane_key, 0) + 1

        setup_name = (
            "V-Bottom Reversal / Recovery" if lane == "REVERSAL"
            else ("Ground-Floor Base" if lane == "BASING"
            else ("Trend Continuation Leader" if lane == "CONTINUATION" else "Unmeasured Mover Breakout"))
        )

        candidates.append(
            {
                "symbol": clean_sym,
                "schwab_symbol": sym,
                "side": "LONG",
                "lane": lane,
                "screener_setup": setup_name,
                "price": round(float(last_px), 2),
                "52w_high": round(float(high_52), 2),
                "52w_low": round(float(low_52), 2),
                "pos_52w": round(float(pos_52w), 1),
                "headroom_52w": round(float(headroom_52w), 1),
                "high_pct": round((last_px / high_52 * 100), 1) if high_52 > 0 else 0.0,
                "volume": int(tot_vol),
                "avg_10d_vol": int(avg_10d_vol),
                "vol_ratio": round(vol_ratio, 2),
                "net_pct_change": round(float(pct_chg), 2),
                "pe_ratio": round(float(fund.get("peRatio") or 0.0), 1),
            }
        )

    logger.info(f"Stage 1 filter complete: {len(candidates)} candidates passed multi-lane liquidity, and biotech exclusions.")
    return candidates


def stage1_short_filter(
    raw_quotes: Dict[str, Dict[str, Any]],
    biotech_set: set[str],
    funnel_tracker: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Stage 1 Filter for Prime Short Candidates:
      - Price $10-$500 (above $500 only if large cap)
      - 10-day Average Volume >= 800,000 shares
      - Sitting at 52-Week High Top: pos_52w >= 88.0%
      - Bumping against ceiling: Headroom to 52w High <= 4.5%
      - Downside runway from 52w low >= 25.0% (plenty of air below)
      - Exclude clinical biotechs
    """
    candidates = []

    for sym, val in raw_quotes.items():
        clean_sym = sym.replace("/", ".")
        if clean_sym.upper() in biotech_set:
            if funnel_tracker:
                funnel_tracker["rejections"]["biotech_exclusion"] = funnel_tracker["rejections"].get("biotech_exclusion", 0) + 1
            continue

        quote = val.get("quote") or {}
        fund = val.get("fundamental") or {}

        last_px = (
            quote.get("lastPrice")
            or quote.get("closePrice")
            or val.get("regular", {}).get("regularMarketLastPrice")
            or 0.0
        )
        band = price_band_reject(sym, last_px)
        if band:
            if funnel_tracker:
                funnel_tracker["rejections"][band] = funnel_tracker["rejections"].get(band, 0) + 1
            continue

        high_52 = quote.get("52WeekHigh") or 0.0
        low_52 = quote.get("52WeekLow") or 0.0
        if high_52 <= 0 or low_52 <= 0 or high_52 <= low_52:
            if funnel_tracker:
                funnel_tracker["rejections"]["missing_52w_data"] = funnel_tracker["rejections"].get("missing_52w_data", 0) + 1
            continue

        headroom_52w = (high_52 - last_px) / last_px * 100
        range_span_52w = high_52 - low_52
        pos_52w = ((last_px - low_52) / range_span_52w) * 100
        downside_air_52w = (last_px - low_52) / last_px * 100

        # Mode A ONLY. Mode B (Stage-4 bear-flag) was removed after the 10-year verbatim run:
        # 9,112 trades at PF 0.74 (IS) / 0.79 (OOS) with 75% stopped out in 4-7 days.
        is_exhaustion = (headroom_52w <= 4.5 and pos_52w >= 88.0 and downside_air_52w >= 25.0)

        if not is_exhaustion:
            if funnel_tracker:
                funnel_tracker["rejections"]["short_band_miss"] = funnel_tracker["rejections"].get("short_band_miss", 0) + 1
            continue

        avg_10d_vol = fund.get("avg10DaysVolume") or fund.get("avg1YearVolume") or 0.0
        if avg_10d_vol < 800_000:
            if funnel_tracker:
                funnel_tracker["rejections"]["low_volume"] = funnel_tracker["rejections"].get("low_volume", 0) + 1
            continue

        tot_vol = quote.get("totalVolume") or 0
        pct_chg = quote.get("netPercentChange") or 0.0

        if funnel_tracker:
            funnel_tracker["stage1_passed"]["short"] = funnel_tracker["stage1_passed"].get("short", 0) + 1

        candidates.append(
            {
                "symbol": clean_sym,
                "schwab_symbol": sym,
                "side": "SHORT",
                "lane": "SHORT_EXHAUSTION",
                "screener_setup": "Ceiling Rejection Exhaustion",
                "price": round(float(last_px), 2),
                "52w_high": round(float(high_52), 2),
                "52w_low": round(float(low_52), 2),
                "pos_52w": round(float(pos_52w), 1),
                "headroom_52w": round(float(headroom_52w), 1),
                "downside_air_52w": round(float(downside_air_52w), 1),
                "volume": int(tot_vol),
                "avg_10d_vol": int(avg_10d_vol),
                "net_pct_change": round(float(pct_chg), 2),
                "pe_ratio": round(float(fund.get("peRatio") or 0.0), 1),
            }
        )

    logger.info(f"Stage 1 Short filter complete: {len(candidates)} overextended ceiling candidates found.")
    return candidates


def evaluate_technical_coiling(
    candles: List[Dict[str, Any]],
    spy_20d_return: float,
    lane: str = "BASING",
    reject_out: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Evaluates 60-200 daily OHLCV bars for Pre-Move Coiling & Relative Strength vs SPY across Basing or Continuation lanes."""
    def _rej(reason: str) -> None:
        if reject_out is not None:
            reject_out.append(reason)
        return None

    if len(candles) < 50:
        return _rej("short_history")

    df = pd.DataFrame(candles)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    closes = df["close"]
    highs = df["high"]
    lows = df["low"]
    vols = df["volume"]

    last_close = float(closes.iloc[-1])
    last_high = float(highs.iloc[-1])
    last_low = float(lows.iloc[-1])
    last_vol = float(vols.iloc[-1])
    if not np.isfinite(last_close) or last_close <= 0:
        return _rej("invalid_price")

    # 1. Moving Averages
    ema20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(closes.rolling(50).mean().iloc[-1])
    sma200 = (
        float(closes.rolling(200).mean().iloc[-1])
        if len(closes) >= 200
        else float(closes.rolling(len(closes)).mean().iloc[-1])
    )

    # 1. Primary Trend & Bullish Moving Average Alignment:
    if lane == "REVERSAL":
        # Reversal & V-Bottom Lane:
        # Stock was beaten down / in capitulation; price must be stabilizing at or above recent 10-bar swing low
        swing_lo_test = float(lows.iloc[-10:].min()) if len(lows) >= 10 else float(lows.min())
        if last_close < (swing_lo_test * 0.98):
            return _rej("trend_alignment")
    else:
        # Must be above rising 200 SMA (or within 2%)
        if last_close < (sma200 * 0.98):
            return _rej("trend_alignment")

        # Disqualify downtrend / relief-bounce traps:
        # Price must not be capped underneath a declining 50 SMA
        if last_close < (sma50 * 0.995):
            return _rej("trend_alignment")

        # 20 EMA must be above 50 SMA (bullish moving average alignment; no death crosses)
        if ema20 < (sma50 * 0.985):
            return _rej("trend_alignment")

        # 50 SMA must be healthy relative to 200 SMA (Stage 1 base or Stage 2 advance)
        if sma50 < (sma200 * 0.98):
            return _rej("trend_alignment")

    # Extension limits (25% for basing, 35% for continuation leaders, up to 45% for unmeasured movers)
    ext_200_pct = (last_close - sma200) / sma200 * 100
    max_ext = 45.0 if lane == "UNMEASURED" else (35.0 if lane == "CONTINUATION" else 25.0)
    if lane != "REVERSAL" and ext_200_pct > max_ext:
        return _rej("extended_200")

    # 2. Gate 2: Relative Strength vs SPY over 20 days
    ticker_20d_return = (last_close - float(closes.iloc[-21])) / float(closes.iloc[-21]) if len(closes) >= 21 else 0.0
    relative_strength = ticker_20d_return - spy_20d_return  # Excess return vs SPY
    min_rs = 0.0 if lane in ("CONTINUATION", "UNMEASURED") else (-0.75 if lane == "REVERSAL" else -0.10)
    if relative_strength < min_rs:
        return _rej("rs_lag")

    # 3. Support Proximity or Unmeasured Mover Breakout Gate
    dist_ema20_pct = abs(last_close - ema20) / last_close * 100
    dist_sma50_pct = abs(last_close - sma50) / last_close * 100
    near_ema20 = dist_ema20_pct <= 4.5 and last_close >= (ema20 * 0.985)
    near_sma50 = dist_sma50_pct <= 4.5 and last_close >= (sma50 * 0.985)

    if lane == "UNMEASURED":
        # Unmeasured Mover & Breakout: Volume expansion, break of 20d high, 1-to-3 day move >= 2.5% above zone
        high_20d_prior = float(highs.iloc[-21:-1].max()) if len(highs) >= 21 else float(highs.iloc[:-1].max())
        break_20d = (last_high >= high_20d_prior * 0.99) or (last_close >= high_20d_prior * 0.985)
        avg_vol_20 = float(vols.rolling(20).mean().iloc[-1])
        rvol = (last_vol / avg_vol_20) if avg_vol_20 > 0 else 1.0
        rvol_ok = (rvol >= 1.0) or (last_vol >= 400_000)
        move_above_ema20 = (last_close - ema20) / ema20 * 100
        move_3d_pct = (last_close - float(closes.iloc[-4])) / float(closes.iloc[-4]) * 100 if len(closes) >= 4 else move_above_ema20
        move_ok = (move_above_ema20 >= 2.5 or move_3d_pct >= 2.5)

        if not (break_20d and rvol_ok and move_ok):
            return _rej("breakout_gate")
    elif lane == "REVERSAL":
        # Reversal & V-Bottom: price holds near recent swing low or lower BB / support
        pass
    else:
        max_dist = 4.5 if lane == "CONTINUATION" else 3.5
        near_ema20_lane = dist_ema20_pct <= max_dist and last_close >= (ema20 * 0.985)
        near_sma50_lane = dist_sma50_pct <= max_dist and last_close >= (sma50 * 0.985)
        if not (near_ema20_lane or near_sma50_lane):
            return _rej("support_distance")

    # 4. ATR & Bollinger / Keltner Squeeze
    tr1 = highs - lows
    tr2 = (highs - closes.shift(1)).abs()
    tr3 = (lows - closes.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr20 = float(tr.rolling(20).mean().iloc[-1])

    # Bollinger Bands (20, 2.0)
    bb_mid = closes.rolling(20).mean().iloc[-1]
    bb_std = closes.rolling(20).std().iloc[-1]
    bb_upper = bb_mid + (2.0 * bb_std)
    bb_lower = bb_mid - (2.0 * bb_std)

    # Keltner Channels (20, 1.5)
    kc_upper = bb_mid + (1.5 * atr20)
    kc_lower = bb_mid - (1.5 * atr20)

    squeeze_on = (bb_lower > kc_lower) and (bb_upper < kc_upper)

    # 5. NR7 (Narrowest range in 7 days)
    recent_ranges = (highs - lows).iloc[-7:]
    nr7 = (last_high - last_low) <= recent_ranges.min()

    # 6. Volume Exhaustion
    avg_vol_20 = float(vols.rolling(20).mean().iloc[-1])
    vol_dry = (last_vol / avg_vol_20) <= 0.80 if avg_vol_20 > 0 else False
    vol_declining_3d = vols.iloc[-1] < vols.iloc[-2] < vols.iloc[-3] if len(vols) >= 3 else False

    # 7. 60-Day Range & Resistance Runway
    high_60d = float(highs.iloc[-60:].max()) if len(highs) >= 60 else float(highs.max())
    low_60d = float(lows.iloc[-60:].min()) if len(lows) >= 60 else float(lows.min())
    headroom_pct = (high_60d - last_close) / last_close * 100
    range_span_60d = high_60d - low_60d
    range_pos_pct = ((last_close - low_60d) / range_span_60d * 100) if range_span_60d > 0 else 50.0

    # For basing lane, require at least 6.0% headroom to prior 60d resistance
    if lane == "BASING" and headroom_pct < 6.0:
        return _rej("headroom_under_6")

    # 8. Revanth Proxy R:R & Dynamic Structural + Vol-Regime Stop (with buffer below support):
    from src.tracking.trade_rules import dynamic_swing_atr_floor
    swing_lo = float(lows.iloc[-10:].min()) if len(lows) >= 10 else float(lows.min())
    if lane == "REVERSAL":
        target_hi = round(max(ema20, last_close * 1.10), 2)
        sup_ref = swing_lo
    else:
        target_hi = round(high_60d * 1.12, 2) if (lane in ("CONTINUATION", "UNMEASURED") or high_60d <= last_close) else high_60d
        sup_ref = min(s for s in (swing_lo, ema20, sma50) if s is not None and s > 0)
    k_floor = dynamic_swing_atr_floor(atr20 / last_close if last_close > 0 else None, hv20_low=bool(squeeze_on or nr7), close_only=True)
    stop_calc = round(min(sup_ref - (0.25 * atr20), last_close - (k_floor * atr20)), 2)
    raw_risk = last_close - stop_calc
    long_risk = max(0.50, min(raw_risk, last_close * 0.15)) if raw_risk > 0 else 0.50
    long_reward = max(target_hi - last_close, 0.01)
    long_rr = round(long_reward / long_risk, 1) if long_risk > 0 and long_reward > 0 else 0.0
    atrs_up = round(long_risk / atr20, 2) if atr20 > 0 else 0.0

    if long_rr < 1.5:
        return _rej("rr_under_1_5")

    # CONTINUATION exit target capped at 2.5R. 10-year verbatim IS/OOS: high_60d*1.12 was only reached
    # on 2.5-2.8% of trades (54% expired at the 21-bar timeout); capping the EXIT at 2.5R raised target-hit
    # rate to 12.5-18.5% and portfolio CAGR +14.18% -> +17.29% (IS) / +10.87% -> +22.01% (OOS),
    # Sharpe 0.81 -> 0.98 (IS) / 0.66 -> 1.10 (OOS). The R:R gate above keeps the uncapped target, exactly
    # as measured (only the exit target moves).
    exit_target_hi = target_hi
    if lane == "CONTINUATION":
        exit_target_hi = round(min(target_hi, last_close + 2.5 * long_risk), 2)

    if lane == "UNMEASURED":
        setup_posture = "Unmeasured Mover Breakout"
    elif lane == "REVERSAL":
        setup_posture = "V-Bottom Reversal / Recovery"
    elif lane == "CONTINUATION":
        setup_posture = "Trend Continuation (20 EMA Pullback Stalking)"
    else:
        setup_posture = "Open Runway (Dip Buy)" if headroom_pct >= 12.0 else "Mid-Base Coil (Pullback)"
    atr_pct = (atr20 / last_close) * 100

    # 9. Candlestick Pattern Recognition via TA-Lib (Bullish at Support)
    opens_arr = df["open"].values.astype(np.float64)
    highs_arr = df["high"].values.astype(np.float64)
    lows_arr = df["low"].values.astype(np.float64)
    closes_arr = df["close"].values.astype(np.float64)
    bull_pattern = detect_candlestick_pattern_talib(opens_arr, highs_arr, lows_arr, closes_arr, side="LONG")

    # 10. Pine Screener Engine Integration (rev-screener.pine)
    try:
        from src.screener.pine_screener_engine import evaluate_pine_screener_model
        pine_metrics = evaluate_pine_screener_model(df)
    except Exception as e_pine:
        logger.debug(f"Pine screener calculation warning: {e_pine}")
        pine_metrics = {}

    # Strict Quality Gate for Long Basing Setups:
    stage = pine_metrics.get("weinstein_stage")
    if stage is not None and stage in (3, 4) and lane not in ("UNMEASURED", "REVERSAL"):
        return _rej("stage_3_4")  # Stage 4 is a declining falling knife; Stage 3 is topping distribution.

    score = pine_metrics.get("priority_score")
    if score is not None and score < 50.0 and lane not in ("UNMEASURED", "REVERSAL"):
        return _rej("score_below_50")  # Weak setup below conviction threshold.

    if lane == "REVERSAL":
        p_str = (bull_pattern or "").lower()
        has_rev_pattern = any(k in p_str for k in ("hammer", "harami", "engulfing", "star", "piercing", "doji", "reversal", "coil", "compression"))
        _raw_rsi2 = pine_metrics.get("rsi2")
        if _raw_rsi2 is None:
            _raw_rsi2 = pine_metrics.get("connors_rsi_raw")
        if _raw_rsi2 is None:
            _raw_rsi2 = pine_metrics.get("connors_rsi3")
        rsi2_val = float(_raw_rsi2) if _raw_rsi2 is not None else 50.0
        is_rsi_os = rsi2_val <= 25.0
        is_rev_zone = (pine_metrics.get("rev_zone_long") or 0.0) >= 2.0 or bool(pine_metrics.get("is_extreme_reversal"))
        if not (has_rev_pattern or is_rsi_os or is_rev_zone):
            return _rej("reversal_no_pattern")



    res = {
        "bar_close": round(last_close, 2),
        "ema20": round(ema20, 2),
        "sma50": round(sma50, 2),
        "sma200": round(sma200, 2),
        "ext_200_pct": round(float(ext_200_pct), 1),
        "dist_ema20_pct": round(dist_ema20_pct, 2),
        "dist_sma50_pct": round(dist_sma50_pct, 2),
        "relative_strength_20d": round(relative_strength * 100, 2),
        "squeeze_on": bool(squeeze_on),
        "nr7": bool(nr7),
        "vol_dry": bool(vol_dry),
        "vol_declining_3d": bool(vol_declining_3d),
        "headroom_pct": round(float(headroom_pct), 1),
        "ceiling_level": round(float(high_60d), 2),
        "stop_level": stop_calc,
        "target_level": round(float(exit_target_hi), 2),
        "long_rr": long_rr,
        "atrs_up": atrs_up,
        "range_pos_pct": round(float(range_pos_pct), 1),
        "is_ceiling_coil": False,
        "setup_posture": setup_posture,
        "pattern": bull_pattern,
        "atr_pct": round(float(atr_pct), 2),
        "support_level": round(float(ema20 if near_ema20 else sma50), 2),
        "support_type": "20 EMA" if near_ema20 else ("50 SMA" if near_sma50 else "Breakout Base"),
        "side": "LONG",
        "lane": lane,
    }
    res.update(pine_metrics)
    return res


def print_funnel_summary(funnel_tracker: Dict[str, Any]):
    """Logs detailed count of how many tickers reach and drop out at each filter stage."""
    total = funnel_tracker.get("total_quotes", 0)
    rej = funnel_tracker.get("rejections", {})
    stg1 = funnel_tracker.get("stage1_passed", {})
    stg2_rej = funnel_tracker.get("stage2_rejections", {})
    stg2_pass = funnel_tracker.get("stage2_passed", 0)

    print("\n" + "=" * 95)
    print("📊 SCHWAB SCREENER FUNNEL AUDIT (Stage-by-Stage Drop-off Breakdown)")
    print("=" * 95)
    print(f"  Total Constituents Evaluated:      {total:>5}")
    print(f"  • Rejected - Biotech Exclusion:    {rej.get('biotech_exclusion', 0):>5}")
    print(f"  • Rejected - Price < $10.00:       {rej.get('price_under_min', 0):>5}")
    print(f"  • Rejected - > $500, not large cap:{rej.get('price_over_max_not_large_cap', 0):>5}")
    print(f"  • Rejected - Volume < 500k:        {rej.get('low_volume', 0):>5}")
    print(f"  • Rejected - Missing 52w Data:     {rej.get('missing_52w_data', 0):>5}")
    print(f"  • Rejected - Out of Bounds / Chg:  {rej.get('out_of_bounds_or_excess_chg', 0):>5}")
    print(f"  ---------------------------------------------------------------------------------")
    print(f"  Passed Stage 1 Fast Filter:        {sum(stg1.values()):>5}")
    print(f"    - Basing Lane:                   {stg1.get('basing', 0):>5}")
    print(f"    - Continuation Lane:             {stg1.get('continuation', 0):>5}")
    print(f"    - Reversal Lane:                 {stg1.get('reversal', 0):>5}")
    print(f"    - Unmeasured Mover Lane:         {stg1.get('unmeasured', 0):>5}")
    if stg1.get('short', 0) > 0:
        print(f"    - Short Exhaustion Lane:         {stg1.get('short', 0):>5}")
    print(f"  ---------------------------------------------------------------------------------")
    print(f"  Stage 2 Technical Scanned:         {funnel_tracker.get('stage2_scanned', 0):>5}")
    if stg2_rej:
        for reason, cnt in sorted(stg2_rej.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  • Rejected - {reason:<22} {cnt:>5}")
    else:
        print(f"  • Rejected - Technical / MA / R:R: {0:>5}")
    print(f"  ---------------------------------------------------------------------------------")
    print(f"  Passed Stage 2 Final Survivors:    {stg2_pass:>5}")
    short_scanned = funnel_tracker.get("stage2_short_scanned", 0)
    if short_scanned:
        short_rej = funnel_tracker.get("stage2_short_rejections", {})
        print(f"  ---------------------------------------------------------------------------------")
        print(f"  Stage 2 Short Scanned:             {short_scanned:>5}")
        for reason, cnt in sorted(short_rej.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  • Short Rej - {reason:<21} {cnt:>5}")
        print(f"  Passed Stage 2 Short Survivors:    {funnel_tracker.get('stage2_short_passed', 0):>5}")
    print("=" * 95 + "\n")


def run_stage2_technical_scan(
    client,
    candidates: List[Dict[str, Any]],
    spy_20d_return: float,
    max_workers: int = 4,
    funnel_tracker: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Pulls historical daily candles for Stage 1 survivors and scores pre-move coiling."""
    survivors = []
    logger.info(f"Running Stage 2 Technical Compression scan across {len(candidates)} candidates...")

    stage2_rej: Dict[str, int] = dict(funnel_tracker.get("stage2_rejections") or {}) if funnel_tracker is not None else {}

    def _eval_ticker(cand):
        schwab_sym = cand["schwab_symbol"]
        cand_lane = cand.get("lane", "BASING")
        for attempt in range(3):
            try:
                r = client.get_price_history_every_day(schwab_sym)
                if r.status_code == 429:
                    time.sleep(1.0 + attempt * 0.75)
                    continue
                if r.status_code == 200:
                    data = r.json()
                    candles = data.get("candles") or []
                    reasons: List[str] = []
                    metrics = evaluate_technical_coiling(candles, spy_20d_return, lane=cand_lane, reject_out=reasons)
                    if metrics:
                        cand_copy = dict(cand)
                        if metrics.get("bar_close") is not None:
                            cand_copy["quote_price"] = cand_copy.get("price")
                            cand_copy["price"] = float(metrics["bar_close"])
                        cand_copy.update(metrics)
                        cand_copy["side"] = "LONG"
                        cand_copy["lane"] = cand_lane
                        return cand_copy, None
                    return None, (reasons[0] if reasons else "technical_filter_failed")
            except Exception as e:
                logger.debug(f"Error fetching candles for {schwab_sym}: {e}")
                time.sleep(0.5)
        return None, "data_error"

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_eval_ticker, c): c for c in candidates}
        for future in concurrent.futures.as_completed(futures):
            res, rej_reason = future.result()
            if res:
                survivors.append(res)
            elif rej_reason:
                stage2_rej[rej_reason] = stage2_rej.get(rej_reason, 0) + 1

    if funnel_tracker is not None:
        funnel_tracker["stage2_scanned"] = len(candidates)
        funnel_tracker["stage2_rejections"] = stage2_rej
        funnel_tracker["stage2_passed"] = len(survivors)

    # Sort deterministically: Core lane tier (BASING 10y OOS PF 1.45 > CONTINUATION PF 1.21 > shadow)
    # > PB funnel > proxy R:R > Squeeze active > Long R:R > headroom.
    _lane_rank = {"BASING": 2, "CONTINUATION": 1}
    survivors.sort(
        key=lambda x: (
            _lane_rank.get(str(x.get("lane") or "").upper(), 0),
            bool(x.get("pb_funnel")),
            float(x.get("proxy_rr", x.get("long_rr", 0.0)) or 0.0),
            bool(x.get("squeeze_on", False)),
            float(x.get("long_rr", 0.0)),
            float(x.get("headroom_pct", 0.0))
        ),
        reverse=True
    )
    logger.info(f"Stage 2 scan complete: {len(survivors)} pre-move coiled setups survived all gates.")
    return survivors


def save_scan_funnel(funnel_data: Dict[str, Any], date_str: str) -> Path:
    """Saves complete screening funnel audit to data/raw/<date_str>/scan_funnel.json."""
    out_dir = config.BASE_DIR / "data" / "raw" / date_str
    out_dir.mkdir(parents=True, exist_ok=True)
    funnel_file = out_dir / "scan_funnel.json"
    funnel_file.write_text(json.dumps(funnel_data, indent=2), encoding="utf-8")
    logger.info(f"Screening funnel recorded to {funnel_file}")
    return funnel_file


def save_survivors_manifest(top_picks: List[Dict[str, Any]], date_str: str) -> Path:
    """Save the screener snapshot to data/raw/<date_str>/schwab_survivors.json ONLY.

    survivors.json is the research queue (watch_runaway / mover rows appended by
    alert_db._sync_to_survivors_file). Writing screener output into it both mislabeled the
    queue as screener candidates and silently dropped queue rows on every scan."""
    out_dir = config.BASE_DIR / "data" / "raw" / date_str
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = []
    for p in top_picks:
        manifest.append(
            {
                "Ticker": str(p["symbol"]),
                "Symbol": str(p["symbol"]),
                "symbol": str(p["symbol"]),
                "source": "schwab_pre_move_scan",
                "side": str(p.get("side", "LONG")),
                "lane": str(p.get("lane", "BASING")),
                "screener_setup": str(p.get("setup_posture") or f"Pre-Move Compression ({p.get('support_type', '20 EMA')})"),
                "setup_posture": str(p.get("setup_posture", "Pullback")),
                "support_level": float(p["support_level"]),
                "stop_level": float(p.get("stop_level", p["support_level"])),
                "target_level": float(p.get("target_level", p.get("ceiling_level", 0.0))),
                "long_rr": float(p.get("long_rr", 1.5)),
                "atrs_up": float(p.get("atrs_up", 0.0)),
                "ceiling_level": float(p.get("ceiling_level", 0.0)),
                "headroom_pct": float(p.get("headroom_pct", 0.0)),
                "headroom_52w": float(p.get("headroom_52w", 0.0)),
                "pos_52w": float(p.get("pos_52w", 50.0)),
                "is_ceiling_coil": bool(p.get("is_ceiling_coil", False)),
                "range_pos_pct": float(p.get("range_pos_pct", 50.0)),
                "atr_pct": float(p["atr_pct"]),
                "pattern": str(p.get("pattern", "Support Coil")),
                "relative_strength_20d": float(p["relative_strength_20d"]),
                "squeeze_on": bool(p["squeeze_on"]),
                "nr7": bool(p["nr7"]),
                "vol_dry": bool(p.get("vol_dry", False)),
                "price": float(p["price"]),
                # Pine Screener Engine Fields (rev-screener.pine)
                "weinstein_stage": int(p.get("weinstein_stage", 1)),
                "rev_zone_long": float(p.get("rev_zone_long", 0.0)),
                "rev_zone_short": float(p.get("rev_zone_short", 0.0)),
                "is_extreme_reversal": bool(p.get("is_extreme_reversal", False)),
                "buy_score": float(p.get("buy_score", 50.0)),
                "sell_score": float(p.get("sell_score", 50.0)),
                "prime_signal": int(p.get("prime_signal", 0)),
                "vcp_energy": int(p.get("vcp_energy", 0)),
                "entry_rank": float(p.get("entry_rank", 50.0)),
                "priority_score": float(p.get("priority_score", 50.0)),
                "priority_tier": str(p.get("priority_tier", "MONITOR")),
                # PB funnel is the autonomous-dispatch gate; proxy_rr is the tiebreak. Both must
                # survive the manifest or the UI sorts on long_rr and shows no PB badge at all.
                "pb_funnel": p.get("pb_funnel"),
                "proxy_rr": (float(p["proxy_rr"]) if p.get("proxy_rr") is not None else None),
                "tastytrade": p.get("tastytrade"),
                "tastytrade_alert_active": bool(p.get("tastytrade_alert_active", False)),
            }
        )

    schwab_file = out_dir / "schwab_survivors.json"
    schwab_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    logger.info(f"Saved {len(manifest)} coiled swing candidates to {schwab_file}")
    return schwab_file


_ALL_SURVIVOR_FIELDS = (
    "lane",
    "price",
    "pattern",
    "squeeze_on",
    "nr7",
    "vol_dry",
    "vol_declining_3d",
    "weinstein_stage",
    "priority_score",
    "priority_tier",
    "rev_zone_long",
    "rev_zone_short",
    "rsi2",
    "is_extreme_reversal",
    "pb_funnel",
    "relative_strength_20d",
    "rel_20d_vs_spy",
    "long_rr",
    "short_rr",
    "proxy_rr",
    "support_level",
    "stop_level",
    "target_level",
    "ceiling_level",
    "atr_pct",
    "ext_200_pct",
    "headroom_pct",
)


def save_all_survivors_snapshot(
    long_survivors: List[Dict[str, Any]],
    short_survivors: List[Dict[str, Any]],
    date_str: str,
) -> Path:
    """Persist all scored Stage-2 survivors (not capped at top_n) for pattern forward-scoring.

    Merges by (symbol, side) within the date-scoped file so intraday scans preserve earlier hits
    and a long-only or short-only scan never wipes the other side.
    """
    out_dir = config.BASE_DIR / "data" / "raw" / date_str
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_file = out_dir / "schwab_survivors_all.json"

    now_iso = datetime.now(ZoneInfo("America/Denver")).isoformat(timespec="seconds")
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if snap_file.exists():
        try:
            existing = json.loads(snap_file.read_text(encoding="utf-8"))
            if isinstance(existing, list):
                for row in existing:
                    if isinstance(row, dict) and row.get("symbol"):
                        key = (str(row["symbol"]).upper(), str(row.get("side") or "LONG").upper())
                        merged[key] = row
        except Exception as e_read:
            logger.warning(f"Could not read existing {snap_file}; starting fresh: {e_read}")

    incoming = [(p, str(p.get("side") or "LONG").upper()) for p in (long_survivors or [])]
    incoming += [(p, "SHORT") for p in (short_survivors or [])]

    for p, side in incoming:
        sym = str(p.get("symbol") or p.get("Ticker") or "").strip().upper()
        if not sym:
            continue
        key = (sym, side)
        prev = merged.get(key) or {}
        rec: Dict[str, Any] = {
            "symbol": sym,
            "side": side,
            "scan_date": date_str,
            "first_seen_at": prev.get("first_seen_at") or now_iso,
            "captured_at": now_iso,
        }
        for field in _ALL_SURVIVOR_FIELDS:
            rec[field] = p.get(field)
        merged[key] = rec

    ordered = [merged[k] for k in sorted(merged.keys(), key=lambda ks: (ks[1], ks[0]))]
    tmp_file = snap_file.with_suffix(".json.tmp")
    tmp_file.write_text(json.dumps(ordered, indent=2), encoding="utf-8")
    os.replace(tmp_file, snap_file)
    logger.info(f"Saved {len(ordered)} total scored survivors ({len(incoming)} this scan) to {snap_file}")
    return snap_file


def evaluate_short_setup(
    candles: List[Dict[str, Any]],
    spy_ret_20d: Optional[float] = None,
    reject_out: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Evaluates Mode A (Ceiling Exhaustion) short candidates.

    Mode A catches parabolic blow-off tops (>= 15% above 200 SMA, within 5% of 60d high).
    Mode B (Stage-4 bear-flag) was removed after the 10-year verbatim run measured PF 0.74 (IS) /
    0.79 (OOS) across 9,112 trades with 75% stopped out in 4-7 days — mechanical single-stock
    shorting has no measured edge in any regime.
    `spy_ret_20d` is retained for signature compatibility (informational only).
    """
    def _rej(reason: str) -> None:
        if reject_out is not None:
            reject_out.append(reason)
        return None

    if len(candles) < 50:
        return _rej("short_history")

    df = pd.DataFrame(candles)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    closes = df["close"]
    highs = df["high"]
    lows = df["low"]
    vols = df["volume"]

    last_close = float(closes.iloc[-1])
    last_open = float(df["open"].iloc[-1])
    last_high = float(highs.iloc[-1])
    last_low = float(lows.iloc[-1])
    last_vol = float(vols.iloc[-1])
    if not np.isfinite(last_close) or last_close <= 0:
        return _rej("invalid_price")

    ema20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(closes.rolling(50).mean().iloc[-1])
    sma200 = (
        float(closes.rolling(200).mean().iloc[-1])
        if len(closes) >= 200
        else float(closes.rolling(len(closes)).mean().iloc[-1])
    )

    ext_200_pct = (last_close - sma200) / sma200 * 100 if sma200 > 0 else 0.0
    high_60d = float(highs.iloc[-60:].max()) if len(highs) >= 60 else float(highs.max())
    headroom_60d = (high_60d - last_close) / last_close * 100
    downside_to_50sma = (last_close - sma50) / last_close * 100

    # Volatility Squeeze & ATR20
    tr1 = highs - lows
    tr2 = (highs - closes.shift(1)).abs()
    tr3 = (lows - closes.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr20 = float(tr.rolling(20).mean().iloc[-1])
    if not (atr20 > 0):
        return _rej("missing_atr")

    bb_mid = closes.rolling(20).mean().iloc[-1]
    bb_std = closes.rolling(20).std().iloc[-1]
    bb_upper = bb_mid + (2.0 * bb_std)
    bb_lower = bb_mid - (2.0 * bb_std)
    kc_upper = bb_mid + (1.5 * atr20)
    kc_lower = bb_mid - (1.5 * atr20)
    squeeze_on = bool((bb_lower > kc_lower) and (bb_upper < kc_upper))

    recent_ranges = (highs - lows).iloc[-7:]
    nr7 = bool((last_high - last_low) <= recent_ranges.min())
    avg_vol_20 = float(vols.rolling(20).mean().iloc[-1])
    vol_dry = bool((last_vol / avg_vol_20) <= 0.80 if avg_vol_20 > 0 else False)

    opens_arr = df["open"].values.astype(np.float64)
    highs_arr = df["high"].values.astype(np.float64)
    lows_arr = df["low"].values.astype(np.float64)
    closes_arr = df["close"].values.astype(np.float64)
    pattern = detect_candlestick_pattern_talib(opens_arr, highs_arr, lows_arr, closes_arr, side="SHORT")

    mode_a = (ext_200_pct >= 15.0 and headroom_60d <= 5.0)
    stock_ret_20d = ((last_close / float(closes.iloc[-21])) - 1.0) * 100.0 if len(closes) >= 21 and float(closes.iloc[-21]) > 0 else 0.0
    rel_20d = (stock_ret_20d - float(spy_ret_20d)) if spy_ret_20d is not None else stock_ret_20d

    if not mode_a:
        return _rej("not_mode_a")

    ceiling_level = round(high_60d, 2)
    stop_level = round(high_60d * 1.015, 2)
    target_level = round(sma50, 2)
    risk = stop_level - last_close
    reward = last_close - target_level
    rr_ratio = round(reward / risk, 1) if risk > 0 and reward > 0 else 1.0
    if rr_ratio < 1.5:
        return _rej("rr_under_1_5")
    posture_prefix = "Ceiling Rejection"
    headroom_out = round(headroom_60d, 1)

    # Pine Screener Engine Integration (rev-screener.pine) — SHORT side mirrors scoring
    try:
        from src.screener.pine_screener_engine import evaluate_pine_screener_model
        pine_metrics = evaluate_pine_screener_model(df, side="SHORT")
    except Exception as e_pine:
        logger.debug(f"Pine screener calculation warning: {e_pine}")
        pine_metrics = {}

    stage = pine_metrics.get("weinstein_stage")
    is_extreme = pine_metrics.get("is_extreme_reversal", False)
    if stage == 2 and not is_extreme:
        return _rej("stage_2_not_extreme")

    score = pine_metrics.get("priority_score")
    if score is not None and score < 50.0:
        return _rej("score_below_50")

    res = {
        "bar_close": round(last_close, 2),
        "ceiling_level": ceiling_level,
        "headroom_pct": headroom_out,
        "ext_200_pct": round(ext_200_pct, 1),
        "downside_to_50sma": round(downside_to_50sma, 1),
        "rel_20d_vs_spy": round(rel_20d, 1),
        "sma50": round(sma50, 2),
        "sma200": round(sma200, 2),
        "ema20": round(ema20, 2),
        "squeeze_on": squeeze_on,
        "nr7": nr7,
        "vol_dry": vol_dry,
        "pattern": pattern,
        "stop_level": stop_level,
        "target_level": target_level,
        "short_rr": rr_ratio,
        "short_mode": "CEILING_EXHAUSTION",
        "setup_posture": f"{posture_prefix} ({pattern})",
    }
    res.update(pine_metrics)
    return res


def run_stage2_short_scan(
    client, candidates: List[Dict[str, Any]], max_workers: int = 4,
    spy_ret_20d: Optional[float] = None,
    funnel_tracker: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Pulls historical daily candles for Stage 1 short candidates and scores Mode A ceiling exhaustion."""
    survivors = []
    short_rej: Dict[str, int] = dict(funnel_tracker.get("stage2_short_rejections") or {}) if funnel_tracker is not None else {}
    logger.info(f"Running Stage 2 Short scan (Ceiling Exhaustion) across {len(candidates)} candidates...")

    def _eval_ticker(cand):
        schwab_sym = cand["schwab_symbol"]
        for attempt in range(2):
            try:
                r = client.get_price_history_every_day(schwab_sym)
                if r.status_code == 429:
                    time.sleep(1.0)
                    continue
                if r.status_code == 200:
                    data = r.json()
                    candles = data.get("candles") or []
                    reasons: List[str] = []
                    metrics = evaluate_short_setup(candles, spy_ret_20d=spy_ret_20d, reject_out=reasons)
                    if metrics:
                        cand_copy = dict(cand)
                        if metrics.get("bar_close") is not None:
                            cand_copy["quote_price"] = cand_copy.get("price")
                            cand_copy["price"] = float(metrics["bar_close"])
                        cand_copy.update(metrics)
                        return cand_copy, None
                    return None, (reasons[0] if reasons else "technical_filter_failed")
            except Exception as e:
                logger.debug(f"Error fetching candles for {schwab_sym}: {e}")
                time.sleep(0.5)
        return None, "data_error"

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_eval_ticker, c): c for c in candidates}
        for future in concurrent.futures.as_completed(futures):
            res, rej_reason = future.result()
            if res:
                survivors.append(res)
            elif rej_reason:
                short_rej[rej_reason] = short_rej.get(rej_reason, 0) + 1

    if funnel_tracker is not None:
        funnel_tracker["stage2_short_scanned"] = len(candidates)
        funnel_tracker["stage2_short_rejections"] = short_rej
        funnel_tracker["stage2_short_passed"] = len(survivors)

    # Sort deterministically: Priority score > Extreme reversal > Squeeze active > Short R:R
    survivors.sort(
        key=lambda x: (
            x.get("priority_tier") == "HIGH_PRIORITY",
            float(x.get("priority_score", 0.0)),
            bool(x.get("is_extreme_reversal", False)),
            bool(x.get("squeeze_on", False)),
            float(x.get("short_rr", 0.0)),
            float(x.get("downside_to_50sma", 0.0))
        ),
        reverse=True
    )
    logger.info(f"Stage 2 Short scan complete: {len(survivors)} prime short setups survived all gates.")
    return survivors


def save_short_manifest(top_picks: List[Dict[str, Any]], date_str: str) -> Path:
    """Saves qualified short candidates into data/raw/<date_str>/short_survivors.json."""
    out_dir = config.BASE_DIR / "data" / "raw" / date_str
    out_dir.mkdir(parents=True, exist_ok=True)
    short_file = out_dir / "short_survivors.json"

    manifest = []
    for p in top_picks:
        manifest.append(
            {
                "Ticker": str(p["symbol"]),
                "Symbol": str(p["symbol"]),
                "symbol": str(p["symbol"]),
                "source": "schwab_short_scan",
                "side": "SHORT",
                "screener_setup": str(p.get("setup_posture") or "Prime Short (Ceiling Rejection)"),
                "setup_posture": str(p.get("setup_posture", "Ceiling Rejection")),
                "pattern": str(p.get("pattern", "Ceiling Stall")),
                "price": float(p["price"]),
                "ceiling_level": float(p.get("ceiling_level", 0.0)),
                "headroom_pct": float(p.get("headroom_pct", 0.0)),
                "ext_200_pct": float(p.get("ext_200_pct", 0.0)),
                "downside_to_50sma": float(p.get("downside_to_50sma", 0.0)),
                "target_level": float(p.get("target_level", 0.0)),
                "stop_level": float(p.get("stop_level", 0.0)),
                "short_rr": float(p.get("short_rr", 1.0)),
                "squeeze_on": bool(p.get("squeeze_on", False)),
                "nr7": bool(p.get("nr7", False)),
                "vol_dry": bool(p.get("vol_dry", False)),
                "pos_52w": float(p.get("pos_52w", 95.0)),
                "headroom_52w": float(p.get("headroom_52w", 2.0)),
                # Pine Screener Engine Fields (rev-screener.pine)
                "weinstein_stage": int(p.get("weinstein_stage", 3)),
                "rev_zone_long": float(p.get("rev_zone_long", 0.0)),
                "rev_zone_short": float(p.get("rev_zone_short", 0.0)),
                "is_extreme_reversal": bool(p.get("is_extreme_reversal", False)),
                "buy_score": float(p.get("buy_score", 50.0)),
                "sell_score": float(p.get("sell_score", 50.0)),
                "prime_signal": int(p.get("prime_signal", 0)),
                "vcp_energy": int(p.get("vcp_energy", 0)),
                "entry_rank": float(p.get("entry_rank", 50.0)),
                "priority_score": float(p.get("priority_score", 50.0)),
                "priority_tier": str(p.get("priority_tier", "MONITOR")),
                "tastytrade": p.get("tastytrade"),
                "tastytrade_alert_active": bool(p.get("tastytrade_alert_active", False)),
            }
        )

    short_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    logger.info(f"Saved {len(manifest)} prime short candidates to {short_file}")
    return short_file


# Note: Unified run_schwab_pre_move_scan is defined below with full autonomous pipeline support.

def create_screener_feature_payload(
    sym: str,
    cand: Dict[str, Any],
    rt_quote: Optional[Dict[str, Any]] = None,
    t_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Typed screener feature payload for a candidate WITHOUT a fresh TradingView scrape.

    Provenance contract (see implementation plan, Batch A — "No Synthetic Indicator
    Fabrication"): this is NOT a TradingView Data Window and must never be read as one.
    It carries only OBSERVED Schwab scan metrics with explicit source="SCHWAB_SCAN".
    Unavailable Pine fields are None — never fabricated. The deterministic filter treats
    this payload as research-interested (WATCH) and NEVER fires its measured PASS lanes
    (Code 20 / RSI2 / RR-at-market) on it.
    """
    t_date = t_date or datetime.now().strftime("%Y-%m-%d")

    def _obs(key: str, default=None):
        v = cand.get(key)
        return v if v is not None else default

    price = None
    if rt_quote:
        price = rt_quote.get("price") or rt_quote.get("last_price")
    if price is None:
        price = _obs("price") or _obs("close")
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None

    side = str(_obs("side", "LONG")).upper()

    def _level(key: str):
        v = _obs(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    tt = cand.get("tastytrade") or {}

    payload = {
        # Provenance — the single source of truth that this is NOT a Data Window.
        "datawindow_source": "SCHWAB_SCAN",
        "source": "SCHWAB_SCAN",
        "ticker": sym.upper(),
        "time": t_date,
        "generated_at": datetime.now(ZoneInfo("America/Denver")).isoformat(timespec="seconds"),
        # Side identity — bound at candidate creation; direction-sensitive consumers must reject ambiguity.
        "side": side,
        "setup_family": "EXHAUSTION_SHORT" if side == "SHORT" else "STAGE1_BASING",
        # Observed quote (real-time REST + stage-2 history). None when unavailable.
        "price": price,
        "ema20": _level("ema20"),
        "sma50": _level("sma50"),
        "sma200": _level("sma200"),
        # Observed technical state (Pine screener engine / stage-2 math).
        "weinstein_stage": _obs("weinstein_stage"),
        "is_extreme_reversal": bool(_obs("is_extreme_reversal", False)),
        "squeeze_on": bool(_obs("squeeze_on", False)),
        "nr7": bool(_obs("nr7", False)),
        "ext_200_pct": _level("ext_200_pct"),
        # Observed levels produced by the scan itself (not Pine indicator exports).
        "support_level": _level("support_level"),
        "entry_level": _level("entry_level"),
        "ceiling_level": _level("ceiling_level"),
        "stop_level": _level("stop_level"),
        "target_level": _level("target_level"),
        "long_rr": _level("long_rr"),
        "short_rr": _level("short_rr"),
        # Observed scan conviction.
        "priority_score": _level("priority_score"),
        "priority_tier": _obs("priority_tier"),
        # Observed Tastytrade institutional metrics (None when enrichment unavailable).
        "iv_rank": tt.get("iv_rank"),
        "iv_percentile": tt.get("iv_percentile"),
        "hv30": tt.get("hv30"),
        "iv_hv_diff": tt.get("iv_hv_diff"),
        "liquidity_rating": tt.get("liquidity_rating"),
        # Explicitly UNAVAILABLE Pine indicator exports — None, never fabricated.
        "poc": None,
        "vah": None,
        "val": None,
        "action_long_code": None,
        "action_short_code": None,
        "rsi2_state": None,
    }
    return payload


def _register_slot(t_date: str, selected: List[Dict[str, Any]]) -> str:
    """Register a deep-research slot in SQLite so is_slot_available() reports
    the slot as occupied for the entire autonomous pipeline duration.

    Returns the job_id so it can be cleaned up on completion/failure.
    """
    job_id = f"auto_{t_date}_{'_'.join(p.get('symbol', p.get('Ticker', '')) for p in selected[:3])}"
    try:
        db_path = config.research_watch_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO active_research_jobs (job_id, ticker, mode, pid, stage, status, started_at, log_file, target_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    ",".join(p.get("symbol", p.get("Ticker", "")) for p in selected),
                    "autonomous",
                    os.getpid(),
                    "PIPELINE",
                    "RUNNING",
                    datetime.now(ZoneInfo("America/Denver")).isoformat(timespec="seconds"),
                    "",
                    t_date,
                ),
            )
            conn.commit()
    except Exception as e:
        logger.warning(f"[AUTONOMOUS] Slot registration failed: {e}")
    logger.info(f"[AUTONOMOUS] Slot registered: {job_id}")
    return job_id


def _dispatch_eligible(cand: Dict[str, Any], require_pb: bool = False) -> Tuple[bool, str]:
    """(eligible, basis) for one autonomous-dispatch candidate.

    SCHWAB_SCREENER (default) uses the PB funnel for long candidates. It was measured by
    replaying evaluate_pine_screener_model over historical daily bars across the S&P 500
    constituent universe (348,879 bars / 528 tickers): every no-PB band is era-stable
    NEGATIVE (MEDIUM -0.164R, score 50-65 -0.128R, MONITOR -0.151R) and HIGH_PRIORITY's
    +0.417R is 99% PB with a -1R median, so PB is an exclusion to satisfy, not a bonus.
    The legacy tier/score gate is retired for long setups.

    Short candidates are not PB-funneled (PB was measured on long basing setups only).
    Short setups qualify on short screener conviction: HIGH_PRIORITY tier or priority_score >= SCREENER_MIN_CONVICTION.

    Any OTHER intake keeps its own gate: those candidates arrive here already filtered by their
    own scanner, so their basis is that ingest score and nothing here invents a number for them.

    pb_funnel is never fabricated to reach the PB lane: absent means absent, and it fails closed.
    """
    intake = str(cand.get("intake") or "SCHWAB_SCREENER").upper()
    if intake != "SCHWAB_SCREENER":
        return True, f"{intake}_INGEST_SCORE"
    side = str(cand.get("side") or "LONG").upper()
    if side == "SHORT":
        # Read the env override at call time: the CLI sets CONTINUOUS_MIN_CONVICTION after config.py loaded.
        min_conviction = float(os.getenv("CONTINUOUS_MIN_CONVICTION") or config.SCREENER_MIN_CONVICTION)
        tier = str(cand.get("priority_tier") or "MONITOR")
        score = float(cand.get("priority_score") or 0.0)
        is_qual = (tier == "HIGH_PRIORITY" or score >= min_conviction)
        return is_qual, f"SCREENER_SHORT_{tier}"
    if side == "LONG":
        lane = str(cand.get("lane") or "").upper()
        # UNMEASURED (αEW -0.38% OOS) and REVERSAL (αEW -0.31% OOS) are SHADOW/MONITOR only after the
        # 10-year verbatim run: mixing them into autonomous dispatch collapsed OOS CAGR from +29.05%
        # (BASING+CONTINUATION) to +5.04% by crowding out the core lanes' slots.
        if lane in ("UNMEASURED", "REVERSAL") or cand.get("screener_setup") in ("Unmeasured Mover Breakout", "V-Bottom Reversal / Recovery"):
            return False, f"SCREENER_{lane}_SHADOW"
        if bool(cand.get("pb_funnel")):
            return True, "SCREENER_PB"
        if require_pb:
            return False, "SCREENER_PB_MISSING"
        tier = str(cand.get("priority_tier") or "MONITOR")
        score = float(cand.get("priority_score") or 0.0)
        # Non-PB long screener candidates dispatch to local/mid research (PB requirement is strictly for entry pushes)
        if tier in ("HIGH_PRIORITY", "MEDIUM_PRIORITY") or score >= 55.0:
            return True, "SCREENER_LONG_NON_PB"
        return False, "SCREENER_PB_MISSING"
    return bool(cand.get("pb_funnel")), "SCREENER_PB"


def run_autonomous_screener_pipeline(
    candidates: List[Dict[str, Any]],
    auto_max: int = 5,
    run_deep: bool = True,
    date_str: Optional[str] = None,
    headless: bool = True,
    allow_shadow_shorts: bool = False,
) -> Dict[str, Any]:
    """
    Autonomous Execution Engine for High-Priority Screener Candidates.
    1. Sorts candidates by priority_tier (HIGH_PRIORITY first) and priority_score.
    2. Takes up to auto_max candidates.
    3. Pipeline Sequence (Strictly Gated):
       Step 1: Real-time quote & news ingestion (REST API: Schwab quote + Finnhub/Alpaca news).
               Reuses recent historical data window or synthesizes indicator baseline (ZERO browser).
       Step 2: Local Research (run_local_research.py [date_str] --ticker <sym>) via local Qwen.
       Step 3: "If Satisfied" Gate:
               - Only if local research satisfies conviction & posture:
                 * Scrape TradingView charts (run_swing_research.py [date_str] --ticker <sym>)
                 * Launch Deep Research in slot (run_deep_research.py [date_str] --ticker <sym>)
                 * Sync watch levels & Tastytrade cloud quote alerts (run_watch_alerts.py --sync --once)
               - If NOT satisfied:
                 * Skips chart scraping completely (ZERO browser launched)
                 * Skips deep research completely (preserves GPU slot)
    4. Presents a comprehensive research dossier and summary scoreboard.
    """
    py_exe = _get_python_exe()
    results = []
    t_date = date_str or datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")

    # Quality Gate for Autonomous Dispatch. require_pb=False allows non-PB longs and unmeasured
    # movers into local/mid research (PB requirement is strictly for entry pushes).
    gates = [(c, *_dispatch_eligible(c, require_pb=False)) for c in candidates]
    high_priority_picks = [c for c, ok, _basis in gates if ok]
    if not high_priority_picks:
        logger.info("🤖 [AUTONOMOUS ENGINE] No candidate cleared its dispatch gate today.")
        logger.info("🛡️ Preserving system resources & GPU bandwidth — 0 junk tickers dispatched.")
        print("\n" + "=" * 115)
        print(">> 🤖 AUTONOMOUS SCREENER: 0 candidates cleared the dispatch gate. Nothing dispatched.")
        print(">> Preserving GPU bandwidth & system resources — 0 junk tickers dispatched.")
        print("=" * 115 + "\n")
        return {"count": 0, "researched": []}

    _by_basis: Dict[str, int] = {}
    for _c, _ok, _b in gates:
        if _ok:
            _by_basis[_b] = _by_basis.get(_b, 0) + 1
    logger.info(f"🤖 [AUTONOMOUS ENGINE] Dispatch gate breakdown: {_by_basis}")

    # Sort: PB funnel (longs) / HIGH_PRIORITY (shorts), then proxy/directional R:R
    sorted_picks = sorted(
        high_priority_picks,
        key=lambda x: (
            bool(x.get("pb_funnel")) if str(x.get("side") or "LONG").upper() == "LONG" else (x.get("priority_tier") == "HIGH_PRIORITY"),
            float(x.get("proxy_rr") or x.get("short_rr", x.get("long_rr", 0.0)) or 0.0),
            bool(x.get("is_extreme_reversal", False)),
            bool(x.get("squeeze_on", False)),
            float(x.get("short_rr" if str(x.get("side") or "LONG").upper() == "SHORT" else "long_rr", 0.0)),
        ),
        reverse=True,
    )

    # Deduplication: Exclude candidates that already have deep research reports in trailing 5 sessions
    reports_root = config.BASE_DIR / "reports"
    already_researched = set()
    if reports_root.exists():
        date_dirs = sorted([d for d in reports_root.glob("202*") if d.is_dir()], reverse=True)[:5]
        for d in date_dirs:
            for f in d.glob("*_summary.md"):
                already_researched.add(f.name.replace("_summary.md", "").upper())

    # SHADOW_SHORT: a top bearish candidate (Stage 3/4 distribution/decline, ceiling exhaustion,
    # negative catalyst) goes to deep research to price a defined-risk put spread. It never arms a
    # live equity ticket. One slot at most, and only when no long candidate is waiting for it.
    _shadow_env = str(os.getenv("SHADOW_SHORT_RESEARCH", "1")).strip().lower() not in ("0", "false", "no")
    shadow_on = allow_shadow_shorts or _shadow_env
    short_dropped = [p for p in sorted_picks if (p.get("side") or "LONG").upper() == "SHORT"]
    long_fresh = [
        p for p in sorted_picks
        if (p.get("symbol") or p.get("Ticker") or "").upper().strip() not in already_researched
        and (p.get("side") or "LONG").upper() != "SHORT"
    ]
    short_fresh = [
        p for p in short_dropped
        if (p.get("symbol") or p.get("Ticker") or "").upper().strip() not in already_researched
    ]
    fresh_picks = list(long_fresh)
    if shadow_on and short_fresh and not long_fresh:
        # No long is waiting for the slot: spend it on the single best bearish candidate.
        fresh_picks = short_fresh[:1]
        logger.info(f"🐻 [AUTONOMOUS ENGINE] SHADOW_SHORT dispatch: {fresh_picks[0].get('symbol') or fresh_picks[0].get('Ticker')} "
                    "(defined-risk put research, no live equity ticket).")
    elif short_dropped:
        logger.info(
            f"🚫 [AUTONOMOUS ENGINE] {len(short_dropped)} SHORT candidate(s) held back: "
            f"{'long slots are full' if long_fresh else 'shadow shorts disabled (SHADOW_SHORT_RESEARCH=0)'}."
        )
    if not fresh_picks:
        if short_dropped and len(short_dropped) == len(sorted_picks):
            logger.info("🤖 [AUTONOMOUS ENGINE] Only SHORT candidates supplied — shadow shorts disabled or already researched.")
            return {"count": 0, "researched": [], "reason": "SHORT_UNSUPPORTED"}
        logger.info(f"🤖 [AUTONOMOUS ENGINE] All {len(sorted_picks)} candidates already have recent deep research reports in the last 5 sessions.")
        logger.info("🛡️ Preserving system resources & GPU bandwidth — 0 duplicate runs dispatched.")
        return {"count": 0, "researched": [], "reason": "ALREADY_RESEARCHED"}

    selected = fresh_picks[:auto_max]
    if not selected:
        logger.info("🤖 [AUTONOMOUS ENGINE] No fresh candidates available for autonomous pipeline.")
        return {"count": 0, "researched": []}

    # Register slot occupancy immediately so is_slot_available() reports
    # the slot as taken for the entire pipeline duration (Steps 1-4),
    # preventing double-dispatch from concurrent scan cycles.
    _slot_job_id = _register_slot(t_date, selected)

    try:
        print("\n" + "=" * 115)
        print(f">> 🤖 AUTONOMOUS SCREENER DISPATCH: Selected Top {len(selected)} Fresh High-Priority Setups (Max: {auto_max} | Headless: {headless})")
        print("=" * 115)
        for idx, p in enumerate(selected, 1):
            sym = p.get("symbol") or p.get("Ticker")
            score = p.get("priority_score", 0.0)
            tier = p.get("priority_tier", "MONITOR")
            stage = p.get("weinstein_stage", 1)
            rr = p.get("long_rr", p.get("short_rr", 0.0))
            side_str = p.get("side", "LONG")
            print(f"   [{idx}/{len(selected)}] {sym:<6} | {side_str:<5} | {tier:<15} (Score: {score:<4.1f}) | Stage {stage} | R:R {rr}:1")
        print("=" * 115 + "\n")

        for p in selected:
            sym = p.get("symbol") or p.get("Ticker")
            if not sym:
                continue
            sym = sym.strip().upper()

            # Extra safety check against today's reports
            rep_file = config.BASE_DIR / "reports" / t_date / f"{sym}_summary.md"
            arb_file = config.BASE_DIR / "reports" / t_date / f"{sym}_arbitration.md"
            if rep_file.exists() or arb_file.exists():
                logger.info(f"⏭️ [{sym}] Already has completed deep research report for {t_date}. Skipping.")
                continue

            side_str = (p.get("side") or "LONG").upper()
            stage = p.get("weinstein_stage", 1)
            tier = p.get("priority_tier", "MONITOR")
            score = float(p.get("priority_score", 0.0))
            rr = p.get("long_rr", p.get("short_rr", 0.0))

            logger.info(f"\n========================================================")
            logger.info(f"🤖 [AUTONOMOUS RESEARCH] Starting pipeline for {sym} ({side_str} | Stage {stage})...")
            logger.info(f"========================================================")

            # =========================================================================
            # STEP 1: REAL-TIME DATA & NEWS INGESTION (Fast REST APIs — Zero browser)
            # =========================================================================
            logger.info(f"[{sym}] 1/4: Ingesting real-time quote, options metrics & news context...")
            raw_ticker_dir = config.BASE_DIR / "data" / "raw" / t_date / sym
            raw_ticker_dir.mkdir(parents=True, exist_ok=True)

            # 1a. Real-time live quote
            rt_quote = None
            try:
                from src.clients.schwab_client import get_realtime_quote
                rt_quote = get_realtime_quote(sym)
                if rt_quote:
                    with open(raw_ticker_dir / f"{sym}_quote.json", "w", encoding="utf-8") as f_q:
                        json.dump(rt_quote, f_q, indent=2)
            except Exception as e_q:
                logger.debug(f"[{sym}] Live quote fetch notice: {e_q}")

            # 1b. Real-time news & catalyst
            try:
                from src.clients.news_client import get_ticker_news
                rt_news = get_ticker_news(sym, days=2)
                if rt_news:
                    with open(raw_ticker_dir / f"{sym}_fetch_finnhub_news.json", "w", encoding="utf-8") as f_n:
                        json.dump(rt_news, f_n, indent=2)
            except Exception as e_n:
                logger.debug(f"[{sym}] Live news fetch notice: {e_n}")

            # 1c. Ensure Data Window exists for local research (zero browser — synthesize from screener metrics if no prior scrape)
            dw_json = raw_ticker_dir / f"{sym}_datawindow.json"
            # If no real TradingView Data Window exists, write a TYPED screener feature payload
            # (observed Schwab metrics, source="SCHWAB_SCAN"). We deliberately do NOT fabricate a
            # Data Window: the deterministic filter treats this as research-interested (WATCH) and
            # never fires its measured PASS lanes on it. A fresh scrape in Step 3 supersedes it.
            if not dw_json.exists():
                payload_path = raw_ticker_dir / f"{sym}_screener_payload.json"
                logger.info(f"⚡ [{sym}] No TradingView data window — writing typed screener feature payload (zero fabrication)...")
                try:
                    payload = create_screener_feature_payload(sym, p, rt_quote=rt_quote, t_date=t_date)
                    with open(payload_path, "w", encoding="utf-8") as f_dw:
                        json.dump(payload, f_dw, indent=2)
                    logger.info(f"✅ [{sym}] Screener feature payload written (source=SCHWAB_SCAN).")
                except Exception as e_synth:
                    logger.error(f"[{sym}] Failed to write screener feature payload: {e_synth}")
                    continue

            # =========================================================================
            # STEP 2: LAUNCH LOCAL RESEARCH (Free, Local LLM @ localhost:8000)
            # =========================================================================
            logger.info(f"[{sym}] 2/4: Running Local Research (Deterministic triage + Local Qwen)...")
            try:
                cmd_local = [py_exe, "run_local_research.py", t_date, "--ticker", sym]
                subprocess.run(cmd_local, cwd=config.BASE_DIR, check=True, timeout=300)
            except Exception as e_local:
                logger.error(f"[{sym}] Local research error: {e_local}")
                continue

            # Inspect local triage outcome
            thesis_path = config.BASE_DIR / "data" / "triage" / t_date / "_DEEP_RESEARCH" / sym / f"{sym}_thesis.json"
            if not thesis_path.exists():
                thesis_path = config.BASE_DIR / "data" / "raw" / t_date / sym / f"{sym}_thesis.json"
            if not thesis_path.exists():
                thesis_path = config.BASE_DIR / "data" / "raw" / t_date / f"{sym}_thesis.json"

            # Local triage outcome:
            # Screener setups (Basing, Continuation, Coiled Runners) without preexisting TV data window
            # start with a typed screener payload which the deterministic code-20 filter categorizes as WATCH.
            # We must NOT drop them! If local LLM flags send_for_deep_research, OR if conviction >= 50,
            # OR if priority_tier is HIGH_PRIORITY / score >= 60, they qualify for chart scraping and deep research.
            send_to_deep = False
            triage_verdict = "UNKNOWN"
            rec = {}
            if thesis_path.exists():
                try:
                    from src.logic.process_survivor import _deep_research_gate

                    rec = json.loads(thesis_path.read_text(encoding="utf-8"))
                    triage_d = rec.get("triage") or {}
                    if isinstance(triage_d, dict):
                        triage_verdict = str(triage_d.get("triage", "WATCH"))
                    else:
                        triage_verdict = str(triage_d)
                        triage_d = {"triage": triage_verdict}

                    llm_d = rec.get("llm_data") or {}
                    raw_send = (
                        rec.get("send_for_deep_research")
                        if rec.get("send_for_deep_research") is not None
                        else (triage_d.get("send_for_deep_research")
                              if isinstance(triage_d, dict) and triage_d.get("send_for_deep_research") is not None
                              else (llm_d.get("send_for_deep_research") if isinstance(llm_d, dict) else None))
                    )
                    if raw_send is not None:
                        send_to_deep = bool(raw_send) and triage_verdict != "CUT"
                    else:
                        earn_gate = rec.get("earnings_gate", "PASS")
                        quality_pass, send, rank_score, has_plan = _deep_research_gate(triage_d, earn_gate)
                        send_to_deep = bool(send)

                    # Screener priority override: If screener flagged as HIGH_PRIORITY / score >= 60 / REVERSAL,
                    # don't drop on raw_send=False unless local triage explicitly issued a CUT.
                    if not send_to_deep and triage_verdict != "CUT":
                        p_tier = str(p.get("priority_tier") or "")
                        try:
                            p_score = float(p.get("priority_score") or p.get("score") or 0.0)
                        except (TypeError, ValueError):
                            p_score = 0.0
                        p_lane = str(p.get("lane") or p.get("cand_lane") or "").upper()
                        if p_tier == "HIGH_PRIORITY" or p_score >= 60 or p_lane == "REVERSAL":
                            logger.info(f"[{sym}] Screener priority override: qualifying {p_tier} (score={p_score}, lane={p_lane}) for deep research.")
                            send_to_deep = True
                except Exception as e_gate:
                    logger.warning(f"[{sym}] Error checking deep research eligibility: {e_gate}")
                    send_to_deep = False
            else:
                send_to_deep = False

            explore_hit = False
            if not send_to_deep and thesis_path.exists():
                try:
                    from src.tracking.explore_arm import pick as _explore_pick
                    explore_hit = _explore_pick(sym, t_date, rec.get("triage") if isinstance(rec.get("triage"), dict) else {})
                except Exception as e_exp:
                    logger.debug(f"[{sym}] Exploration arm check failed: {e_exp}")
                if explore_hit:
                    send_to_deep = True
                    logger.info(f"[{sym}] EXPLORE arm: gate-blocked name sampled for deep research (measurement only).")

            logger.info(f"[{sym}] Local triage verdict: {triage_verdict} (send_for_deep_research={send_to_deep})")

            # =========================================================================
            # STEP 3: "IF SATISFIED" GATE -> SCRAPE TRADINGVIEW CHARTS
            # =========================================================================
            is_satisfied = send_to_deep
            chart_png = raw_ticker_dir / f"{sym}_chart.png"
            dw_csv = raw_ticker_dir / f"{sym}_datawindow.csv"
            has_charts = chart_png.exists() and (dw_csv.exists() or (raw_ticker_dir / f"{sym}_datawindow.json").exists())

            if run_deep and is_satisfied:
                if not has_charts:
                    logger.info(f"[{sym}] 3/4: Local research SATISFIED! Scraping TradingView multimodal charts (Headless={headless})...")
                    try:
                        cmd_scrape = [py_exe, "run_swing_research.py", t_date, "--ticker", sym]
                        if headless or os.getenv("HEADLESS_SCRAPE", "0").lower() in ("1", "true", "yes"):
                            cmd_scrape.append("--headless")
                        subprocess.run(cmd_scrape, cwd=config.BASE_DIR, check=True, timeout=900)
                    except subprocess.TimeoutExpired:
                        logger.error(f"[{sym}] Multimodal chart scrape TIMED OUT after 900s.")
                    except Exception as e_scrape:
                        logger.error(f"[{sym}] Multimodal chart scrape notice: {e_scrape}")
                else:
                    logger.info(f"⚡ [{sym}] 3/4: Multimodal chart images already present. Ready for deep pass.")

                # =========================================================================
                # STEP 4: LAUNCH DEEP RESEARCH & WATCH ALERTS (In Slot)
                # =========================================================================
                logger.info(f"[{sym}] 4/4: Launching Deep Research debate & senior PM arbitration...")
                deep_done = False
                deep_timeout_s = int(os.getenv("DEEP_RESEARCH_TIMEOUT_S", "5400"))
                try:
                    cmd_deep = [py_exe, "run_deep_research.py", t_date, "--ticker", sym]
                    if explore_hit:
                        cmd_deep += ["--force", sym]
                    subprocess.run(cmd_deep, cwd=config.BASE_DIR, check=True, timeout=deep_timeout_s)

                    logger.info(f"[{sym}] Syncing research watch levels & Tastytrade cloud quote alerts...")
                    subprocess.run([py_exe, "run_watch_alerts.py", "--sync", "--once"], cwd=config.BASE_DIR, timeout=120)
                    deep_done = True
                except subprocess.TimeoutExpired:
                    logger.error(f"[{sym}] Deep research TIMED OUT after {deep_timeout_s}s.")
                except Exception as e_deep:
                    logger.error(f"[{sym}] Deep research error: {e_deep}")
            else:
                logger.info(f"⏸️ [{sym}] Local research verdict ({triage_verdict}) not satisfied for deep pass. Skipping scrape & deep research to preserve slots.")
                deep_done = False

            # Extract details for presentation
            triage_info = rec.get("triage", {}) if isinstance(rec.get("triage"), dict) else rec
            conviction = triage_info.get("conviction", rec.get("conviction", "N/A"))
            win_prob = triage_info.get("win_prob", rec.get("win_prob", "N/A"))
            reasoning = triage_info.get("reasoning") or rec.get("reasoning") or triage_info.get("pursue_reason") or "N/A"
            sentiment = triage_info.get("sentiment", {})
            sentiment_label = sentiment.get("label", "neutral") if isinstance(sentiment, dict) else str(sentiment)
            headlines = sentiment.get("headlines", []) if isinstance(sentiment, dict) else []

            plan = triage_info.get("long_plan", {}) if side_str == "LONG" else triage_info.get("short_plan", {})
            zone = plan.get("zone", [None, None])
            stop_px = plan.get("stop")
            target_px = plan.get("target")

            # PRESENTATION: Print comprehensive dossier card for each candidate
            print("\n" + "=" * 105)
            print(f"🎯 AUTONOMOUS RESEARCH DOSSIER: ${sym} ({side_str} SETUP)")
            print("=" * 105)
            print(f"  📌 Classification:   Stage {stage} | Priority: {tier} (Score: {score:.1f}) | Pre-Move R:R: {rr}:1")
            print(f"  ⚖️ Local Verdict:     {triage_verdict} | Conviction: {conviction} | Win Probability: {win_prob}%")
            if zone and zone[0] is not None and zone[1] is not None:
                print(f"  🎯 Planned Entry:    [${float(zone[0]):.2f} – ${float(zone[1]):.2f}]")
            if stop_px is not None:
                print(f"  🛑 Tactical Stop:    ${float(stop_px):.2f}")
            if target_px is not None:
                print(f"  🏁 Profit Target:    ${float(target_px):.2f}")
            print(f"  💡 Catalyst / Posture: {reasoning}")
            print(f"  📰 News Sentiment:   {sentiment_label.upper()}")
            if headlines:
                print(f"  🗞️ Headline:         \"{headlines[0][:90]}\"")
            rel_thesis = thesis_path.relative_to(config.BASE_DIR) if thesis_path.exists() else "N/A"
            print(f"  📁 Artifact Dossier: {rel_thesis}")
            print(f"  🚀 Deep Research:    {'✅ APPROVED & COMPLETED' if deep_done else ('⏳ QUALIFIED FOR DEEP PASS' if send_to_deep else '⏸ PRESERVED IN LOCAL TRIAGE')}")
            print("=" * 105 + "\n")

        results.append(
            {
                "ticker": sym,
                "side": side_str,
                "stage": stage,
                "priority_score": score,
                "priority_tier": tier,
                "triage_verdict": triage_verdict,
                "conviction": conviction,
                "win_prob": win_prob,
                "entry_zone": zone,
                "stop": stop_px,
                "target": target_px,
                "send_for_deep_research": send_to_deep,
                "deep_completed": deep_done,
                "thesis_file": str(rel_thesis),
            }
        )
    finally:
        if _slot_job_id:
            try:
                db_path = config.research_watch_db_path()
                if db_path.exists():
                    import sqlite3
                    with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                        conn.execute(
                            "UPDATE active_research_jobs SET status = 'COMPLETED', stage = 'DONE', completed_at = ? WHERE job_id = ?",
                            (datetime.now(ZoneInfo("America/Denver")).isoformat(timespec="seconds"), _slot_job_id),
                        )
                        conn.commit()
            except Exception as e_cleanup:
                logger.warning(f"[AUTONOMOUS] Slot cleanup failed: {e_cleanup}")


    # PRESENTATION: Print consolidated scoreboard table
    print("\n" + "=" * 120)
    print(">> 📊 AUTONOMOUS RESEARCH SCOREBOARD (All Researched Setups)")
    print("=" * 120)
    hdr = f"{'Ticker':<7} | {'Side':<5} | {'Stage':<6} | {'Priority':<14} | {'Verdict':<8} | {'Conviction':<10} | {'Entry Zone':<18} | {'Stop':<8} | {'Target':<8} | {'Deep Research':<14}"
    print(hdr)
    print("-" * len(hdr))
    for r in results:
        z = r.get("entry_zone")
        z_str = f"[${float(z[0]):.1f}-${float(z[1]):.1f}]" if (z and z[0] is not None and z[1] is not None) else "-"
        st_str = f"${float(r['stop']):.2f}" if r.get("stop") is not None else "-"
        tg_str = f"${float(r['target']):.2f}" if r.get("target") is not None else "-"
        deep_status = "COMPLETED" if r.get("deep_completed") else ("QUALIFIED" if r.get("send_for_deep_research") else "LOCAL ONLY")
        conv_val = r.get("conviction", "-")
        conv_str = f"{float(conv_val):.1f}" if isinstance(conv_val, (int, float)) else str(conv_val)[:10]
        print(f"{r['ticker']:<7} | {r['side']:<5} | Stg {r['stage']:<2} | {r['priority_tier'][:14]:<14} | {r['triage_verdict']:<8} | {conv_str:<10} | {z_str:<18} | {st_str:<8} | {tg_str:<8} | {deep_status:<14}")
    print("=" * 120 + "\n")

    logger.info(f"✅ [AUTONOMOUS ENGINE] Finished researching {len(results)} high-priority candidate(s).")
    return {"count": len(results), "researched": results}


def run_schwab_pre_move_scan(
    top_n: int = 10,
    auto_scrape: bool = False,
    autonomous: bool = False,
    auto_max: int = 3,
    target_date: Optional[str] = None,
    side: str = "long",
    headless: bool = True,
    allow_shadow_shorts: bool = False,
) -> Any:
    """Main entry point for the Schwab 1000 Screener (supports Long Basing, Prime Short, or Both)."""
    date_str = target_date or datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    scan_mode = (side or "long").lower()

    logger.info("=" * 80)
    logger.info(f"STARTING SCHWAB 1000 SCAN ({scan_mode.upper()} SIDE | {date_str})")
    logger.info("Universe: Schwab 1000 Index (SCHK ETF Constituents)")
    from src.tracking.screener_gate import set_screener_busy
    set_screener_busy(True, duration_seconds=180.0, reason=f"Schwab 1000 scan ({scan_mode})")

    try:
        return _run_schwab_pre_move_scan_inner(
            date_str=date_str, scan_mode=scan_mode, top_n=top_n, autonomous=autonomous,
            auto_max=auto_max, auto_scrape=auto_scrape, headless=headless,
            allow_shadow_shorts=allow_shadow_shorts,
        )
    finally:
        set_screener_busy(False)


def _run_schwab_pre_move_scan_inner(
    date_str: str, scan_mode: str, top_n: int, autonomous: bool,
    auto_max: int, auto_scrape: bool, headless: bool, allow_shadow_shorts: bool = False,
):
    """Scan body — the caller owns the busy-gate lifecycle."""
    client = get_schwab_client()

    # 1. Gate 1: Market Tide (SPY)
    market_tide = check_market_tide(client)
    spy_20d_return = market_tide.get("spy_20d_return", 0.0)

    # Exclude Biotechnology / clinical trial stocks across both Stage-1 filters
    # (universe.py filters profiled biotech; this also catches unprofiled/EXTRA names).
    biotech_set = load_biotech_exclusion_set()

    # 3. Load universe
    tickers = load_schwab_1000_tickers()
    if not tickers:
        logger.error("No tickers found. Aborting scan.")
        return []

    # 4. Batch quotes (4 seconds for 983 stocks)
    raw_quotes = fetch_all_quotes_batch(client, tickers)
    if not raw_quotes:
        logger.error("Failed to fetch quotes. Aborting.")
        return []

    long_top_picks = []
    short_top_picks = []
    deduped_longs: List[Dict[str, Any]] = []
    qualified_shorts: List[Dict[str, Any]] = []

    funnel_tracker = {
        "date": date_str,
        "scan_mode": scan_mode,
        "total_quotes": len(raw_quotes),
        "rejections": {},
        "stage1_passed": {"basing": 0, "continuation": 0, "short": 0},
    }

    # =========================================================================
    # LONG BASING & CONTINUATION SCAN
    # =========================================================================
    if scan_mode in ("long", "both"):
        stage1_survivors = stage1_fast_filter(raw_quotes, biotech_set, funnel_tracker=funnel_tracker)
        final_survivors = run_stage2_technical_scan(client, stage1_survivors, spy_20d_return, funnel_tracker=funnel_tracker)
        
        # Quality Gate: Never pad with junk or declining tickers
        qualified_longs = [
            s for s in final_survivors
            if (s.get("lane") in ("UNMEASURED", "REVERSAL") or float(s.get("priority_score", 0.0)) >= 50.0)
            and (s.get("lane") == "REVERSAL" or s.get("weinstein_stage") not in (3, 4))
        ]
        seen_syms = set()
        deduped_longs = []
        for s in qualified_longs:
            sym = s.get("symbol")
            if sym and sym not in seen_syms:
                seen_syms.add(sym)
                deduped_longs.append(s)
        long_top_picks = deduped_longs[:top_n]
        filtered_out = len(final_survivors) - len(long_top_picks)

        print("\n" + "=" * 135)
        print(f">> [*] TOP {len(long_top_picks)} PRE-MOVE SWING SETUPS (Schwab 1000 Index / SCHK)")
        if filtered_out > 0:
            print(f">> Filtered out {filtered_out} low-conviction/declining tickers. Showing best setups tight.")
        print(f">> Market Tide: {market_tide.get('trend_str')} (SPY ${market_tide.get('last_px'):.2f})")
        print("=" * 135)
        header = f"{'Rank':<4} | {'Ticker':<7} | {'Lane':<12} | {'Price':<8} | {'Stage':<11} | {'Priority':<16} | {'Long R:R':<8} | {'Support / Stop':<24} | {'Posture':<24}"
        print(header)
        print("-" * len(header))

        for idx, p in enumerate(long_top_picks, 1):
            posture = p.get("setup_posture", "Normal")[:24]
            stage_num = p.get("weinstein_stage", 1)
            stage_lbl = "Base" if stage_num == 1 else "Adv" if stage_num == 2 else "Rec"
            stage_str = f"Stg {stage_num} ({stage_lbl})"
            prio_tier = p.get("priority_tier", "MED")
            prio_str = f"{p.get('priority_score', 0.0):.1f} ({prio_tier[:4]})"
            sup_stop = f"${p.get('support_level', 0.0):.2f} / ${p.get('stop_level', 0.0):.2f}"
            row = f"{idx:<4} | {p['symbol']:<7} | {p.get('lane', 'BASING'):<12} | ${p['price']:<7.2f} | {stage_str:<11} | {prio_str:<16} | {p.get('long_rr', 0.0):<8.1f} | {sup_stop:<24} | {posture:<24}"
            print(row)
        print("=" * 135 + "\n")

        # Enrich with Tastytrade institutional metrics only.
        # Cloud quote alerts are registered exclusively by the continuous screener
        # daemon (single owner). Manual scans must not create cloud alerts.
        try:
            from src.screener.continuous_screener_daemon import enrich_candidates_with_tastytrade
            enrich_candidates_with_tastytrade(long_top_picks, auto_alerts=False)
        except Exception as e_tt:
            logger.debug(f"Tastytrade enrichment notice: {e_tt}")

        save_survivors_manifest(long_top_picks, date_str)

    # =========================================================================
    # PRIME SHORT SCAN
    # =========================================================================
    if scan_mode in ("short", "both"):
        short_funnel = (
            {"rejections": {}, "stage1_passed": {"short": 0}}
            if scan_mode == "both"
            else funnel_tracker
        )
        short_stage1 = stage1_short_filter(raw_quotes, biotech_set, funnel_tracker=short_funnel)
        if scan_mode == "both":
            funnel_tracker["short_stage1_rejections"] = short_funnel["rejections"]
            funnel_tracker["stage1_passed"]["short"] = short_funnel["stage1_passed"].get("short", 0)
        short_survivors = run_stage2_short_scan(
            client, short_stage1,
            spy_ret_20d=market_tide.get("spy_20d_return") if isinstance(market_tide, dict) else None,
            funnel_tracker=funnel_tracker,
        )
        
        # Quality Gate: Never pad with junk or advancing momentum runners
        qualified_shorts = [
            s for s in short_survivors
            if float(s.get("priority_score", 0.0)) >= 50.0 and (s.get("weinstein_stage") != 2 or s.get("is_extreme_reversal"))
        ]
        short_top_picks = qualified_shorts[:top_n]
        filtered_out_s = len(short_survivors) - len(qualified_shorts)

        print("\n" + "=" * 135)
        print(f">> [*] TOP {len(short_top_picks)} PRIME SHORT / CEILING REJECTION SETUPS (Schwab 1000 Index / SCHK)")
        if filtered_out_s > 0:
            print(f">> Filtered out {filtered_out_s} low-conviction/momentum tickers. Showing best setups tight.")
        print(f">> Market Tide: {market_tide.get('trend_str')} (SPY ${market_tide.get('last_px'):.2f})")
        print("=" * 135)
        header = f"{'Rank':<4} | {'Ticker':<7} | {'Price':<8} | {'Stage':<11} | {'Priority':<16} | {'Short R:R':<10} | {'Ceiling Resist':<16} | {'50 SMA Target':<16} | {'Pattern':<20}"
        print(header)
        print("-" * len(header))

        for idx, s in enumerate(short_top_picks, 1):
            stage_num = s.get("weinstein_stage", 3)
            stage_lbl = "Dist" if stage_num == 3 else "Dec" if stage_num == 4 else "Ext"
            stage_str = f"Stg {stage_num} ({stage_lbl})"
            prio_tier = s.get("priority_tier", "MED")
            prio_str = f"{s.get('priority_score', 0.0):.1f} ({prio_tier[:4]})"
            ceil_str = f"${s['ceiling_level']:.2f} (+{s.get('headroom_pct', 0.0):.1f}%)"
            tgt_str = f"${s['target_level']:.2f} (-{s.get('downside_to_50sma', 0.0):.1f}%)"
            row = f"{idx:<4} | {s['symbol']:<7} | ${s['price']:<7.2f} | {stage_str:<11} | {prio_str:<16} | {s['short_rr']:<10.1f} | {ceil_str:<16} | {tgt_str:<16} | {s['pattern']:<20}"
            print(row)
        print("=" * 135 + "\n")

        # Enrich with Tastytrade institutional metrics only.
        # Cloud quote alerts are registered exclusively by the continuous screener
        # daemon (single owner). Manual scans must not create cloud alerts.
        try:
            from src.screener.continuous_screener_daemon import enrich_candidates_with_tastytrade
            enrich_candidates_with_tastytrade(short_top_picks, auto_alerts=False)
        except Exception as e_tt:
            logger.debug(f"Tastytrade enrichment notice: {e_tt}")

        save_short_manifest(short_top_picks, date_str)

    # Print and record scan funnel audit + full scored survivor snapshot
    print_funnel_summary(funnel_tracker)
    save_scan_funnel(funnel_tracker, date_str)
    if deduped_longs or qualified_shorts:
        save_all_survivors_snapshot(deduped_longs, qualified_shorts, date_str)

    # Autonomous Execution Pathway
    if autonomous:
        picks = short_top_picks if scan_mode == "short" else long_top_picks
        if scan_mode == "both":
            picks = long_top_picks + short_top_picks
        run_autonomous_screener_pipeline(picks, auto_max=auto_max, run_deep=True, date_str=date_str,
                                         headless=headless, allow_shadow_shorts=allow_shadow_shorts)

    # Legacy Auto-scrape flag (if passed explicitly)
    elif auto_scrape:
        picks = short_top_picks if scan_mode == "short" else long_top_picks
        if scan_mode == "both":
            picks = long_top_picks + short_top_picks
        run_autonomous_screener_pipeline(picks, auto_max=top_n, run_deep=True, date_str=date_str,
                                         headless=headless, allow_shadow_shorts=allow_shadow_shorts)

    if scan_mode == "short":
        return short_top_picks
    if scan_mode == "both":
        return {"long": long_top_picks, "short": short_top_picks}
    return long_top_picks


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] (SchwabScreener) %(message)s",
    )
    parser = argparse.ArgumentParser(description="Schwab 1000 Pre-Move Compression & Prime Short Screener")
    parser.add_argument("--top", type=int, default=10, help="Number of top candidates to display")
    parser.add_argument("--side", type=str, choices=["long", "short", "both"], default="long", help="Scan side: long, short, or both")
    parser.add_argument("--autonomous", action="store_true", help="Automatically identify high-priority setups and run scrape + local research")
    parser.add_argument("--auto-max", type=int, default=3, help="Max number of high-priority candidates to automatically research")
    parser.add_argument("--auto-scrape", action="store_true", help="Legacy flag: Automatically trigger deep research on top picks")
    parser.add_argument("--headless", action="store_true", help="Run chart scraper in headless mode (no browser window)")
    parser.add_argument("--allow-shadow-shorts", action="store_true",
                        help="Let a top bearish candidate use a free research slot (defined-risk put research, no live equity ticket)")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD")
    args = parser.parse_args()

    run_schwab_pre_move_scan(
        top_n=args.top,
        auto_scrape=args.auto_scrape,
        autonomous=args.autonomous,
        auto_max=args.auto_max,
        target_date=args.date,
        side=args.side,
        headless=args.headless,
        allow_shadow_shorts=args.allow_shadow_shorts,
    )
