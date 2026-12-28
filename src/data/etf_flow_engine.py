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
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

# The Big 4 Macro ETFs — strictly enforced universe to protect system and network I/O
ETF_SYMBOLS: Tuple[str, ...] = ("SPY", "QQQ", "IWM", "SMH")

# Cash-index gamma sidecar: GEX-only polling (never quotes/flow/Big-4 membership —
# cash indexes print no volume, so VWAP/RVOL structure cannot exist for them). SPX/NDX are
# where index dealer gamma actually concentrates, and their chains are the deepest 0DTE
# books in the world; the flip/walls contextualize the ETF tiles and append to the same
# gex_ledger for later scoring. CASH_INDEX_PLAN_SYMBOLS also attach price-only index_setup plans.
CASH_INDEX_GEX_SYMBOLS: Tuple[str, ...] = ("SPX", "NDX")
CASH_INDEX_PLAN_SYMBOLS: Tuple[str, ...] = ("SPX",)

_ET = ZoneInfo("America/New_York")


def _now_et(fmt: str) -> str:
    return datetime.now(_ET).strftime(fmt)

# Three-speed cache TTLs (seconds): fast 15s quotes/regime, 60s options flow, 120s GEX chains
FLOW_CACHE_TTL_SEC: float = 15.0
OPTIONS_FLOW_TTL_SEC: float = 60.0
GEX_CACHE_TTL_SEC: float = 120.0

# Cross-process disk cache path
DISK_CACHE_PATH: Path = config.BASE_DIR / "data" / "cache" / "etf_flow_matrix.json"
_DEFAULT_DISK_CACHE_PATH: Path = DISK_CACHE_PATH
# A ui_server read must tolerate the 15s scanner loop plus its multi-second poll.
DISK_CACHE_MAX_AGE_SEC: float = 45.0


def _pytest_sandboxed() -> bool:
    """Under pytest, never touch the real production cache unless a test explicitly
    repointed DISK_CACHE_PATH (e.g. the cross-process sync test to a tmp dir)."""
    return bool(os.getenv("PYTEST_CURRENT_TEST")) and DISK_CACHE_PATH == _DEFAULT_DISK_CACHE_PATH


# Thread safety: _LOCK guards fast in-memory state; _POLL_LOCK serializes network refresh cycles
_LOCK = threading.Lock()
_POLL_LOCK = threading.Lock()
_CACHED_MATRIX: Optional[Dict[str, Any]] = None
_LAST_FLOW_POLL: float = 0.0
_LAST_GEX_POLL: float = 0.0
_LAST_OPTIONS_POLL: float = 0.0
_LAST_GEX_ATTEMPT: float = 0.0
_LAST_OPTIONS_ATTEMPT: float = 0.0
_GEX_STORE: Dict[str, Any] = {}
_OPTIONS_FLOW_STORE: Dict[str, Any] = {}
_GEX_OFFHOURS_TTL_SEC: float = 900.0
_OPTIONS_OFFHOURS_TTL_SEC: float = 900.0


def _market_open_now() -> bool:
    """NYSE RTH window (09:15 to close+30m ET incl. settle); holiday- and early-close-aware."""
    try:
        from src.utils.market_calendar import ET, is_rth_et

        return is_rth_et(datetime.now(ET), start_hm=(9, 15), end_pad_min=30, include_close=True)
    except Exception:
        return True


def _rth_now() -> bool:
    """Strict NYSE regular session (holiday- and early-close-aware)."""
    try:
        from src.utils.market_calendar import ET, is_rth_et

        return is_rth_et(datetime.now(ET))
    except Exception:
        return False


def _et_clock(ts_iso: Optional[str] = None) -> str:
    """Format an ISO timestamp (or now) in America/New_York so webviews never mislabel host local time as ET."""
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).astimezone(et) if ts_iso else datetime.now(et)
        return dt.strftime("%I:%M:%S %p ET")
    except Exception:
        return ""


def _gex_from_record(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Reconstruct the raw {swing, intraday} GEX payload from a cached matrix record so
    last-good walls survive a cold start or provider outage without copying 45DTE into 0DTE."""
    if not rec:
        return None
    swing = rec.get("gex") or {}
    intraday = rec.get("intraday_gex") or {}
    has_sw = (swing.get("regime") or "UNKNOWN") != "UNKNOWN"
    has_in = (intraday.get("regime") or "UNKNOWN") != "UNKNOWN"
    if not has_sw and not has_in:
        return None
    return {"status": "ok", "spot": rec.get("spot"),
            "swing": swing if has_sw else None,
            "intraday": intraday if has_in else None,
            "descriptive_only": True}


def _load_disk_cache(max_age: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Attempt loading matrix from disk cache for cross-process synchronization.

    max_age overrides the freshness window -- callers serving a provider outage may accept a
    stale-but-real matrix (with its own timestamp) instead of blanking the desk."""
    if _pytest_sandboxed():
        return None
    try:
        if DISK_CACHE_PATH.exists():
            mtime = DISK_CACHE_PATH.stat().st_mtime
            if (time.time() - mtime) < (max_age if max_age is not None else DISK_CACHE_MAX_AGE_SEC):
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
                        if not data.get("intraday_regime_config") or "active_trades" not in data:
                            etfs_map = data.get("etfs") or {}
                            ire_code, ire_txt = _classify_intraday_regime(
                                etfs_map,
                                spy_chg=_chg_if_valid(etfs_map.get("SPY") or {}),
                                qqq_chg=_chg_if_valid(etfs_map.get("QQQ") or {}),
                                semi_lead=float(data.get("semi_lead_spread") or 0.0),
                                breadth_lead=float(data.get("breadth_lead_spread") or 0.0),
                            )
                            ire_meta = get_regime_config(ire_code)
                            data["intraday_regime"] = ire_code
                            data["intraday_regime_name"] = ire_meta["display_name"]
                            data["intraday_regime_short"] = ire_meta["short_title"]
                            data["intraday_summary"] = ire_txt
                            data["intraday_regime_config"] = ire_meta
                            if ire_code != "UNKNOWN":
                                data["strategy_guidance"] = {
                                    "descriptive_only": True,
                                    "condor_verdict": ire_meta["condor_verdict"],
                                    "condor_badge": ire_meta["condor_badge"],
                                    "prohibited": ire_meta["prohibited_strategies"],
                                    "prohibited_why": ire_meta["prohibited_reason"],
                                    "favored": ire_meta["favored_strategies"],
                                    "tactical_rule": ire_meta["tactical_rule"],
                                    "volatility_score": ire_meta["volatility_score"],
                                    "volatility_label": ire_meta["volatility_label"],
                                }
                            data.setdefault("active_trades", _aggregate_active_trades(etfs_map))
                        if not data.get("as_of_et") and data.get("timestamp"):
                            data["as_of_et"] = _et_clock(str(data["timestamp"]))
                        data["is_rth"] = _rth_now()
                        return data
    except Exception as e:
        logger.debug(f"Failed to read ETF matrix disk cache: {e}")
    return None


def _save_disk_cache(matrix: Dict[str, Any]) -> None:
    """Atomically write fresh matrix to disk cache for cross-process consumption."""
    if _pytest_sandboxed():
        return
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


def _opposite_gamma(a: str, b: str) -> bool:
    known = ("LONG_GAMMA", "SHORT_GAMMA")
    return a in known and b in known and a != b


def _pick_scope(gex_obj: Optional[Dict[str, Any]], prefer_intraday: bool, strict_scope: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    swing = (gex_obj or {}).get("swing") or {}
    intra = (gex_obj or {}).get("intraday") or {}
    if strict_scope:
        return (intra if prefer_intraday else swing), {}
    if prefer_intraday:
        primary = intra if intra.get("regime") else swing
    else:
        primary = swing if swing.get("regime") else intra
    return primary, (swing if primary is intra else intra)


def gex_confidence(gex_obj: Optional[Dict[str, Any]], prefer_intraday: bool = False, strict_scope: bool = False) -> Dict[str, Any]:
    """Raw sign + confidence of the scope _resolve_gex_profile reads, for display next to the (demoted) regime."""
    primary, _ = _pick_scope(gex_obj if isinstance(gex_obj, dict) else None, prefer_intraday, strict_scope)
    return {
        "raw_regime": primary.get("regime"),
        "low_confidence": primary.get("confidence") == "LOW",
        "confidence_reasons": primary.get("confidence_reasons") or [],
        "net_gross_ratio": primary.get("net_gross_ratio"),
        "strike_coverage_pct": primary.get("strike_coverage_pct"),
    }


def _resolve_gex_profile(
    gex_obj: Optional[Dict[str, Any]],
    prefer_intraday: bool = False,
    strict_scope: bool = False,
) -> Tuple[str, Optional[float], Optional[float], Optional[float], int]:
    """Deterministically resolve (regime, gamma_flip, call_wall, put_wall, net_gex) from a GEX payload.
    Default prioritizes swing (macro 45 DTE baseline); prefer_intraday=True prioritizes 0-1 DTE intraday walls/flip.
    When strict_scope=True, an absent partition returns UNKNOWN rather than cloning the other horizon's box.
    A scope whose sign is not trustworthy (residual net, thin OI, at the flip) resolves to LOW_CONFIDENCE:
    the sign never drives a regime verdict, but flip/walls/net stay visible.
    """
    if not gex_obj or not isinstance(gex_obj, dict):
        return "UNKNOWN", None, None, None, 0

    primary, secondary = _pick_scope(gex_obj, prefer_intraday, strict_scope)
    if strict_scope and (not primary.get("regime") or primary.get("regime") == "UNKNOWN"):
        return "UNKNOWN", None, None, None, 0
    intra = gex_obj.get("intraday") or {}
    regime = primary.get("regime") or "UNKNOWN"
    if primary.get("confidence") == "LOW":
        regime = "LOW_CONFIDENCE"

    # Never splice a fallback flip onto an opposite gamma regime
    flip = primary.get("gamma_flip")
    if flip is None and secondary.get("regime") == primary.get("regime"):
        flip = secondary.get("gamma_flip")

    # Never splice 45-DTE swing walls into an active 0-1 DTE intraday profile (or across opposite regimes).
    sec_walls = {} if (prefer_intraday and primary is intra) else (secondary if secondary.get("regime") == primary.get("regime") else {})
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
        if regime not in ("LONG_GAMMA", "SHORT_GAMMA"):
            return None
        if flip is not None:
            return (spot >= flip) if spot > 0 else None
        return regime == "LONG_GAMMA"

    spy_above = _above_flip(spy_regime, spy_flip, eff_spy_spot)
    qqq_above = _above_flip(qqq_regime, qqq_flip, eff_qqq_spot)

    if spy_above is None and qqq_above is None:
        return (
            "UNKNOWN",
            "Dealer GEX chain unavailable or low-confidence; macro gamma posture unclassified (descriptive only).",
        )

    # Opposite signed books are not one market-wide gamma regime. Collapsing a split
    # SPY/QQQ book into "downside expansion" lets one weak index overrule the other.
    if _opposite_gamma(spy_regime, qqq_regime):
        return (
            "MIXED_GAMMA",
            f"Mixed 45DTE dealer gamma: SPY {spy_regime} vs QQQ {qqq_regime}; no single market-wide volatility regime (descriptive, unmeasured).",
        )

    # 1. Bearish acceleration: bound per-index (same index must be below flip in -GEX AND selling off)
    spy_short_below = spy_above is False and spy_regime == "SHORT_GAMMA"
    qqq_short_below = qqq_above is False and qqq_regime == "SHORT_GAMMA"
    # A quote timeout (chg is None) is missing tape, not a selloff: never let it
    # manufacture an EXPANSION_BEARISH verdict on a quiet or green day.
    spy_short_selling = spy_short_below and (spy_chg is not None and spy_chg <= -0.25)
    qqq_short_selling = qqq_short_below and (qqq_chg is not None and qqq_chg <= -0.35)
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


def _classify_intraday_regime(
    etf_records: Dict[str, Any],
    spy_chg: Optional[float] = None,
    qqq_chg: Optional[float] = None,
    semi_lead: float = 0.0,
    breadth_lead: float = 0.0,
) -> Tuple[str, str]:
    """Classify 0-1 DTE intraday regime from intraday_gex and RTH OR/EM structure (unaffected by 45DTE put skew)."""
    spy_r = etf_records.get("SPY") or {}
    qqq_r = etf_records.get("QQQ") or {}
    spy_ig = spy_r.get("intraday_gex") or {}
    qqq_ig = qqq_r.get("intraday_gex") or {}
    spy_reg = spy_ig.get("regime") or "UNKNOWN"
    qqq_reg = qqq_ig.get("regime") or "UNKNOWN"
    _usable = ("LONG_GAMMA", "SHORT_GAMMA")
    if spy_reg not in _usable and qqq_reg not in _usable:
        return ("UNKNOWN", "0DTE GEX chain unavailable or low-confidence; intraday gamma posture unclassified (descriptive only).")

    spy_spot = float(spy_r.get("spot") or 0.0)
    qqq_spot = float(qqq_r.get("spot") or 0.0)
    spy_idx = spy_r.get("index_setup") or {}
    qqq_idx = qqq_r.get("index_setup") or {}
    spy_ip = spy_idx.get("intraday_plan") or {}
    qqq_ip = qqq_idx.get("intraday_plan") or {}
    spy_cp = spy_idx.get("condor_plan") or {}
    qqq_cp = qqq_idx.get("condor_plan") or {}

    spy_flip = spy_ig.get("gamma_flip")
    qqq_flip = qqq_ig.get("gamma_flip")

    # 1. Check active -GEX downside expansion FIRST so one index crashing never masks behind the other's box
    spy_below_flip = spy_flip is not None and spy_spot > 0 and spy_spot < float(spy_flip)
    qqq_below_flip = qqq_flip is not None and qqq_spot > 0 and qqq_spot < float(qqq_flip)
    spy_hard_dn = spy_reg == "SHORT_GAMMA" and spy_ip.get("state") == "TRIGGERED" and spy_ip.get("side") == "SHORT"
    qqq_hard_dn = qqq_reg == "SHORT_GAMMA" and qqq_ip.get("state") == "TRIGGERED" and qqq_ip.get("side") == "SHORT"

    def _downside_confirmed(idx: Dict[str, Any]) -> Optional[bool]:
        ev = ((idx or {}).get("or_event") or {})
        state = ev.get("state")
        if state in ("BREAKDOWN_OPEN", "BREAKDOWN_CONTINUATION"):
            ratio = ev.get("continuation_vol_rvol") if state == "BREAKDOWN_CONTINUATION" else None
            if ratio is None:
                ratio = ev.get("break_vol_rvol")
            if ratio is not None:
                return float(ratio) >= 1.5
            return False  # break exists, but without volume evidence it is not proven expansion
        if state in ("NO_BREAK", "FAILED_BREAKDOWN"):
            return False
        return None  # legacy/stale matrix or bars unavailable: keep the prior day-change heuristic

    spy_struct_dn = _downside_confirmed(spy_idx)
    qqq_struct_dn = _downside_confirmed(qqq_idx)
    spy_dn = spy_reg == "SHORT_GAMMA" and (
        spy_hard_dn or ((spy_flip is None or spy_below_flip) and spy_chg is not None and spy_chg <= -0.25 and spy_struct_dn is not False)
    )
    qqq_dn = qqq_reg == "SHORT_GAMMA" and (
        qqq_hard_dn or ((qqq_flip is None or qqq_below_flip) and qqq_chg is not None and qqq_chg <= -0.35 and qqq_struct_dn is not False)
    )
    if spy_hard_dn or qqq_hard_dn:
        return (
            "EXPANSION_BEARISH",
            "0DTE downside expansion risk: triggered short in one index pre-empts mixed gamma (descriptive, unmeasured).",
        )
    if _opposite_gamma(spy_reg, qqq_reg):
        return (
            "MIXED_GAMMA",
            f"Mixed 0DTE dealer gamma: SPY {spy_reg} vs QQQ {qqq_reg}; no single market-wide volatility regime (descriptive, unmeasured).",
        )
    if spy_dn or qqq_dn:
        has_real_flip = (spy_dn and spy_below_flip) or (qqq_dn and qqq_below_flip)
        flip_clause = "below 0-1 DTE Gamma Flip in -GEX" if has_real_flip else "in deep 0-1 DTE -GEX (no nearby flip)"
        return (
            "EXPANSION_BEARISH",
            f"0DTE downside expansion risk: index {flip_clause} with bearish momentum (descriptive, unmeasured).",
        )

    # 2. Check active -GEX upside squeeze (triggered upside break or both in -GEX above flip)
    spy_up_sq = spy_reg == "SHORT_GAMMA" and spy_flip is not None and spy_spot >= float(spy_flip)
    qqq_up_sq = qqq_reg == "SHORT_GAMMA" and qqq_flip is not None and qqq_spot >= float(qqq_flip)
    if (spy_up_sq and spy_ip.get("state") == "TRIGGERED" and spy_ip.get("side") == "LONG") or (
        qqq_up_sq and qqq_ip.get("state") == "TRIGGERED" and qqq_ip.get("side") == "LONG"
    ):
        return (
            "ACCELERATION_BULLISH",
            "0DTE upside squeeze: index breaking higher above 0-1 DTE Gamma Flip in -GEX (descriptive, unmeasured).",
        )

    # 3. +GEX Pinned Box: require real non-null Put & Call walls (or live TRIGGERED condor) and no active breakout
    def _pinned_0dte(reg: str, ig: Dict[str, Any], spot: float, ip: Dict[str, Any], cp: Dict[str, Any]) -> bool:
        if reg != "LONG_GAMMA" or spot <= 0:
            return False
        if cp.get("state") == "TRIGGERED":
            return True
        pw, cw = ig.get("put_wall"), ig.get("call_wall")
        if pw is None or cw is None or not (float(pw) <= spot <= float(cw)):
            return False
        em_ok = ip.get("em_used_pct") is None or float(ip["em_used_pct"]) < 75.0
        not_breaking = ip.get("state") != "TRIGGERED" or ip.get("setup_type") == "GEX_WALL_FADE"
        return em_ok and not_breaking

    if _pinned_0dte(spy_reg, spy_ig, spy_spot, spy_ip, spy_cp) or _pinned_0dte(qqq_reg, qqq_ig, qqq_spot, qqq_ip, qqq_cp):
        rth_live = (
            spy_cp.get("state") == "TRIGGERED"
            or qqq_cp.get("state") == "TRIGGERED"
            or spy_idx.get("session") == "RTH"
            or qqq_idx.get("session") == "RTH"
            or (not spy_idx.get("session") and not qqq_idx.get("session") and _rth_now())
        )
        msg = (
            "0DTE +GEX Pinned Box: SPY/QQQ inside 0-1 DTE Call/Put walls & Opening Range — 0DTE Iron Condors aligned (descriptive, unmeasured)."
            if rth_live else
            "0-1 DTE +GEX Box: SPY/QQQ between Call/Put walls; wait for 09:45 ET Opening Range before arming 0DTE Iron Condors (descriptive, unmeasured)."
        )
        return ("PINNED_RANGE", msg)

    if spy_up_sq or qqq_up_sq:
        return (
            "ACCELERATION_BULLISH",
            "0DTE upside squeeze: index above 0-1 DTE Gamma Flip in -GEX (descriptive, unmeasured).",
        )

    if spy_reg == "LONG_GAMMA" and qqq_reg == "LONG_GAMMA":
        if semi_lead < -0.60 or breadth_lead < -0.80:
            return (
                "BREADTH_DIVERGENCE",
                "0DTE narrow breadth: SPY & QQQ in 0-1 DTE +GEX, but SMH or IWM lagging significantly (descriptive, unmeasured).",
            )
        return (
            "EXPANSION_BULLISH",
            "0DTE +GEX trend support: SPY & QQQ in 0-1 DTE positive gamma with directional travel (descriptive, unmeasured).",
        )

    spy_unconfirmed_dn = spy_reg == "SHORT_GAMMA" and (spy_flip is None or spy_below_flip) and spy_chg is not None and spy_chg <= -0.25
    qqq_unconfirmed_dn = qqq_reg == "SHORT_GAMMA" and (qqq_flip is None or qqq_below_flip) and qqq_chg is not None and qqq_chg <= -0.35
    if spy_unconfirmed_dn or qqq_unconfirmed_dn:
        return (
            "DEFENSIVE_PULLBACK",
            "0DTE downside risk below the Gamma Flip in -GEX, but Opening-Range continuation is not confirmed (unbroken or failed breakdown) — treat the gap-down as context, not proven expansion (descriptive, unmeasured).",
        )

    why = "one index gamma sign is low-confidence" if "LOW_CONFIDENCE" in (spy_reg, qqq_reg) else "mixed 0-1 DTE gamma across SPY & QQQ"
    return (
        "DEFENSIVE_PULLBACK",
        f"0DTE transitional posture: {why} — trade setup-specific OR/wall levels (descriptive, unmeasured).",
    )


def _aggregate_active_trades(etf_records: Dict[str, Any], index_gex: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Collect and rank all live/armed trades (0DTE Condor, 0DTE Directional, Swing Directional/Condor, Re-armed) across Big 4 + SPX."""
    out: List[Dict[str, Any]] = []
    for sym in ETF_SYMBOLS:
        idx = ((etf_records.get(sym) or {}).get("index_setup")) or {}
        out.extend(idx.get("active_trades") or [])
    if index_gex:
        for sym in CASH_INDEX_PLAN_SYMBOLS:
            idx = ((index_gex.get(sym) or {}).get("index_setup")) or {}
            out.extend(idx.get("active_trades") or [])
    rank = {"TRIGGERED": 0, "RE_ARMED": 1, "ARMED": 2}
    out.sort(key=lambda t: (rank.get(str(t.get("state") or ""), 9), 0 if t.get("side") == "CONDOR" else 1))
    return out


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
    "MIXED_GAMMA": {
        "display_name": "Mixed Index Gamma",
        "short_title": "Mixed Gamma",
        "icon": "⚖️",
        "tone": "amber",
        "gamma_status": "DIVERGENT",
        "gamma_label": "SPY/QQQ Gamma Split (Unmeasured)",
        "volatility_mode": "TRANSITIONAL",
        "volatility_label": "Index-Specific Volatility (Descriptive)",
        "volatility_score": 60,
        "condor_verdict": "HIGH_RISK",
        "condor_badge": "MIXED GAMMA (UNMEASURED)",
        "prohibited_strategies": [
            "Broad-Market Tight Neutral Short Vol",
        ],
        "prohibited_reason": (
            "SPY/QQQ gamma signs disagree, so a single market-wide dealer-gamma regime is not defined. Descriptive context only."
        ),
        "favored_strategies": [
            "Index-Specific Defined-Risk Structures",
            "Cash / Wait for Gamma Alignment",
        ],
        "tactical_rule": "Descriptive context only (unmeasured): trade the individual index/setup level; do not infer broad upside or downside expansion from a split gamma book.",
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
    """Fetch high-precision real-time quotes for the Big 4 ETFs + cash-index sidecar (SPX/NDX)."""
    out: Dict[str, Dict[str, Any]] = {}
    all_syms = ETF_SYMBOLS + CASH_INDEX_GEX_SYMBOLS

    schwab_batch_ok = False
    # 1. Primary: Single Schwab realtime quote batch (SPY/QQQ/IWM/SMH + $SPX/$NDX, ~100ms)
    try:
        from src.clients.schwab_client import get_realtime_quotes_batch
        sq_batch = get_realtime_quotes_batch(list(all_syms))
        if sq_batch:
            schwab_batch_ok = True
            for sym in all_syms:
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
                        "is_extended_hours": bool(sq.get("is_extended_hours")),
                    }
            if len(out) == len(all_syms):
                return out
    except Exception as e:
        logger.debug(f"Direct Schwab ETF batch quote fallback: {e}")

    # 2. Fallback: QuoteRouter hierarchy (Tastytrade DXLink -> Alpaca -> Yahoo -> yfinance;
    # skip re-hitting Schwab sequentially if batch just timed out).
    from src.clients.quote_router import get_quote_router
    router = get_quote_router()
    for sym in all_syms:
        if sym in out:
            continue
        qd = (
            router.get_index_quote(sym, prefer_schwab=schwab_batch_ok)
            if sym in CASH_INDEX_GEX_SYMBOLS
            else router.get_watchlist_quote(sym, prefer_schwab=schwab_batch_ok)
        )
        if qd and qd.last_price > 0:
            bid = qd.bid if qd.bid > 0 else qd.last_price
            ask = qd.ask if qd.ask > 0 else qd.last_price
            spread = max(0.0, round(ask - bid, 4))
            loc, pressure = _calculate_flow_metrics(bid, ask, qd.last_price)
            # Backup feeds (DXLink Quote before Summary) report close=0 & net_percent_change=0.0
            # when prior close is missing: emit None rather than a fake +0.00% day.
            has_prev = (getattr(qd, "close", 0.0) or 0.0) > 0 or (getattr(qd, "net_change", 0.0) or 0.0) != 0 or qd.net_percent_change != 0
            out[sym] = {
                "symbol": sym,
                "spot": qd.last_price,
                "bid": bid,
                "ask": ask,
                "spread": spread,
                "change_pct_1d": round(qd.net_percent_change, 2) if has_prev else None,
                "volume": qd.volume,
                "source": qd.source,
                "quote_location": loc,
                "flow_pressure": pressure,
                "is_extended_hours": bool(getattr(qd, "is_extended_hours", False)),
            }
        elif sym in ETF_SYMBOLS:
            out[sym] = {
                "symbol": sym,
                "spot": 0.0,
                "bid": 0.0,
                "ask": 0.0,
                "spread": 0.0,
                "change_pct_1d": None,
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
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(_fetch_one_gex, sym): sym for sym in ETF_SYMBOLS + CASH_INDEX_GEX_SYMBOLS}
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
                        "as_of": d.get("as_of"),
                    }
                return sym, None
            except Exception as e_s:
                logger.debug(f"[{sym}] Options flow fetch error: {e_s}")
                return sym, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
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
    global _CACHED_MATRIX, _LAST_FLOW_POLL, _LAST_GEX_POLL, _LAST_OPTIONS_POLL, _LAST_GEX_ATTEMPT, _LAST_OPTIONS_ATTEMPT, _GEX_STORE, _OPTIONS_FLOW_STORE

    with _POLL_LOCK:
        t0 = time.time()
        # Outside market hours option chains are static: keep the closing RTH snapshot
        # and poll at a slow cadence instead of re-downloading every 60-120s.
        mkt_open = _market_open_now()
        gex_ttl = GEX_CACHE_TTL_SEC if mkt_open else max(GEX_CACHE_TTL_SEC, _GEX_OFFHOURS_TTL_SEC)
        opt_ttl = OPTIONS_FLOW_TTL_SEC if mkt_open else max(OPTIONS_FLOW_TTL_SEC, _OPTIONS_OFFHOURS_TTL_SEC)
        with _LOCK:
            if not force_flow and not force_gex and _CACHED_MATRIX is not None:
                if (t0 - _LAST_FLOW_POLL) < FLOW_CACHE_TTL_SEC:
                    return _CACHED_MATRIX
            need_flow = force_flow or (_CACHED_MATRIX is None) or (t0 - _LAST_FLOW_POLL >= FLOW_CACHE_TTL_SEC)
            need_gex = force_gex or (not _GEX_STORE) or (t0 - _LAST_GEX_ATTEMPT >= gex_ttl)
            need_options = force_flow or (not _OPTIONS_FLOW_STORE) or (t0 - _LAST_OPTIONS_ATTEMPT >= opt_ttl)
            prev_gex = dict(_GEX_STORE)
            prev_opt = dict(_OPTIONS_FLOW_STORE)
            prev_etfs = dict((_CACHED_MATRIX or {}).get("etfs") or {})
            prev_index_recs = dict((_CACHED_MATRIX or {}).get("index_gex") or {})
        if not prev_etfs or not prev_index_recs:
            # Cold start (or warm cache missing index_gex): seed last-good rows from disk
            # so a transient provider blip doesn't blank GEX/flow cards.
            _disk_seed = _load_disk_cache(max_age=86400.0) or {}
            if not prev_etfs:
                prev_etfs = dict(_disk_seed.get("etfs") or {})
            if not prev_index_recs:
                prev_index_recs = dict(_disk_seed.get("index_gex") or {})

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

        # force=true bypasses freshness TTLs -- it never authorizes discarding
        # last-good GEX/options/quote data on a transient provider failure.
        if need_gex:
            fresh_gex = futs["gex"].result() or {}
            merged_gex = {}
            for sym in ETF_SYMBOLS + CASH_INDEX_GEX_SYMBOLS:
                v = fresh_gex.get(sym)
                if v is None:
                    v = prev_gex.get(sym) or _gex_from_record(prev_etfs.get(sym) or prev_index_recs.get(sym))
                    if v is not None:
                        v = {**v, "stale": True}
                merged_gex[sym] = v
            has_any_gex = any(v is not None for v in fresh_gex.values())
        else:
            merged_gex = prev_gex
            has_any_gex = False

        if need_options:
            fresh_opt = futs["opt"].result() or {}
            merged_opt = {}
            for sym in ETF_SYMBOLS:
                v = fresh_opt.get(sym)
                if v is None:
                    v = prev_opt.get(sym) or (prev_etfs.get(sym) or {}).get("options_flow")
                    if v is not None:
                        v = {**v, "stale": True}
                merged_opt[sym] = v
            has_any_opt = any(v is not None for v in fresh_opt.values())
        else:
            merged_opt = prev_opt
            has_any_opt = False

        if need_flow:
            fresh_quotes = futs["quotes"].result() or {}
            quotes: Dict[str, Any] = {}
            for sym in ETF_SYMBOLS + CASH_INDEX_GEX_SYMBOLS:
                fq = fresh_quotes.get(sym) or {}
                pq = (prev_etfs.get(sym) if sym in ETF_SYMBOLS else prev_index_recs.get(sym)) or {}
                if float(fq.get("spot") or 0.0) > 0 or float(pq.get("spot") or 0.0) <= 0:
                    quotes[sym] = fq
                else:
                    quotes[sym] = {**pq, "stale_quote": True}
            has_any_quote = any(float((fresh_quotes.get(s) or {}).get("spot") or 0.0) > 0 for s in ETF_SYMBOLS)
        else:
            quotes = {**prev_index_recs, **prev_etfs}
            has_any_quote = False

        prev_matrix = _CACHED_MATRIX
        if (prev_matrix is not None and (need_flow or need_gex or need_options)
                and not (has_any_quote or has_any_gex or has_any_opt)):
            # Total provider outage: nothing fresh arrived -- keep serving the last good
            # matrix (stores already hold retained per-symbol data) and retry next tick.
            logger.warning("ETF flow providers unavailable; serving last good matrix")
            with _LOCK:
                _GEX_STORE = merged_gex
                _OPTIONS_FLOW_STORE = merged_opt
                if need_flow:
                    _LAST_FLOW_POLL = done_ts
                if need_gex:
                    _LAST_GEX_ATTEMPT = done_ts
                if need_options:
                    _LAST_OPTIONS_ATTEMPT = done_ts
                return prev_matrix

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
            regime_s, flip_s, cw_s, pw_s, net_gex_s = _resolve_gex_profile(g, strict_scope=False)
            i_reg, i_flip, i_cw, i_pw, i_net = _resolve_gex_profile(g, prefer_intraday=True, strict_scope=True)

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
                "change_pct_1d": _chg_if_valid(q),
                "bid": float(q.get("bid") or 0.0),
                "ask": float(q.get("ask") or 0.0),
                "spread": float(q.get("spread") or 0.0),
                "volume": int(q.get("volume") or 0),
                "quote_pressure": quote_pressure,
                "flow_pressure": pressure_val,
                "quote_location": (float(q["quote_location"]) if q.get("quote_location") is not None else 0.5),
                "source": q.get("source", "UNKNOWN"),
                "stale_quote": bool(q.get("stale_quote")),
                "gex_stale": bool((g or {}).get("stale")),
                "is_extended_hours": bool(q.get("is_extended_hours")),
                "options_flow": opt if opt else None,
                "gex": {
                    "regime": regime_s,
                    "net_gex_usd_per_1pct": net_gex_s,
                    "gamma_flip": flip_s,
                    "call_wall": cw_s,
                    "put_wall": pw_s,
                    **gex_confidence(g, strict_scope=False),
                },
                "intraday_gex": {
                    "regime": i_reg,
                    "net_gex_usd_per_1pct": i_net,
                    "gamma_flip": i_flip,
                    "call_wall": i_cw,
                    "put_wall": i_pw,
                    **gex_confidence(g, prefer_intraday=True, strict_scope=True),
                },
            }

        # Cash-index gamma sidecar records (SPX/NDX): live 15s spot/change from Schwab/Tastytrade
        # paired with 0-1DTE + 45DTE gamma walls/flip. No options_flow or OR/VWAP structure (no volume).
        index_gex: Dict[str, Any] = {}
        for sym in CASH_INDEX_GEX_SYMBOLS:
            g = merged_gex.get(sym)
            if not g:
                continue
            x_regime, x_flip, x_cw, x_pw, x_net = _resolve_gex_profile(g, strict_scope=False)
            xi_reg, xi_flip, xi_cw, xi_pw, xi_net = _resolve_gex_profile(g, prefer_intraday=True, strict_scope=True)
            if x_regime == "UNKNOWN" and xi_reg == "UNKNOWN":
                continue
            q = quotes.get(sym) or {}
            live_spot = float(q.get("spot") or 0.0)
            index_gex[sym] = {
                "symbol": sym,
                "spot": live_spot if live_spot > 0 else float(g.get("spot") or 0.0),
                "change_pct_1d": _chg_if_valid(q),
                "source": q.get("source") or str(g.get("source") or "UNKNOWN").upper(),
                "stale_quote": bool(q.get("stale_quote")),
                "gex_stale": bool(g.get("stale")),
                "gex": {
                    "regime": x_regime,
                    "net_gex_usd_per_1pct": x_net,
                    "gamma_flip": x_flip,
                    "call_wall": x_cw,
                    "put_wall": x_pw,
                    **gex_confidence(g, strict_scope=False),
                },
                "intraday_gex": {
                    "regime": xi_reg,
                    "net_gex_usd_per_1pct": xi_net,
                    "gamma_flip": xi_flip,
                    "call_wall": xi_cw,
                    "put_wall": xi_pw,
                    **gex_confidence(g, prefer_intraday=True, strict_scope=True),
                },
            }

        # Index trade structure (VWAP / OR / PDH-PDL / EM guard / timing gates / swing rules).
        # 30s structural cache inside; trigger dispatch is deduped per (symbol, rule, side, day).
        try:
            from src.logic.index_trade_engine import dispatch_signals, get_index_setup, prefetch_ivr_batch

            prefetch_ivr_batch(ETF_SYMBOLS + CASH_INDEX_PLAN_SYMBOLS)

            equity = dry_powder_total = vix_price = None
            if not os.getenv("PYTEST_CURRENT_TEST"):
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
                rec = etf_records.get(sym) if sym in ETF_SYMBOLS else index_gex.get(sym)
                rec = rec or {}
                s = float(rec.get("spot") or 0.0)
                if s <= 0:
                    return sym, None
                ig_rec = rec.get("intraday_gex") or {}
                eff_gex = ig_rec if ig_rec.get("regime") not in (None, "UNKNOWN") else rec.get("gex")
                setup = get_index_setup(sym, spot=s, gex=eff_gex,
                                        swing_gex=rec.get("gex"),
                                        vix=vix_price, equity=equity, dry_powder=dry_powder_total)
                if setup:
                    dispatch_signals(sym, setup)
                return sym, setup

            plan_syms = ETF_SYMBOLS + tuple(s for s in CASH_INDEX_PLAN_SYMBOLS if s in index_gex)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(plan_syms)) as ex:
                for sym, setup in ex.map(_index_setup, plan_syms):
                    if setup:
                        target = etf_records if sym in ETF_SYMBOLS else index_gex
                        target[sym]["index_setup"] = setup
        except Exception as e_is:
            logger.debug(f"index setup attach failed: {e_is}")

        regime_meta = get_regime_config(regime_code)
        intraday_code, intraday_text = _classify_intraday_regime(
            etf_records, spy_chg=spy_chg, qqq_chg=qqq_chg, semi_lead=semi_lead, breadth_lead=breadth_lead
        )
        intraday_meta = get_regime_config(intraday_code)
        eff_meta = intraday_meta if intraday_code != "UNKNOWN" else regime_meta
        active_trades = _aggregate_active_trades(etf_records, index_gex=index_gex)

        now_utc_iso = datetime.now(timezone.utc).isoformat()
        matrix = {
            "timestamp": now_utc_iso,
            "as_of_et": _et_clock(now_utc_iso),
            "is_rth": _rth_now(),
            "descriptive_only": True,
            "measured_verdict": regime_meta["measured_verdict"],
            "master_regime": regime_code,
            "master_regime_name": regime_meta["display_name"],
            "master_regime_short": regime_meta["short_title"],
            "master_summary": regime_text,
            "regime_config": regime_meta,
            "intraday_regime": intraday_code,
            "intraday_regime_name": intraday_meta["display_name"],
            "intraday_regime_short": intraday_meta["short_title"],
            "intraday_summary": intraday_text,
            "intraday_regime_config": intraday_meta,
            "active_trades": active_trades,
            "strategy_guidance": {
                "descriptive_only": True,
                "condor_verdict": eff_meta["condor_verdict"],
                "condor_badge": eff_meta["condor_badge"],
                "prohibited": eff_meta["prohibited_strategies"],
                "prohibited_why": eff_meta["prohibited_reason"],
                "favored": eff_meta["favored_strategies"],
                "tactical_rule": eff_meta["tactical_rule"],
                "volatility_score": eff_meta["volatility_score"],
                "volatility_label": eff_meta["volatility_label"],
            },
            "semi_lead_spread": semi_lead,
            "breadth_lead_spread": breadth_lead,
            "etfs": etf_records,
            "index_gex": index_gex,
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
            if need_gex:
                _LAST_GEX_ATTEMPT = done_ts
                if has_any_gex:
                    _LAST_GEX_POLL = done_ts
            if need_options:
                _LAST_OPTIONS_ATTEMPT = done_ts
                if has_any_opt:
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
    global _CACHED_MATRIX, _LAST_FLOW_POLL, _LAST_GEX_ATTEMPT, _LAST_OPTIONS_ATTEMPT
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
                    mtime = DISK_CACHE_PATH.stat().st_mtime
                except OSError:
                    mtime = time.time()
                _LAST_FLOW_POLL = mtime
                disk_etfs = disk_data.get("etfs") or {}
                disk_gex_recs = {**(disk_data.get("index_gex") or {}), **disk_etfs}
                for sym in ETF_SYMBOLS + CASH_INDEX_GEX_SYMBOLS:
                    rec = disk_gex_recs.get(sym) or {}
                    if sym not in _GEX_STORE:
                        gx_r = _gex_from_record(rec)
                        if gx_r:
                            _GEX_STORE[sym] = gx_r
                    if sym in ETF_SYMBOLS and sym not in _OPTIONS_FLOW_STORE and rec.get("options_flow"):
                        _OPTIONS_FLOW_STORE[sym] = rec["options_flow"]
                if _GEX_STORE and _LAST_GEX_ATTEMPT <= 0:
                    _LAST_GEX_ATTEMPT = mtime
                if _OPTIONS_FLOW_STORE and _LAST_OPTIONS_ATTEMPT <= 0:
                    _LAST_OPTIONS_ATTEMPT = mtime
            return disk_data

    return poll_cycle(force_flow=force_refresh, force_gex=force_refresh)


def get_etf_matrix_with_fallback(force_refresh: bool = False, stale_ok_sec: float = 900.0) -> Dict[str, Any]:
    """Matrix accessor that never blanks or stalls the desk: reuses a <20s dedicated-scanner
    disk snapshot on force=true, bounds live refreshes to 6.5s when a fallback exists, and
    serves the last good matrix (up to stale_ok_sec) if providers are down."""
    if force_refresh:
        recent = _load_disk_cache(max_age=20.0)
        if recent and all(
            float(((recent.get("etfs") or {}).get(s) or {}).get("spot") or 0) > 0
            and (((recent.get("etfs") or {}).get(s) or {}).get("gex") or {}).get("regime") not in (None, "UNKNOWN")
            for s in ETF_SYMBOLS
        ) and all(
            s not in (recent.get("index_gex") or {}) or bool((recent["index_gex"][s] or {}).get("index_setup"))
            for s in CASH_INDEX_PLAN_SYMBOLS
        ):
            with _LOCK:
                global _CACHED_MATRIX
                _CACHED_MATRIX = recent
            return recent

    fallback = _CACHED_MATRIX or _load_disk_cache(max_age=stale_ok_sec)
    if fallback is not None and not os.getenv("PYTEST_CURRENT_TEST"):
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            mat = pool.submit(get_etf_matrix, force_refresh).result(timeout=8.5)
        except Exception:
            fallback = _load_disk_cache(max_age=stale_ok_sec) or fallback
            return {**fallback, "stale": True}
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    else:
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
    if mat.get("intraday_regime") and mat.get("intraday_regime") != "UNKNOWN":
        lines.insert(
            2,
            f"0DTE Intraday Regime: {mat['intraday_regime']} ({mat.get('intraday_regime_name', '')}) — {mat.get('intraday_summary', '')}",
        )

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
            cp = idx.get("condor_plan") or {}
            if cp.get("state") in ("TRIGGERED", "ARMED"):
                co = cp.get("option") or {}
                c_legs = (f" {co.get('legs_label')} credit ${float(co['mid_credit']):.2f} "
                          f"max loss ${float(co['max_loss']):.0f}" if co.get("priced") else "")
                lines.append(
                    f"   0DTE Condor: {cp['state']}{c_legs} [{cp.get('verdict', 'UNMEASURED')}] {cp.get('why', '')}"
                )
            lines.append(sw_line)
            scp = idx.get("swing_condor") or {}
            if scp.get("state") in ("TRIGGERED", "ARMED"):
                sco = scp.get("option") or {}
                sc_legs = (f" {sco.get('legs_label')} credit ${float(sco['mid_credit']):.2f} "
                           f"max loss ${float(sco['max_loss']):.0f}" if sco.get("priced") else "")
                lines.append(
                    f"   Swing Condor (14-45DTE): {scp['state']}{sc_legs} [{scp.get('verdict', 'UNMEASURED')}] {scp.get('why', '')}"
                )

    # Cash-index gamma sidecar: SPX/NDX carry the deepest dealer-gamma books in the world
    # (no volume/flow tape exists for a cash index, so there is no structure block).
    def _gex_scope_str(g: Dict[str, Any]) -> str:
        regime = g.get("regime", "UNKNOWN")
        flip = g.get("gamma_flip")
        flip_str = f"${float(flip):.2f}" if flip is not None else "None"
        cw, pw = g.get("call_wall"), g.get("put_wall")
        cw_str = f"${float(cw):.1f}" if cw is not None else "None"
        pw_str = f"${float(pw):.1f}" if pw is not None else "None"
        return f"{regime} (Flip: {flip_str}) | Call Wall: {cw_str} | Put Wall: {pw_str}"

    for sym in CASH_INDEX_GEX_SYMBOLS:
        ix = (mat.get("index_gex") or {}).get(sym) or {}
        if not ix:
            continue
        spot = float(ix.get("spot") or 0.0)
        chg_str = f" ({float(ix['change_pct_1d']):+.2f}%)" if ix.get("change_pct_1d") is not None else ""
        stale_tag = " [stale]" if (ix.get("gex_stale") or ix.get("stale_quote")) else ""
        parts = []
        ig = ix.get("intraday_gex") or {}
        if ig.get("regime") and ig.get("regime") != "UNKNOWN":
            parts.append(f"0-1DTE: {_gex_scope_str(ig)}")
        g = ix.get("gex") or {}
        if g.get("regime") and g.get("regime") != "UNKNOWN":
            parts.append(f"45DTE: {_gex_scope_str(g)}")
        if parts:
            lines.append(f"• {sym} (cash index): ${spot:.2f}{chg_str}{stale_tag} | " + " | ".join(parts))
            c_idx = ix.get("index_setup") or {}
            if c_idx:
                def _cf(v):
                    return f"${float(v):.2f}" if v is not None else "n/a"
                c_gate = c_idx.get("timing_gate") or {}
                c_ip = c_idx.get("intraday_plan") or {}
                c_em = c_idx.get("em") or {}
                c_em_str = f" | EM ±${c_em['dollar']:.2f}" if c_em.get("priced") else ""
                c_em_used = f" ({c_ip.get('em_used_pct'):.0f}% used)" if c_ip.get("em_used_pct") is not None else ""
                lines.append(
                    f"   Index Struct: OR {_cf(c_idx.get('or_low'))}-{_cf(c_idx.get('or_high'))}"
                    f" | PD {_cf(c_idx.get('pdl'))}/{_cf(c_idx.get('pdh'))} | VWAP/RVOL n/a (cash index)"
                    f"{c_em_str}{c_em_used} | Gate: {c_gate.get('label', 'n/a')} | Intraday: {c_ip.get('state', 'n/a')}"
                )
                c_cp = c_idx.get("condor_plan") or {}
                if c_cp.get("state") in ("TRIGGERED", "ARMED"):
                    c_co = c_cp.get("option") or {}
                    c_legs = (f" {c_co.get('legs_label')} credit ${float(c_co['mid_credit']):.2f} "
                              f"max loss ${float(c_co['max_loss']):.0f}" if c_co.get("priced") else "")
                    lines.append(f"   0DTE Condor: {c_cp['state']}{c_legs} [{c_cp.get('verdict', 'UNMEASURED')}] {c_cp.get('why', '')}")
                c_sp = c_idx.get("swing_plan") or {}
                if c_sp.get("state"):
                    c_sw = f"   Swing (14-45DTE): {c_sp.get('state', 'n/a')}"
                    if c_sp.get("state") == "TRIGGERED":
                        c_sw += (f" {c_sp.get('rule')} {c_sp.get('side')} E {_cf(c_sp.get('entry'))} "
                                 f"S {_cf(c_sp.get('stop'))} T1 {_cf(c_sp.get('target_1'))} R:R {c_sp.get('rr')}")
                    lines.append(f"{c_sw} [{c_sp.get('verdict', 'UNMEASURED')}] {c_sp.get('why', '')}")

    return "\n".join(lines)


def _classify_flow_bias(pc: float, put_pct: int) -> Tuple[bool, bool]:
    """Single source of truth for (is_bearish, is_bullish) across top banner, digest bullets, and 0DTE card."""
    call_pct = 100 - put_pct
    is_bear = ((pc >= 1.20 and put_pct >= 52) or (put_pct >= 58 and pc >= 0.95)) and call_pct < 58
    is_bull = (not is_bear) and (((pc <= 0.82 and call_pct >= 52) or (call_pct >= 58 and pc <= 1.05)) and put_pct < 58)
    return is_bear, is_bull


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

    # GEX context resolved via 0-1 DTE priority for 0DTE flow synthesis
    try:
        from src.data.gex import fetch_gex
        gex = fetch_gex(sym)
        regime, flip, cw, pw, _ = _resolve_gex_profile(gex, prefer_intraday=True)
    except Exception:
        regime, flip, cw, pw = "UNKNOWN", None, None, None

    bullets = []
    is_bear_flow, is_bull_flow = _classify_flow_bias(pc, put_pct)

    # 1. Flow Bias & Sentiment (heuristic, unmeasured)
    if is_bear_flow:
        bullets.append({
            "title": "Flow Bias & Sentiment (Heuristic)",
            "tag": "PUT-HEAVY · UNMEASURED",
            "tone": "red",
            "text": f"P/C {pc:.2f} with {put_pct}% of session premium in puts (${put_prem/1e6:.1f}M Puts vs ${call_prem/1e6:.1f}M Calls on {put_vol:,} vs {call_vol:,} contracts). Heuristic read — no measured edge."
        })
    elif is_bull_flow:
        bullets.append({
            "title": "Flow Bias & Sentiment (Heuristic)",
            "tag": "CALL-HEAVY · UNMEASURED",
            "tone": "green",
            "text": f"P/C {pc:.2f} with {call_pct}% of session premium in calls (${call_prem/1e6:.1f}M Calls vs ${put_prem/1e6:.1f}M Puts on {call_vol:,} vs {put_vol:,} contracts). Heuristic read — no measured edge."
        })
    else:
        bullets.append({
            "title": "Flow Bias & Sentiment (Heuristic)",
            "tag": "BALANCED · UNMEASURED",
            "tone": "amber",
            "text": f"P/C {pc:.2f}. Premium split: {call_pct}% Calls (${call_prem/1e6:.1f}M) vs {put_pct}% Puts (${put_prem/1e6:.1f}M). Heuristic read — no measured edge."
        })

    # 2. Whale clusters
    if top_whales:
        whale_strs = []
        for w in top_whales:
            s_val = float(w.get("strike") or 0.0)
            p_val = float(w.get("premium") or 0.0)
            voi_val = float(w.get("vol_to_oi") or 1.0)
            oi_val = float(w.get("open_interest") or 0.0)
            voi_txt = f"{voi_val:.1f}x vol/OI" if oi_val > 0 else "session volume (OI 0)"
            cp = str(w.get("c_p") or w.get("type") or "").strip()
            side = str(w.get("side") or "Mid").strip()
            whale_strs.append(f"${s_val:.0f} {cp} (${p_val/1e6:.1f}M session notional · {voi_txt} · last print {side})")

        ask_calls = sum(1 for w in top_whales if str(w.get("c_p") or w.get("type") or "").strip().lower() == "call" and str(w.get("side") or "") in ("Ask", "Above"))
        ask_puts = sum(1 for w in top_whales if str(w.get("c_p") or w.get("type") or "").strip().lower() == "put" and str(w.get("side") or "") in ("Ask", "Above"))
        if ask_calls > ask_puts:
            aggr_note = "the largest last prints were at the Ask on Calls"
        elif ask_puts > ask_calls:
            aggr_note = "the largest last prints were at the Ask on Puts"
        elif ask_calls > 0:
            aggr_note = "the largest last prints were Ask-side across Calls and Puts"
        else:
            aggr_note = "the largest last prints were at Mid/Bid"
        bullets.append({
            "title": "Largest Session-Notional Contracts",
            "tag": f"{len(top_whales)} LARGEST SESSION-NOTIONAL",
            "tone": "orange",
            "text": f"Largest cumulative session notional (descriptive, unmeasured — not 'smart money'): {', '.join(whale_strs)}. Side is the last print's location vs the current quote; {aggr_note}."
        })

    # 3. Dealer Gamma (GEX) Mechanics
    above_flip = False
    if flip is not None and flip > 0 and spot > 0:
        dist_pct = ((spot - flip) / flip) * 100
        above_flip = dist_pct >= 0
        if regime == "SHORT_GAMMA":
            gex_mech = (
                "In negative dealer gamma above flip, dealers chase rallies by buying delta, amplifying upside velocity."
                if above_flip else
                "In negative dealer gamma below flip, dealers hedge declines by selling delta, amplifying downside velocity."
            )
        else:
            gex_mech = "In positive dealer gamma, market makers dampen volatility by buying dips and selling into rallies."
        bullets.append({
            "title": "Dealer GEX & Volatility Regime",
            "tag": f"{regime} ({'ABOVE' if above_flip else 'BELOW'} FLIP)",
            "tone": "purple" if regime == "SHORT_GAMMA" else "cyan",
            "text": f"Spot (${spot:.2f}) is trading {abs(dist_pct):.2f}% {'above' if above_flip else 'below'} the ${flip:.2f} 0-1 DTE Gamma Flip in {regime}. {gex_mech} Dealer sign is assumed, not observed; walls are reference levels, not support/resistance."
        })
    else:
        bullets.append({
            "title": "Dealer GEX & Volatility Regime",
            "tag": regime,
            "tone": "purple",
            "text": f"0-1 DTE dealer gamma posture is {regime}. Dealer sign is assumed, not observed; this is descriptive context, not a trade gate."
        })

    # 4. Tape context (All 4 Dealer x Flow Quadrants) — descriptive only, never a signal
    lead_strike = float(top_whales[0].get("strike") or 0.0) if top_whales else 0.0
    strike_lead = f"${lead_strike:.0f}" if lead_strike > 0 else "underlying"

    if regime == "SHORT_GAMMA" and is_bear_flow:
        action_text = f"Put-heavy tape in -GEX (unmeasured). Largest put session notional sits at {strike_lead}; -GEX can amplify moves in either direction. Reference only — not a directional signal."
    elif regime == "SHORT_GAMMA" and is_bull_flow:
        flip_ctx = f"Spot above ${flip:.2f} Gamma Flip" if above_flip and flip else (f"Spot below ${flip:.2f} Gamma Flip" if flip else "Short-gamma tape")
        action_text = f"Call-heavy tape in -GEX (unmeasured). {flip_ctx}; -GEX can amplify moves in either direction. Reference only — not a directional signal."
    elif regime == "LONG_GAMMA" and is_bull_flow:
        action_text = f"Call-heavy tape in +GEX (unmeasured). Largest call session notional sits at {strike_lead}; positive dealer gamma dampens moves. Reference only — not a directional signal."
    elif regime == "LONG_GAMMA" and is_bear_flow:
        action_text = f"Put-heavy tape in +GEX (unmeasured). Largest put session notional sits at {strike_lead}; positive dealer gamma dampens moves. Reference only — not a directional signal."
    else:
        action_text = "Two-way tape (unmeasured). No flow imbalance and no measured edge; walls are reference levels, not trade levels."

    bullets.append({
        "title": "Tape Context & Reference Levels",
        "tag": "DESCRIPTIVE CONTEXT — NOT A SIGNAL",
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
    try:
        as_of_et = str(flow_data.get("as_of") or "")[:8]
        if len(as_of_et) == 8:
            zero_dte["time_et"] = as_of_et
        if zero_dte.get("verdict") in ("TAKE_CALLS", "TAKE_PUTS", "TAKE_CONDOR"):
            from src.tracking.forward_log import record_forward_observation

            record_forward_observation("OPTIONS_FLOW_0DTE", sym, zero_dte)
    except Exception as e_zd:
        logger.debug(f"0DTE forward log failed for {sym}: {e_zd}")

    return {
        "status": "ok",
        "ticker": sym,
        "provider": "Deterministic Flow Engine (descriptive, unmeasured)",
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

    # 2. Unified flow-bias rule (matches top banner & digest bullets — never contradicts itself)
    is_bearish, is_bullish = _classify_flow_bias(pc, put_pct)

    _plan_syms = ETF_SYMBOLS + CASH_INDEX_PLAN_SYMBOLS
    _idx_src = (
        (((_CACHED_MATRIX or {}).get("etfs") or {}).get(sym) or {})
        if sym in ETF_SYMBOLS
        else (((_CACHED_MATRIX or {}).get("index_gex") or {}).get(sym) or {})
    )
    idx_cached = _idx_src.get("index_setup") if sym in _plan_syms else None
    if idx_cached is None and sym in _plan_syms and spot > 0 and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from src.logic.index_trade_engine import get_index_setup

            idx_cached = get_index_setup(sym, spot=spot, gex={"regime": regime, "gamma_flip": flip, "call_wall": cw, "put_wall": pw})
        except Exception:
            idx_cached = None

    # Enforce Big-4 timing gates & EM exhaustion FIRST — but keep 09:30-09:45 OR_FORMING open so live 0DTE contracts show at the bell!
    is_or_forming = False
    if idx_cached:
        gate = idx_cached.get("timing_gate") or {}
        ip = idx_cached.get("intraday_plan") or {}
        is_or_forming = gate.get("code") == "OR_FORMING"
        if gate.get("allowed") is False and not is_or_forming:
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

    # Balanced tape -> propose live 0DTE Iron Condor when +GEX condor_plan is priced (including 09:30-09:45 provisional open condor), else stand aside
    if not is_bearish and not is_bullish:
        cp = (idx_cached or {}).get("condor_plan") or {}
        co = cp.get("option") or {}
        condor_ready = cp.get("state") == "TRIGGERED" or (is_or_forming and cp.get("state") == "ARMED")
        if condor_ready and co.get("priced"):
            cp_h = cp.get("horizon") or expiry_label
            open_tag = " · OR FORMING" if is_or_forming else ""
            return {
                "verdict": "TAKE_CONDOR",
                "verdict_label": f"{cp_h} IRON CONDOR{open_tag} (UNMEASURED)",
                "conviction": 4,
                "measured": False,
                "play": f"{sym} {cp_h} {co['legs_label']} Iron Condor",
                "side": "CONDOR",
                "expiry": cp_h,
                "strike": round(spot, 0) if spot > 0 else 0,
                "contract_price": co.get("mid_credit"),
                "entry_px": round(spot, 2),
                "stop_px": 0.0,
                "target_px": 0.0,
                "option": co,
                "date": _now_et("%Y-%m-%d"),
                "time_et": _now_et("%H:%M:%S"),
                "entry": f"${float(co['mid_credit']):.2f} net credit (Spot ${spot:.2f})",
                "stop": f"<${co['put_short_strike']:g} or >${co['call_short_strike']:g} (5m close)",
                "target1": f"50% credit (${float(co['take_profit_debit']):.2f}) · BE ${float(co['lower_breakeven']):.2f}-${float(co['upper_breakeven']):.2f}",
                "time_box": cp.get("time_box", "50% credit take-profit or flat by 3:30 PM ET"),
                "why": cp.get("why") or f"Balanced tape (P/C {pc:.2f}) in 0DTE +GEX: sell {co['legs_label']} outside walls/OR.",
                "kill_it_if": f"Spot 5m candle closes outside ${co['put_short_strike']:g}-${co['call_short_strike']:g} or RVOL breaks Opening Range.",
            }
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

    # Determine strike
    if best:
        chosen_strike = float(best.get("strike") or spot)
        chosen_price = float(best["price"]) if best.get("price") else None
        chosen_prem_m = float(best.get("premium") or 0.0) / 1e6
        chosen_voi = float(best.get("vol_to_oi") or 1.0)
        chosen_oi = float(best.get("open_interest") or 0.0)
        chosen_side = str(best.get("side") or "Mid")
        voi_txt = f"{chosen_voi:.1f}x session volume/OI" if chosen_oi > 0 else "session volume (OI 0)"
        whale_context = f"${chosen_prem_m:.1f}M cumulative session notional at the ${chosen_strike:.0f} strike (last print {chosen_side}; {voi_txt})"
    else:
        chosen_strike = round(spot, 0) if spot > 0 else 0
        chosen_price = None
        whale_context = f"ATM {target_side} strike"

    if is_bearish:
        verdict_label = "PUT FLOW BIAS (UNMEASURED)"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}P reference"
        entry_str = f"${spot:.2f} (reference spot)" if spot > 0 else "Reference"
        used_flip = bool(flip and flip > spot and (flip - spot) / spot <= 0.015)
        if used_flip:
            stop_px, stop_str = float(flip), f"${flip:.2f} (Gamma Flip reference · dealer sign assumed)"
        else:
            stop_px = spot + max(1.5, spot * 0.004)
            stop_str = f"${stop_px:.2f} (5m close invalidation)" if spot > 0 else "--"

        if pw and pw < spot and (spot - pw) / spot <= 0.03:
            t1_px, t1_str = float(pw), f"${pw:.2f} (Put Wall reference)"
        else:
            t1_px = spot - max(2.5, spot * 0.006)
            t1_str = f"${t1_px:.2f} (reference extension)" if spot > 0 else "--"

        why_text = f"Descriptive tape read (unmeasured, 0-1 DTE GEX {regime}): put activity concentrated in {whale_context}. Reference only — not a trade signal."
        kill_lvl = f"${stop_px:.2f} ({'Gamma Flip reference' if used_flip else '5m invalidation'})" if spot > 0 else "entry resistance"
        kill_text = f"Spot 5m candle closes back above {kill_lvl} on volume. This invalidates the tape read; it is not a trade stop."
        conviction = 4

    else:
        verdict_label = "CALL FLOW BIAS (UNMEASURED)"
        play_name = f"{sym} {expiry_label} ${chosen_strike:.0f}C reference"
        entry_str = f"${spot:.2f} (reference spot)" if spot > 0 else "Reference"
        used_flip = bool(flip and flip < spot and (spot - flip) / spot <= 0.015)
        if used_flip:
            stop_px, stop_str = float(flip), f"${flip:.2f} (Gamma Flip reference · dealer sign assumed)"
        else:
            stop_px = spot - max(1.5, spot * 0.004)
            stop_str = f"${stop_px:.2f} (5m close invalidation)" if spot > 0 else "--"

        if cw and cw > spot and (cw - spot) / spot <= 0.03:
            t1_px, t1_str = float(cw), f"${cw:.2f} (Call Wall reference)"
        else:
            t1_px = spot + max(2.5, spot * 0.006)
            t1_str = f"${t1_px:.2f} (reference extension)" if spot > 0 else "--"

        why_text = f"Descriptive tape read (unmeasured, 0-1 DTE GEX {regime}): call activity concentrated in {whale_context}. Reference only — not a trade signal."
        kill_lvl = f"${stop_px:.2f} ({'Gamma Flip reference' if used_flip else '5m invalidation'})" if spot > 0 else "entry support"
        kill_text = f"Spot 5m candle closes back below {kill_lvl} on volume. This invalidates the tape read; it is not a trade stop."
        conviction = 4

    if is_or_forming:
        verdict_label = f"{verdict_label.replace(' (UNMEASURED)', '')} · OPENING DRIVE (UNMEASURED)"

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
        "entry_px": round(spot, 2),
        "stop_px": round(stop_px, 2),
        "target_px": round(t1_px, 2),
        "date": _now_et("%Y-%m-%d"),
        "time_et": _now_et("%H:%M:%S"),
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
        first = True
        try:
            while True:
                try:
                    mat = poll_cycle(force_flow=first, force_gex=first)
                    first = False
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


