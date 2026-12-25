"""
Execution Validator & Bar-Based Fill Simulator
=============================================
Provides deterministic evaluation of trade setups against historical and live bar extremes (OHLC).
Ensures that dip buys and breakout trades are accurately audited for fills, target hits,
and invalidations across the lifetime of the setup, preventing false "MISSED RUNAWAY" alarms.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, date
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# In-memory cache for daily OHLC bars: {symbol: (fetch_timestamp, DataFrame)}
_BARS_CACHE: Dict[str, Tuple[float, Any]] = {}
_BARS_CACHE_TTL = 60.0  # seconds


def _get_last_closed_session_date() -> str:
    """Return YYYY-MM-DD of the most recent completed market session."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    try:
        now_et = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        now_et = datetime.now()

    # If today is Mon-Fri and past 16:15 ET, today's regular session has closed
    if now_et.weekday() < 5 and (now_et.hour > 16 or (now_et.hour == 16 and now_et.minute >= 15)):
        return now_et.strftime("%Y-%m-%d")

    # Otherwise step back to previous weekday
    d = now_et.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _fetch_alpaca_bars_batch(symbols: List[str], start_date: str) -> Dict[str, Any]:
    """Fast batch daily OHLC fetch via Alpaca Market Data REST (50 syms/call, <1s total)."""
    import os
    import pandas as pd
    import requests

    key = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
    sec = os.getenv("ALPACA_SECRET_KEY")
    from src.tracking import bars_store as _bs
    if not key or not sec or not symbols or time.time() < getattr(_bs, "_ALPACA_DOWN_UNTIL", 0.0):
        return {}
    out: Dict[str, Any] = {}
    last_closed = _get_last_closed_session_date()
    clean_syms = sorted({str(s).upper().strip() for s in symbols if s and not str(s).startswith("^")})
    for i in range(0, len(clean_syms), 50):
        chunk = clean_syms[i:i + 50]
        try:
            r = requests.get(
                "https://data.alpaca.markets/v2/stocks/bars",
                params={"symbols": ",".join(chunk), "timeframe": "1Day", "start": start_date, "limit": 1000, "feed": "iex"},
                headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec},
                timeout=(2.5, 6.0),
            )
            if r.status_code != 200:
                continue
            for sym, blist in (r.json().get("bars") or {}).items():
                if not blist:
                    continue
                df = pd.DataFrame([
                    {"date_str": b["t"][:10], "Open": float(b["o"]), "High": float(b["h"]),
                     "Low": float(b["l"]), "Close": float(b["c"]), "Volume": float(b.get("v") or 0)}
                    for b in blist if b["t"][:10] <= last_closed
                ])
                if not df.empty:
                    df.set_index("date_str", inplace=True)
                    out[sym.upper()] = df
        except Exception as e:
            _bs._ALPACA_DOWN_UNTIL = time.time() + 600.0
            logger.debug(f"Alpaca batch bars chunk failed (circuit open 10m): {e}")
            break
    return out


def prefetch_bars_batch(symbols: List[str], start_date: str) -> int:
    """Warm _BARS_CACHE for many symbols in one batch Alpaca call instead of N yfinance timeouts."""
    now = time.time()
    fetched = _fetch_alpaca_bars_batch(symbols, start_date)
    for sym, df in fetched.items():
        _BARS_CACHE[sym] = (now, df)
    return len(fetched)


def get_bars_since_date(symbol: str, start_date: str, allow_network: bool = True) -> Optional[Any]:
    """
    Fetch daily OHLC bars for a symbol from start_date to today (inclusive).
    Uses in-memory cache with 60s TTL, verifying that the cached range covers start_date.
    When allow_network=False, skips yfinance network downloads and only checks memory/local CSV.
    """
    sym = (symbol or "").upper().strip()
    if not sym or sym.startswith("^"):
        return None

    # If start_date is today or later, today's daily bar is not yet a closed historical bar in Yahoo Finance.
    # evaluate_setup_lifecycle_bars handles live intraday session extremes via session_low / session_high / live_price.
    from zoneinfo import ZoneInfo
    today_str = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    if start_date >= today_str:
        return None

    now = time.time()
    cached = _BARS_CACHE.get(sym)
    if cached and (now - cached[0] < _BARS_CACHE_TTL):
        df = cached[1]
        if df is not None and not df.empty:
            try:
                # Only use cache if its earliest date is at or before start_date
                min_idx = df.index.min()
                min_date_str = str(min_idx)[:10]
                if min_date_str <= start_date:
                    sub = df[df.index >= start_date]
                    if not sub.empty:
                        return sub
            except Exception:
                pass
        elif df is None:
            # Negative cache hit — avoids hitting network every second for unavailable data
            return None

    # 1. Check local datawindow CSV first — only if it contains up to the last closed session
    try:
        from src import config
        import pandas as pd
        raw_root = config.BASE_DIR / "data" / "raw"
        if raw_root.exists():
            last_closed = _get_last_closed_session_date()
            for d in sorted(raw_root.glob("*/"), reverse=True):
                cand = d / sym / f"{sym}_datawindow.csv"
                if cand.exists():
                    df_csv = pd.read_csv(cand)
                    col_map = {c.lower(): c for c in df_csv.columns}
                    time_col = col_map.get("time") or col_map.get("date")
                    if time_col and "close" in col_map:
                        df_csv["date_str"] = df_csv[time_col].astype(str).str.slice(0, 10)
                        last_csv_date = str(df_csv["date_str"].max())[:10]
                        # A CSV scraped on signal day only holds the signal bar; require it to cover up to last closed session
                        if last_csv_date >= last_closed and (df_csv["date_str"] >= start_date).any():
                            sub = df_csv[(df_csv["date_str"] >= start_date) & (df_csv["date_str"] <= last_closed)].copy()
                            sub.set_index("date_str", inplace=True)
                            rename_cols = {}
                            for orig, standard in [("open", "Open"), ("high", "High"), ("low", "Low"), ("close", "Close")]:
                                if orig in col_map:
                                    rename_cols[col_map[orig]] = standard
                            sub.rename(columns=rename_cols, inplace=True)
                            _BARS_CACHE[sym] = (now, sub)
                            return sub
    except Exception as e_csv:
        logger.debug(f"Local CSV check failed for {sym}: {e_csv}")

    if not allow_network:
        return None

    # 2. Schwab daily price history (primary broker feed)
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from datetime import date as _d_cls
            import pandas as pd
            from src.tracking.candle_service import _schwab_daily_candles

            days_need = max(30, (_d_cls.today() - _d_cls.fromisoformat(start_date[:10])).days + 10)
            last_closed = _get_last_closed_session_date()
            sc_bars = [
                {"date_str": b["date"], "Open": float(b["open"]), "High": float(b["high"]),
                 "Low": float(b["low"]), "Close": float(b["close"]), "Volume": float(b.get("volume") or 0)}
                for b in _schwab_daily_candles(sym, days_need)
                if b.get("date") and b["date"] <= last_closed
            ]
            if sc_bars:
                df_sc = pd.DataFrame(sc_bars).set_index("date_str")
                _BARS_CACHE[sym] = (now, df_sc)
                sub_sc = df_sc[df_sc.index >= start_date]
                if not sub_sc.empty:
                    return sub_sc
        except Exception as e_sc:
            logger.debug(f"Schwab daily bars fallback skipped for {sym}: {e_sc}")

    # 3. Fast Alpaca REST daily bars fallback
    try:
        alp = _fetch_alpaca_bars_batch([sym], start_date)
        if sym in alp and not alp[sym].empty:
            _BARS_CACHE[sym] = (now, alp[sym])
            return alp[sym]
    except Exception as e_alp:
        logger.debug(f"Alpaca bars fallback failed for {sym}: {e_alp}")

    # 3. Fallback to yfinance with silenced logger and strict 2.0s timeout
    try:
        yf_l = logging.getLogger("yfinance")
        yf_l.setLevel(logging.CRITICAL)
        yf_l.propagate = False
        import yfinance as yf
        import pandas as pd
        import concurrent.futures

        def _fetch_yf():
            return yf.download(sym.replace(".", "-"), start=start_date, progress=False, auto_adjust=False, timeout=2.0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_fetch_yf)
            df = fut.result(timeout=2.0)

        if df is not None and not df.empty:
            if hasattr(df, "columns") and isinstance(df.columns, pd.MultiIndex):
                df = df.copy()
                df.columns = [c[0] for c in df.columns]
            last_closed = _get_last_closed_session_date()
            if hasattr(df, "index"):
                idx_strs = [str(x)[:10] for x in df.index]
                sub_mask = [d <= last_closed for d in idx_strs]
                df = df[sub_mask]
            _BARS_CACHE[sym] = (now, df)
            return df
        else:
            _BARS_CACHE[sym] = (now, None)
    except Exception as e:
        logger.debug(f"Failed fetching historical bars for {sym} via yfinance: {e}")
        _BARS_CACHE[sym] = (now, None)

    return None


def evaluate_setup_lifecycle_bars(
    bars: Optional[Any],
    setup_date: str,
    side: str = "LONG",
    entry_type: str = "LIMIT",
    entry_low: float = 0.0,
    entry_high: float = 0.0,
    breakout_level: float = 0.0,
    stop_loss: float = 0.0,
    target_1: float = 0.0,
    target_2: float = 0.0,
    live_price: float = 0.0,
    session_low: Optional[float] = None,
    session_high: Optional[float] = None,
    current_status: str = "STALKING",
    proximity_tolerance_pct: float = 0.5,
    max_holding_bars: Optional[int] = None,
    strategy_id: Optional[str] = None,
    opening_ceiling: Optional[float] = None,
    skip_setup_bar: bool = False,
    setup_lane: Optional[str] = None,
    close_only_stop: bool = False,
    scale_at_r: Optional[float] = None,
    catastrophic_r: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Pure chronological bar-walking evaluation helper.
    Evaluates order eligibility, fill, stop, targets, and time exits bar by bar.
    """
    side = (side or "LONG").upper().strip()
    entry_type = (entry_type or "LIMIT").upper().strip()
    curr_st = (current_status or "STALKING").upper().strip()

    entry_low = float(entry_low or 0.0)
    entry_high = float(entry_high or 0.0)
    breakout_lvl = float(breakout_level or 0.0)
    stop_loss = float(stop_loss or 0.0)
    target_1 = float(target_1 or 0.0)
    target_2 = float(target_2 or 0.0)
    live_px = float(live_price or 0.0)

    # 1. Parse all bars for chronological processing and EMA5 warming
    all_bars: List[Dict[str, Any]] = []
    if bars is not None and hasattr(bars, "iterrows"):
        try:
            if hasattr(bars, "columns") and getattr(bars.columns, "nlevels", 1) > 1:
                bars = bars.copy()
                bars.columns = [c[0] for c in bars.columns]
            for idx, row in bars.iterrows():
                d_str = str(row.get("bar_date") or row.get("Date") or row.get("date") or idx)[:10]
                o = float(row.get("Open") if "Open" in row else row.get("open", 0.0))
                h = float(row.get("High") if "High" in row else row.get("high", 0.0))
                l = float(row.get("Low") if "Low" in row else row.get("low", 0.0))
                c = float(row.get("Close") if "Close" in row else row.get("close", 0.0))
                if h > 0 and l > 0:
                    all_bars.append({
                        "date": d_str,
                        "open": o if o > 0 else l,
                        "high": h,
                        "low": l,
                        "close": c if c > 0 else l,
                        "is_live_session": False,
                    })
        except Exception as e_parse:
            logger.debug(f"Error iterating bar rows: {e_parse}")
    elif isinstance(bars, list):
        for b in bars:
            d_str = str(b.get("bar_date") or b.get("Date") or b.get("date"))[:10]
            o = float(b.get("Open") if "Open" in b else b.get("open", 0.0))
            h = float(b.get("High") if "High" in b else b.get("high", 0.0))
            l = float(b.get("Low") if "Low" in b else b.get("low", 0.0))
            c = float(b.get("Close") if "Close" in b else b.get("close", 0.0))
            if h > 0 and l > 0:
                all_bars.append({
                    "date": d_str,
                    "open": o if o > 0 else l,
                    "high": h,
                    "low": l,
                    "close": c if c > 0 else l,
                    "is_live_session": False,
                })

    all_bars.sort(key=lambda r: r["date"])

    # Pre-compute EMA5 across all_bars for RSI2 recovery detection (warmed with prior bars)
    multiplier_5 = 2.0 / (5.0 + 1.0)
    cur_ema5 = None
    for b in all_bars:
        c_val = b["close"]
        if cur_ema5 is None:
            cur_ema5 = c_val
        else:
            cur_ema5 = (c_val - cur_ema5) * multiplier_5 + cur_ema5
        b["ema5"] = cur_ema5

    # Filter bar_records for walking from setup_date forward
    bar_records: List[Dict[str, Any]] = [
        b for b in all_bars
        if not (setup_date and b["date"] < setup_date)
        and not (skip_setup_bar and setup_date and b["date"] == setup_date)
    ]

    # If live intraday session extremes are provided, append as current partial bar only when live_px > 0
    if live_px > 0 and ((session_low is not None and session_low > 0) or (session_high is not None and session_high > 0)):
        cur_l = float(session_low) if (session_low is not None and session_low > 0) else live_px
        cur_h = float(session_high) if (session_high is not None and session_high > 0) else live_px
        cur_c = live_px
        cur_o = (cur_l + cur_h) / 2.0
        from zoneinfo import ZoneInfo
        today_str = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

        if bar_records and bar_records[-1]["date"] == today_str:
            bar_records[-1]["high"] = max(bar_records[-1]["high"], cur_h)
            bar_records[-1]["low"] = min(bar_records[-1]["low"], cur_l)
            bar_records[-1]["close"] = cur_c
            bar_records[-1]["is_live_session"] = True
        else:
            bar_records.append({
                "date": today_str,
                "open": cur_o,
                "high": cur_h,
                "low": cur_l,
                "close": cur_c,
                "is_live_session": True,
            })

    # Track extremes across all observed bars
    all_lows = [b["low"] for b in bar_records] if bar_records else ([live_px] if live_px > 0 else [0.0])
    all_highs = [b["high"] for b in bar_records] if bar_records else ([live_px] if live_px > 0 else [0.0])
    min_low = min(all_lows) if all_lows else live_px
    max_high = max(all_highs) if all_highs else live_px

    # State machine variables
    was_filled = False
    fill_price = 0.0
    fill_date: Optional[str] = None
    activation_date: Optional[str] = None
    exit_date: Optional[str] = None
    exit_price: Optional[float] = None
    hit_t1 = False
    hit_t2 = False
    hit_stop = False
    hit_recovery = False
    hit_target_level: Optional[str] = None
    is_terminal = False
    is_reclaimed = False
    episode_index = 1
    bars_held = 0
    unfilled_bars_count = 0
    scaled = False
    partial_px: Optional[float] = None
    initial_risk: float = 0.0
    status = curr_st
    notes = ""

    lane_str = (setup_lane or strategy_id or "").upper().strip()
    is_rsi2_lane = (lane_str == "RSI2" or lane_str == "RSI2_PULLBACK")
    is_mean_rev = is_rsi2_lane or (lane_str == "OVERSOLD")
    if is_mean_rev:
        max_holding_bars = min(max_holding_bars, 5) if max_holding_bars else 5
    is_next_open_model = is_rsi2_lane or (entry_type == "NEXT_OPEN")
    recovery_due = False

    # 2. Chronological bar walk
    for bar in bar_records:
        b_date = bar["date"]
        b_open = bar["open"]
        b_high = bar["high"]
        b_low = bar["low"]
        b_close = bar["close"]

        if is_terminal:
            # Check for possible setup reclaim (creates a new episode)
            if status in ("STOP_BREACHED", "INVALIDATED", "GAP_STOP"):
                if side == "LONG" and entry_low > 0 and entry_high > 0:
                    if entry_low <= b_close <= entry_high or (b_low <= entry_high and b_high >= entry_low):
                        is_reclaimed = True
            continue

        if not was_filled:
            # Enforce 5-bar fill window inside walk
            if unfilled_bars_count >= 5:
                status = "NOT_FILLED"
                is_terminal = True
                notes = "Expired: setup did not fill within 5 bars"
                break

            # Open below stop before fill = GAP_STOP, no fill
            if stop_loss > 0 and ((side == "LONG" and b_open <= stop_loss) or (side == "SHORT" and b_open >= stop_loss)):
                status = "GAP_STOP"
                is_terminal = True
                hit_stop = True
                exit_date = None
                exit_price = None
                notes = f"Gap stop at open (${b_open:.2f}) prior to fill on {b_date}"
                break

            # Check eligibility for fill on this bar
            eligible_for_fill = False
            pot_fill = 0.0

            if is_next_open_model:
                if setup_date and b_date <= setup_date and len(bar_records) > 1:
                    # Setup bar forming/closing; eligible opening is strictly the next session
                    continue
                # Single next-open execution: must fill at open, or expire if ceiling exceeded
                if opening_ceiling and opening_ceiling > 0 and b_open > opening_ceiling:
                    status = "EXPIRED_CEILING"
                    is_terminal = True
                    notes = f"Expired: Next open (${b_open:.2f}) on {b_date} exceeded opening ceiling (${opening_ceiling:.2f})"
                    continue
                else:
                    eligible_for_fill = True
                    pot_fill = b_open
            elif entry_type == "BREAKOUT" and breakout_lvl > 0:
                if side == "LONG" and b_high >= breakout_lvl:
                    eligible_for_fill = True
                    pot_fill = max(b_open, breakout_lvl)
                elif side == "SHORT" and b_low <= breakout_lvl:
                    eligible_for_fill = True
                    pot_fill = min(b_open, breakout_lvl)
            elif entry_type == "MARKET":
                eligible_for_fill = True
                pot_fill = b_open
            else:
                # LIMIT / Dip buy (strict eligibility: price must reach limit level)
                if side == "LONG":
                    limit_ceil = entry_high if entry_high > 0 else entry_low
                    if limit_ceil > 0 and b_low <= limit_ceil:
                        eligible_for_fill = True
                        pot_fill = b_open if b_open <= limit_ceil else limit_ceil
                else:
                    limit_flr = entry_low if entry_low > 0 else entry_high
                    if limit_flr > 0 and b_high >= limit_flr:
                        eligible_for_fill = True
                        pot_fill = b_open if b_open >= limit_flr else limit_flr

            # Check target and stop triggers on this bar
            bar_hit_t1 = target_1 > 0 and ((side == "LONG" and b_high >= target_1) or (side == "SHORT" and b_low <= target_1))
            bar_hit_target = bar_hit_t1
            target_hit_name = "T1" if bar_hit_t1 else ""

            bar_hit_stop = False
            if stop_loss > 0:
                # Defined-risk verticals are invalidated on the daily close, not an intraday wick:
                # 56% of stopped equity longs bounced back above the stop, while the spread's own
                # max loss already caps the risk.
                if side == "LONG" and (b_close <= stop_loss if close_only_stop else b_low <= stop_loss):
                    bar_hit_stop = True
                elif side == "SHORT" and (b_close >= stop_loss if close_only_stop else b_high >= stop_loss):
                    bar_hit_stop = True

            if not eligible_for_fill:
                # Did not fill. If target was reached before fill, it is MISSED_RUNAWAY
                if bar_hit_target:
                    status = "MISSED_RUNAWAY"
                    is_terminal = True
                    hit_t1 = bar_hit_t1
                    hit_target_level = target_hit_name
                    notes = f"Runaway: price reached target {target_hit_name} on {b_date} without filling entry"
                    continue
                elif bar_hit_stop:
                    status = "INVALIDATED"
                    is_terminal = True
                    hit_stop = True
                    exit_date = None
                    exit_price = None
                    notes = f"Invalidated: breached stop (${stop_loss:.2f}) on {b_date} prior to entry fill"
                    continue
                else:
                    if setup_date and b_date > setup_date:
                        unfilled_bars_count += 1
                        if unfilled_bars_count >= 5:
                            status = "NOT_FILLED"
                            is_terminal = True
                            notes = "Expired: setup did not fill within 5 bars"
                            break
                    continue
            else:
                # Eligible for fill on this bar
                # If price opened already past target, target hit before fill could execute -> runaway
                if side == "LONG" and target_1 > 0 and b_open >= target_1:
                    status = "MISSED_RUNAWAY"
                    is_terminal = True
                    hit_t1 = True
                    hit_target_level = "T1"
                    notes = f"Runaway: opened above target (${target_1:.2f}) on {b_date} before limit fill"
                    continue
                elif side == "SHORT" and target_1 > 0 and b_open <= target_1:
                    status = "MISSED_RUNAWAY"
                    is_terminal = True
                    hit_t1 = True
                    hit_target_level = "T1"
                    notes = f"Runaway: opened below target (${target_1:.2f}) on {b_date} before limit fill"
                    continue

                # Reject long fills right next to the stop from MIN_STOP_DIST_START_DATE onward (never re-grade older plans)
                from src.tracking.trade_rules import (
                    MIN_STOP_DIST_EXEMPT_LANES,
                    MIN_STOP_DIST_PCT,
                    MIN_STOP_DIST_START_DATE,
                )
                if (
                    side == "LONG"
                    and setup_date and str(setup_date)[:10] >= MIN_STOP_DIST_START_DATE
                    and lane_str not in MIN_STOP_DIST_EXEMPT_LANES
                    and stop_loss > 0 and pot_fill > 0
                    and (pot_fill - stop_loss) / pot_fill < MIN_STOP_DIST_PCT
                ):
                    status = "NOT_FILLED"
                    is_terminal = True
                    notes = (
                        f"Not taken: stop distance {(pot_fill - stop_loss) / pot_fill:.2%} "
                        f"(fill ${pot_fill:.2f}, stop ${stop_loss:.2f}) below minimum {MIN_STOP_DIST_PCT:.1%}"
                    )
                    break

                # Order fills!
                was_filled = True
                fill_price = pot_fill
                if stop_loss > 0:
                    _init_rk = (fill_price - stop_loss) if side == "LONG" else (stop_loss - fill_price)
                    if _init_rk > 0:
                        initial_risk = _init_rk
                if is_mean_rev and stop_loss > 0 and target_1 > 0:
                    from src.logic.actionable_gate import clamp_mean_reversion_t1
                    target_1 = clamp_mean_reversion_t1(fill_price, stop_loss, target_1, side)
                    bar_hit_t1 = target_1 > 0 and ((side == "LONG" and b_high >= target_1) or (side == "SHORT" and b_low <= target_1))
                    bar_hit_target = bar_hit_t1
                    target_hit_name = "T1" if bar_hit_t1 else ""
                fill_date = b_date
                activation_date = setup_date or b_date
                status = "IN_TRADE"
                bars_held = 1

                # Re-evaluate stop on fill bar when close_only_stop uses catastrophic_r
                fill_stop_exit_px = b_close if close_only_stop else stop_loss
                if close_only_stop and catastrophic_r and catastrophic_r > 0 and initial_risk > 0 and fill_price > 0:
                    cat_stop_fill = (fill_price - catastrophic_r * initial_risk) if side == "LONG" else (fill_price + catastrophic_r * initial_risk)
                    if (side == "LONG" and b_low <= cat_stop_fill) or (side == "SHORT" and b_high >= cat_stop_fill):
                        bar_hit_stop = True
                        fill_stop_exit_px = min(b_open, cat_stop_fill) if side == "LONG" else max(b_open, cat_stop_fill)

                # Evaluate same-bar stop and target following fill
                if bar_hit_stop and bar_hit_target:
                    # Path-accurate frozen convention: stop checked before target
                    status = "STOP_BREACHED"
                    hit_stop = True
                    is_terminal = True
                    exit_date = b_date
                    exit_price = fill_stop_exit_px
                    notes = f"Same-bar stop/target ambiguity on {b_date}: stop-first convention resolved to STOP_BREACHED"
                    continue
                elif bar_hit_stop:
                    status = "STOP_BREACHED"
                    hit_stop = True
                    is_terminal = True
                    exit_date = b_date
                    exit_price = fill_stop_exit_px
                    notes = f"Stop breached (${fill_stop_exit_px:.2f}) on entry bar {b_date}"
                    continue
                elif bar_hit_target:
                    # Target on fill bar only if filled at open
                    if pot_fill == b_open:
                        status = "TARGET_HIT"
                        hit_t1 = True
                        hit_target_level = "T1"
                        if side == "LONG":
                            exit_price = b_open if b_open >= target_1 else target_1
                        else:
                            exit_price = b_open if b_open <= target_1 else target_1
                        is_terminal = True
                        exit_date = b_date
                        notes = f"Target {hit_target_level} reached on entry bar {b_date} (filled at open)"
                        continue
                    else:
                        notes = f"Filled limit at ${pot_fill:.2f} on {b_date}"

                if is_rsi2_lane and bar.get("ema5") is not None:
                    if side == "LONG" and b_close > bar["ema5"]:
                        recovery_due = True
                    elif side == "SHORT" and b_close < bar["ema5"]:
                        recovery_due = True

        else:
            # Active in trade from a prior bar
            # Check for queued recovery exit from prior bar's close > EMA5
            if recovery_due:
                if stop_loss > 0 and ((side == "LONG" and b_open <= stop_loss) or (side == "SHORT" and b_open >= stop_loss)):
                    status = "STOP_BREACHED"
                    hit_stop = True
                    is_terminal = True
                    exit_date = b_date
                    exit_price = b_open
                    notes = f"Stop breached on gap open (${b_open:.2f}) before recovery exit on {b_date}"
                    continue
                else:
                    status = "RECOVERY_EXIT"
                    hit_recovery = True
                    hit_target_level = "RECOVERY"
                    is_terminal = True
                    exit_date = b_date
                    exit_price = b_open
                    notes = f"Recovery exit on next open (${b_open:.2f}) following close above EMA5 on {b_date}"
                    continue

            bars_held += 1

            # Two-stage exit: bank 50% at +scale_at_r R, move the runner's stop to breakeven.
            # Measured: 51.6% of -1R stop-outs printed +2% in favour first, so banking +1.5R lifts
            # the win rate 15.2% -> 22.0% and saves +11.15R on the same trades. The runner's exit is
            # blended into exit_price below so callers keep computing one honest R.
            if scale_at_r and not scaled and stop_loss > 0 and fill_price > 0:
                risk0 = (fill_price - stop_loss) if side == "LONG" else (stop_loss - fill_price)
                if risk0 > 0:
                    trig = (fill_price + scale_at_r * risk0) if side == "LONG" else (fill_price - scale_at_r * risk0)
                    if (side == "LONG" and b_high >= trig) or (side == "SHORT" and b_low <= trig):
                        scaled = True
                        partial_px = trig
                        stop_loss = fill_price
                        notes = f"Scaled 50% at {scale_at_r:g}R (${trig:.2f}); runner stop at breakeven"

            # Check stop loss (including gap-through-stop and optional catastrophic_r intraday circuit breaker)
            bar_hit_stop = False
            stop_exit_px = stop_loss
            stop_reason_note = ""
            if close_only_stop:
                cat_stop = None
                if catastrophic_r and catastrophic_r > 0 and initial_risk > 0 and fill_price > 0:
                    cat_stop = (fill_price - catastrophic_r * initial_risk) if side == "LONG" else (fill_price + catastrophic_r * initial_risk)
                if cat_stop is not None and ((side == "LONG" and b_low <= cat_stop) or (side == "SHORT" and b_high >= cat_stop)):
                    bar_hit_stop = True
                    stop_exit_px = min(b_open, cat_stop) if side == "LONG" else max(b_open, cat_stop)
                    stop_reason_note = f"emergency stop ${stop_exit_px:.2f}"
                elif stop_loss > 0 and ((side == "LONG" and b_close <= stop_loss) or (side == "SHORT" and b_close >= stop_loss)):
                    bar_hit_stop = True
                    stop_exit_px = b_close
                    stop_reason_note = f"close ${stop_exit_px:.2f}"
            elif stop_loss > 0:
                if side == "LONG" and b_low <= stop_loss:
                    bar_hit_stop = True
                    if b_open <= stop_loss:
                        stop_exit_px = b_open
                        stop_reason_note = f"gap open ${round(b_open, 2)}"
                    else:
                        stop_exit_px = stop_loss
                        stop_reason_note = f"${round(stop_loss, 2)}"
                elif side == "SHORT" and b_high >= stop_loss:
                    bar_hit_stop = True
                    if b_open >= stop_loss:
                        stop_exit_px = b_open
                        stop_reason_note = f"gap open ${round(b_open, 2)}"
                    else:
                        stop_exit_px = stop_loss
                        stop_reason_note = f"${round(stop_loss, 2)}"

            # Check targets: T1 closes the trade
            bar_hit_t1 = target_1 > 0 and ((side == "LONG" and b_high >= target_1) or (side == "SHORT" and b_low <= target_1))

            if bar_hit_stop and bar_hit_t1:
                # Path-accurate frozen convention: stop checked before target
                status = "STOP_BREACHED"
                hit_stop = True
                is_terminal = True
                exit_date = b_date
                exit_price = stop_exit_px
                notes = f"Same-bar stop/target ambiguity on {b_date}: stop-first convention resolved to STOP_BREACHED"
                continue
            elif bar_hit_stop:
                status = "STOP_BREACHED"
                hit_stop = True
                is_terminal = True
                exit_date = b_date
                exit_price = stop_exit_px
                notes = f"Stop breached on {b_date} ({stop_reason_note})"
                continue
            elif bar_hit_t1:
                status = "TARGET_HIT"
                hit_t1 = True
                hit_target_level = "T1"
                is_terminal = True
                exit_date = b_date
                if side == "LONG":
                    exit_price = b_open if b_open >= target_1 else target_1
                else:
                    exit_price = b_open if b_open <= target_1 else target_1
                notes = f"Target 1 reached (${exit_price:.2f}) after fill"
                continue

            # Check max holding bars (e.g. 10-bar time exit for RSI2, 21-bar general)
            if max_holding_bars and bars_held >= max_holding_bars:
                status = "TIME_EXIT"
                is_terminal = True
                exit_date = b_date
                exit_price = b_close
                notes = f"Time exit reached ({max_holding_bars} bars held) on {b_date}"
                continue

            # Queue recovery exit if active position closed above EMA5 (RSI2 only)
            if is_rsi2_lane and bar.get("ema5") is not None:
                if side == "LONG" and b_close > bar["ema5"]:
                    recovery_due = True
                elif side == "SHORT" and b_close < bar["ema5"]:
                    recovery_due = True

    # 3. Post-walk status resolution if still non-terminal
    if not is_terminal:
        if was_filled:
            status = "IN_TRADE"
            notes = f"Active position holding above stop (${stop_loss:.2f})"
        else:
            # Order never filled
            if entry_low > 0 and entry_high > 0 and live_px > 0 and entry_low <= live_px <= entry_high:
                status = "IN_ZONE"
                notes = f"Spot in entry zone [${entry_low:.2f} - ${entry_high:.2f}]"
            else:
                status = "STALKING"
                dist_pct = round(((live_px - entry_high) / entry_high) * 100, 2) if entry_high > 0 and live_px > 0 else 0.0
                notes = f"Stalking: {dist_pct:+.1f}% from limit zone"

    # Compute unrealized / realized PnL %
    unrealized_pnl_pct = 0.0
    r_scaled: Optional[float] = None
    if scaled and partial_px and exit_price is not None:
        exit_price = round(0.5 * float(partial_px) + 0.5 * float(exit_price), 4)
        if was_filled and fill_price > 0 and initial_risk > 0:
            r_scaled = round(((exit_price - fill_price) if side == "LONG" else (fill_price - exit_price)) / initial_risk, 4)
            if r_scaled >= 0.1 and status in ("STOP_BREACHED", "STOPPED"):
                status = "COMPLETED"
    if was_filled and fill_price > 0:
        eval_px = exit_price if (is_terminal and exit_price is not None) else live_px
        if eval_px > 0:
            if side == "LONG":
                unrealized_pnl_pct = round(((eval_px - fill_price) / fill_price) * 100, 2)
            else:
                unrealized_pnl_pct = round(((fill_price - eval_px) / fill_price) * 100, 2)

    return {
        "status": status,
        "was_filled": was_filled,
        "fill_price": fill_price,
        "fill_date": fill_date,
        "activation_date": activation_date,
        "exit_date": exit_date,
        "exit_price": exit_price,
        "hit_target_level": hit_target_level,
        "min_low": min_low,
        "max_high": max_high,
        "hit_t1": hit_t1,
        "hit_t2": hit_t2,
        "hit_stop": hit_stop,
        "hit_recovery": hit_recovery,
        "unrealized_pnl_pct": unrealized_pnl_pct,
        "r_scaled": r_scaled,
        "bars_held": bars_held,
        "notes": notes,
        "is_terminal": is_terminal,
        "is_reclaimed": is_reclaimed,
        "episode_index": 2 if is_reclaimed else episode_index,
        "modeled_vs_observed": "MODELED",
    }


def evaluate_setup_lifecycle(
    ticker: str,
    setup_date: str,
    side: str = "LONG",
    entry_type: str = "LIMIT",
    entry_low: float = 0.0,
    entry_high: float = 0.0,
    breakout_level: float = 0.0,
    stop_loss: float = 0.0,
    target_1: float = 0.0,
    target_2: float = 0.0,
    live_price: float = 0.0,
    session_low: Optional[float] = None,
    session_high: Optional[float] = None,
    current_status: str = "STALKING",
    proximity_tolerance_pct: float = 0.5,
    max_holding_bars: Optional[int] = None,
    strategy_id: Optional[str] = None,
    opening_ceiling: Optional[float] = None,
    skip_setup_bar: bool = False,
    setup_lane: Optional[str] = None,
    close_only_stop: bool = False,
    scale_at_r: Optional[float] = None,
    catastrophic_r: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Public seam for setup lifecycle evaluation.
    Fetches historical bars and delegates to evaluate_setup_lifecycle_bars.
    """
    sym = ticker.upper().strip()
    bars = None
    if setup_date and sym:
        from datetime import datetime, timedelta
        try:
            d_obj = datetime.strptime(setup_date[:10], "%Y-%m-%d")
            warm_start_date = (d_obj - timedelta(days=40)).strftime("%Y-%m-%d")
        except Exception:
            warm_start_date = setup_date
        bars = get_bars_since_date(sym, warm_start_date)

    return evaluate_setup_lifecycle_bars(
        bars=bars,
        setup_date=setup_date,
        side=side,
        entry_type=entry_type,
        entry_low=entry_low,
        entry_high=entry_high,
        breakout_level=breakout_level,
        stop_loss=stop_loss,
        target_1=target_1,
        target_2=target_2,
        live_price=live_price,
        session_low=session_low,
        session_high=session_high,
        current_status=current_status,
        proximity_tolerance_pct=proximity_tolerance_pct,
        max_holding_bars=max_holding_bars,
        strategy_id=strategy_id,
        opening_ceiling=opening_ceiling,
        skip_setup_bar=skip_setup_bar,
        setup_lane=setup_lane,
        close_only_stop=close_only_stop,
        scale_at_r=scale_at_r,
        catastrophic_r=catastrophic_r,
    )

