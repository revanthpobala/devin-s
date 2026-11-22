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

# Three-speed cache TTLs (seconds): fast 15s quotes/regime, 60s options flow, 120s GEX chains
FLOW_CACHE_TTL_SEC: float = 15.0
OPTIONS_FLOW_TTL_SEC: float = 60.0
GEX_CACHE_TTL_SEC: float = 120.0

# Cross-process disk cache path
DISK_CACHE_PATH: Path = config.BASE_DIR / "data" / "cache" / "etf_flow_matrix.json"

# Thread safety: _LOCK guards fast in-memory state; _POLL_LOCK serializes network refresh cycles
_LOCK = threading.Lock()
_POLL_LOCK = threading.Lock()
_CACHED_MATRIX: Optional[Dict[str, Any]] = None
_LAST_FLOW_POLL: float = 0.0
_LAST_GEX_POLL: float = 0.0
_LAST_OPTIONS_POLL: float = 0.0
_GEX_STORE: Dict[str, Any] = {}
_OPTIONS_FLOW_STORE: Dict[str, Any] = {}


def _load_disk_cache(max_age: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Attempt loading matrix from disk cache for cross-process synchronization.

    max_age overrides the freshness window -- callers serving a provider outage may accept a
    stale-but-real matrix (with its own timestamp) instead of blanking the desk."""
    try:
        if DISK_CACHE_PATH.exists():
            mtime = DISK_CACHE_PATH.stat().st_mtime
            if (time.time() - mtime) < (max_age if max_age is not None else FLOW_CACHE_TTL_SEC):
                with open(DISK_CACHE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data and isinstance(data, dict) and data.get("etfs"):
                        # Upgrade legacy or incomplete cached schemas to current descriptive config
                        if (
                            not data.get("descriptive_only")
                            or not data.get("strategy_guidance")
                            or not data.get("regime_config")
                        ):
                            regime_code = data.get("master_regime", "UNKNOWN")
                            regime_meta = get_regime_config(regime_code)
                            data["descriptive_only"] = True
                            data["measured_verdict"] = regime_meta["measured_verdict"]
                            data["master_regime_name"] = regime_meta["display_name"]
                            data["master_regime_short"] = regime_meta["short_title"]
                            data["regime_config"] = regime_meta
                            data["strategy_guidance"] = {
                                "descriptive_only": True,
                                "condor_verdict": regime_meta["condor_verdict"],
                                "condor_badge": regime_meta["condor_badge"],
                                "prohibited": regime_meta["prohibited_strategies"],
                                "prohibited_why": regime_meta["prohibited_reason"],
                                "favored": regime_meta["favored_strategies"],
                                "tactical_rule": regime_meta["tactical_rule"],
                                "volatility_score": regime_meta["volatility_score"],
                                "volatility_label": regime_meta["volatility_label"],
                            }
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


def _first_num(*vals: Any) -> Optional[float]:
    for v in vals:
        if v is not None:
            return float(v)
    return None


def _resolve_gex_profile(
    gex_obj: Optional[Dict[str, Any]],
    prefer_intraday: bool = False,
) -> Tuple[str, Optional[float], Optional[float], Optional[float], int]:
    """Deterministically resolve (regime, gamma_flip, call_wall, put_wall, net_gex) from a GEX payload.
    Default prioritizes swing (macro 45 DTE baseline); prefer_intraday=True prioritizes 0-1 DTE intraday walls/flip.
    """
    if not gex_obj or not isinstance(gex_obj, dict):
        return "UNKNOWN", None, None, None, 0

    swing = gex_obj.get("swing") or {}
    intra = gex_obj.get("intraday") or {}
    if prefer_intraday:
        primary = intra if intra.get("regime") else swing
        secondary = swing if primary is intra else intra
    else:
        primary = swing if swing.get("regime") else intra
        secondary = intra if primary is swing else swing
    regime = primary.get("regime") or "UNKNOWN"

    # Never splice a fallback flip onto an opposite gamma regime
    flip = primary.get("gamma_flip")
    if flip is None and secondary.get("regime") == regime:
        flip = secondary.get("gamma_flip")

    # Never splice 45-DTE swing walls into an active 0-1 DTE intraday profile (or across opposite regimes).
    sec_walls = {} if (prefer_intraday and primary is intra) else (secondary if secondary.get("regime") == regime else {})
    cw_val = _first_num(
        primary.get("call_wall"), primary.get("call_gex_wall"),
        sec_walls.get("call_wall"), sec_walls.get("call_gex_wall"),
    )
    pw_val = _first_num(
        primary.get("put_wall"), primary.get("put_gex_wall"),
        sec_walls.get("put_wall"), sec_walls.get("put_gex_wall"),
    )
    raw_net = _first_num(primary.get("net_gex_usd_per_1pct"), sec_walls.get("net_gex_usd_per_1pct"))
    net_gex = int(raw_net) if raw_net is not None else 0
    flip_val = float(flip) if flip is not None else None

    return regime, flip_val, cw_val, pw_val, net_gex


def _classify_master_regime(
    spy_gex: Optional[Dict[str, Any]],
    qqq_gex: Optional[Dict[str, Any]],
    semi_lead: float,
    breadth_lead: float,
    spy_spot: float,
    qqq_spot: float,
    spy_chg: Optional[float] = None,
    qqq_chg: Optional[float] = None,
) -> Tuple[str, str]:
    """Classify descriptive master market regime from GEX profiles, tape, and intermarket spreads."""
    spy_regime, spy_flip, spy_cw, spy_pw, _ = _resolve_gex_profile(spy_gex)
    qqq_regime, qqq_flip, _, _, _ = _resolve_gex_profile(qqq_gex)

    eff_spy_spot = spy_spot if spy_spot > 0 else float((spy_gex or {}).get("spot") or 0.0)
    eff_qqq_spot = qqq_spot if qqq_spot > 0 else float((qqq_gex or {}).get("spot") or 0.0)

    def _above_flip(regime: str, flip: Optional[float], spot: float) -> Optional[bool]:
        if regime == "UNKNOWN":
            return None
        if flip is not None:
            return (spot >= flip) if spot > 0 else None
        return regime == "LONG_GAMMA"

    spy_above = _above_flip(spy_regime, spy_flip, eff_spy_spot)
    qqq_above = _above_flip(qqq_regime, qqq_flip, eff_qqq_spot)

    if spy_above is None and qqq_above is None:
        return (
            "UNKNOWN",
            "Dealer GEX chain unavailable; macro gamma posture unclassified (descriptive only).",
        )

    # 1. Bearish acceleration: bound per-index (same index must be below flip in -GEX AND selling off)
    spy_short_below = spy_above is False and spy_regime == "SHORT_GAMMA"
    qqq_short_below = qqq_above is False and qqq_regime == "SHORT_GAMMA"
    spy_short_selling = spy_short_below and (spy_chg is None or spy_chg <= -0.25)
    qqq_short_selling = qqq_short_below and (qqq_chg is None or qqq_chg <= -0.35)
    if spy_short_selling or qqq_short_selling:
        return (
            "EXPANSION_BEARISH",
            "Downside volatility risk (descriptive, unmeasured): SPY/QQQ below assumed Gamma Flip in -GEX with negative tape.",
        )

    # 2. Defensive posture: below flip without active selloff (put-heavy ETF OI on flat/green tape, or +GEX flip test)
    if spy_above is False or qqq_above is False:
        if spy_short_below or qqq_short_below:
            return (
                "DEFENSIVE_PULLBACK",
                "Put-skewed -GEX book below assumed Gamma Flip, but index tape is holding flat/positive (descriptive, unmeasured).",
            )
        return (
            "DEFENSIVE_PULLBACK",
            "Defensive posture: major index below assumed Gamma Flip in +GEX; watching support vs breakdown (descriptive, unmeasured).",
        )

    # 3. Breadth divergence: indices above flip, but small caps or semis lagging significantly
    if semi_lead < -0.60 or breadth_lead < -0.80:
        return (
            "BREADTH_DIVERGENCE",
            "Divergent breadth: mega-cap indices above flip, but SMH or IWM lagging significantly (breakout failure risk).",
        )

    # 4. Above flip in -GEX: upside short-gamma squeeze
    if spy_regime == "SHORT_GAMMA" or qqq_regime == "SHORT_GAMMA":
        return (
            "ACCELERATION_BULLISH",
            "High-momentum upside: indices above assumed Gamma Flip in -GEX (descriptive, unmeasured).",
        )

    # 5. Above flip in +GEX: muted range inside walls -> PINNED_RANGE; directional trend -> EXPANSION_BULLISH
    in_spy_box = spy_pw is None or spy_cw is None or eff_spy_spot <= 0 or (spy_pw <= eff_spy_spot <= spy_cw)
    tape_muted = (
        (spy_chg is not None or qqq_chg is not None)
        and (spy_chg is None or abs(spy_chg) < 0.35)
        and (qqq_chg is None or abs(qqq_chg) < 0.45)
        and semi_lead <= 0.25
    )
    if in_spy_box and tape_muted:
        return (
            "PINNED_RANGE",
            "Range-bound +GEX posture: muted index velocity between Call/Put GEX walls (descriptive, unmeasured).",
        )

    return (
        "EXPANSION_BULLISH",
        "Bullish trend support: SPY & QQQ above assumed Gamma Flip in +GEX with supportive participation (descriptive, unmeasured).",
    )


# =========================================================================
# MASTER REGIME CONFIG (DESCRIPTIVE ONLY — UNMEASURED DEALER-SIGN HEURISTIC)
# =========================================================================
MASTER_REGIME_CONFIG: Dict[str, Dict[str, Any]] = {
    "EXPANSION_BEARISH": {
        "display_name": "Downside Volatility Expansion",
        "short_title": "Downside Expansion (-GEX)",
        "icon": "🔴",
        "tone": "red",
        "gamma_status": "NEGATIVE_GAMMA",
        "gamma_label": "Assumed -GEX + Negative Tape (Unmeasured)",
        "volatility_mode": "EXPANSION",
        "volatility_label": "Elevated Downside Volatility (Descriptive)",
        "volatility_score": 90,
        "condor_verdict": "UNFAVORABLE",
        "condor_badge": "SHORT-GAMMA HEADWIND (UNMEASURED)",
        "prohibited_strategies": [
            "Tight Iron Condors",
            "Short Strangles",
        ],
        "prohibited_reason": (
            "Under the SpotGamma sign assumption, negative net gamma can amplify directional moves and expand IV against short-vega wings. Descriptive context only — never a trade gate."
        ),
        "favored_strategies": [
            "Defined-Risk Put Spreads",
            "Cash / Wait for Structural Floor",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): prioritize individual setup R:R and hard stops over macro GEX.",
    },
    "EXPANSION_BULLISH": {
        "display_name": "Bullish Trend Support",
        "short_title": "Bullish Trend (+GEX)",
        "icon": "🟢",
        "tone": "green",
        "gamma_status": "POSITIVE_GAMMA",
        "gamma_label": "Assumed +GEX Active (Unmeasured)",
        "volatility_mode": "TRENDING_PROTECTED",
        "volatility_label": "Constructive Trend (+GEX Assumed)",
        "volatility_score": 35,
        "condor_verdict": "SELECTIVE",
        "condor_badge": "SELECTIVE (BULLISH BIAS · UNMEASURED)",
        "prohibited_strategies": [
            "Naked Short Calls",
        ],
        "prohibited_reason": (
            "Under assumed positive dealer gamma, dips tend to be absorbed while upside grind pressures tight short call strikes. Descriptive context only."
        ),
        "favored_strategies": [
            "Bull Call Spreads",
            "Long Equities on Pullbacks",
            "Wide Credit Put Spreads",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): evaluate setups on individual Data Window levels and R:R.",
    },
    "ACCELERATION_BULLISH": {
        "display_name": "Upside Volatility Squeeze",
        "short_title": "Upside Squeeze (-GEX)",
        "icon": "🚀",
        "tone": "cyan",
        "gamma_status": "NEGATIVE_GAMMA",
        "gamma_label": "Assumed -GEX Above Flip (Unmeasured)",
        "volatility_mode": "EXPANSION",
        "volatility_label": "Upside Expansion (-GEX Assumed)",
        "volatility_score": 85,
        "condor_verdict": "UNFAVORABLE",
        "condor_badge": "CALL-WING HEADWIND (UNMEASURED)",
        "prohibited_strategies": [
            "Tight Iron Condors",
            "Tight Credit Call Spreads",
        ],
        "prohibited_reason": (
            "Spot above flip in assumed negative gamma can expand upside velocity through short call strikes. Descriptive context only."
        ),
        "favored_strategies": [
            "Defined-Risk Call Debit Spreads",
            "Trailing Equity Stops",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): avoid capping upside tightly into momentum.",
    },
    "DEFENSIVE_PULLBACK": {
        "display_name": "Defensive Flip / Skew Watch",
        "short_title": "Defensive Watch",
        "icon": "🛡️",
        "tone": "amber",
        "gamma_status": "TRANSITIONAL",
        "gamma_label": "Below Assumed Flip / Tape Holding (Unmeasured)",
        "volatility_mode": "DEFENSIVE",
        "volatility_label": "Put-Skewed OI or Flip Test (Descriptive)",
        "volatility_score": 55,
        "condor_verdict": "HIGH_RISK",
        "condor_badge": "INFLECTION WATCH (UNMEASURED)",
        "prohibited_strategies": [
            "Tight Neutral Short Vol",
        ],
        "prohibited_reason": (
            "Index is below assumed Gamma Flip (common on put-hedged ETFs even in flat/green tape) or testing +GEX support. Descriptive context only."
        ),
        "favored_strategies": [
            "Defined-Risk Spreads",
            "Individual Floor / Reversal Setups",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): ETF put skew often keeps net GEX negative without a selloff; rely on price levels.",
    },
    "BREADTH_DIVERGENCE": {
        "display_name": "Divergent Breadth Watch",
        "short_title": "Breadth Divergence",
        "icon": "⚠️",
        "tone": "amber",
        "gamma_status": "DIVERGENT",
        "gamma_label": "SMH or IWM Lagging (Descriptive)",
        "volatility_mode": "TRAP_RISK",
        "volatility_label": "Narrow Breadth (SMH / IWM Lagging)",
        "volatility_score": 70,
        "condor_verdict": "HIGH_RISK",
        "condor_badge": "NARROW BREADTH (UNMEASURED)",
        "prohibited_strategies": [
            "Extended Breakout Chasing",
        ],
        "prohibited_reason": (
            "SMH or IWM is lagging QQQ/SPY intraday, signaling narrow participation. Descriptive context only."
        ),
        "favored_strategies": [
            "Selective Individual Setups",
            "Defined-Risk Structures",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): demand clean R:R at market rather than chasing extended breakouts.",
    },
    "PINNED_RANGE": {
        "display_name": "Range-Bound / Mean-Reverting",
        "short_title": "Pinned Range (+GEX)",
        "icon": "🎯",
        "tone": "blue",
        "gamma_status": "POSITIVE_GAMMA",
        "gamma_label": "Assumed +GEX Between Walls (Unmeasured)",
        "volatility_mode": "RANGE_BOUND",
        "volatility_label": "Low Velocity Inside GEX Box (Descriptive)",
        "volatility_score": 20,
        "condor_verdict": "FAVORED",
        "condor_badge": "FAVORABLE FOR DEFINED-RISK THETA (UNMEASURED)",
        "prohibited_strategies": [
            "Short-Dated OTM Breakout Lottery Calls/Puts",
        ],
        "prohibited_reason": (
            "Muted index velocity inside Call/Put walls under assumed +GEX exposes short-dated OTM debit options to theta decay. Descriptive context only."
        ),
        "favored_strategies": [
            "Iron Condors (Defined Risk Outside Walls)",
            "Credit Spreads",
            "Calendar Spreads",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): keep defined-risk short strikes outside Call and Put walls.",
    },
}


def get_regime_config(regime_code: str) -> Dict[str, Any]:
    """Retrieve structured UI metadata for a regime code (descriptive only)."""
    from src.data.gex import MEASURED_VERDICT

    if regime_code in MASTER_REGIME_CONFIG:
        out = dict(MASTER_REGIME_CONFIG[regime_code])
        out["descriptive_only"] = True
        out["measured_verdict"] = MEASURED_VERDICT
        return out
    clean = (regime_code or "UNKNOWN").replace("_", " ").title()
    return {
        "display_name": clean,
        "short_title": clean,
        "icon": "🌊",
        "tone": "muted",
        "gamma_status": "UNKNOWN",
        "gamma_label": "GEX Chain Unavailable (Unmeasured)",
        "volatility_mode": "NEUTRAL",
        "volatility_label": "Unclassified (No GEX Data)",
        "volatility_score": 50,
        "condor_verdict": "NEUTRAL",
        "condor_badge": "UNCLASSIFIED (NO GEX DATA)",
        "prohibited_strategies": [],
        "prohibited_reason": "Dealer GEX chain unavailable; no macro regime inferred.",
        "favored_strategies": ["Evaluate individual ticker merit"],
        "tactical_rule": "Proceed strictly from setup-specific Data Window levels.",
        "descriptive_only": True,
        "measured_verdict": MEASURED_VERDICT,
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


def _chg_if_valid(q: Dict[str, Any]) -> Optional[float]:
    if not q or q.get("source") == "UNAVAILABLE" or q.get("change_pct_1d") is None:
        return None
    return float(q["change_pct_1d"])


def poll_cycle(force_flow: bool = False, force_gex: bool = False) -> Dict[str, Any]:
    """Execute a single evaluation cycle across the Big 4 ETFs without holding _LOCK across network I/O."""
    global _CACHED_MATRIX, _LAST_FLOW_POLL, _LAST_GEX_POLL, _LAST_OPTIONS_POLL, _GEX_STORE, _OPTIONS_FLOW_STORE

    with _POLL_LOCK:
        t0 = time.time()
        with _LOCK:
            if not force_flow and not force_gex and _CACHED_MATRIX is not None:
                if (t0 - _LAST_FLOW_POLL) < FLOW_CACHE_TTL_SEC:
                    return _CACHED_MATRIX
            need_flow = force_flow or (_CACHED_MATRIX is None) or (t0 - _LAST_FLOW_POLL >= FLOW_CACHE_TTL_SEC)
            need_gex = force_gex or (not _GEX_STORE) or (t0 - _LAST_GEX_POLL >= GEX_CACHE_TTL_SEC)
            need_options = force_flow or (not _OPTIONS_FLOW_STORE) or (t0 - _LAST_OPTIONS_POLL >= OPTIONS_FLOW_TTL_SEC)
            prev_gex = dict(_GEX_STORE)
            prev_opt = dict(_OPTIONS_FLOW_STORE)
            prev_etfs = dict((_CACHED_MATRIX or {}).get("etfs") or {})
            last_gex_ts = _LAST_GEX_POLL
            last_opt_ts = _LAST_OPTIONS_POLL
            last_flow_ts = _LAST_FLOW_POLL

        # Run needed network fetches concurrently outside _LOCK
        futs: Dict[str, concurrent.futures.Future] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            if need_gex:
                futs["gex"] = ex.submit(fetch_etf_gex_batch, force_gex)
            if need_options:
                futs["opt"] = ex.submit(fetch_etf_options_flow, force_flow)
            if need_flow:
                futs["quotes"] = ex.submit(fetch_etf_quotes)

        done_ts = time.time()

        if need_gex:
            fresh_gex = futs["gex"].result() or {}
            can_keep_prev = (not force_gex) and ((done_ts - last_gex_ts) < 2 * GEX_CACHE_TTL_SEC)
            merged_gex = {
                sym: (fresh_gex.get(sym) if fresh_gex.get(sym) is not None else (prev_gex.get(sym) if can_keep_prev else None))
                for sym in ETF_SYMBOLS
            }
            has_any_gex = any(v is not None for v in fresh_gex.values())
        else:
            merged_gex = prev_gex
            has_any_gex = False

        if need_options:
            fresh_opt = futs["opt"].result() or {}
            can_keep_opt = (not force_flow) and ((done_ts - last_opt_ts) < 2 * OPTIONS_FLOW_TTL_SEC)
            merged_opt = {
                sym: (fresh_opt.get(sym) if fresh_opt.get(sym) is not None else (prev_opt.get(sym) if can_keep_opt else None))
                for sym in ETF_SYMBOLS
            }
            has_any_opt = any(v is not None for v in fresh_opt.values())
        else:
            merged_opt = prev_opt
            has_any_opt = False

        if need_flow:
            fresh_quotes = futs["quotes"].result() or {}
            can_keep_q = (not force_flow) and ((done_ts - last_flow_ts) < 2 * FLOW_CACHE_TTL_SEC)
            quotes: Dict[str, Any] = {}
            for sym in ETF_SYMBOLS:
                fq = fresh_quotes.get(sym) or {}
                if float(fq.get("spot") or 0.0) > 0 or not can_keep_q or float((prev_etfs.get(sym) or {}).get("spot") or 0.0) <= 0:
                    quotes[sym] = fq
                else:
                    quotes[sym] = prev_etfs[sym]
            has_any_quote = any(float((fresh_quotes.get(s) or {}).get("spot") or 0.0) > 0 for s in ETF_SYMBOLS)
        else:
            quotes = prev_etfs
            has_any_quote = False

        # Compute intermarket spreads only from valid quotes (never subtract 0.0% when a leg is UNAVAILABLE)
        smh_chg = _chg_if_valid(quotes.get("SMH", {}))
        qqq_chg = _chg_if_valid(quotes.get("QQQ", {}))
        iwm_chg = _chg_if_valid(quotes.get("IWM", {}))
        spy_chg = _chg_if_valid(quotes.get("SPY", {}))

        semi_lead = round(smh_chg - qqq_chg, 2) if (smh_chg is not None and qqq_chg is not None) else 0.0
        breadth_lead = round(iwm_chg - spy_chg, 2) if (iwm_chg is not None and spy_chg is not None) else 0.0

        spy_spot = float(quotes.get("SPY", {}).get("spot") or 0.0)
        qqq_spot = float(quotes.get("QQQ", {}).get("spot") or 0.0)

        regime_code, regime_text = _classify_master_regime(
            spy_gex=merged_gex.get("SPY"),
            qqq_gex=merged_gex.get("QQQ"),
            semi_lead=semi_lead,
            breadth_lead=breadth_lead,
            spy_spot=spy_spot,
            qqq_spot=qqq_spot,
            spy_chg=spy_chg,
            qqq_chg=qqq_chg,
        )

        etf_records = {}
        for sym in ETF_SYMBOLS:
            q = quotes.get(sym, {})
            g = merged_gex.get(sym)
            opt = (merged_opt or {}).get(sym) or {}
            regime_s, flip_s, cw_s, pw_s, net_gex_s = _resolve_gex_profile(g)
            i_reg, i_flip, i_cw, i_pw, i_net = _resolve_gex_profile(g, prefer_intraday=True)

            quote_pressure = q.get("quote_pressure") or q.get("flow_pressure", "NEUTRAL")
            # True flow pressure from options sentiment (fallback to quote order book)
            opt_sent = opt.get("sentiment")
            if opt_sent == "Bullish":
                pressure_val = "BUY_PRESSURE"
            elif opt_sent == "Bearish":
                pressure_val = "SELL_PRESSURE"
            else:
                pressure_val = quote_pressure

            spot_val = float(q.get("spot") or (g or {}).get("spot") or 0.0)
            etf_records[sym] = {
                "symbol": sym,
                "spot": spot_val,
                "change_pct_1d": float(q.get("change_pct_1d") or 0.0),
                "bid": float(q.get("bid") or 0.0),
                "ask": float(q.get("ask") or 0.0),
                "spread": float(q.get("spread") or 0.0),
                "volume": int(q.get("volume") or 0),
                "quote_pressure": quote_pressure,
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
                "intraday_gex": {
                    "regime": i_reg,
                    "net_gex_usd_per_1pct": i_net,
                    "gamma_flip": i_flip,
                    "call_wall": i_cw,
                    "put_wall": i_pw,
                },
            }

        # Index trade structure (VWAP / OR / PDH-PDL / EM guard / timing gates / swing rules).
        # 30s structural cache inside; trigger dispatch is deduped per (symbol, rule, side, day).
        try:
            from src.logic.index_trade_engine import dispatch_signals, get_index_setup, prefetch_ivr_batch

            prefetch_ivr_batch()

            equity = dry_powder_total = vix_price = None
            try:
                from src.tracking.schwab_portfolio_manager import get_portfolio_positions, get_portfolio_summary
                from src.ui.services.deploy_planner import dry_powder
                from src.ui.services.opportunity_service import get_market_regime

                summary = get_portfolio_summary() or {}
                positions = get_portfolio_positions() or []
                equity = float(summary.get("total_liquidation_value") or 0.0) or None
                dry_powder_total = dry_powder(summary, positions).get("total")
                vix_price = ((get_market_regime() or {}).get("vix") or {}).get("price")
            except Exception as e_dp:
                logger.debug(f"deploy plan context unavailable: {e_dp}")

            def _index_setup(sym: str):
                rec = etf_records.get(sym) or {}
                s = float(rec.get("spot") or 0.0)
                if s <= 0:
                    return sym, None
                setup = get_index_setup(sym, spot=s, gex=rec.get("intraday_gex") or rec.get("gex"),
                                        vix=vix_price, equity=equity, dry_powder=dry_powder_total)
                if setup:
                    dispatch_signals(sym, setup)
                return sym, setup

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(ETF_SYMBOLS)) as ex:
                for sym, setup in ex.map(_index_setup, ETF_SYMBOLS):
                    if setup:
                        etf_records[sym]["index_setup"] = setup
        except Exception as e_is:
            logger.debug(f"index setup attach failed: {e_is}")

        regime_meta = get_regime_config(regime_code)

        matrix = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "descriptive_only": True,
            "measured_verdict": regime_meta["measured_verdict"],
            "master_regime": regime_code,
            "master_regime_name": regime_meta["display_name"],
            "master_regime_short": regime_meta["short_title"],
            "master_summary": regime_text,
            "regime_config": regime_meta,
            "strategy_guidance": {
                "descriptive_only": True,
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
        any_live_spot = any(r["spot"] > 0 for r in etf_records.values())
        prev_matrix = _CACHED_MATRIX
        prev_live = bool(prev_matrix) and any(
            float(((prev_matrix.get("etfs") or {}).get(s) or {}).get("spot") or 0) > 0 for s in ETF_SYMBOLS
        )
        if not any_live_spot and prev_live:
            # Provider outage (Schwab cooldown / fallback chain down): keep serving the last good
            # matrix and retry on the next tick instead of blanking the desk with zeros.
            logger.warning("ETF flow providers unavailable; serving last good matrix")
            return prev_matrix
        with _LOCK:
            _GEX_STORE = merged_gex
            _OPTIONS_FLOW_STORE = merged_opt
            if need_gex and (has_any_gex or force_gex):
                _LAST_GEX_POLL = done_ts
            if need_options and (has_any_opt or force_flow):
                _LAST_OPTIONS_POLL = done_ts
            if need_flow and (has_any_quote or force_flow or _CACHED_MATRIX is None):
                _LAST_FLOW_POLL = done_ts
            _CACHED_MATRIX = matrix
        if any_live_spot:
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
                try:
                    _LAST_FLOW_POLL = DISK_CACHE_PATH.stat().st_mtime
                except OSError:
                    _LAST_FLOW_POLL = time.time()
            return disk_data

    return poll_cycle(force_flow=force_refresh, force_gex=force_refresh)


def get_etf_matrix_with_fallback(force_refresh: bool = False, stale_ok_sec: float = 900.0) -> Dict[str, Any]:
    """Matrix accessor that never blanks the desk: if every provider is down, serve the last
    good matrix from disk (up to stale_ok_sec old) rather than a zeroed payload."""
    mat = get_etf_matrix(force_refresh=force_refresh)
    if any(float((r or {}).get("spot") or 0) > 0 for r in (mat.get("etfs") or {}).values()):
        return mat
    stale = _load_disk_cache(max_age=stale_ok_sec)
    if stale and any(float((r or {}).get("spot") or 0) > 0 for r in (stale.get("etfs") or {}).values()):
        stale["stale"] = True
        return stale
    return mat


def get_etf_regime_summary(matrix: Optional[Dict[str, Any]] = None) -> str:
    """Format a descriptive macro ETF & GEX context block for research prompts (unmeasured; never a gate)."""
    from src.data.gex import MEASURED_VERDICT

    mat = matrix or get_etf_matrix()
    etfs = mat.get("etfs", {})
    raw_regime = mat.get("master_regime", "UNKNOWN")
    meta = get_regime_config(raw_regime)
    regime_name = mat.get("master_regime_name") or meta.get("display_name", "")

    lines = [
        "--- MACRO ETF REGIME & DEALER GAMMA FLOW (SPY / QQQ / IWM / SMH — descriptive only) ---",
        f"Master Regime: {raw_regime} ({regime_name}) — {mat.get('master_summary', '')}",
        f"Intermarket Spreads: SMH vs QQQ = {mat.get('semi_lead_spread', 0.0):+.2f}% | IWM vs SPY = {mat.get('breadth_lead_spread', 0.0):+.2f}%",
        f"Note: {MEASURED_VERDICT}",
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

        # Index trade structure (index_trade_engine): real levels + gated plans.
        idx = e.get("index_setup") or {}
        if idx:
            def _f(v):
                return f"${float(v):.2f}" if v is not None else "n/a"
            gate = idx.get("timing_gate") or {}
            ip = idx.get("intraday_plan") or {}
            sp = idx.get("swing_plan") or {}
            em = idx.get("em") or {}
            em_str = f" | EM ±${em['dollar']:.2f}" if em.get("priced") else ""
            em_used = f" ({ip.get('em_used_pct'):.0f}% used)" if ip.get("em_used_pct") is not None else ""
            bias_str = f" | GEX bias: {ip['gex_bias']}" if ip.get("gex_bias") and ip["gex_bias"] != "UNKNOWN" else ""
            lines.append(
                f"   Index Struct: VWAP {_f(idx.get('vwap'))} | OR {_f(idx.get('or_low'))}-{_f(idx.get('or_high'))}"
                f" | PD {_f(idx.get('pdl'))}/{_f(idx.get('pdh'))} | RVOL {idx.get('rvol') or 'n/a'}x{em_str}{em_used}{bias_str}"
                f" | Gate: {gate.get('label', 'n/a')}"
            )
            stx = idx.get("structure") or {}
            if stx.get("state"):
                lines.append(
                    f"   Structure: {stx['state']} | close {_f(stx.get('close'))} vs prior low {_f(stx.get('prior_low'))}"
                    f" ({stx.get('pct_vs_prior_low')}%), 20d low {_f(stx.get('low_20'))}"
                    f" ({stx.get('pct_vs_20d_low')}%), 200SMA ({stx.get('pct_vs_200sma')}%)"
                    f" | {stx.get('read', '')}"
                )
            ip_line = f"   Intraday (0-2DTE): {ip.get('state', 'n/a')}"
            if ip.get("state") == "TRIGGERED":
                ip_line += (f" {ip.get('side')} E {_f(ip.get('entry'))} S {_f(ip.get('stop'))}"
                            f" T1 {_f(ip.get('target_1'))} R:R {ip.get('rr')}")
            elif ip.get("retest_entry"):
                ip_line += (f" {ip.get('side') or ''} retest {_f(ip.get('retest_entry'))}"
                            f" S {_f(ip.get('stop'))} T1 {_f(ip.get('target_1'))} R:R {ip.get('rr')}")
            elif ip.get("armed_entry"):
                ip_line += (f" armed {ip.get('armed_side')} {_f(ip.get('armed_entry'))}"
                            f" S {_f(ip.get('stop'))} T1 {_f(ip.get('target_1'))} R:R {ip.get('rr')}")
            ip_line += f" [{ip.get('verdict', 'UNMEASURED')}] {ip.get('why', '')}"
            sw_line = f"   Swing (14-45DTE): {sp.get('state', 'n/a')}"
            if sp.get("state") == "TRIGGERED":
                sw_line += (f" {sp.get('rule')} {sp.get('side')} E {_f(sp.get('entry'))} S {_f(sp.get('stop'))}"
                            f" T1 {_f(sp.get('target_1'))} R:R {sp.get('rr')}")
            sw_line += f" [{sp.get('verdict', 'UNMEASURED')}] {sp.get('why', '')}"
            lines.append(ip_line)
            lines.append(sw_line)

    return "\n".join(lines)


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


def _zero_dte_stand_aside(sym: str, spot: float, expiry: str, why: str,
                          conviction: int = 3, **extra: Any) -> Dict[str, Any]:
    """A flow observation is not a trade. Return no ticket when quality checks fail."""
    code = extra.pop("reason_code", "QUALITY_GATE")
    return {
        "verdict": "STAND_ASIDE", "verdict_label": f"STAND ASIDE ({code})",
        "reason_code": code, "conviction": conviction, "measured": False,
        "play": f"{sym} {expiry} — NO QUALITY CONTRACT", "side": "NEUTRAL", "expiry": expiry,
        "strike": round(spot, 0) if spot > 0 else 0, "contract_price": None,
        "entry": "--", "stop": "--", "target1": "--",
        "time_box": "Wait for a priced ATM contract with >= 1.5R payoff",
        "why": why, "kill_it_if": "Trade only from validated price levels.", **extra,
    }


def _zero_dte_quality(a: Dict[str, Any], side: str, spot: float,
                      stop: float, target: float) -> Tuple[bool, str, Dict[str, Any]]:
    """Check the actual premium paid, not a fabricated intrinsic R:R.

    A 0DTE stop is a 5m close, not expiry. Intrinsic-at-stop/target is shown as an
    expiry floor only; it must not be used as an intraday reward/risk ratio.
    """
    k, px = float(a.get("strike") or 0), float(a.get("price") or 0)
    if px <= 0:
        return False, "NO_PRICE", {}
    intrinsic = max(k - spot, 0.0) if side == "PUT" else max(spot - k, 0.0)
    tv = round(px - intrinsic, 2)
    if tv < -0.05:
        return False, f"STALE_MID (mid ${px:.2f} below intrinsic ${intrinsic:.2f})", {}
    bid, ask = a.get("bid"), a.get("ask")
    if bid is not None and ask is not None and (float(bid or 0) <= 0 or float(ask or 0) <= 0
                                               or (float(ask) - float(bid)) / px > 0.25):
        return False, "WIDE_SPREAD", {}
    stop_intr = max(k - stop, 0.0) if side == "PUT" else max(stop - k, 0.0)
    target_intr = max(k - target, 0.0) if side == "PUT" else max(target - k, 0.0)
    return True, "", {"time_value": tv, "premium_usd": round(px * 100, 2),
                      "intrinsic_at_stop": round(stop_intr, 2),
                      "intrinsic_at_target": round(target_intr, 2)}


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

    # 2. Determine directional flow bias (descriptive only — unmeasured; require real flow imbalance, not -GEX alone)
    is_bearish = pc >= 1.15 or put_pct >= 58
    is_bullish = pc <= 0.85 or call_pct >= 58

    # Resolve conflicting signals: weight whale premium volume on Ask
    if is_bearish and is_bullish:
        if put_pct >= 55:
            is_bullish = False
        elif call_pct >= 55:
            is_bearish = False
        else:
            is_bearish = False
            is_bullish = False

    # Stand aside if pinned range or balanced without flow imbalance
    if not is_bearish and not is_bullish:
        return {
            "verdict": "STAND_ASIDE",
            "verdict_label": "STAND ASIDE (BALANCED)",
            "conviction": 3,
            "measured": False,
            "play": f"{sym} {expiry_label} — NO FLOW IMBALANCE",
            "side": "NEUTRAL",
            "expiry": expiry_label,
            "strike": round(spot, 0) if spot > 0 else 0,
            "entry": "--",
            "stop": "--",
            "target1": "--",
            "time_box": "Wait for confirmed price level cross",
            "why": f"Balanced options tape (P/C {pc:.2f}, {put_pct}% Puts / {call_pct}% Calls). Descriptive only — unmeasured.",
            "kill_it_if": "Trade only from validated price levels.",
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
            # 0DTE long options are ATM or at most ~0.5% ITM, never deep-ITM stock substitutes.
            if target_side == "PUT" and s_val > spot * 1.005:
                continue
            if target_side == "CALL" and s_val < spot * 0.995:
                continue
        candidates.append(a)

    def _score_candidate(c):
        side_mult = 2.0 if str(c.get("side") or "").lower() in ("ask", "above") else 1.0
        prem = float(c.get("premium") or 0.0)
        voi = float(c.get("vol_to_oi") or 1.0)
        return prem * side_mult * (voi ** 0.5)

    candidates.sort(key=_score_candidate, reverse=True)
    best = candidates[0] if candidates else None

    # Enforce Big-4 timing gates & EM exhaustion from cached index_setup so modal never contradicts desk card
    idx_cached = (((_CACHED_MATRIX or {}).get("etfs") or {}).get(sym) or {}).get("index_setup") if sym in ETF_SYMBOLS else None
    if idx_cached:
        gate = idx_cached.get("timing_gate") or {}
        ip = idx_cached.get("intraday_plan") or {}
        if gate.get("allowed") is False:
            return {
                "verdict": "STAND_ASIDE",
                "verdict_label": f"BLOCKED ({gate.get('code', 'CUTOFF')})",
                "conviction": 2,
                "measured": False,
                "play": f"{sym} {expiry_label} — {gate.get('label', 'Entry window closed')}",
                "side": "NEUTRAL",
                "expiry": expiry_label,
                "strike": round(spot, 0) if spot > 0 else 0,
                "contract_price": None,
                "entry": "--",
                "stop": "--",
                "target1": "--",
                "time_box": "Flat before 3:45 PM ET EOD",
                "why": gate.get("why") or "Outside permitted intraday entry window.",
                "kill_it_if": "No new 0DTE entries outside permitted timing windows.",
            }
        if ip.get("state") == "EXHAUSTED_EM":
            ret = ip.get("retest_entry")
            return {
                "verdict": "STAND_ASIDE",
                "verdict_label": "SESSION EM EXHAUSTED — WAIT RETEST",
                "conviction": 3,
                "measured": bool(ip.get("measured")),
                "play": f"{sym} {expiry_label} — wait for VWAP/OR retest",
                "side": ip.get("side") or "NEUTRAL",
                "expiry": expiry_label,
                "strike": round(ret or spot, 0) if (ret or spot) > 0 else 0,
                "contract_price": None,
                "entry": f"${ret:.2f} (retest)" if ret else "--",
                "stop": f"${ip['stop']:.2f}" if ip.get("stop") else "--",
                "target1": f"${ip['target_1']:.2f}" if ip.get("target_1") else "--",
                "time_box": ip.get("time_box", "Flat before 3:45 PM ET EOD"),
                "why": ip.get("why") or "Move already exceeded session Expected Move.",
                "kill_it_if": "Do not chase past 1.0x session Expected Move.",
            }

    # Determine strike
    if best:
        chosen_strike = float(best.get("strike") or spot)
        chosen_price = float(best["price"]) if best.get("price") else None
        chosen_prem_m = float(best.get("premium") or 0.0) / 1e6
        chosen_voi = float(best.get("vol_to_oi") or 1.0)
        chosen_side = str(best.get("side") or "Mid")
        whale_context = f"${chosen_prem_m:.1f}M printed on {chosen_side} ({chosen_voi:.1f}x OI)"
    else:
        chosen_strike = round(spot, 0) if spot > 0 else 0
        chosen_price = None
        whale_context = f"ATM {target_side} strike"

    if is_bearish:
        verdict_label = "PUT FLOW BIAS (UNMEASURED)"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}P reference"
        entry_str = f"${spot:.2f} (reference spot)" if spot > 0 else "Reference"

        if flip and flip > spot and (flip - spot) / spot <= 0.015:
            stop_px, stop_str = float(flip), f"${flip:.2f} (assumed Gamma Flip)"
        else:
            stop_px = spot + max(1.5, spot * 0.004)
            stop_str = f"${stop_px:.2f} (5m close invalidation)" if spot > 0 else "--"

        if pw and pw < spot and (spot - pw) / spot <= 0.03:
            t1_px, t1_str = float(pw), f"${pw:.2f} (Put Wall)"
        else:
            t1_px = spot - max(2.5, spot * 0.006)
            t1_str = f"${t1_px:.2f} (reference extension)" if spot > 0 else "--"

        why_text = f"Descriptive tape read (unmeasured, GEX {regime}): put activity concentrated in {whale_context}."
        kill_text = f"Spot 5m candle closes back above {flip if flip else 'entry resistance'} on volume."
        conviction = 4

    else:
        verdict_label = "CALL FLOW BIAS (UNMEASURED)"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}C reference"
        entry_str = f"${spot:.2f} (reference spot)" if spot > 0 else "Reference"

        if flip and flip < spot and (spot - flip) / spot <= 0.015:
            stop_px, stop_str = float(flip), f"${flip:.2f} (assumed Gamma Flip)"
        else:
            stop_px = spot - max(1.5, spot * 0.004)
            stop_str = f"${stop_px:.2f} (5m close invalidation)" if spot > 0 else "--"

        if cw and cw > spot and (cw - spot) / spot <= 0.03:
            t1_px, t1_str = float(cw), f"${cw:.2f} (Call Wall)"
        else:
            t1_px = spot + max(2.5, spot * 0.006)
            t1_str = f"${t1_px:.2f} (reference extension)" if spot > 0 else "--"

        why_text = f"Descriptive tape read (unmeasured, GEX {regime}): call activity concentrated in {whale_context}."
        kill_text = f"Spot 5m candle closes back below {flip if flip else 'entry support'} on volume."
        conviction = 4

    if not best:
        return _zero_dte_stand_aside(sym, spot, expiry_label,
                                     f"{why_text} No priced ATM/one-strike ITM contract qualifies.",
                                     reason_code="NO_ATM_CONTRACT")
    quality_ok, quality_reason, quality = _zero_dte_quality(best, target_side, spot, stop_px, t1_px)
    if not quality_ok:
        return _zero_dte_stand_aside(sym, spot, expiry_label,
                                     f"{why_text} Rejected: {quality_reason}.", reason_code=quality_reason)

    return {
        "verdict": "TAKE_PUTS" if is_bearish else "TAKE_CALLS",
        "verdict_label": verdict_label,
        "conviction": conviction,
        "measured": False,
        "play": play_name,
        "side": target_side,
        "expiry": expiry_label,
        "strike": chosen_strike,
        "contract_price": chosen_price,
        "premium_at_risk_usd": quality.get("premium_usd"),
        "time_value": quality.get("time_value"),
        "intrinsic_at_stop": quality.get("intrinsic_at_stop"),
        "intrinsic_at_target": quality.get("intrinsic_at_target"),
        "payoff_note": "Premium is the actual cost. Intrinsic levels are expiry floors, not an intraday R:R.",
        "entry": entry_str,
        "stop": stop_str,
        "target1": t1_str,
        "time_box": "Flat before 3:45 PM ET EOD",
        "why": why_text,
        "kill_it_if": kill_text,
    }


def main():
    import argparse
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Dedicated Big 4 ETF Macro Flow & GEX Scanner (SPY, QQQ, IWM, SMH)")
    parser.add_argument("--once", action="store_true", help="Execute a single scan and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuous dedicated monitoring loop")
    parser.add_argument("--interval", type=int, default=15, help="Loop interval in seconds (default: 15s)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    if args.loop:
        logger.info(f"Starting Dedicated Big 4 ETF Scanner loop (interval: {args.interval}s)...")
        try:
            while True:
                try:
                    mat = poll_cycle()
                    print("\n" + "=" * 70)
                    print(get_etf_regime_summary(mat))
                    print("=" * 70, flush=True)
                except Exception as exc:
                    logger.error(f"ETF scanner cycle error: {exc}", exc_info=True)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("Dedicated ETF Scanner stopped by user.")
    else:
        mat = poll_cycle()
        print("\n" + get_etf_regime_summary(mat) + "\n")


if __name__ == "__main__":
    main()


