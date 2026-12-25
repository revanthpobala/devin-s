"""Pine structural cluster as the binding geometry for judge plans.

The only measured long edge (in zone, at-market R:R >= 2) was earned on Pine's own zone, stop and target. LLM-drawn
levels have no measured basis: in October 2026 none of 118 judge plans passed the level gate, mostly on stops tighter
than Pine's. So when Pine has a valid long plan its levels overwrite the judge's; the judge keeps the verdict, the
narrative and target_2 above Pine's target.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

PINE_LONG_KEYS = (
    "Long Entry Zone Bot",
    "Long Entry Zone Top",
    "Long Stop Loss",
    "Long Target",
    "Long Target T1 Waypoint",
)
PINE_SHORT_KEYS = (
    "Short Entry Zone Bot",
    "Short Entry Zone Top",
    "Short Stop Loss",
    "Short Target",
    "Short Target T1 Waypoint",
)
_PINE_SNAKE_ALIASES = (
    "long_entry_zone_bot",
    "long_entry_zone_top",
    "long_stop_loss",
    "long_target",
    "short_entry_zone_bot",
    "short_entry_zone_top",
    "short_stop_loss",
    "short_target",
)


def _bar_date_str(row: Dict[str, Any]) -> str:
    return str(row.get("bar_date") or row.get("time") or row.get("date") or "")[:10]


def closed_bar_pine_dw(
    dw: Dict[str, Any],
    bars: Optional[List[Dict[str, Any]]] = None,
    forming: bool = False,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Return (pine_dw, bar_date) for Pine's long/short zone, stop, and target.

    When ``forming`` is True and ``bars`` contains a bar dated strictly before ``dw``'s bar date,
    Pine's zone, stop, target, T1 waypoint (long and short), and close are replaced with that last
    closed bar so Pine validates against that bar's own close. Leaves RSI2 fields untouched.
    """
    dw_date = _bar_date_str(dw) or None
    if not forming or not bars:
        return dw, dw_date
    closed_bar: Optional[Dict[str, Any]] = None
    for b in reversed(bars):
        bd = _bar_date_str(b)
        if not bd:
            continue
        if not dw_date or bd < dw_date:
            closed_bar = b
            break
    if closed_bar is None:
        return dw, dw_date
    out = dict(dw)
    for alias in _PINE_SNAKE_ALIASES:
        out.pop(alias, None)
    cb_close = _f(closed_bar, "close", "Close")
    out["close"] = cb_close
    out["Close"] = cb_close
    for k in (*PINE_LONG_KEYS, *PINE_SHORT_KEYS):
        if k in closed_bar:
            out[k] = _f(closed_bar, k)
        else:
            out.pop(k, None)
    cb_date = _bar_date_str(closed_bar)
    out["bar_date"] = cb_date
    return out, cb_date


def _f(dw: Dict[str, Any], *keys: str) -> Optional[float]:
    for k in keys:
        try:
            v = float(dw.get(k))
            if v > 0:
                return v
        except (TypeError, ValueError):
            continue
    return None


def pine_long_plan(
    dw: Dict[str, Any],
    *,
    bars: Optional[List[Dict[str, Any]]] = None,
    forming: bool = False,
) -> Optional[Dict[str, float]]:
    """Pine zone/stop/target when they form a usable long: stop < close < target, zone (if any) above stop."""
    dw, _ = closed_bar_pine_dw(dw, bars, forming)
    close = _f(dw, "close", "Close")
    stop = _f(dw, "Long Stop Loss", "long_stop_loss")
    target = _f(dw, "Long Target", "long_target")
    if not (close and stop and target) or not (stop < close < target):
        return None
    lo = _f(dw, "Long Entry Zone Bot", "long_entry_zone_bot")
    hi = _f(dw, "Long Entry Zone Top", "long_entry_zone_top")
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    if not (lo and hi and stop < lo < target):
        lo = hi = None
    return {"close": close, "stop": stop, "target": target, "zone_low": lo, "zone_high": hi}


def apply_pine_levels(
    watch_data: Dict[str, Any],
    dw: Dict[str, Any],
    *,
    bars: Optional[List[Dict[str, Any]]] = None,
    forming: bool = False,
) -> str:
    """Overwrite shares_plan stop/target/zone with Pine's when valid. Returns 'pine' or 'llm'."""
    if str(watch_data.get("side") or "LONG").upper() != "LONG":
        watch_data["levels_source"] = "llm"
        return "llm"
    pine_dw, lv_date = closed_bar_pine_dw(dw, bars, forming)
    pine = pine_long_plan(pine_dw)
    sp = watch_data.setdefault("shares_plan", {})
    if not pine:
        watch_data["levels_source"] = "llm"
        return "llm"
    watch_data["llm_levels"] = {k: sp.get(k) for k in ("entry_zone_low", "entry_zone_high", "tactical_stop", "target_1", "target_2")}
    sp["tactical_stop"] = round(pine["stop"], 2)
    sp["target_1"] = round(pine["target"], 2)
    try:
        t2 = float(sp.get("target_2") or 0)
    except (TypeError, ValueError):
        t2 = 0.0
    sp["target_2"] = t2 if t2 > pine["target"] else 0.0
    if pine["zone_low"]:
        sp["entry_zone_low"], sp["entry_zone_high"] = round(pine["zone_low"], 2), round(pine["zone_high"], 2)
        if str(sp.get("entry_type") or "").upper() in ("", "NO_ENTRY", "NONE"):
            sp["entry_type"] = "LIMIT"
    else:
        try:
            lo = float(sp.get("entry_zone_low") or 0)
        except (TypeError, ValueError):
            lo = 0.0
        if lo <= pine["stop"]:
            sp["entry_zone_low"] = sp["entry_zone_high"] = 0.0
            sp["entry_type"] = "NO_ENTRY"
    inv = watch_data.get("invalidation")
    if isinstance(inv, dict):
        inv["price_level"] = sp["tactical_stop"]
    watch_data["levels_source"] = "pine"
    if lv_date:
        watch_data["levels_bar_date"] = lv_date
    return "pine"


def pine_short_plan(
    dw: Dict[str, Any],
    *,
    bars: Optional[List[Dict[str, Any]]] = None,
    forming: bool = False,
) -> Optional[Dict[str, float]]:
    """Pine short zone/stop/target when they form a usable short: target < close < stop, zone below stop."""
    dw, _ = closed_bar_pine_dw(dw, bars, forming)
    close = _f(dw, "close", "Close")
    stop = _f(dw, "Short Stop Loss", "short_stop_loss")
    target = _f(dw, "Short Target", "short_target")
    if not (close and stop and target) or not (target < close < stop):
        return None
    lo = _f(dw, "Short Entry Zone Bot", "short_entry_zone_bot")
    hi = _f(dw, "Short Entry Zone Top", "short_entry_zone_top")
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    if not (lo and hi and target < hi < stop):
        lo = hi = None
    return {"close": close, "stop": stop, "target": target, "zone_low": lo, "zone_high": hi}


def apply_pine_short_levels(
    watch_data: Dict[str, Any],
    dw: Dict[str, Any],
    *,
    bars: Optional[List[Dict[str, Any]]] = None,
    forming: bool = False,
) -> str:
    """Overwrite a SHORT plan's stop/target/zone with Pine's when valid. Returns 'pine' or 'llm'."""
    pine_dw, lv_date = closed_bar_pine_dw(dw, bars, forming)
    pine = pine_short_plan(pine_dw)
    sp = watch_data.setdefault("shares_plan", {})
    if not pine:
        watch_data["levels_source"] = "llm"
        return "llm"
    watch_data["llm_levels"] = {k: sp.get(k) for k in ("entry_zone_low", "entry_zone_high", "tactical_stop", "target_1", "target_2")}
    sp["tactical_stop"] = round(pine["stop"], 2)
    sp["target_1"] = round(pine["target"], 2)
    try:
        t2 = float(sp.get("target_2") or 0)
    except (TypeError, ValueError):
        t2 = 0.0
    sp["target_2"] = t2 if 0 < t2 < pine["target"] else 0.0
    if pine["zone_low"]:
        sp["entry_zone_low"], sp["entry_zone_high"] = round(pine["zone_low"], 2), round(pine["zone_high"], 2)
        if str(sp.get("entry_type") or "").upper() in ("", "NO_ENTRY", "NONE"):
            sp["entry_type"] = "LIMIT"
    else:
        try:
            hi = float(sp.get("entry_zone_high") or 0)
        except (TypeError, ValueError):
            hi = 0.0
        if hi >= pine["stop"]:
            sp["entry_zone_low"] = sp["entry_zone_high"] = 0.0
            sp["entry_type"] = "NO_ENTRY"
    inv = watch_data.get("invalidation")
    if isinstance(inv, dict):
        inv["price_level"] = sp["tactical_stop"]
        inv["condition"] = "DAILY_CLOSE_ABOVE"
    watch_data["levels_source"] = "pine"
    if lv_date:
        watch_data["levels_bar_date"] = lv_date
    return "pine"


def rsi2_order_live(dw: Dict[str, Any]) -> bool:
    """Pending only on its own signal bar. Pine advances the engine on confirmed bars, so a scrape before the
    post-market close shows the prior bar's PENDING after the next open already filled or skipped it."""
    try:
        pack = int(round(float(dw.get("RSI2 Events Pack"))))
        state, armed = (pack >> 10) & 7, bool(pack & 2)
    except (TypeError, ValueError):
        try:
            state, armed = int(float(dw.get("_rsi2_state_code") or 0)), bool(dw.get("_rsi2_armed_event"))
        except (TypeError, ValueError):
            return False
    return state == 2 and armed


def apply_rsi2_order(watch_data: Dict[str, Any], dw: Dict[str, Any]) -> bool:
    """RSI2 lane: Pine's pending open-only order is the plan. The judge may veto it (CASH_SKIP) but not re-level it."""
    stop, t1 = _f(dw, "RSI2 Fixed Stop", "rsi2_fixed_stop"), _f(dw, "RSI2 Fixed Target", "rsi2_fixed_target")
    ceil = _f(dw, "RSI2 Entry Or Opening Ceiling", "rsi2_entry_ceiling")
    if not rsi2_order_live(dw) or not (stop and t1 and ceil) or not stop < ceil < t1:
        return False
    sp = watch_data.get("shares_plan") or {}
    watch_data["llm_levels"] = {k: sp.get(k) for k in ("entry_zone_low", "entry_zone_high", "tactical_stop", "target_1", "target_2")}
    watch_data["shares_plan"] = {
        "side": "LONG", "entry_type": "NEXT_OPEN",
        "entry_zone_low": round(stop + 0.01, 2), "entry_zone_high": round(ceil, 2), "entry_max": round(ceil, 2),
        "tactical_stop": round(stop, 2), "target_1": round(t1, 2), "target_2": 0.0,
        "breakout_level": 0.0, "breakout_stop": 0.0,
        "exit_rule": "sell next open after a close above EMA5, or after 10 bars",
    }
    inv = watch_data.get("invalidation")
    if isinstance(inv, dict):
        inv["price_level"] = round(stop, 2)
    watch_data["levels_source"] = "rsi2"
    return True
