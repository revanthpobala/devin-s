"""The single rulebook. The desk, the paper agent and the deep-research gate all read these; the LLM trades by the same rules as the user.

Earnings is not a blackout. Entries are taken through earnings, so a plan must state a stance and the evidence for it.
Stops follow Pine when Pine has a valid plan, otherwise the plan's own structural stop no tighter than STOP_ATR_MIN.
Size is 100 shares, or an option at the chain mid; dollar risk is information, not a cap.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

from src.tracking.rr_config import (  # noqa: F401  (single copy, re-exported)
    GREEN_RR,
    MIN_STOP_DIST_EXEMPT_LANES,
    MIN_STOP_DIST_PCT,
    MIN_STOP_DIST_START_DATE,
    STOP_ATR_MAX_SWING,
    STOP_ATR_MIN,
    STOP_ATR_MIN_CLOSE,
    STOP_ATR_MIN_HIGH_VOL,
    STOP_ATR_MIN_SQUEEZE,
    min_rr,
)

SHARES_PER_TRADE = 100
T1_MAX_EXPECTED_MOVE_MULT = 1.5
EARNINGS_WINDOW_BARS = 21
EARNINGS_STANCES = ("HOLD_THROUGH", "EXIT_BEFORE", "EARNINGS_PLAY")
TICKET_GOOD_TIL_SESSIONS = 10
# Measured (near_zone_lane.py --bounce, full_v4_av2, in zone & R:R at market >= 2): reaching entry + 1.0 ATR before the
# stop within 10 bars beats break-even in all four eras and both ticker halves (43.5% vs 41.2%). Shorter windows do not.
BOUNCE_ATR = 1.0
BOUNCE_BARS = 10


def earnings_gate(days_to_earnings: Optional[int]) -> str:
    """Gate string for triage payloads. Earnings is context, never FAIL or CAUTION."""
    return "UNKNOWN" if days_to_earnings is None else "PASS"


def earnings_in_window(days_to_earnings: Optional[int]) -> bool:
    return days_to_earnings is not None and 0 <= days_to_earnings <= EARNINGS_WINDOW_BARS


def normalize_stance(raw: object) -> Optional[str]:
    s = str(raw or "").strip().upper().replace(" ", "_").replace("-", "_")
    return s if s in EARNINGS_STANCES else None


DEFAULT_RISK_BUDGET_USD = 500.0


def compute_position_shares(
    entry: float,
    stop: float,
    risk_budget_usd: float = DEFAULT_RISK_BUDGET_USD,
    min_shares: int = 1,
    max_shares: int = 500,
) -> int:
    """Position sizing by dollar risk: Risk per trade is set by position size, not by squeezing the stop.
    If the natural stop is wide, cut share count until dollar risk is the same. Never above the
    per-name notional cap, so this agrees with the layered plan's share count.
    """
    try:
        e = float(entry or 0.0)
        s = float(stop or 0.0)
        rb = float(risk_budget_usd or DEFAULT_RISK_BUDGET_USD)
    except (TypeError, ValueError):
        return SHARES_PER_TRADE
    if e <= s or s <= 0 or e <= 0:
        return SHARES_PER_TRADE
    risk_per_share = max(e - s, 0.01)
    shares = min(int(rb / risk_per_share), max_shares_by_notional(e))
    return max(min_shares, min(shares, max_shares))


def _dw_get_num(dw: Optional[Dict[str, Any]], *keys: str) -> Optional[float]:
    if not dw or not isinstance(dw, dict):
        return None
    lower = {str(k).lower(): v for k, v in dw.items()}
    for k in keys:
        v = dw.get(k)
        if v is None:
            v = lower.get(k.lower())
        if v is not None:
            try:
                f = float(v)
                if math.isfinite(f):
                    return f
            except (TypeError, ValueError):
                continue
    return None


def _is_compressed_dw(dw: Optional[Dict[str, Any]]) -> bool:
    if not dw:
        return False
    hv_lo = _dw_get_num(dw, "hv20_low", "HV20 Low Causal (Stagnation Flag)", "HV20 Low (Stagnation Flag)")
    en_st = _dw_get_num(dw, "energy_state", "Energy State 3 Exp 2 Warm 1 Sqz 0 Dorm")
    return bool((hv_lo is not None and hv_lo >= 1.0) or (en_st is not None and int(round(en_st)) == 1))


def dynamic_swing_atr_floor(
    atr_pct: Optional[float] = None,
    hv20_low: bool = False,
    close_only: bool = True,
) -> float:
    """Volatility-regime minimum stop distance (in Daily ATR14 units) from planned fill."""
    if atr_pct is not None and atr_pct >= 0.04:
        return STOP_ATR_MIN_HIGH_VOL if close_only else 1.50
    if hv20_low or (atr_pct is not None and 0 < atr_pct < 0.022):
        return STOP_ATR_MIN_SQUEEZE if close_only else 1.10
    return STOP_ATR_MIN_CLOSE if close_only else STOP_ATR_MIN


def compute_dynamic_stop(
    entry: float,
    atr: float,
    side: str = "LONG",
    horizon: str = "SWING",
    dw: Optional[Dict[str, Any]] = None,
    lane: Optional[str] = None,
    zone_low: float = 0.0,
    zone_high: float = 0.0,
    pine_stop: float = 0.0,
    swing_low_10d: float = 0.0,
    close_only: bool = True,
    # Intraday / 0DTE 5m structure inputs
    or_low: Optional[float] = None,
    or_high: Optional[float] = None,
    vwap: Optional[float] = None,
    session_lod: Optional[float] = None,
    session_hod: Optional[float] = None,
    em_dollar: Optional[float] = None,
    wall: Optional[float] = None,
    setup_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Unified multi-horizon dynamic stop engine (Timeframe x Structural Anchor x Trigger Basis)."""
    side_u = str(side or "LONG").upper()
    hor_u = str(horizon or "SWING").upper()
    dir_s = 1.0 if side_u == "LONG" else -1.0
    e_px = float(entry or 0.0)
    a_val = float(atr or 0.0)

    # ── Horizon A: 0DTE / INTRADAY (5-minute ATR + OR/VWAP/EM) ───────────────────
    if hor_u in ("INTRADAY", "0DTE", "1DTE", "0-2 DTE"):
        a5 = a_val if a_val > 0 else max(
            ((float(or_high) - float(or_low)) / 2.5) if (or_high and or_low and float(or_high) > float(or_low)) else 0.0,
            e_px * 0.0015,
        )
        em_d = float(em_dollar or 0.0)
        max_dist = min(1.50 * a5, 0.35 * em_d) if em_d > 0 else (1.50 * a5)
        min_dist = max(1.00 * a5, e_px * 0.0015)
        if max_dist < min_dist:
            max_dist = min_dist

        st_type = str(setup_type or "").upper()
        anchor_name = "5M_ATR_FLOOR"
        raw_st = e_px - dir_s * 1.25 * a5
        if side_u == "LONG":
            if st_type == "OPENING_DRIVE":
                refs = [x for x in (session_lod, vwap) if x and float(x) < e_px]
                if refs:
                    raw_st = min(float(x) for x in refs) - 0.15 * a5
                    anchor_name = "OPEN_LOD_VWAP"
            elif st_type in ("GEX_WALL_FADE", "V_RECLAIM_LONG"):
                refs = [x for x in (wall, vwap, session_lod) if x and float(x) < e_px]
                if refs:
                    raw_st = max(float(x) for x in refs) - 0.15 * a5
                    anchor_name = "VWAP_WALL"
            elif or_low and or_high and float(or_high) > float(or_low):
                orl_f, orh_f = float(or_low), float(or_high)
                or_w = orh_f - orl_f
                or_mid = 0.5 * (orl_f + orh_f)
                if em_d > 0 and or_w > 0.60 * em_d:
                    ref = min(float(vwap), or_mid) if (vwap and float(vwap) < e_px) else or_mid
                    raw_st = ref - 0.20 * a5
                    anchor_name = "VWAP_OR_MID"
                else:
                    raw_st = orl_f - 0.15 * a5
                    anchor_name = "OR_LOW"
            dist = max(min_dist, min(max_dist, e_px - raw_st))
            stop_px = round(e_px - dist, 2)
        else:
            if st_type == "OPENING_DRIVE":
                refs = [x for x in (session_hod, vwap) if x and float(x) > e_px]
                if refs:
                    raw_st = max(float(x) for x in refs) + 0.15 * a5
                    anchor_name = "OPEN_HOD_VWAP"
            elif st_type == "GEX_WALL_FADE":
                refs = [x for x in (wall, vwap, session_hod) if x and float(x) > e_px]
                if refs:
                    raw_st = min(float(x) for x in refs) + 0.15 * a5
                    anchor_name = "VWAP_WALL"
            elif or_low and or_high and float(or_high) > float(or_low):
                orl_f, orh_f = float(or_low), float(or_high)
                or_w = orh_f - orl_f
                or_mid = 0.5 * (orl_f + orh_f)
                if em_d > 0 and or_w > 0.60 * em_d:
                    ref = max(float(vwap), or_mid) if (vwap and float(vwap) > e_px) else or_mid
                    raw_st = ref + 0.20 * a5
                    anchor_name = "VWAP_OR_MID"
                else:
                    raw_st = orh_f + 0.15 * a5
                    anchor_name = "OR_HIGH"
            dist = max(min_dist, min(max_dist, raw_st - e_px))
            stop_px = round(e_px + dist, 2)

        return {
            "stop": stop_px, "anchor": anchor_name,
            "basis": f"{anchor_name} (5m close, cat 1.75R)",
            "width_atr": round(abs(e_px - stop_px) / a5, 2) if a5 > 0 else None,
            "k_min": round(min_dist / a5, 2) if a5 > 0 else 1.0,
            "close_only": True, "stop_mode": "5M_CLOSE", "catastrophic_r": 1.75,
            "prefer_spread": False,
        }

    # ── Horizon C: POSITION / RS-CORE / LEAPS (Weekly structural MA) ─────────────
    if hor_u in ("POSITION", "CORE", "RS_CORE", "LEAPS"):
        ma50 = _dw_get_num(dw, "ma50", "MA 50 Mid", "sma50")
        w150 = _dw_get_num(dw, "weinstein", "Weinstein MA 150")
        ma200 = _dw_get_num(dw, "ma200", "MA 200 Slow", "sma200")
        buf = 0.50 * a_val if a_val > 0 else e_px * 0.02
        if hor_u == "LEAPS" and ma200 and ma200 < e_px:
            st_p, anc = round(ma200 - buf, 2), "SMA200_WEEKLY"
        else:
            refs = [x for x in (w150, ma200, ma50) if x and x < e_px]
            st_p = round(min(refs) - buf, 2) if refs else round(e_px * 0.88, 2)
            anc = "WEINSTEIN_CORE" if refs else "CORE_12PCT"
        return {
            "stop": st_p, "anchor": anc, "basis": f"{anc} (weekly close)",
            "width_atr": round(abs(e_px - st_p) / a_val, 2) if a_val > 0 else None,
            "k_min": 0.50, "close_only": True, "stop_mode": "WEEKLY_CLOSE",
            "catastrophic_r": None, "prefer_spread": hor_u == "LEAPS",
        }

    # ── Horizon B: SWING (Daily ATR14 x Structural Support x Close-Confirmed) ────
    if e_px <= 0 or a_val <= 0:
        fb = round(pine_stop, 2) if pine_stop > 0 else round(e_px * (0.95 if side_u == "LONG" else 1.05), 2)
        return {"stop": fb, "anchor": "FALLBACK", "basis": "fallback", "width_atr": None,
                "k_min": STOP_ATR_MIN, "close_only": close_only,
                "stop_mode": "DAILY_CLOSE" if close_only else "INTRABAR_WICK",
                "catastrophic_r": 1.5 if close_only else None, "prefer_spread": False}

    atr_pct = a_val / e_px
    compressed = _is_compressed_dw(dw)
    lane_u = str(lane or "").upper()
    is_mean_rev = lane_u in ("RSI2", "OVERSOLD", "CODE20", "REVERSAL")
    k_min = 1.25 if (is_mean_rev and close_only) else dynamic_swing_atr_floor(atr_pct, hv20_low=compressed, close_only=close_only)
    k_max = (STOP_ATR_MAX_SWING + 0.25) if atr_pct >= 0.04 else STOP_ATR_MAX_SWING

    if side_u == "SHORT":
        z_hi = float(zone_high or 0.0) or (_dw_get_num(dw, "short_ztop", "Short Entry Zone Top") or 0.0)
        ceil_guard = max(e_px, z_hi) if z_hi > 0 else e_px
        floor_s = e_px + k_min * a_val
        if z_hi > 0:
            floor_s = max(floor_s, z_hi + 0.35 * a_val)
        # Honor Pine's cluster-based short stop directly when it already clears the dynamic noise floor
        if pine_stop >= floor_s and pine_stop <= e_px + k_max * a_val:
            st_px = round(pine_stop, 2)
            return {
                "stop": st_px, "anchor": "PINE_CLUSTER_STOP",
                "basis": f"PINE_CLUSTER_STOP ({'daily close, cat 1.5R' if close_only else 'wick'})",
                "width_atr": round((st_px - e_px) / a_val, 2), "k_min": k_min,
                "close_only": close_only, "stop_mode": "DAILY_CLOSE" if close_only else "INTRABAR_WICK",
                "catastrophic_r": 1.5 if close_only else None, "prefer_spread": True,
            }
        if pine_stop > ceil_guard and pine_stop <= e_px + k_max * a_val:
            floor_s = max(floor_s, pine_stop)
        cands_s = []
        for nm, ks in (("MA20", ("ma20", "MA 20 Fast")), ("MA50", ("ma50", "MA 50 Mid")),
                       ("WEINSTEIN150", ("weinstein", "Weinstein MA 150")),
                       ("AVWAP_RES", ("avwap_resistance", "AVWAP Resistance")),
                       ("HVN_ABOVE", ("vp_hvn_above", "VP HVN Above"))):
            v = _dw_get_num(dw, *ks)
            if v and ceil_guard < v <= e_px + k_max * a_val:
                cands_s.append((nm, v + 0.25 * a_val))
        for nm, ks in (("PIVOT_R1", ("_pivot_r1", "pivot_r1")), ("PIVOT_R2", ("_pivot_r2", "pivot_r2"))):
            v = _dw_get_num(dw, *ks)
            if v and ceil_guard < v <= e_px + k_max * a_val:
                cands_s.append((nm, v + 0.20 * a_val))
        for pv in ((dw or {}).get("_overhead_key_resistances") or []) if isinstance(dw, dict) else []:
            try:
                pvf = float(pv)
                if ceil_guard < pvf <= e_px + k_max * a_val:
                    cands_s.append(("PIVOT_HIGH", pvf + 0.25 * a_val))
            except (TypeError, ValueError):
                pass
        valid_s = [(nm, px) for nm, px in cands_s if floor_s - 1e-6 <= px <= e_px + k_max * a_val]
        if valid_s:
            anc, st_px = min(valid_s, key=lambda x: x[1])
        else:
            anc, st_px = "VOL_FLOOR", floor_s
        st_px = round(st_px, 2)
        return {
            "stop": st_px, "anchor": anc,
            "basis": f"{anc} ({'daily close, cat 1.5R' if close_only else 'wick'})",
            "width_atr": round((st_px - e_px) / a_val, 2), "k_min": k_min,
            "close_only": close_only, "stop_mode": "DAILY_CLOSE" if close_only else "INTRABAR_WICK",
            "catastrophic_r": 1.5 if close_only else None, "prefer_spread": True,
        }

    # LONG Swing: honor Pine's cluster stop first when it already clears the dynamic noise floor;
    # otherwise snap to real structural MAs / AVWAP / HVN / Swing Pivot Lows / Weekly Pivot S1/S2.
    z_lo = float(zone_low or 0.0) or (_dw_get_num(dw, "long_zbot", "Long Entry Zone Bot") or 0.0)
    low_guard = min(e_px, z_lo) if (0 < z_lo < e_px * 1.05) else e_px
    floor_px = e_px - k_min * a_val
    if 0 < z_lo <= e_px:
        floor_px = min(floor_px, z_lo - 0.35 * a_val)
    if 0 < pine_stop <= floor_px and pine_stop >= max(e_px - k_max * a_val, e_px * 0.75):
        st_px = round(max(0.01, pine_stop), 2)
        return {
            "stop": st_px, "anchor": "PINE_CLUSTER_STOP",
            "basis": f"PINE_CLUSTER_STOP ({'daily close, cat 1.5R' if close_only else 'wick'})",
            "width_atr": round((e_px - st_px) / a_val, 2), "k_min": k_min,
            "close_only": close_only, "stop_mode": "DAILY_CLOSE" if close_only else "INTRABAR_WICK",
            "catastrophic_r": 1.5 if close_only else None, "prefer_spread": bool(atr_pct >= 0.04),
        }
    # Never tighten a stop ABOVE Pine's valid cluster stop when widening for noise/structure
    if 0 < pine_stop < low_guard and pine_stop >= max(e_px - k_max * a_val, e_px * 0.75):
        floor_px = min(floor_px, pine_stop)

    cands = []
    pead_lo = _dw_get_num(dw, "pead_low", "PEAD Reaction Low")
    if pead_lo and (e_px - k_max * a_val) <= pead_lo < low_guard:
        cands.append(("PEAD_LOW", pead_lo - 0.20 * a_val))
    if swing_low_10d and (e_px - k_max * a_val) <= swing_low_10d < low_guard:
        cands.append(("SWING_LOW_10D", float(swing_low_10d) - 0.25 * a_val))
    for nm, ks in (("PIVOT_S1", ("_pivot_s1", "pivot_s1")), ("PIVOT_S2", ("_pivot_s2", "pivot_s2"))):
        v = _dw_get_num(dw, *ks)
        if v and (e_px - k_max * a_val) <= v < low_guard:
            cands.append((nm, v - 0.20 * a_val))
    for pv in ((dw or {}).get("_underlying_key_supports") or []) if isinstance(dw, dict) else []:
        try:
            pvf = float(pv)
            if (e_px - k_max * a_val) <= pvf < low_guard:
                cands.append(("PIVOT_LOW", pvf - 0.25 * a_val))
        except (TypeError, ValueError):
            pass

    struct_specs = (
        (("HVN_BELOW", ("vp_hvn_below", "VP HVN Below")),
         ("AVWAP_SUP", ("avwap_support", "AVWAP Support")),
         ("MA50", ("ma50", "MA 50 Mid")),
         ("WEINSTEIN150", ("weinstein", "Weinstein MA 150")),
         ("MA20", ("ma20", "MA 20 Fast")),
         ("SPRINT_EMA", ("sprint_ema", "Sprint Line EMA")))
        if not is_mean_rev else
        (("AVWAP_SUP", ("avwap_support", "AVWAP Support")),
         ("HVN_BELOW", ("vp_hvn_below", "VP HVN Below")),
         ("MA200", ("ma200", "MA 200 Slow")))
    )
    for nm, ks in struct_specs:
        v = _dw_get_num(dw, *ks)
        if v and (e_px - k_max * a_val) <= v < low_guard:
            cands.append((nm, v - 0.25 * a_val))

    valid = [(nm, px) for nm, px in cands if (e_px - k_max * a_val) <= px <= floor_px + 1e-6 and px > 0]
    if valid:
        anc, st_px = max(valid, key=lambda x: x[1])
    else:
        anc, st_px = "VOL_FLOOR", floor_px

    st_px = round(max(0.01, st_px), 2)
    return {
        "stop": st_px,
        "anchor": anc,
        "basis": f"{anc} ({'daily close, cat 1.5R' if close_only else 'wick'})",
        "width_atr": round((e_px - st_px) / a_val, 2),
        "k_min": k_min,
        "close_only": close_only,
        "stop_mode": "DAILY_CLOSE" if close_only else "INTRABAR_WICK",
        "catastrophic_r": 1.5 if close_only else None,
        "prefer_spread": bool(atr_pct >= 0.04),
    }


def dynamic_max_allowed_stop(
    fill: float,
    atr: float,
    pine_stop: float = 0.0,
    dw: Optional[Dict[str, Any]] = None,
    close_only: bool = False,
    lane: Optional[str] = None,
    zone_low: float = 0.0,
    horizon: str = "SWING",
) -> Tuple[float, str]:
    """Return (max_allowed_stop_price, basis_description) for level validation gates."""
    hor_u = str(horizon or "SWING").upper()
    if hor_u in ("POSITION", "CORE", "RS_CORE", "LEAPS"):
        cap = round(float(fill) - 0.50 * float(atr), 2) if atr > 0 else round(float(fill) * 0.95, 2)
        return cap, "weekly/core structural floor (0.50 ATR)"
    if dw is None and not close_only:
        cap = max_allowed_stop(fill, atr, pine_stop)
        basis = "Pine stop" if (pine_stop > 0 and pine_stop <= cap + 0.01) else f"fill - {STOP_ATR_MIN:.2f}*ATR ({STOP_ATR_MIN:g} ATR noise floor)"
        return cap, basis

    fill_f, atr_f, pine_f = float(fill or 0.0), float(atr or 0.0), float(pine_stop or 0.0)
    if atr_f <= 0 or fill_f <= 0:
        return max_allowed_stop(fill_f, atr_f, pine_f), "fallback floor"
    atr_pct = atr_f / fill_f
    compressed = _is_compressed_dw(dw)
    k_min = dynamic_swing_atr_floor(atr_pct, hv20_low=compressed, close_only=close_only)
    atr_cap = round(fill_f - k_min * atr_f, 2)
    if zone_low > 0 and zone_low <= fill_f:
        atr_cap = min(atr_cap, round(float(zone_low) - 0.35 * atr_f, 2))
    if not close_only and pine_f > 0 and pine_f <= atr_cap:
        return round(pine_f, 2), f"Pine stop (<= {k_min:g} ATR dynamic floor)"
    mode_lbl = "close-confirmed" if close_only else "wick"
    reg_lbl = "squeeze" if compressed or atr_pct < 0.022 else ("high-vol" if atr_pct >= 0.04 else "normal-vol")
    return round(atr_cap, 2), f"fill - {k_min:.2f}*ATR ({reg_lbl} {mode_lbl} floor)"


def max_allowed_stop(
    fill: float,
    atr: float,
    pine_stop: float = 0.0,
    dw: Optional[Dict[str, Any]] = None,
    close_only: bool = False,
) -> float:
    """Highest stop (tightest) the rulebook allows.
    Preserves legacy 1.25 ATR wick floor when called without dw/close_only; uses dynamic regime floor otherwise.
    """
    if dw is not None or close_only:
        return dynamic_max_allowed_stop(fill, atr, pine_stop=pine_stop, dw=dw, close_only=close_only)[0]
    try:
        fill_f = float(fill or 0.0)
        atr_f = float(atr or 0.0)
        pine_f = float(pine_stop or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if atr_f <= 0:
        return round(pine_f, 2) if pine_f > 0 else round(fill_f * 0.95, 2)
    atr_cap = round(fill_f - STOP_ATR_MIN * atr_f, 2)
    if pine_f > 0:
        return round(min(pine_f, atr_cap), 2)
    return atr_cap


# Pine quick_exit_stalk_study.py, zero cost, full_v4_av2 in zone & fade off, Long RR At Market 0.5-1.0: plan T1 +0.039R
# (2006-11 negative); target raised to entry + 1R +0.051R (entry risk) / +0.063R (signal-close risk), 52.8% win, positive
# in all four eras and both ticker halves.
ONE_R_BAND = (0.5, 1.0)


def one_r_target(rr_at_market: Optional[float], spot: float, stop: float, target_1: float) -> Optional[float]:
    """1R target for a long whose Pine R:R at market is in ONE_R_BAND; None when the rule does not apply.
    A stop more than 25% below spot means a bad stored spot (HAL 4725 vs a $35 close), not a plan."""
    try:
        rr, px, st, t1 = float(rr_at_market), float(spot or 0), float(stop or 0), float(target_1 or 0)
    except (TypeError, ValueError):
        return None
    if not (ONE_R_BAND[0] <= rr < ONE_R_BAND[1]) or not (0.75 * px < st < px) or min_rr() > 1.0:
        return None
    t = math.ceil(round((2 * px - st) * 100, 6)) / 100
    return t if t > t1 else None


def risk_usd(entry: float, stop: float, qty: int = SHARES_PER_TRADE) -> float:
    return round(max(entry - stop, 0.0) * qty, 2)


def entry_max_for_rr(target: float, stop: float, rr: Optional[float] = None) -> float:
    """Highest entry price at which (target - entry) / (entry - stop) still meets the green R:R (2.0)."""
    r = float(rr if rr is not None else GREEN_RR)
    return (target + r * stop) / (1.0 + r)


# --- account-level caps (sizing guardrails, measurement-independent) --------------------------
# The research edge is small (~+0.03R/trade relative to the market). Position size, concentration
# and earnings-gap exposure are risk limits, not alpha. Every layered plan and ticket is capped by
# these so a single name or a single gap cannot blow a hole in the account. Env-overridable.
import os as _os

ACCOUNT_EQUITY_USD = float(_os.getenv("ACCOUNT_EQUITY_USD", "170000"))
MAX_POSITION_NOTIONAL_PCT = float(_os.getenv("MAX_POSITION_NOTIONAL_PCT", "0.05"))  # 5% of equity per name
MAX_EARNINGS_GAP_LOSS_USD = float(_os.getenv("MAX_EARNINGS_GAP_LOSS_USD", "1000"))  # 2x implied move gap
MIN_STOP_ATR_FOR_SIZING = STOP_ATR_MIN  # never size off a stop tighter than the STOP_ATR_MIN (1.25 ATR) floor


def max_shares_by_notional(price: float, equity_usd: float = 0.0) -> int:
    """Largest whole-share count whose notional stays within MAX_POSITION_NOTIONAL_PCT of equity."""
    try:
        p = float(price or 0.0)
        eq = float(equity_usd or 0.0) or ACCOUNT_EQUITY_USD
    except (TypeError, ValueError):
        return 10_000_000
    if p <= 0:
        return 10_000_000
    return max(0, int((eq * MAX_POSITION_NOTIONAL_PCT) / p))


def max_shares_by_earnings_gap(
    price: float, implied_move_pct: Optional[float], days_to_earnings: Optional[int],
    window_bars: int = EARNINGS_WINDOW_BARS, max_gap_loss_usd: float = 0.0,
    gap_pct: Optional[float] = None,
) -> Optional[int]:
    """Share cap so an earnings down-gap loses at most max_gap_loss_usd.

    Uses ``gap_pct`` (full down move in percent) when provided; otherwise 2× ``implied_move_pct``.
    Returns None when earnings are outside the holding window or no gap input is usable.
    """
    if not earnings_in_window(days_to_earnings):
        return None
    try:
        p = float(price or 0.0)
    except (TypeError, ValueError):
        return None
    if p <= 0:
        return None
    cap_usd = float(max_gap_loss_usd or MAX_EARNINGS_GAP_LOSS_USD)
    try:
        gp = float(gap_pct) if gap_pct is not None else None
    except (TypeError, ValueError):
        gp = None
    if gp is not None and gp > 0:
        gap_loss_per_share = p * (gp / 100.0)
    else:
        try:
            im = float(implied_move_pct or 0.0)
        except (TypeError, ValueError):
            return None
        if im <= 0:
            return None
        gap_loss_per_share = p * (2.0 * im / 100.0)
    if gap_loss_per_share <= 0:
        return None
    return max(0, int(cap_usd / gap_loss_per_share))
