"""
src/logic/level_validation.py — Level-validation gate for every write path.

validate_levels(plan, dw, side) -> (ok, reasons)

Runs deterministic checks on LLM-emitted trade levels before they are
persisted to any database or report. Failures are logged as
source=judge, verdict=REJECTED_BY_GATE so the gate itself is measurable.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from src import config
from src.logic.strike_validator import validate_strike_geometry
from src.tracking import trade_rules

logger = logging.getLogger(__name__)

# Configurable gates imported directly from src.config
LEVEL_RR_FLOOR = config.LEVEL_RR_FLOOR
LEVEL_ATR_STOP_MIN = config.LEVEL_ATR_STOP_MIN
LEVEL_PINE_DRIFT_ATR = config.LEVEL_PINE_DRIFT_ATR
T1_MAX_EM_MULT = trade_rules.T1_MAX_EXPECTED_MOVE_MULT


def _dw_num(dw: Dict[str, Any], *keys: str) -> float:
    """Case-insensitive lookup in a parsed data-window dict; returns 0.0 if absent."""
    if not dw:
        return 0.0
    lower = {str(k).lower(): v for k, v in dw.items()}
    for key in keys:
        val = dw.get(key)
        if val is None:
            val = lower.get(str(key).lower())
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return 0.0


def check_geometry(
    side: str,
    entry_type: str,
    entry_low: float,
    entry_high: float,
    breakout_level: float,
    stop: float,
    t1: float,
    t2: float = 0.0,
    spot: float = 0.0,
) -> List[str]:
    """Return reasons for bad underlying geometry.

    LONG only. Effective entry = breakout_level if BREAKOUT else (entry_low, entry_high).
    Required ordering: stop < eff_low <= eff_high < t1 (<= t2 if t2 > 0).
    All required levels must be strictly positive.
    Rejects degenerate zones where entry_low == entry_high == spot.
    """
    reasons: List[str] = []
    side = (side or "LONG").upper()
    entry_type = (entry_type or "LIMIT").upper()
    if entry_type in ("NO_ENTRY", "NONE", ""):
        reasons.append("entry_type is NO_ENTRY")
        return reasons

    if side != "LONG":
        reasons.append("SHORT side rejected — measured edge is long-only post-COVID")
        return reasons

    if entry_type == "BREAKOUT":
        eff_low = eff_high = breakout_level if breakout_level and breakout_level > 0 else 0.0
    else:
        eff_low = float(entry_low or 0.0)
        eff_high = float(entry_high or 0.0)

    if eff_low <= 0:
        reasons.append(f"entry_low must be > 0, got {eff_low}")
    if eff_high <= 0:
        reasons.append(f"entry_high must be > 0, got {eff_high}")
    if stop <= 0:
        reasons.append(f"stop must be > 0, got {stop}")
    if t1 <= 0:
        reasons.append(f"target_1 must be > 0, got {t1}")

    if not reasons:
        # A3: Reject degenerate zones where entry_low == entry_high == spot
        if entry_type != "BREAKOUT" and spot > 0 and abs(eff_low - eff_high) < 1e-4 and abs(eff_low - spot) < 0.01:
            reasons.append(f"degenerate zone (entry_low == entry_high == spot ${spot:.2f})")
        if not (stop < eff_low <= eff_high < t1):
            if stop >= eff_low:
                reasons.append(f"stop ${stop:.4f} >= entry_low ${eff_low:.4f}")
            if eff_low > eff_high:
                reasons.append(f"entry_low ${eff_low:.4f} > entry_high ${eff_high:.4f}")
            if eff_high >= t1:
                reasons.append(f"entry_high ${eff_high:.4f} >= target_1 ${t1:.4f}")
        if t2 > 0 and t1 > t2:
            reasons.append(f"target_1 ${t1:.4f} > target_2 ${t2:.4f}")

    return reasons


def check_breakout_geometry(
    breakout_level: float,
    breakout_stop: float,
    target_1: float,
    side: str = "LONG",
    rr_floor: Optional[float] = None,
    target_2: float = 0.0,
) -> Tuple[bool, List[str]]:
    """Validate a plan's breakout path at its own trigger.

    The META case: a LIMIT plan carried breakout_level 747.60, breakout_stop 735.00,
    target_1 742.09 and target_2 747.60 — both targets AT OR BELOW the trigger.
    check_geometry only orders levels for entry_type == "BREAKOUT", so a plan that
    happened to carry a `breakout_level` field on a LIMIT entry was never checked
    on that path, was stored, and was then evaluated against a trigger its own
    targets had already passed.

    Applies to ANY plan with breakout_level > 0, whatever its entry_type. Requires
    target_1 AND target_2 at or above breakout_level (at or below = broken) and
    R:R at the trigger (target_1 - breakout_level) / (breakout_level - breakout_stop)
    >= rr_floor. The GOOGL case (T1 356.73 vs trigger 356.83) is the same shape.
    """
    if (side or "LONG").upper() != "LONG":
        return True, []
    bl = float(breakout_level or 0.0)
    if bl <= 0:
        return True, []
    if rr_floor is None:
        from src.tracking.rr_config import min_rr
        rr_floor = min_rr()

    reasons: List[str] = []
    t1 = float(target_1 or 0.0)
    t2 = float(target_2 or 0.0)
    if t1 <= 0:
        reasons.append(
            f"breakout trigger ${bl:.4f} has no target_1 — the trigger cannot be measured"
        )
    elif (t1 > 0 and t1 <= bl) or (t2 > 0 and t2 <= bl):
        # At or below the trigger — whichever target broke first, the trigger is broken.
        broken_lvl, broken_val = ("target_1", t1) if (t1 > 0 and t1 <= bl) else ("target_2", t2)
        reasons.append(
            f"{broken_lvl} ${broken_val:.4f} is at or below breakout trigger ${bl:.4f} — targets must sit above the trigger"
        )

    bs = float(breakout_stop or 0.0)
    if bs <= 0:
        reasons.append(
            f"breakout trigger ${bl:.4f} has no breakout_stop — R:R at the trigger is unmeasurable"
        )
    elif bs >= bl:
        reasons.append(
            f"breakout_stop ${bs:.4f} >= breakout trigger ${bl:.4f} — negative risk at the trigger"
        )
    elif t1 > bl:
        rr_at_trigger = (t1 - bl) / (bl - bs)
        if rr_at_trigger < rr_floor:
            reasons.append(
                f"R:R at trigger {rr_at_trigger:.2f} below {rr_floor:.2f} floor"
            )
    return (len(reasons) == 0), reasons


def _rebuild_targets_above_trigger(
    trigger: float,
    old_t1: float,
    old_t2: float,
    stop: float,
    atr: float,
    ticker: str = "",
    date_str: str = "",
) -> Tuple[float, float, str]:
    """Rebuild T1/T2 ABOVE a trigger whose targets sat at or below it.

    A broken trigger is never zeroed (plan/no-lost-movers follow-up): the trigger
    stays armed and its targets are rebuilt above it, tagged ``targets_rebuilt``.
    Order of preference, each one a real number rather than an invented one:
      1. the next daily-bar resistance at least 1 ATR above the trigger (a level price
         actually reached, from the same bars source as _compute_atr14_from_bars). A high
         closer than 1 ATR is a wick inside the trigger's own noise, not a target.
      2. an ATR multiple: T1 = trigger + 2x ATR, T2 = trigger + 4x ATR
      3. the plan's own stop distance: T1 = trigger + 2x risk, T2 = trigger + 4x risk
    Returns (t1, t2, basis) — basis names which rule produced the numbers.
    """
    basis = "atr_multiple"
    t1 = t2 = 0.0
    if trigger <= 0:
        return max(old_t1, 0.0), max(old_t2, 0.0), "none"

    # 1. Next resistance from daily bars.
    if ticker:
        try:
            from datetime import datetime, timedelta

            from src.tracking.execution_validator import get_bars_since_date

            start = (datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date() - timedelta(days=120)).strftime("%Y-%m-%d") if date_str else ""
            bars = get_bars_since_date(ticker, start) if start else get_bars_since_date(ticker, date_str or "")
            if bars is not None and len(bars) > 0:
                highs = []
                for i in range(len(bars)):
                    row = bars.iloc[i]
                    h = _f(row.get("High") if hasattr(row, "get") else None)
                    if h > trigger + max(atr, 0.0):
                        highs.append(h)
                if highs:
                    highs.sort()
                    t1 = highs[0]
                    higher = [h for h in highs if h > t1]
                    t2 = higher[len(higher) // 2] if higher else t1 + (t1 - trigger)
                    basis = "next_resistance"
        except Exception:
            t1 = t2 = 0.0
            basis = "atr_multiple"

    # 2. ATR multiple.
    if t1 <= 0 and atr > 0:
        t1 = round(trigger + 2.0 * atr, 4)
        t2 = round(trigger + 4.0 * atr, 4)
        basis = "atr_multiple"

    # 3. The plan's own stop distance.
    if t1 <= 0 and stop > 0 and trigger > stop:
        risk = trigger - stop
        t1 = round(trigger + 2.0 * risk, 4)
        t2 = round(trigger + 4.0 * risk, 4)
        basis = "stop_distance_multiple"

    if t1 <= 0:
        # Nothing real to measure against: keep the old targets with the trigger armed
        # and say so, rather than inventing levels.
        return max(old_t1, 0.0), max(old_t2, 0.0), "none"

    if t2 <= t1:
        t2 = round(t1 + max(t1 - trigger, 0.01 * trigger), 4)
    return round(t1, 4), round(t2, 4), basis


def _zone_midpoint(entry_low: float, entry_high: float) -> float:
    if entry_low and entry_high:
        return (entry_low + entry_high) / 2.0
    return 0.0


def _planned_rr(entry_low: float, entry_high: float, stop: float, target_1: float, side: str) -> float:
    """Planned R:R from entry_high (worst-case fill for LONG)."""
    if not entry_high or not target_1 or not stop:
        return 0.0
    if side == "LONG":
        risk = entry_high - stop
        reward = target_1 - entry_high
    else:
        risk = stop - entry_low
        reward = entry_low - target_1
    if risk > 0 and reward > 0:
        return round(reward / risk, 4)
    return 0.0


def _f(val: Any) -> Optional[float]:
    """Safe float cast returning None on error."""
    if val is None or val == "" or val == "N/A":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _pine_drift(
    plan: Dict[str, Any], dw: Dict[str, Any], side: str
) -> List[Dict[str, Any]]:
    """Compare LLM levels against Pine exports; return list of drift dicts."""
    drifts: List[Dict[str, Any]] = []
    if side != "LONG":
        return drifts

    atr = _dw_num(dw, "RSI2 ATR14", "rsi2_atr14", "atr14", "ATR 14", "atr_14")
    if atr <= 0:
        return drifts

    pine_map = {
        "entry_low": ("Long Entry Zone Bot",),
        "entry_high": ("Long Entry Zone Top",),
        "stop": ("Long Stop Loss",),
        "target_1": ("Long Target", "Long Target T1 Waypoint"),
    }

    llm_field_to_pine_keys = {
        "entry_low": ("entry_zone_low",),
        "entry_high": ("entry_zone_high",),
        "stop": ("tactical_stop",),
        "target_1": ("target_1",),
    }

    if plan.get("one_r_target"):
        pine_map.pop("target_1")

    # If Pine has no active entry zone or pine stop is an ancient outlier (>2.5 ATR or >25% below close),
    # do not enforce drift against a phantom stop.
    has_entry_keys = any(k in dw for k in ("Long Entry Zone Bot", "long_entry_zone_bot", "Long Entry Zone Top", "long_entry_zone_top"))
    has_pine_zone = bool(_dw_num(dw, "Long Entry Zone Bot", "long_entry_zone_bot") or _dw_num(dw, "Long Entry Zone Top", "long_entry_zone_top"))
    close_px = _dw_num(dw, "close", "Close")
    pine_st_val = _dw_num(dw, "Long Stop Loss", "long_stop_loss")
    if pine_st_val > 0 and close_px > 0:
        if (has_entry_keys and not has_pine_zone) or (close_px - pine_st_val) > 2.5 * atr or pine_st_val < close_px * 0.75:
            pine_map.pop("stop", None)

    for plan_key, pine_keys in pine_map.items():
        llm_keys = llm_field_to_pine_keys[plan_key]
        pine_val = _dw_num(dw, *pine_keys)
        llm_val = 0.0
        for k in llm_keys:
            try:
                v = plan.get(k)
                if v is not None:
                    llm_val = float(v)
                    if llm_val:
                        break
            except (ValueError, TypeError):
                continue
        if pine_val > 0 and llm_val:
            # Never penalize a stop widened (lower on LONG, higher on SHORT) to satisfy the dynamic noise/structural floor
            if plan_key == "stop":
                side_u = str(side or "LONG").upper()
                widened_ok = (llm_val < pine_val and pine_val - llm_val <= 2.5 * atr) if side_u == "LONG" else (llm_val > pine_val and llm_val - pine_val <= 2.5 * atr)
                if widened_ok and (plan.get("stop_widened_for_floor") or plan.get("close_only_stop")):
                    continue
            diff = abs(llm_val - pine_val)
            if atr > 0 and diff > LEVEL_PINE_DRIFT_ATR * atr:
                drifts.append({
                    "field": plan_key,
                    "pine_value": pine_val,
                    "llm_value": llm_val,
                    "abs_diff": round(diff, 4),
                    "atr": round(atr, 4),
                    "drift_in_atr": round(diff / atr, 4),
                    "threshold_atr": LEVEL_PINE_DRIFT_ATR,
                })

    return drifts


def _signal_bar_low(ticker: str, date_str: str) -> float:
    """Low of the last daily bar on or before date_str; 0.0 when unavailable."""
    if not ticker:
        return 0.0
    try:
        from datetime import datetime, timedelta
        from src.tracking.execution_validator import get_bars_since_date

        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        bars = get_bars_since_date(ticker, (d - timedelta(days=7)).strftime("%Y-%m-%d"))
        if bars is None or len(bars) == 0:
            return 0.0
        sub = bars[[str(x)[:10] <= d.isoformat() for x in bars.index]]
        if len(sub) == 0:
            return 0.0
        row = sub.iloc[-1]
        return float(row.get("Low", row.get("low", 0.0)) or 0.0)
    except Exception as e:
        logger.debug(f"Signal bar low unavailable for {ticker}: {e}")
        return 0.0


def _compute_atr14_from_bars(ticker: str, date_str: str) -> float:
    """Compute 14-period ATR from historical daily bars up to date_str."""
    if not ticker:
        return 0.0
    try:
        from datetime import datetime, timedelta
        from src.tracking.execution_validator import get_bars_since_date
        try:
            d_obj = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        except Exception:
            d_obj = datetime.now().date()
        start_date = (d_obj - timedelta(days=45)).strftime("%Y-%m-%d")
        bars = get_bars_since_date(ticker, start_date)
        if bars is None or len(bars) < 2:
            return 0.0

        if hasattr(bars, "index"):
            idx_strs = [str(x)[:10] for x in bars.index]
            sub_mask = [d <= str(date_str)[:10] for d in idx_strs]
            sub = bars[sub_mask]
            if len(sub) < 2:
                sub = bars
        else:
            sub = bars

        trs = []
        for i in range(1, len(sub)):
            prev_close = float(sub.iloc[i-1].get("Close", sub.iloc[i-1].get("close", 0.0)))
            high = float(sub.iloc[i].get("High", sub.iloc[i].get("high", 0.0)))
            low = float(sub.iloc[i].get("Low", sub.iloc[i].get("low", 0.0)))
            if high > 0 and low > 0 and prev_close > 0:
                tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
                trs.append(tr)

        if len(trs) >= 14:
            return round(sum(trs[-14:]) / 14.0, 4)
        elif trs:
            return round(sum(trs) / len(trs), 4)
    except Exception as e:
        logger.debug(f"Failed to compute fallback ATR14 for {ticker}: {e}")
    return 0.0




from src.clients.earnings_client import AFTER_CLOSE_PRINT_DONE_ET


def earnings_days_for(ticker: str, date_str: Optional[str] = None, dw: Optional[Dict[str, Any]] = None,
                      now_et: Optional[Any] = None, allow_network: bool = True) -> Optional[int]:
    """Trading days to the next earnings from date_str (today if absent); None when unknown or when a print dated
    today is already out (Data Window carries the EPS, or past BTO 09:30 ET / AMC 16:30 ET cutoff)."""
    from datetime import date, datetime

    signal_d = None
    if date_str:
        try:
            signal_d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        except Exception:
            signal_d = None
    if signal_d is None:
        signal_d = date.today()
    from src.clients.earnings_client import (
        cached_earnings_time_of_day,
        get_next_earnings_days,
        is_same_day_earnings_done,
    )

    days = get_next_earnings_days(ticker, as_of_date=signal_d, allow_network=allow_network)
    dw_days = _dw_num(dw or {}, "earnings_days", "days_to_earnings", "bars_to_earnings")
    if dw_days > 0 and (days is None or dw_days < days):
        days = int(dw_days)
    if days == 0:
        tod = cached_earnings_time_of_day(ticker, for_date=signal_d)
        if is_same_day_earnings_done(signal_d, time_of_day=tod, dw=dw, now_et=now_et, as_of_date=signal_d):
            return None
    return days


def earnings_reported_on(dw: Optional[Dict[str, Any]], day: str) -> Optional[str]:
    """The date when the Data Window already carries reported EPS for `day` (a before-open report inside the bar)."""
    for ev in (dw or {}).get("_earnings_reaction_events") or []:
        if isinstance(ev, dict) and ev.get("eps_reported") is not None and str(ev.get("date"))[:10] == str(day)[:10]:
            return str(day)[:10]
    return None


def validate_levels(
    plan: Dict[str, Any],
    dw: Dict[str, Any],
    side: str,
    ticker: Optional[str] = None,
    date_str: Optional[str] = None,
) -> Tuple[bool, List[str]]:
    """Validate trade levels before persisting.

    Checks:
    1. Level ordering: LONG requires stop < entry_low <= entry_high < target_1 <= target_2.
    2. R:R floor: planned R:R from zone midpoint >= LEVEL_RR_FLOOR (default 1.5).
    3. Stop placement:
       - Measured Pine lanes (RR_SETUP, RR_SETUP_STRONG, CODE20, OVERSOLD): must match Pine Long Stop Loss & Long Target within 0.05.
       - RSI2 lane: abs(stop - (close - 2*ATR)) <= 0.05*ATR and abs(t1 - (close + 4*ATR)) <= 0.05*ATR.
       - Judge invented (FLOOR_DEFENSE, BREAKOUT, WATCH_SHADOW): 1-ATR stop floor.
    4. Pine drift: flag when LLM levels differ from Pine by more than LEVEL_PINE_DRIFT_ATR x ATR (skipped for RSI2).
    5. Options: strike_validator.validate_strike_geometry on options_plan.

    Returns (ok, reasons). ok=True means all checks pass. Failures are logged
    as source=judge, verdict=REJECTED_BY_GATE.

    NOTE — mutates ``plan`` in place. A demoted breakout is re-armed from its recorded reason and
    its targets are rebuilt above it (``target_1``/``target_2``/``breakout_target_*``, tagged
    ``targets_rebuilt``); R:R fields (``rr_at_trigger``/``rr_at_zone``/``rr_at_market``),
    ``deferred``, ``setup_lane`` and ``earnings_*`` are annotated too. A caller that persists the
    plan must persist THIS dict, not the pre-validation copy — otherwise the repair is silently
    dropped. (``restore_demoted_trigger`` re-derives it on read, so a dropped repair is not
    permanent, just invisible.)
    """
    reasons: List[str] = []
    side = (side or "LONG").upper()
    ticker = (ticker or str(plan.get("ticker") or dw.get("ticker") or "")).strip().upper()
    date_str = date_str or str(plan.get("date") or dw.get("date") or "")

    # Safely cast plan values with float(); return gate failure on bad values, never raise
    try:
        entry_low = float(plan.get("entry_low") or plan.get("entry_zone_low") or 0.0)
        entry_high = float(plan.get("entry_high") or plan.get("entry_zone_high") or 0.0)
        stop = float(plan.get("stop") or plan.get("tactical_stop") or 0.0)
        target_1 = float(plan.get("target_1") or 0.0)
        target_2 = float(plan.get("target_2") or 0.0)
        breakout_level = float(plan.get("breakout_level") or 0.0)
        entry_type = str(plan.get("entry_type") or "LIMIT").upper()
    except (ValueError, TypeError) as e_cast:
        return False, [f"Invalid non-numeric level in plan: {e_cast}"]

    # ── Reject SHORT ──────────────────────────────────────────
    if side != "LONG":
        reasons.append("SHORT side rejected — measured edge is long-only post-COVID")
        return False, reasons

    # ── 2. ATR14 presence (hard fail if missing) ───────────────
    # Computed before the geometry passes: the trigger rebuild falls back to ATR multiples.
    atr = _dw_num(dw, "RSI2 ATR14", "rsi2_atr14", "atr14", "ATR 14", "atr_14", "ATR", "wilder_atr14")
    if atr <= 0:
        atr = _compute_atr14_from_bars(ticker, date_str)
    if atr <= 0:
        reasons.append("missing ATR14 — hard fail")

    # ── 2b. Signal bar already traded through the stop: the plan is dead on arrival ──
    signal_low = _signal_bar_low(ticker, date_str)
    if stop > 0 and signal_low > 0 and signal_low <= stop:
        reasons.append(f"signal bar low {signal_low:.2f} at or through stop {stop:.2f}")

    # ── 1. Level ordering & geometry ───────────────────────────
    spot = _dw_num(dw, "close", "Close", "spot", "last", "price")
    if spot <= 0:
        try:
            spot = float(plan.get("spot") or plan.get("price") or 0.0)
        except (ValueError, TypeError):
            spot = 0.0

    geo_reasons = check_geometry(
        side=side,
        entry_type=entry_type,
        entry_low=entry_low,
        entry_high=entry_high,
        breakout_level=float(breakout_level or 0.0),
        stop=stop,
        t1=target_1,
        t2=target_2,
        spot=spot,
    )
    reasons.extend(geo_reasons)

    # ── C1. Breakout geometry for ANY plan carrying a trigger ───────────
    # META slipped through because this check only ran for entry_type ==
    # "BREAKOUT". A trigger whose targets sit at/below it is NOT zeroed: the trigger
    # stays armed (it is a real level the desk is watching) and T1/T2 are rebuilt
    # above it from the next resistance or an ATR multiple, tagged targets_rebuilt.
    # A pure-breakout plan keeps its entry; a limit-zone plan keeps its zone path.
    rr_at_trigger = 0.0
    if breakout_level > 0:
        bo_ok, bo_reasons = check_breakout_geometry(
            breakout_level=breakout_level,
            breakout_stop=float(plan.get("breakout_stop") or 0.0),
            target_1=target_1,
            target_2=target_2,
            side=side,
        )
        if not bo_ok:
            rebuilt_t1, rebuilt_t2, basis = _rebuild_targets_above_trigger(
                trigger=breakout_level,
                old_t1=target_1,
                old_t2=target_2,
                stop=stop,
                atr=atr,
                ticker=ticker,
                date_str=date_str,
            )
            # Dual plan (zone and trigger): the zone keeps its own targets, the trigger gets the rebuilt ones.
            dual = entry_low > 0 and entry_high > 0 and entry_type != "BREAKOUT"
            if dual:
                plan["breakout_target_1"] = rebuilt_t1
                plan["breakout_target_2"] = rebuilt_t2
            else:
                plan["target_1"] = rebuilt_t1
                plan["target_2"] = rebuilt_t2
                target_1, target_2 = rebuilt_t1, rebuilt_t2
            plan["targets_rebuilt"] = True
            plan["targets_rebuilt_basis"] = basis
            plan["breakout_demoted_reason"] = (
                f"{'; '.join(bo_reasons)}; trigger kept, "
                + (f"breakout targets rebuilt above it via {basis}; zone targets unchanged" if dual else f"targets rebuilt above it via {basis}")
            )
            logger.info(
                f"[LEVEL_GATE] {ticker or 'plan'}: trigger ${breakout_level:.4f} kept, "
                f"{'breakout ' if dual else ''}targets rebuilt to T1 ${rebuilt_t1:.2f} / T2 ${rebuilt_t2:.2f} via {basis}."
            )
        bs_val = float(plan.get("breakout_stop") or stop or 0.0)
        bt1 = float(plan.get("breakout_target_1") or 0.0) or target_1
        if bs_val > 0 and bt1 > breakout_level and breakout_level > bs_val:
            rr_at_trigger = round((bt1 - breakout_level) / (breakout_level - bs_val), 4)
    plan["rr_at_trigger"] = rr_at_trigger

    has_shares_entry = entry_type not in ("NO_ENTRY", "NONE", "")
    if not has_shares_entry and "entry_type is NO_ENTRY" not in reasons:
        reasons.append("entry_type is NO_ENTRY")
    missing_required = []
    if has_shares_entry and entry_type != "BREAKOUT" and (not entry_low or not entry_high):
        missing_required.append("entry_low/entry_high")
    if has_shares_entry and not stop:
        missing_required.append("stop")
    if has_shares_entry and not target_1:
        missing_required.append("target_1")
    if missing_required:
        reasons.append(f"missing required levels ({', '.join(missing_required)})")

    # ── Lanes classification ──────────────────────────────────
    setup_lane = str(plan.get("setup_lane") or plan.get("lane") or dw.get("setup_lane") or "").upper()
    is_judge = (str(plan.get("source") or "").lower() in ("judge", "arbitration") or bool(plan.get("is_judge", False)))
    if is_judge:
        setup_lane = "JUDGE"
        plan["setup_lane"] = "JUDGE"
    is_measured_pine = setup_lane in ("RR_SETUP", "RR_SETUP_STRONG", "CODE20", "OVERSOLD")
    is_rsi2 = (setup_lane == "RSI2")
    is_measured_lane = is_measured_pine or is_rsi2

    # ── 3. Stop placement & geometry ──────────────────────────
    if has_shares_entry and is_measured_pine:
        pine_stop = _dw_num(dw, "Long Stop Loss", "long_stop_loss")
        pine_target = _dw_num(dw, "Long Target", "long_target")
        if pine_stop <= 0 or pine_target <= 0:
            reasons.append(f"pine_levels_missing: {setup_lane} lane requires Pine Long Stop Loss and Long Target, but levels are missing in Data Window (stop={pine_stop}, target={pine_target})")
        else:
            widened_ok = (
                stop < pine_stop
                and (plan.get("stop_widened_for_floor") or plan.get("close_only_stop"))
                and (atr <= 0 or (pine_stop - stop) <= 2.5 * atr)
            )
            if abs(stop - pine_stop) > 0.05 and not widened_ok:
                reasons.append(
                    f"{setup_lane} lane requires stop to match Pine Long Stop Loss (${pine_stop:.2f}), got ${stop:.2f}"
                )
            if abs(target_1 - pine_target) > 0.05:
                reasons.append(
                    f"{setup_lane} lane requires target_1 to match Pine Long Target (${pine_target:.2f}), got ${target_1:.2f}"
                )
    elif has_shares_entry and is_rsi2:
        # A pending signal waits for an opening below its ceiling, so today's close/ATR can differ from the
        # signal bar's; Pine's fixed levels are the reference when exported.
        close_px = spot if spot > 0 else _dw_num(dw, "close", "Close")
        sig_atr = atr
        pine_stop = _dw_num(dw, "RSI2 Fixed Stop", "rsi2_fixed_stop")
        pine_t1 = _dw_num(dw, "RSI2 Fixed Target", "rsi2_fixed_target")
        if pine_stop > 0 and pine_t1 > pine_stop:
            sig_atr = (pine_t1 - pine_stop) / 6.0
            close_px = pine_stop + 2.0 * sig_atr
        if close_px > 0 and sig_atr > 0:
            exp_stop = close_px - (2.0 * sig_atr)
            exp_t1 = close_px + (4.0 * sig_atr)
            tol = 0.05 * sig_atr
            if abs(stop - exp_stop) > tol or abs(target_1 - exp_t1) > tol:
                reasons.append(
                    f"rsi2_geometry: stop ${stop:.2f} (exp ${exp_stop:.2f}) or target_1 ${target_1:.2f} (exp ${exp_t1:.2f}) deviates > 0.05 ATR (${tol:.2f}) from close +/- 2/4 ATR"
                )
    elif has_shares_entry:
        # Judge-invented levels (FLOOR_DEFENSE, BREAKOUT, WATCH_SHADOW, JUDGE): the stop may not be tighter than
        # Pine's own stop (the geometry the measured edge was earned with). With no Pine stop the floor is the
        # measured minimum width from dynamic_max_allowed_stop (STOP_ATR_MIN, 1.25 ATR wick floor in the
        # normal-vol regime; 0.90-1.35 close-confirmed by regime), below the fill.
        fill = (
            breakout_level if (entry_type == "BREAKOUT" and breakout_level > 0)
            else (_zone_midpoint(entry_low, entry_high) if (plan.get("close_only_stop") and entry_low > 0 and entry_high > 0)
                  else (entry_low if entry_low > 0 else entry_high))
        )
        if atr > 0 and fill > 0:
            pine_stop = _dw_num(dw, "Long Stop Loss", "long_stop_loss")
            has_entry_keys = any(k in dw for k in ("Long Entry Zone Bot", "long_entry_zone_bot", "Long Entry Zone Top", "long_entry_zone_top"))
            has_pine_zone = bool(_dw_num(dw, "Long Entry Zone Bot", "long_entry_zone_bot") or _dw_num(dw, "Long Entry Zone Top", "long_entry_zone_top"))
            # Only respect pine_stop if Pine actually has an active long entry zone,
            # and pine_stop is not an absurd stale outlier (> 2.5 ATR or > 25% below fill)
            if pine_stop > 0:
                if (has_entry_keys and not has_pine_zone) or (fill - pine_stop) > 2.5 * atr or pine_stop < fill * 0.75:
                    pine_stop = 0.0

            close_only_p = bool(plan.get("close_only_stop"))
            horizon_p = str(plan.get("horizon") or ("LEAPS" if str((plan.get("options_plan") or {}).get("structure") or "").upper() == "LEAPS" else "SWING"))
            max_allowed_stop, basis = trade_rules.dynamic_max_allowed_stop(
                fill, atr, pine_stop=pine_stop,
                dw=(dw if close_only_p else None),
                close_only=close_only_p,
                lane=setup_lane,
                zone_low=entry_low if close_only_p else 0.0,
                horizon=horizon_p,
            )
            if stop > max_allowed_stop + 0.005:
                reasons.append(
                    f"stop ${stop:.4f} exceeds max allowed stop ${max_allowed_stop:.4f} (must be <= {basis})"
                )

    # ── 4. R:R floor & At-Market R:R ───────────────────────────
    if spot > stop and target_1 > spot:
        rr_at_market = round((target_1 - spot) / (spot - stop), 4)
    else:
        rr_at_market = 0.0
    plan["rr_at_market"] = rr_at_market

    # A resting limit above the live price is a plan to wait, not an order at market: judge it at the zone top,
    # the price it can actually fill at. The measured gate (in zone AND R:R at market >= floor) is enforced again
    # at fire time by the watch cycle, so nothing executes on this number.
    deferred_limit = (
        has_shares_entry and entry_type not in ("MARKET", "BREAKOUT")
        and entry_high > 0 and spot > entry_high and stop < entry_high < target_1
        # Structural limit on "wait for a pullback": once price has covered half the zone-to-target move the
        # plan is a chase, not a wait (LLY, META). The half is a structural cut, not a measured number.
        # A scenario zone is a wait by construction: price has to come back to it before anything fills.
        and ((spot - entry_high) <= 0.5 * (target_1 - entry_high) or bool(plan.get("from_scenario")))
    )
    deferred_breakout = (
        has_shares_entry and entry_type == "BREAKOUT" and breakout_level > 0 and spot > 0 and spot < breakout_level
    )
    plan["deferred"] = bool(deferred_limit or deferred_breakout)
    rr_at_zone = round((target_1 - entry_high) / (entry_high - stop), 4) if deferred_limit else None
    plan["rr_at_zone"] = rr_at_zone
    if deferred_breakout and rr_at_trigger > 0:
        rr_gate_value = rr_at_trigger
    elif rr_at_zone is not None:
        rr_gate_value = rr_at_zone
    else:
        rr_gate_value = rr_at_market

    # Planned R:R floor to T1 (non-measured lanes)
    if has_shares_entry and not is_measured_lane and not plan.get("one_r_target"):
        from src.tracking.rr_config import min_rr as _floor
        planned_floor = min(LEVEL_RR_FLOOR, _floor())
        if entry_type == "BREAKOUT" and breakout_level > 0:
            bo_stop = float(plan.get("breakout_stop") or stop)
            rr = _planned_rr(breakout_level, breakout_level, bo_stop, target_1, side)
        else:
            mid_entry = _zone_midpoint(entry_low, entry_high) if (entry_low and entry_high) else entry_high
            rr = _planned_rr(entry_low, mid_entry, stop, target_1, side)
        if rr < planned_floor:
            reasons.append(
                f"planned R:R {rr:.4f} to T1 below floor {planned_floor}"
            )

    # At-market R:R floor applies to ALL lanes (including measured lanes)
    if has_shares_entry:
        from src.tracking.rr_config import min_rr as at_market_floor
        if rr_gate_value < at_market_floor():
            basis = "trigger" if (deferred_breakout and rr_at_trigger > 0) else ("zone-top" if rr_at_zone is not None else "at-market")
            reasons.append(
                f"{basis} R:R {rr_gate_value:.3f} below {at_market_floor():.3f} floor "
                f"for lane {setup_lane or 'DEFAULT'}"
            )

    # ── 5. Target 1 ceiling vs 21b Expected Move (skip for measured lanes, RSI2, & Pine's own Long Target) ──
    pine_t1_dw = _dw_num(dw, "Long Target", "long_target", "RSI2 Fixed Target", "rsi2_fixed_target")
    is_pine_target = bool(pine_t1_dw > 0 and target_1 > 0 and abs(target_1 - pine_t1_dw) <= 0.05)
    if has_shares_entry and not is_measured_lane and not is_pine_target:
        close_px = spot if spot > 0 else _dw_num(dw, "close", "Close")
        exp_move_pct = _dw_num(dw, "Exp Move % (21b)", "Exp Move Pct 21b", "exp_move_pct", "exp_move")
        if exp_move_pct > 1.0:
            exp_move_pct = exp_move_pct / 100.0
        if close_px > 0 and exp_move_pct > 0 and target_1 > 0:
            max_t1 = close_px * (1.0 + T1_MAX_EM_MULT * exp_move_pct)
            if target_1 > round(max_t1 + 0.05, 2):
                reasons.append(
                    f"target_1 ${target_1:.2f} exceeds 1.5x 21b expected move ceiling ${max_t1:.2f}"
                )

    # ── 6. Earnings: a stance, not a blackout (src/tracking/trade_rules.py) ──
    # Entries are taken through earnings. The days always ride on the plan; a judge plan inside the window must name
    # its stance (HOLD_THROUGH / EXIT_BEFORE / EARNINGS_PLAY), backed by the earnings packet it was shown.
    kind = str(plan.get("kind") or "NEW").upper()
    if kind == "NEW" and ticker:
        try:
            days_to_earnings = earnings_days_for(ticker, date_str, dw)
            plan["earnings_days"] = days_to_earnings
            if trade_rules.earnings_in_window(days_to_earnings):
                stance = trade_rules.normalize_stance(plan.get("earnings_stance"))
                plan["earnings_stance"] = stance
                if is_judge and has_shares_entry and stance is None:
                    reasons.append(
                        f"earnings_stance missing: earnings {days_to_earnings} trading bars away, "
                        f"plan must declare {'/'.join(trade_rules.EARNINGS_STANCES)}"
                    )
        except Exception as e:
            logger.debug(f"Earnings lookup failed in validate_levels: {e}")

    # ── 7. Pine drift (skip for RSI2 and for scenario zones, which sit where Pine has no plan by design) ──
    if not is_rsi2 and not plan.get("from_scenario"):
        drifts = _pine_drift(plan, dw, side)
        for d in drifts:
            reasons.append(
                f"pine drift on {d['field']}: LLM ${d['llm_value']:.4f} vs "
                f"Pine ${d['pine_value']:.4f} (diff {d['drift_in_atr']:.2f} ATR, "
                f"threshold {d['threshold_atr']} ATR)"
            )

    # ── 8. Options geometry ────────────────────────────────────
    options_plan = plan.get("options_plan", {}) or {}
    structure = str(options_plan.get("structure", "") or "").upper().replace(" ", "_")
    # A deferred options plan (actionable false, no priced legs) is a note, not a structure; it must not sink the share plan.
    if structure and structure != "NONE" and options_plan.get("actionable") is not False:
        opt_spot = _dw_num(dw, "close", "Close", "spot", "last", "price")
        if opt_spot <= 0:
            opt_spot = _f(plan.get("spot")) or _f(plan.get("price")) or _f(plan.get("current_price")) or entry_high or 0.0
        exp_move = _dw_num(dw, "exp_move_pct", "Exp Move Pct (21b)", "Exp Move Pct 21b")
        if (exp_move is None or exp_move <= 0) and atr > 0 and opt_spot > 0:
            import math
            exp_move = round((atr * math.sqrt(21) / opt_spot) * 100.0, 2)
        long_strike = _f(options_plan.get("long_strike"))
        short_strike = _f(options_plan.get("short_strike"))
        if (options_plan.get("long_strike") is not None and long_strike is None) or (options_plan.get("short_strike") is not None and short_strike is None):
            reasons.append("bad_strike: non-numeric or invalid strike in options_plan")
        max_profit = _f(options_plan.get("max_profit"))
        max_loss = _f(options_plan.get("max_loss"))
        if max_profit is not None or max_loss is not None:
            if max_profit is None or max_loss is None:
                reasons.append("options geometry: max_profit/max_loss incomplete — defined-risk spreads require both values")
            elif max_profit <= 0 and max_loss <= 0:
                reasons.append("options geometry: max_profit/max_loss both non-positive — undefined risk structure rejected")
        is_valid, defects = validate_strike_geometry(
            strategy_type=structure,
            spot_price=opt_spot,
            exp_move_pct_21b=exp_move,
            long_strike=long_strike or None,
            short_strike=short_strike or None,
            max_profit=max_profit or None,
            max_loss=max_loss or None,
        )
        if is_judge and defects:
            defects = [d for d in defects if "within 1.25x ExpMove" not in d]
            is_valid = (len(defects) == 0)
        if not is_valid:
            options_plan["actionable"] = False
            options_plan["defects"] = defects
            is_opt_only = (not has_shares_entry) or (str(plan.get("trade_vehicle", "")).upper() == "OPTIONS")
            if is_opt_only:
                for defect in defects:
                    reasons.append(f"options geometry: {defect}")
            else:
                logger.info(f"Demoted options plan for {ticker or 'plan'} to non-actionable: {defects}; equity trade remains active.")

    ok = len(reasons) == 0
    if not ok:
        logger.warning(
            f"[LEVEL_GATE] side={side} FAILED: {'; '.join(reasons)}"
        )

    return ok, reasons
