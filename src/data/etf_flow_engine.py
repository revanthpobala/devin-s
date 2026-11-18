"""etf_flow_engine.py — High-precision, zero-bloat order flow and dealer gamma (GEX) engine
strictly scoped to the Big 4 macro ETFs: SPY, QQQ, IWM, and SMH.

Institutional Rationale:
  85%+ of dealer gamma hedging and institutional macro liquidity adjustments occur directly
  in these four benchmark vehicles:
    - SPY: S&P 500 benchmark & macro dealer gamma anchor (the Gamma Flip line).
    - QQQ: Tech & growth momentum engine.
    - IWM: Russell 2000 small-cap risk-on / risk-off breadth confirmation.
    - SMH: Semiconductor leading indicator (hardware / AI capital expenditure).

Two-Speed Interval Design:
  1. Fast Interval (60s): Real-time quotes, spread, quote location, and order flow pressure.
  2. Medium Interval (180s / 3m): Dealer Gamma Exposure (GEX), Gamma Flip, and Call/Put Walls.
     (Options Open Interest is updated by OCC overnight; recalculating every 3m captures spot
     and IV migration without burning broker API rate limits).
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import config

logger = logging.getLogger(__name__)

# The Big 4 Macro ETFs — strictly enforced universe to protect system and network I/O
ETF_SYMBOLS: Tuple[str, ...] = ("SPY", "QQQ", "IWM", "SMH")

# Two-speed cache TTLs (seconds)
FLOW_CACHE_TTL_SEC: float = 60.0
GEX_CACHE_TTL_SEC: float = 180.0

# Cross-process disk cache path
DISK_CACHE_PATH: Path = config.BASE_DIR / "data" / "cache" / "etf_flow_matrix.json"

# Thread safety
_LOCK = threading.Lock()
_CACHED_MATRIX: Optional[Dict[str, Any]] = None
_LAST_FLOW_POLL: float = 0.0
_LAST_GEX_POLL: float = 0.0
_LAST_OPTIONS_POLL: float = 0.0
_GEX_STORE: Dict[str, Any] = {}
_OPTIONS_FLOW_STORE: Dict[str, Any] = {}


def _load_disk_cache() -> Optional[Dict[str, Any]]:
    """Attempt loading fresh matrix from disk cache for cross-process synchronization."""
    try:
        if DISK_CACHE_PATH.exists():
            mtime = DISK_CACHE_PATH.stat().st_mtime
            if (time.time() - mtime) < FLOW_CACHE_TTL_SEC:
                with open(DISK_CACHE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data and isinstance(data, dict) and data.get("etfs"):
                        # Ensure schema backwards compatibility with enriched strategy guidance
                        if not data.get("strategy_guidance") or not data.get("regime_config"):
                            regime_code = data.get("master_regime", "UNKNOWN")
                            regime_meta = get_regime_config(regime_code)
                            data.setdefault("master_regime_name", regime_meta["display_name"])
                            data.setdefault("master_regime_short", regime_meta["short_title"])
                            data.setdefault("regime_config", regime_meta)
                            data.setdefault("strategy_guidance", {
                                "condor_verdict": regime_meta["condor_verdict"],
                                "condor_badge": regime_meta["condor_badge"],
                                "prohibited": regime_meta["prohibited_strategies"],
                                "prohibited_why": regime_meta["prohibited_reason"],
                                "favored": regime_meta["favored_strategies"],
                                "tactical_rule": regime_meta["tactical_rule"],
                                "volatility_score": regime_meta["volatility_score"],
                                "volatility_label": regime_meta["volatility_label"],
                            })
                        return data
    except Exception as e:
        logger.debug(f"Failed to read ETF matrix disk cache: {e}")
    return None


def _save_disk_cache(matrix: Dict[str, Any]) -> None:
    """Atomically write fresh matrix to disk cache for cross-process consumption."""
    try:
        DISK_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = DISK_CACHE_PATH.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(matrix, f, indent=2)
        os.replace(tmp_path, DISK_CACHE_PATH)
    except Exception as e:
        logger.debug(f"Failed to write ETF matrix disk cache: {e}")


def _calculate_flow_metrics(bid: float, ask: float, last: float) -> Tuple[float, str]:
    """Calculate quote location and buyer/seller pressure from top-of-book pricing.

    Returns:
      (quote_location, flow_pressure)
      quote_location: 0.0 (at bid) to 1.0 (at ask).
      flow_pressure: 'BUY_PRESSURE', 'SELL_PRESSURE', or 'NEUTRAL'.
    """
    if (
        math.isnan(bid)
        or math.isnan(ask)
        or math.isnan(last)
        or bid <= 0
        or ask <= 0
        or ask <= bid
    ):
        return 0.5, "NEUTRAL"

    # Location of last print relative to bid/ask spread
    loc = (last - bid) / (ask - bid)
    loc = max(0.0, min(1.0, loc))

    if loc >= 0.70:
        pressure = "BUY_PRESSURE"
    elif loc <= 0.30:
        pressure = "SELL_PRESSURE"
    else:
        pressure = "NEUTRAL"

    return round(loc, 3), pressure


def _resolve_gex_profile(
    gex_obj: Optional[Dict[str, Any]]
) -> Tuple[str, Optional[float], Optional[float], Optional[float], int]:
    """Deterministically resolve (regime, gamma_flip, call_wall, put_wall, net_gex) from a GEX payload.
    Prioritizes swing (macro 45 DTE baseline) and falls back to intraday (tactical 1 DTE).
    """
    if not gex_obj or not isinstance(gex_obj, dict):
        return "UNKNOWN", None, None, None, 0

    swing = gex_obj.get("swing") or {}
    intra = gex_obj.get("intraday") or {}

    regime = swing.get("regime") or intra.get("regime") or "UNKNOWN"
    flip = swing.get("gamma_flip") if swing.get("gamma_flip") is not None else intra.get("gamma_flip")
    cw = swing.get("call_wall") or swing.get("call_gex_wall") or intra.get("call_wall") or intra.get("call_gex_wall")
    pw = swing.get("put_wall") or swing.get("put_gex_wall") or intra.get("put_wall") or intra.get("put_gex_wall")
    net_gex = int(float(swing.get("net_gex_usd_per_1pct") or intra.get("net_gex_usd_per_1pct") or 0))

    flip_val = float(flip) if flip is not None else None
    cw_val = float(cw) if cw is not None else None
    pw_val = float(pw) if pw is not None else None

    return regime, flip_val, cw_val, pw_val, net_gex


def _classify_master_regime(
    spy_gex: Optional[Dict[str, Any]],
    qqq_gex: Optional[Dict[str, Any]],
    semi_lead: float,
    breadth_lead: float,
    spy_spot: float,
    qqq_spot: float,
) -> Tuple[str, str]:
    """Classify master market regime from GEX profiles and intermarket spreads.

    Sequential Evaluation Priority:
      1. Downside Danger: Indices below flip in -GEX (EXPANSION_BEARISH)
      2. Defensive Pullback: Indices testing/below flip in +GEX (DEFENSIVE_PULLBACK)
      3. Severe Divergence: Indices above flip, but SMH or IWM lagging (BREADTH_DIVERGENCE)
      4. Bullish Regimes: Indices above flip with healthy breadth (EXPANSION_BULLISH / ACCELERATION_BULLISH)
      5. Default: Range-bound / Pinned (PINNED_RANGE)
    """
    spy_regime, spy_flip, _, _, _ = _resolve_gex_profile(spy_gex)
    qqq_regime, qqq_flip, _, _, _ = _resolve_gex_profile(qqq_gex)

    # Gamma flip resolution:
    # If flip is known and spot > 0, compare directly to spot.
    # If flip is None (entire chain in one regime):
    #   - SHORT_GAMMA: dealer book is 100% negative gamma -> NOT above flip.
    #   - LONG_GAMMA: dealer book is 100% positive gamma -> above flip.
    if spy_flip is not None and spy_spot > 0:
        spy_above_flip = spy_spot >= spy_flip
    else:
        spy_above_flip = (spy_regime == "LONG_GAMMA")

    if qqq_flip is not None and qqq_spot > 0:
        qqq_above_flip = qqq_spot >= qqq_flip
    else:
        qqq_above_flip = (qqq_regime == "LONG_GAMMA")

    # 1. Bearish acceleration / downside danger: Major indices below flip in -GEX
    if ((not spy_above_flip and spy_regime == "SHORT_GAMMA") or 
        (not qqq_above_flip and qqq_regime == "SHORT_GAMMA")):
        return (
            "EXPANSION_BEARISH",
            "Downside volatility danger: SPY/QQQ below Gamma Flip in -GEX; dealer delta hedging accelerates selloffs.",
        )

    # 2. Defensive pullback: Major indices testing or below Gamma Flip in +GEX
    if not spy_above_flip or not qqq_above_flip:
        return (
            "DEFENSIVE_PULLBACK",
            "Defensive posture: Major indices testing Gamma Flip; watch for dealer support or breakdown.",
        )

    # 3. Breadth divergence: Both indices above flip, but small caps or semis lagging significantly
    if semi_lead < -0.60 or breadth_lead < -0.80:
        return (
            "BREADTH_DIVERGENCE",
            "Divergent breadth: Mega-cap tech floating, but SMH or IWM lagging significantly (breakout failure risk).",
        )

    # 4. Bullish expansion: SPY & QQQ above flip with supportive participation
    if spy_above_flip and qqq_above_flip:
        if spy_regime == "LONG_GAMMA" and qqq_regime == "LONG_GAMMA":
            return (
                "EXPANSION_BULLISH",
                "Bullish trend support: SPY & QQQ above Gamma Flip in +GEX (dips protected); SMH confirms leadership.",
            )
        else:
            return (
                "ACCELERATION_BULLISH",
                "High-momentum bull run: Indices above flip in -GEX; dealer short-covering expands upside volatility.",
            )

    # 5. Default: Range-bound / Pinned
    return (
        "PINNED_RANGE",
        "Range-bound / pinned: Market makers dampening volatility between major Call/Put GEX walls.",
    )


# =========================================================================
# MASTER REGIME CONFIG & OPTIONS STRATEGY MATRIX
# =========================================================================
MASTER_REGIME_CONFIG: Dict[str, Dict[str, Any]] = {
    "EXPANSION_BEARISH": {
        "display_name": "Downside Volatility Expansion",
        "short_title": "Downside Expansion (-GEX)",
        "icon": "🔴",
        "tone": "red",
        "gamma_status": "NEGATIVE_GAMMA",
        "gamma_label": "⚡ Negative Gamma (-GEX) Active",
        "volatility_mode": "EXPANSION",
        "volatility_label": "High Volatility Expansion (Range Breaking)",
        "volatility_score": 90,
        "condor_verdict": "LETHAL",
        "condor_badge": "⛔ PROHIBITED / CONDOR TRAP",
        "prohibited_strategies": [
            "Iron Condors",
            "Credit Put Spreads",
            "Short Strangles",
            "Mean-Reversion Longs",
        ],
        "prohibited_reason": (
            "Dealers in Short Gamma are forced to sell deltas into drops, accelerating downward momentum. "
            "Put wings get run over rapidly and rising IV expands option premiums against short vega."
        ),
        "favored_strategies": [
            "Debit Put Spreads",
            "Long Puts / Long Volatility (VIX)",
            "Trend-Following Equities Short",
        ],
        "tactical_rule": "DO NOT sell neutral credit spreads or iron condors. Trade directional debit or stand aside.",
    },
    "EXPANSION_BULLISH": {
        "display_name": "Bullish Trend Support",
        "short_title": "Bullish Trend (+GEX)",
        "icon": "🟢",
        "tone": "green",
        "gamma_status": "POSITIVE_GAMMA",
        "gamma_label": "🛡️ Positive Gamma (+GEX) Active",
        "volatility_mode": "TRENDING_PROTECTED",
        "volatility_label": "Controlled Trend (Dips Cushioned)",
        "volatility_score": 35,
        "condor_verdict": "SELECTIVE",
        "condor_badge": "⚠️ SELECTIVE (BULLISH BIAS)",
        "prohibited_strategies": [
            "Naked Call Spreads",
            "Aggressive Short Equities",
        ],
        "prohibited_reason": (
            "Dealers in Positive Gamma buy dips and absorb selling. Shorting into +GEX results in painful mean-reversion squeezes."
        ),
        "favored_strategies": [
            "Bull Call Spreads",
            "Long Equities on Pullbacks",
            "Covered Calls",
            "Wide Credit Put Spreads (Below Put Wall)",
        ],
        "tactical_rule": "Dealers absorb pullbacks. Trade bullish debit spreads or buy dips near Gamma Flip.",
    },
    "ACCELERATION_BULLISH": {
        "display_name": "Upside Volatility Squeeze",
        "short_title": "Upside Squeeze (-GEX)",
        "icon": "🚀",
        "tone": "cyan",
        "gamma_status": "NEGATIVE_GAMMA",
        "gamma_label": "⚡ Negative Gamma Short-Covering Active",
        "volatility_mode": "EXPANSION",
        "volatility_label": "High Volatility Melt-Up (Call Wing Danger)",
        "volatility_score": 85,
        "condor_verdict": "LETHAL",
        "condor_badge": "⛔ PROHIBITED (CALL BLOWOUT)",
        "prohibited_strategies": [
            "Iron Condors",
            "Credit Call Spreads",
            "Short Strangles",
        ],
        "prohibited_reason": (
            "Dealers in Short Gamma above flip must buy rising underlying, accelerating upside melt-up. "
            "Call wings on neutral spreads will be blown through."
        ),
        "favored_strategies": [
            "Momentum Call Debit Spreads",
            "Long Calls / OTM Runners",
            "Trailing Long Equity Stop Scalps",
        ],
        "tactical_rule": "Upside volatility expanding. Avoid selling call premium; ride upside debit.",
    },
    "DEFENSIVE_PULLBACK": {
        "display_name": "Defensive Flip Test",
        "short_title": "Defensive Flip Test",
        "icon": "🛡️",
        "tone": "amber",
        "gamma_status": "TRANSITIONAL",
        "gamma_label": "⚖️ Testing Gamma Flip Inflection",
        "volatility_mode": "DEFENSIVE",
        "volatility_label": "Inflection Point (Breakout or Bounce Pending)",
        "volatility_score": 60,
        "condor_verdict": "HIGH_RISK",
        "condor_badge": "⚠️ HIGH RISK (INFLECTION ZONE)",
        "prohibited_strategies": [
            "Tight Iron Condors",
            "Premature Dip Buys",
        ],
        "prohibited_reason": (
            "Price is testing the Gamma Flip boundary. A breach into -GEX triggers immediate volatility acceleration."
        ),
        "favored_strategies": [
            "Wait for Confirmation at Put Wall",
            "Defined-Risk Straddles",
            "Stalk Reversal / Breakdown",
        ],
        "tactical_rule": "Stand aside on neutral spreads until indices either hold Flip or break into -GEX.",
    },
    "BREADTH_DIVERGENCE": {
        "display_name": "Divergent Breadth Trap",
        "short_title": "Breadth Divergence (Trap Risk)",
        "icon": "⚠️",
        "tone": "amber",
        "gamma_status": "DIVERGENT",
        "gamma_label": "⚠️ Tech Floating / Small Caps Lagging",
        "volatility_mode": "TRAP_RISK",
        "volatility_label": "Fragile Market (False Breakout Environment)",
        "volatility_score": 70,
        "condor_verdict": "HIGH_RISK",
        "condor_badge": "⚠️ HIGH RISK (FALSE BREAKOUTS)",
        "prohibited_strategies": [
            "Breakout Buying without Breadth",
            "Tight Iron Condors on Indexes",
        ],
        "prohibited_reason": (
            "SMH or IWM is severely lagging QQQ/SPY. Mega-caps hide underlying distribution. "
            "Sudden sector rotations break condor wings unpredictably."
        ),
        "favored_strategies": [
            "Pair Trades (Long Leader / Short Laggard)",
            "Tight Cash Posture",
            "Selective High-Conviction Individual Setups",
        ],
        "tactical_rule": "Do not trust broad market breakout moves. Protect capital against rug-pulls.",
    },
    "PINNED_RANGE": {
        "display_name": "Range-Bound / Mean-Reverting",
        "short_title": "Pinned Range (+GEX)",
        "icon": "🎯",
        "tone": "blue",
        "gamma_status": "POSITIVE_GAMMA",
        "gamma_label": "🧲 Positive Gamma Between GEX Walls",
        "volatility_mode": "RANGE_BOUND",
        "volatility_label": "Low Volatility Chop (Volatility Suppressed)",
        "volatility_score": 15,
        "condor_verdict": "FAVORED",
        "condor_badge": "🟢 PRIME FOR IRON CONDORS",
        "prohibited_strategies": [
            "Out-of-the-Money Debit Breakouts",
            "Chasing Momentum near Call Wall",
        ],
        "prohibited_reason": (
            "Market makers actively dampen price velocity by selling rips and buying dips between walls. "
            "Directional debit options suffer severe theta bleed."
        ),
        "favored_strategies": [
            "Iron Condors (Short strikes outside Call/Put Walls)",
            "Credit Spreads (Iron Butterfly / Condor)",
            "Calendar Spreads",
            "Mean-Reversion Fades at Walls",
        ],
        "tactical_rule": "Prime environment for premium selling. Keep wings outside Call Wall and Put Wall.",
    },
}


def get_regime_config(regime_code: str) -> Dict[str, Any]:
    """Retrieve structured UI and options strategy metadata for a regime code."""
    if regime_code in MASTER_REGIME_CONFIG:
        return dict(MASTER_REGIME_CONFIG[regime_code])
    clean = (regime_code or "UNKNOWN").replace("_", " ").title()
    return {
        "display_name": clean,
        "short_title": clean,
        "icon": "🌊",
        "tone": "muted",
        "gamma_status": "UNKNOWN",
        "gamma_label": "Gamma Status Unknown",
        "volatility_mode": "NEUTRAL",
        "volatility_label": "Neutral Volatility",
        "volatility_score": 50,
        "condor_verdict": "NEUTRAL",
        "condor_badge": "⚪ NEUTRAL",
        "prohibited_strategies": [],
        "prohibited_reason": "No regime-specific strategy prohibition active.",
        "favored_strategies": ["Evaluate individual ticker merit"],
        "tactical_rule": "Proceed based on setup-specific technical levels.",
    }


def fetch_etf_quotes() -> Dict[str, Dict[str, Any]]:
    """Fetch high-precision real-time quotes for the Big 4 ETFs."""
    out: Dict[str, Dict[str, Any]] = {}
    
    # 1. Primary: Direct Schwab realtime quote batch (4 symbols, ~100ms)
    try:
        from src.clients.schwab_client import get_realtime_quotes_batch
        sq_batch = get_realtime_quotes_batch(list(ETF_SYMBOLS))
        if sq_batch:
            for sym in ETF_SYMBOLS:
                sq = sq_batch.get(sym, {})
                px = float(sq.get("last_price") or 0.0)
                if px > 0:
                    bid = float(sq.get("bid") or px)
                    ask = float(sq.get("ask") or px)
                    spread = max(0.0, round(ask - bid, 4))
                    loc, pressure = _calculate_flow_metrics(bid, ask, px)
                    out[sym] = {
                        "symbol": sym,
                        "spot": px,
                        "bid": bid,
                        "ask": ask,
                        "spread": spread,
                        "change_pct_1d": round(float(sq.get("net_percent_change") or 0.0), 2),
                        "volume": int(sq.get("volume") or 0),
                        "source": "SCHWAB",
                        "quote_location": loc,
                        "flow_pressure": pressure,
                    }
            if len(out) == len(ETF_SYMBOLS):
                return out
    except Exception as e:
        logger.debug(f"Direct Schwab ETF batch quote fallback: {e}")

    # 2. Fallback: QuoteRouter hierarchy
    from src.clients.quote_router import get_quote_router
    router = get_quote_router()
    for sym in ETF_SYMBOLS:
        if sym in out:
            continue
        qd = router.get_watchlist_quote(sym, prefer_schwab=True)
        if qd and qd.last_price > 0:
            bid = qd.bid if qd.bid > 0 else qd.last_price
            ask = qd.ask if qd.ask > 0 else qd.last_price
            spread = max(0.0, round(ask - bid, 4))
            loc, pressure = _calculate_flow_metrics(bid, ask, qd.last_price)
            out[sym] = {
                "symbol": sym,
                "spot": qd.last_price,
                "bid": bid,
                "ask": ask,
                "spread": spread,
                "change_pct_1d": round(qd.net_percent_change, 2),
                "volume": qd.volume,
                "source": qd.source,
                "quote_location": loc,
                "flow_pressure": pressure,
            }
        else:
            out[sym] = {
                "symbol": sym,
                "spot": 0.0,
                "bid": 0.0,
                "ask": 0.0,
                "spread": 0.0,
                "change_pct_1d": 0.0,
                "volume": 0,
                "source": "UNAVAILABLE",
                "quote_location": 0.5,
                "flow_pressure": "NEUTRAL",
            }
    return out


def fetch_etf_gex_batch(force: bool = False) -> Dict[str, Any]:
    """Fetch GEX profiles for the Big 4 ETFs concurrently via existing gex.py."""
    from src.data.gex import fetch_gex

    def _fetch_one_gex(sym: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        try:
            res = fetch_gex(sym, force_refresh=force)
            if res.get("status") == "ok":
                return sym, res
            return sym, None
        except Exception as e:
            logger.debug(f"[{sym}] GEX fetch failed: {e}")
            return sym, None

    out: Dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ETF_SYMBOLS)) as executor:
        futures = {executor.submit(_fetch_one_gex, sym): sym for sym in ETF_SYMBOLS}
        for future in concurrent.futures.as_completed(futures):
            sym, res = future.result()
            out[sym] = res
    return out


def fetch_etf_options_flow(force: bool = False) -> Dict[str, Any]:
    """Fetch structured options flow and sentiment for the Big 4 ETFs concurrently."""
    out: Dict[str, Any] = {}
    try:
        from src.clients.schwab_client import get_unusual_options_flow_data

        def _fetch_one_opt(sym: str) -> Tuple[str, Optional[Dict[str, Any]]]:
            try:
                d = get_unusual_options_flow_data(sym, force_refresh=force)
                if d and d.get("status") == "ok":
                    c_prem = float(d.get("total_call_premium") or 0.0)
                    p_prem = float(d.get("total_put_premium") or 0.0)
                    tot = c_prem + p_prem
                    c_pct = round((c_prem / tot) * 100) if tot > 0 else 50
                    p_pct = 100 - c_pct
                    return sym, {
                        "sentiment": d.get("flow_sentiment") or "Neutral",
                        "sentiment_label": d.get("sentiment_label") or "Balanced Flow",
                        "put_to_call": float(d.get("put_to_call") or 1.0),
                        "call_volume": int(d.get("total_call_volume") or 0),
                        "put_volume": int(d.get("total_put_volume") or 0),
                        "call_premium": c_prem,
                        "put_premium": p_prem,
                        "bullish_premium": float(d.get("bullish_premium") or 0.0),
                        "bearish_premium": float(d.get("bearish_premium") or 0.0),
                        "call_pct": c_pct,
                        "put_pct": p_pct,
                        "whales_count": len(d.get("anomalies") or []),
                    }
                return sym, None
            except Exception as e_s:
                logger.debug(f"[{sym}] Options flow fetch error: {e_s}")
                return sym, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(ETF_SYMBOLS)) as executor:
            futures = {executor.submit(_fetch_one_opt, sym): sym for sym in ETF_SYMBOLS}
            for future in concurrent.futures.as_completed(futures):
                sym, data = future.result()
                out[sym] = data
    except Exception as e:
        logger.debug(f"Options flow module load failed: {e}")
    return out


def poll_cycle(force_flow: bool = False, force_gex: bool = False) -> Dict[str, Any]:
    """Execute a single evaluation cycle across the Big 4 ETFs."""
    global _CACHED_MATRIX, _LAST_FLOW_POLL, _LAST_GEX_POLL, _LAST_OPTIONS_POLL, _GEX_STORE, _OPTIONS_FLOW_STORE

    with _LOCK:
        now = time.time()
        # Double-checked locking: If another thread refreshed while we waited for the lock
        if not force_flow and not force_gex and _CACHED_MATRIX is not None:
            if (now - _LAST_FLOW_POLL) < FLOW_CACHE_TTL_SEC:
                return _CACHED_MATRIX

        # Check if flow needs refresh
        need_flow = force_flow or (_CACHED_MATRIX is None) or (now - _LAST_FLOW_POLL >= FLOW_CACHE_TTL_SEC)
        # Check if GEX needs refresh
        need_gex = force_gex or (not _GEX_STORE) or (now - _LAST_GEX_POLL >= GEX_CACHE_TTL_SEC)
        # Check if Options flow needs refresh
        need_options = force_flow or (not _OPTIONS_FLOW_STORE) or (now - _LAST_OPTIONS_POLL >= FLOW_CACHE_TTL_SEC)

        if need_gex:
            _GEX_STORE = fetch_etf_gex_batch(force=force_gex)
            _LAST_GEX_POLL = now

        if need_options:
            _OPTIONS_FLOW_STORE = fetch_etf_options_flow(force=force_flow)
            _LAST_OPTIONS_POLL = now

        quotes = fetch_etf_quotes() if need_flow else (_CACHED_MATRIX.get("etfs") if _CACHED_MATRIX else {})
        if need_flow:
            _LAST_FLOW_POLL = now

        # Compute intermarket spreads (safe null handling)
        smh_chg = float(quotes.get("SMH", {}).get("change_pct_1d") or 0.0)
        qqq_chg = float(quotes.get("QQQ", {}).get("change_pct_1d") or 0.0)
        iwm_chg = float(quotes.get("IWM", {}).get("change_pct_1d") or 0.0)
        spy_chg = float(quotes.get("SPY", {}).get("change_pct_1d") or 0.0)

        semi_lead = round(smh_chg - qqq_chg, 2)
        breadth_lead = round(iwm_chg - spy_chg, 2)

        spy_spot = float(quotes.get("SPY", {}).get("spot") or 0.0)
        qqq_spot = float(quotes.get("QQQ", {}).get("spot") or 0.0)

        regime_code, regime_text = _classify_master_regime(
            spy_gex=_GEX_STORE.get("SPY"),
            qqq_gex=_GEX_STORE.get("QQQ"),
            semi_lead=semi_lead,
            breadth_lead=breadth_lead,
            spy_spot=spy_spot,
            qqq_spot=qqq_spot,
        )

        etf_records = {}
        for sym in ETF_SYMBOLS:
            q = quotes.get(sym, {})
            g = _GEX_STORE.get(sym)
            opt = (_OPTIONS_FLOW_STORE or {}).get(sym) or {}
            regime_s, flip_s, cw_s, pw_s, net_gex_s = _resolve_gex_profile(g)

            # True flow pressure from options sentiment (fallback to quote order book)
            opt_sent = opt.get("sentiment")
            if opt_sent == "Bullish":
                pressure_val = "BUY_PRESSURE"
            elif opt_sent == "Bearish":
                pressure_val = "SELL_PRESSURE"
            else:
                pressure_val = q.get("flow_pressure", "NEUTRAL")

            etf_records[sym] = {
                "symbol": sym,
                "spot": float(q.get("spot") or 0.0),
                "change_pct_1d": float(q.get("change_pct_1d") or 0.0),
                "bid": float(q.get("bid") or 0.0),
                "ask": float(q.get("ask") or 0.0),
                "spread": float(q.get("spread") or 0.0),
                "volume": int(q.get("volume") or 0),
                "flow_pressure": pressure_val,
                "quote_location": float(q.get("quote_location") or 0.5),
                "source": q.get("source", "UNKNOWN"),
                "options_flow": opt if opt else None,
                "gex": {
                    "regime": regime_s,
                    "net_gex_usd_per_1pct": net_gex_s,
                    "gamma_flip": flip_s,
                    "call_wall": cw_s,
                    "put_wall": pw_s,
                },
            }

        regime_meta = get_regime_config(regime_code)

        matrix = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "master_regime": regime_code,
            "master_regime_name": regime_meta["display_name"],
            "master_regime_short": regime_meta["short_title"],
            "master_summary": regime_text,
            "regime_config": regime_meta,
            "strategy_guidance": {
                "condor_verdict": regime_meta["condor_verdict"],
                "condor_badge": regime_meta["condor_badge"],
                "prohibited": regime_meta["prohibited_strategies"],
                "prohibited_why": regime_meta["prohibited_reason"],
                "favored": regime_meta["favored_strategies"],
                "tactical_rule": regime_meta["tactical_rule"],
                "volatility_score": regime_meta["volatility_score"],
                "volatility_label": regime_meta["volatility_label"],
            },
            "semi_lead_spread": semi_lead,
            "breadth_lead_spread": breadth_lead,
            "etfs": etf_records,
            "flow_ttl_sec": FLOW_CACHE_TTL_SEC,
            "gex_ttl_sec": GEX_CACHE_TTL_SEC,
        }
        _CACHED_MATRIX = matrix
        _save_disk_cache(matrix)
        return matrix


def get_etf_matrix(force_refresh: bool = False) -> Dict[str, Any]:
    """Thread-safe accessor for the Big 4 ETF flow and gamma matrix.

    Returns cached matrix if fresh; checks disk cache for cross-process synchronization;
    otherwise executes poll_cycle according to two-speed TTL.
    """
    global _CACHED_MATRIX, _LAST_FLOW_POLL
    now = time.time()
    with _LOCK:
        if _CACHED_MATRIX is not None and not force_refresh:
            if (now - _LAST_FLOW_POLL) < FLOW_CACHE_TTL_SEC:
                return _CACHED_MATRIX

    # Cross-process synchronization: check if background scanner already wrote fresh matrix to disk
    if not force_refresh:
        disk_data = _load_disk_cache()
        if disk_data is not None:
            with _LOCK:
                _CACHED_MATRIX = disk_data
                _LAST_FLOW_POLL = time.time()
            return disk_data

    return poll_cycle(force_flow=force_refresh)


def get_etf_regime_summary(matrix: Optional[Dict[str, Any]] = None) -> str:
    """Format an institutional executive summary markdown block for deep research prompts."""
    mat = matrix or get_etf_matrix()
    etfs = mat.get("etfs", {})
    raw_regime = mat.get("master_regime", "UNKNOWN")
    meta = get_regime_config(raw_regime)
    regime_name = mat.get("master_regime_name") or meta.get("display_name", "")
    strat = mat.get("strategy_guidance") or {
        "condor_badge": meta.get("condor_badge", ""),
        "prohibited": meta.get("prohibited_strategies", []),
        "favored": meta.get("favored_strategies", []),
    }
    condor_badge = strat.get("condor_badge", "")
    badge_str = f" [{condor_badge}]" if condor_badge else ""

    lines = [
        "--- MACRO ETF REGIME & DEALER GAMMA FLOW (SPY / QQQ / IWM / SMH) ---",
        f"Master Regime: {raw_regime} ({regime_name}){badge_str} — {mat.get('master_summary', '')}",
        f"Strategy Guidance: Prohibited: {', '.join(strat.get('prohibited', []))} | Favored: {', '.join(strat.get('favored', []))}",
        f"Intermarket Spreads: SMH vs QQQ = {mat.get('semi_lead_spread', 0.0):+.2f}% | IWM vs SPY = {mat.get('breadth_lead_spread', 0.0):+.2f}%",
    ]

    for sym in ETF_SYMBOLS:
        e = etfs.get(sym, {})
        spot = float(e.get("spot") or 0.0)
        chg = float(e.get("change_pct_1d") or 0.0)
        flow = e.get("flow_pressure", "NEUTRAL")
        opt = e.get("options_flow") or {}
        opt_lbl = opt.get("sentiment_label")
        flow_desc = opt_lbl if opt_lbl else flow
        g = e.get("gex", {})
        regime = g.get("regime", "UNKNOWN")
        flip = g.get("gamma_flip")
        flip_str = f"${float(flip):.2f}" if flip is not None else "None"
        cw = g.get("call_wall")
        pw = g.get("put_wall")
        cw_str = f"${float(cw):.1f}" if cw is not None else "None"
        pw_str = f"${float(pw):.1f}" if pw is not None else "None"
        walls = f"Call Wall: {cw_str} | Put Wall: {pw_str}"

        lines.append(
            f"• {sym}: ${spot:.2f} ({chg:+.2f}%) [{flow_desc}] | Regime: {regime} (Flip: {flip_str}) | {walls}"
        )

    return "\n".join(lines)


def check_etf_alignment(
    side: str = "long",
    sector: Optional[str] = None,
    matrix: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate whether macro ETF flow and dealer gamma support or oppose a trade setup.

    Returns:
      {
        "aligned": bool,
        "verdict": "ALIGNED" | "NEUTRAL" | "HEADWIND_WARNING" | "TRAP_RISK",
        "reason": str
      }
    """
    mat = matrix or get_etf_matrix()
    regime = mat.get("master_regime", "UNKNOWN")
    etfs = mat.get("etfs", {})
    spy_spot = float(etfs.get("SPY", {}).get("spot") or 0.0)
    spy_cw_raw = etfs.get("SPY", {}).get("gex", {}).get("call_wall")
    spy_cw = float(spy_cw_raw) if spy_cw_raw is not None else None
    semi_spread = float(mat.get("semi_lead_spread") or 0.0)

    side_clean = side.lower().strip()

    # 1. Long side checks
    if side_clean == "long":
        # Check if SPY is jammed directly into Call Wall in +GEX (pinning / ceiling trap)
        if spy_cw and spy_spot > 0 and abs(spy_spot - spy_cw) / spy_spot < 0.003:
            return {
                "aligned": False,
                "verdict": "TRAP_RISK",
                "reason": f"SPY pinned at major Call Wall ${spy_cw:.1f}; upside ceiling risk for long breakouts.",
            }

        # Check for semiconductor drag on tech setups
        is_tech = sector and ("tech" in sector.lower() or "semi" in sector.lower())
        if is_tech and semi_spread <= -0.50:
            return {
                "aligned": False,
                "verdict": "HEADWIND_WARNING",
                "reason": f"SMH lagging QQQ by {semi_spread:+.2f}%; semiconductor distribution headwind for tech.",
            }

        if regime in ("EXPANSION_BULLISH", "ACCELERATION_BULLISH"):
            return {
                "aligned": True,
                "verdict": "ALIGNED",
                "reason": "Macro ETFs above Gamma Flip with supportive dealer positioning and positive breadth.",
            }

        if regime == "EXPANSION_BEARISH":
            return {
                "aligned": False,
                "verdict": "HEADWIND_WARNING",
                "reason": "Macro indices below Gamma Flip in -GEX; dealer delta hedging accelerates selling.",
            }

        if regime == "BREADTH_DIVERGENCE":
            return {
                "aligned": False,
                "verdict": "HEADWIND_WARNING",
                "reason": "Divergent market breadth (SMH or IWM lagging); heightened false breakout risk for longs.",
            }

        return {
            "aligned": True,
            "verdict": "NEUTRAL",
            "reason": "ETF regime is balanced/range-bound; trade can proceed on individual merit.",
        }

    # 2. Short side checks
    elif side_clean == "short":
        if regime == "EXPANSION_BEARISH":
            return {
                "aligned": True,
                "verdict": "ALIGNED",
                "reason": "Macro indices below Gamma Flip in -GEX; broad dealer selling supports short momentum.",
            }

        if regime in ("EXPANSION_BULLISH", "ACCELERATION_BULLISH"):
            return {
                "aligned": False,
                "verdict": "HEADWIND_WARNING",
                "reason": "Fighting +GEX dealer floor on broad market; short setups risk mean-reversion squeezes.",
            }

        return {
            "aligned": True,
            "verdict": "NEUTRAL",
            "reason": "Macro regime neutral for short.",
        }

    return {"aligned": True, "verdict": "NEUTRAL", "reason": "No directional alignment constraint applied."}


def generate_options_flow_ai_summary(ticker: str, flow_data: Dict[str, Any]) -> Dict[str, Any]:
    """Generate an incisive, institutional AI summary of options flow & whale tape (Unusual Whales style)."""
    sym = (ticker or "SPY").upper().strip()
    spot = float(flow_data.get("underlying_price") or 0.0)
    pc = float(flow_data.get("put_to_call") or 1.0)
    call_prem = float(flow_data.get("total_call_premium") or 0.0)
    put_prem = float(flow_data.get("total_put_premium") or 0.0)
    call_vol = int(flow_data.get("total_call_volume") or 0)
    put_vol = int(flow_data.get("total_put_volume") or 0)
    tot_prem = call_prem + put_prem
    put_pct = round((put_prem / tot_prem) * 100) if tot_prem > 0 else 50
    call_pct = 100 - put_pct

    anomalies = flow_data.get("anomalies") or []
    # Safe numerical sorting (prevents NoneType comparison errors)
    top_whales = sorted(anomalies, key=lambda x: float(x.get("premium") or 0.0), reverse=True)[:4]

    # GEX context resolved via unified priority
    try:
        from src.data.gex import fetch_gex
        gex = fetch_gex(sym)
        regime, flip, cw, pw, _ = _resolve_gex_profile(gex)
    except Exception:
        regime, flip, cw, pw = "UNKNOWN", None, None, None

    bullets = []

    # 1. Flow Bias & Sentiment
    if pc >= 1.25 or put_pct >= 60:
        bullets.append({
            "title": "Institutional Bias & Sentiment",
            "tag": "HEAVY BEARISH PUT FLOW",
            "tone": "red",
            "text": f"Aggressive put domination with a {pc:.2f} Put/Call volume ratio. Puts account for {put_pct}% of total traded premium (${put_prem/1e6:.1f}M Puts vs ${call_prem/1e6:.1f}M Calls on {put_vol:,} vs {call_vol:,} contracts)."
        })
    elif pc <= 0.80 or call_pct >= 60:
        bullets.append({
            "title": "Institutional Bias & Sentiment",
            "tag": "BULLISH CALL ACCUMULATION",
            "tone": "green",
            "text": f"Bullish call accumulation with a {pc:.2f} Put/Call volume ratio. Calls account for {call_pct}% of total traded premium (${call_prem/1e6:.1f}M Calls vs ${put_prem/1e6:.1f}M Puts on {call_vol:,} vs {put_vol:,} contracts)."
        })
    else:
        bullets.append({
            "title": "Institutional Bias & Sentiment",
            "tag": "BALANCED / TWO-WAY FLOW",
            "tone": "amber",
            "text": f"Balanced options flow with a {pc:.2f} Put/Call ratio. Premium split: {call_pct}% Calls (${call_prem/1e6:.1f}M) vs {put_pct}% Puts (${put_prem/1e6:.1f}M)."
        })

    # 2. Whale clusters
    if top_whales:
        whale_strs = []
        for w in top_whales:
            s_val = float(w.get("strike") or 0.0)
            p_val = float(w.get("premium") or 0.0)
            voi_val = float(w.get("vol_to_oi") or 1.0)
            cp = str(w.get("c_p") or w.get("type") or "").strip()
            side = str(w.get("side") or "Mid").strip()
            whale_strs.append(f"${s_val:.0f} {cp} (${p_val/1e6:.1f}M · {voi_val:.1f}x OI · {side})")

        ask_calls = sum(1 for w in top_whales if str(w.get("c_p") or w.get("type") or "").strip().lower() == "call" and str(w.get("side") or "") in ("Ask", "Above"))
        ask_puts = sum(1 for w in top_whales if str(w.get("c_p") or w.get("type") or "").strip().lower() == "put" and str(w.get("side") or "") in ("Ask", "Above"))
        if ask_calls > ask_puts:
            aggr_note = "lifting the Ask on Calls (aggressive upside buyer flow)"
        elif ask_puts > ask_calls:
            aggr_note = "lifting the Ask on Puts (aggressive downside put buying / institutional hedging)"
        elif ask_calls > 0:
            aggr_note = "active Ask-side execution across both Calls and Puts"
        else:
            aggr_note = "order flow trading primarily at Mid/Bid (passive execution)"
        bullets.append({
            "title": "Dominant Whale Clusters",
            "tag": f"{len(top_whales)} MAJOR WHALE BLOCKS",
            "tone": "orange",
            "text": f"Smart money heavily concentrated in: {', '.join(whale_strs)}. Major prints are {aggr_note}."
        })

    # 3. Dealer Gamma (GEX) Mechanics
    if flip is not None and flip > 0 and spot > 0:
        dist_pct = ((spot - flip) / flip) * 100
        above = dist_pct >= 0
        if regime == "SHORT_GAMMA":
            gex_mech = "In negative dealer gamma, market makers are mechanically forced to short underlying futures/shares as spot declines, creating downward volatility acceleration."
        else:
            gex_mech = "In positive dealer gamma, market makers dampen volatility by buying dips and selling into rallies."
        bullets.append({
            "title": "Dealer GEX & Volatility Regime",
            "tag": f"{regime} ({'ABOVE' if above else 'BELOW'} FLIP)",
            "tone": "purple" if regime == "SHORT_GAMMA" else "cyan",
            "text": f"Spot (${spot:.2f}) is trading {abs(dist_pct):.2f}% {'above' if above else 'below'} the ${flip:.2f} Gamma Flip in {regime}. {gex_mech}"
        })
    else:
        bullets.append({
            "title": "Dealer GEX & Volatility Regime",
            "tag": regime,
            "tone": "purple",
            "text": f"Dealer gamma posture is {regime}. Dealer delta-hedging aligns with current broad macro trajectory."
        })

    # 4. Actionable Playbook (All 4 Dealer x Flow Quadrants)
    lead_strike = float(top_whales[0].get("strike") or 0.0) if top_whales else 0.0
    strike_lead = f"${lead_strike:.0f}" if lead_strike > 0 else "underlying"

    if regime == "SHORT_GAMMA" and (pc >= 1.25 or put_pct >= 60):
        action_text = f"Downside momentum accelerator active. Watch largest put strike clusters ({strike_lead}) as downward magnets or breakdown triggers before any structural bounce."
    elif regime == "SHORT_GAMMA" and (pc <= 0.80 or call_pct >= 60):
        action_text = f"Upside short-covering squeeze active. Spot above Gamma Flip in -GEX forces dealer short-covering on rallies; watch call strikes ({strike_lead}) for momentum continuation."
    elif regime == "LONG_GAMMA" and (pc <= 0.80 or call_pct >= 60):
        action_text = f"Upside trend continuation favored. Dealer positive gamma cushions pullbacks; call sweeps ({strike_lead}) suggest target expansion toward major Call Walls."
    elif regime == "LONG_GAMMA" and (pc >= 1.25 or put_pct >= 60):
        action_text = f"Hedging flow into dealer support. Heavy put volume is absorbed by positive dealer gamma (+GEX); watch Put Walls for dip-buyer stabilization rather than runaway cascade."
    else:
        action_text = "Two-way range-bound conditions. Trade defensively between major Call/Put open interest walls; wait for a confirmed volume breakout through Gamma Flip."

    bullets.append({
        "title": "Tactical Intelligence & Key Levels",
        "tag": "ACTIONABLE PLAYBOOK",
        "tone": "cyan",
        "text": action_text
    })

    zero_dte = extract_0dte_action_setup(
        sym=sym,
        spot=spot,
        anomalies=anomalies,
        regime=regime,
        flip=flip,
        cw=cw,
        pw=pw,
        pc=pc,
        put_pct=put_pct,
    )

    return {
        "status": "ok",
        "ticker": sym,
        "provider": "Institutional Flow Engine (Unusual Whales Model)",
        "timestamp": datetime.now(timezone.utc).strftime("%I:%M:%S %p UTC"),
        "bullets": bullets,
        "zero_dte_setup": zero_dte,
    }


def extract_0dte_action_setup(
    sym: str,
    spot: float,
    anomalies: List[Dict[str, Any]],
    regime: str,
    flip: Optional[float],
    cw: Optional[float],
    pw: Optional[float],
    pc: float,
    put_pct: int,
) -> Dict[str, Any]:
    """
    Synthesize live options flow, GEX gamma inflection, and 0DTE whale sweeps
    into a concrete, actionable 0DTE decision card per gems/revanth-0dte.md.
    """
    call_pct = 100 - put_pct
    anoms = anomalies or []

    # 1. Gather near-dated contracts (0DTE priority, fallback to 1DTE)
    near_0d = [a for a in anoms if int(a.get("dte") or a.get("days_to_expiry") or 0) == 0]
    is_next_day = False
    if not near_0d:
        near_0d = [a for a in anoms if int(a.get("dte") or a.get("days_to_expiry") or 0) <= 1]
        is_next_day = bool(near_0d)

    expiry_label = "1DTE" if is_next_day else "0DTE"

    # 2. Determine directional thesis
    # Bearish signals: PC >= 1.15, put_pct >= 58%, or spot below Gamma Flip in SHORT_GAMMA
    is_bearish = (pc >= 1.15 or put_pct >= 58) or (regime == "SHORT_GAMMA" and flip and spot < flip)
    # Bullish signals: PC <= 0.85, call_pct >= 58%, or spot above Gamma Flip in SHORT_GAMMA
    is_bullish = (pc <= 0.85 or call_pct >= 58) or (regime == "SHORT_GAMMA" and flip and spot > flip)

    # Resolve conflicting signals: weight whale premium volume on Ask
    if is_bearish and is_bullish:
        if put_pct >= 55:
            is_bullish = False
        elif call_pct >= 55:
            is_bearish = False
        else:
            is_bearish = bool(flip and spot < flip)
            is_bullish = not is_bearish

    # Stand aside if pinned range or balanced without gamma edge
    if not is_bearish and not is_bullish:
        return {
            "verdict": "STAND_ASIDE",
            "verdict_label": "⛔ STAND ASIDE",
            "conviction": 4,
            "play": f"{sym} {expiry_label} — NO ENTRY (PINNED / BALANCED)",
            "side": "NEUTRAL",
            "expiry": expiry_label,
            "strike": round(spot, 0) if spot > 0 else 0,
            "entry": "--",
            "stop": "--",
            "target1": "--",
            "time_box": "Wait for volume expansion through Gamma Flip",
            "why": f"Market balanced (P/C {pc:.2f}, {put_pct}% Puts / {call_pct}% Calls). 0DTE theta decay crushes un-accelerated positions.",
            "kill_it_if": "Wait for spot to break Gamma Flip or clear major strike wall.",
        }

    # 3. Filter candidate strikes
    target_side = "PUT" if is_bearish else "CALL"
    candidates = []
    for a in near_0d:
        cp = str(a.get("c_p") or a.get("type") or "").upper().strip()
        if cp != target_side:
            continue
        s_val = float(a.get("strike") or 0.0)
        if spot > 0:
            if abs(s_val - spot) / spot > 0.035:
                continue
        candidates.append(a)

    def _score_candidate(c):
        side_mult = 2.0 if str(c.get("side") or "").lower() in ("ask", "above") else 1.0
        prem = float(c.get("premium") or 0.0)
        voi = float(c.get("vol_to_oi") or 1.0)
        return prem * side_mult * (voi ** 0.5)

    candidates.sort(key=_score_candidate, reverse=True)
    best = candidates[0] if candidates else None

    # Determine strike
    if best:
        chosen_strike = float(best.get("strike") or spot)
        chosen_price = float(best.get("price") or 2.50)
        chosen_prem_m = float(best.get("premium") or 0.0) / 1e6
        chosen_voi = float(best.get("vol_to_oi") or 1.0)
        chosen_side = str(best.get("side") or "Mid")
        whale_context = f"${chosen_prem_m:.1f}M swept on {chosen_side} ({chosen_voi:.1f}x OI)"
    else:
        chosen_strike = round(spot, 0) if spot > 0 else 0
        chosen_price = 2.00
        whale_context = f"ATM {target_side} strike"

    if is_bearish:
        verdict_label = "🔴 TAKE PUTS"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}P ATM"
        entry_str = f"${spot:.2f} (or pullback to ${spot + 0.40:.2f})" if spot > 0 else "Market / Retest"

        if flip and flip > spot and (flip - spot) / spot <= 0.015:
            stop_str = f"${flip:.2f} (Gamma Flip reclaim)"
        else:
            stop_str = f"${spot + max(1.5, spot * 0.004):.2f} (5m close invalidation)" if spot > 0 else "--"

        if pw and pw < spot and (spot - pw) / spot <= 0.03:
            t1_str = f"${pw:.2f} (Put Wall)"
        else:
            t1_str = f"${spot - max(2.5, spot * 0.006):.2f} (Liquidity Expansion)" if spot > 0 else "--"

        why_text = f"Dealers in {regime} mechanically shorting into downward drift; smart money concentrated in {whale_context}."
        kill_text = f"Spot 5m candle closes back above {flip if flip else 'entry resistance'} on volume."
        conviction = 8 if (best and str(best.get("side") or "").lower() in ("ask", "above")) else 7

    else:
        verdict_label = "🟢 TAKE CALLS"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}C ATM"
        entry_str = f"${spot:.2f} (or pullback to ${spot - 0.40:.2f})" if spot > 0 else "Market / Retest"

        if flip and flip < spot and (spot - flip) / spot <= 0.015:
            stop_str = f"${flip:.2f} (Gamma Flip breakdown)"
        else:
            stop_str = f"${spot - max(1.5, spot * 0.004):.2f} (5m close invalidation)" if spot > 0 else "--"

        if cw and cw > spot and (cw - spot) / spot <= 0.03:
            t1_str = f"${cw:.2f} (Call Wall)"
        else:
            t1_str = f"${spot + max(2.5, spot * 0.006):.2f} (Upside Expansion)" if spot > 0 else "--"

        why_text = f"Dealers in {regime} forced to cover on upside expansion; smart money concentrated in {whale_context}."
        kill_text = f"Spot 5m candle closes back below {flip if flip else 'entry support'} on volume."
        conviction = 8 if (best and str(best.get("side") or "").lower() in ("ask", "above")) else 7

    return {
        "verdict": "TAKE_PUTS" if is_bearish else "TAKE_CALLS",
        "verdict_label": verdict_label,
        "conviction": conviction,
        "play": play_name,
        "side": target_side,
        "expiry": expiry_label,
        "strike": chosen_strike,
        "contract_price": chosen_price,
        "entry": entry_str,
        "stop": stop_str,
        "target1": t1_str,
        "time_box": "Flat before 3:45 PM ET EOD",
        "why": why_text,
        "kill_it_if": kill_text,
    }


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Dedicated Big 4 ETF Macro Flow & GEX Scanner (SPY, QQQ, IWM, SMH)")
    parser.add_argument("--once", action="store_true", help="Execute a single scan and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuous dedicated monitoring loop")
    parser.add_argument("--interval", type=int, default=60, help="Loop interval in seconds (default: 60s)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    if args.loop:
        logger.info(f"Starting Dedicated Big 4 ETF Scanner loop (interval: {args.interval}s)...")
        try:
            while True:
                mat = poll_cycle()
                print("\n" + "=" * 70)
                print(get_etf_regime_summary(mat))
                print("=" * 70)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("Dedicated ETF Scanner stopped by user.")
    else:
        mat = poll_cycle()
        print("\n" + get_etf_regime_summary(mat) + "\n")


if __name__ == "__main__":
    main()


