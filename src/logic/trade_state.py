"""One display state per plan, from measured facts only: ACTIONABLE / ARMED / NO TRADE.

Replaces the LLM verdict word and the n/10 conviction on cards. Numbers come from AGENTS.md:
- in zone & at-market R:R bands (full_v4_av2, path-accurate 21 bars): 2-3 +0.08R, >=3 +0.14R, win ~31-35%.
- limit fill odds: P(low touches close - k*ATR within 10 bars), 532 names: 0.5 77%, 1 58%, 1.5 43%, 2 31%.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

RR_MIN = 2.0
MAX_ARM_ATR = 2.0
_FILL_10D = ((0.0, 100.0), (0.5, 77.0), (1.0, 58.0), (1.5, 43.0), (2.0, 31.0))


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def fill_odds_10d(atr_below: float) -> int:
    for (k0, p0), (k1, p1) in zip(_FILL_10D, _FILL_10D[1:]):
        if atr_below <= k1:
            return round(p0 + (p1 - p0) * (atr_below - k0) / (k1 - k0))
    return round(_FILL_10D[-1][1])


def _band(rr: float) -> str:
    if rr >= 2:
        return "hist +0.148R, ~33% win"
    if rr >= 1.5:
        return "hist +0.072R, ~41% win"
    if rr >= 1.25:
        return "hist +0.063R, era-unstable"
    return "hist +0.035R, marginal"


def trade_state(price: Any, zone_low: Any, zone_high: Any, stop: Any, target: Any, atr: Any = None,
                side: str = "LONG", gate_rejected: bool = False, reasons: Optional[Iterable[str]] = None,
                fade: Any = None, in_zone_now: Optional[bool] = None, rr_min: Optional[float] = None) -> Dict[str, Any]:
    """`in_zone_now` lets the caller pass the same tolerance the gate used (screener shorts carry a
    single ceiling price, so an exact lo <= px <= hi test would never read in-zone)."""
    px, lo, hi, st, t1, a = (_f(x) for x in (price, zone_low, zone_high, stop, target, atr))
    try:
        floor = float(rr_min) if rr_min is not None else RR_MIN
        if floor <= 0:
            floor = RR_MIN
    except (TypeError, ValueError):
        floor = RR_MIN
    out = lambda state, label, detail="": {"state": state, "label": label, "detail": detail}
    if gate_rejected:
        first = next(iter(reasons or []), "") or "rejected by the level gate"
        return out("NO_TRADE", "NO TRADE · gate", str(first)[:160])
    if str(side or "LONG").upper() == "SHORT":
        # Symmetric mirror of the long rule. Measured on research_pattern_lab in SPY <= 20 EMA tape:
        # the short limit rally paid +0.74R/trade (74.1% win, n=27), so the short side is no longer
        # "levels only" -- it uses the same in-zone + R:R floor contract, inverted.
        if not (px and st and t1):
            return out("NO_TRADE", "NO TRADE · no plan", "missing price, stop or target")
        if px >= st:
            return out("NO_TRADE", "NO TRADE · above stop", f"price {px:.2f} at or over stop {st:.2f}")
        if px <= t1:
            return out("NO_TRADE", "NO TRADE · at target", f"price {px:.2f} at or below target {t1:.2f}")
        rr = (px - t1) / (st - px)
        in_zone = bool(in_zone_now) if in_zone_now is not None else bool(lo and hi and lo <= px <= hi)
        faded = fade is not None and str(fade) not in ("0", "0.0", "False", "")
        if in_zone and rr >= floor and not faded:
            return out("ACTIONABLE", f"ACTIONABLE · R:R {rr:.1f}", f"in ceiling zone, R:R {rr:.2f} at market ({_band(rr)})")
        limit = (t1 + floor * st) / (1 + floor)
        if lo and rr >= floor:
            limit = max(limit, lo)
        if not a or limit >= st:
            return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}", f"R:R {rr:.2f} at market; no usable limit")
        if limit <= px:
            why = "fade active" if faded else ("price above the ceiling zone" if hi and px > hi else "no ceiling zone")
            return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}", f"{why}; R:R {rr:.2f} at market is outside the measured in-zone rule")
        k = max(0.0, (limit - px) / a)
        odds = fill_odds_10d(k)
        if k > MAX_ARM_ATR:
            return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}",
                       f"R:R {rr:.2f} at market; R:R {floor:g} needs {limit:.2f}, {k:.1f} ATR above (~{odds}% fill in 10d)")
        why = "fade active" if faded else ("out of zone" if rr >= floor else f"R:R {rr:.2f} at market")
        return out("ARMED", f"ARMED {limit:.2f} · {odds}% fill",
                   f"{why}; limit {limit:.2f} is {k:.1f} ATR above, ~{odds}% fill odds in 10 days, R:R >= {floor:g} there")
    if not (px and st and t1):
        return out("NO_TRADE", "NO TRADE · no plan", "missing price, stop or target")
    if px <= st:
        return out("NO_TRADE", "NO TRADE · below stop", f"price {px:.2f} at or under stop {st:.2f}")
    if px >= t1:
        return out("NO_TRADE", "NO TRADE · at target", f"price {px:.2f} at or above target {t1:.2f}")
    rr = (t1 - px) / (px - st)
    in_zone = bool(in_zone_now) if in_zone_now is not None else bool(lo and hi and lo <= px <= hi)
    faded = fade is not None and str(fade) not in ("0", "0.0", "False", "")
    if in_zone and rr >= floor and not faded:
        return out("ACTIONABLE", f"ACTIONABLE · R:R {rr:.1f}", f"in zone, R:R {rr:.2f} at market ({_band(rr)})")
    limit = (t1 + floor * st) / (1 + floor)
    if hi and rr >= floor:
        limit = min(limit, hi)
    if not a or limit <= st:
        return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}", f"R:R {rr:.2f} at market; no usable limit")
    if limit >= px:
        # Capitulation floor fix: when price flushes below the Pine zone (e.g. QQQ $608.45 < $615.72) and sits
        # tightly above Pine stop, check if widening the stop to STOP_ATR_MIN below current price STILL clears >= 2.0R!
        if lo and px < lo and a and not faded:
            from src.tracking.rr_config import STOP_ATR_MIN

            wide_st = round(min(st, px - STOP_ATR_MIN * a), 2)
            if wide_st > 0 and px > wide_st:
                wide_rr = (t1 - px) / (px - wide_st)
                if wide_rr >= floor:
                    return out(
                        "ARMED",
                        f"ARMED {px:.2f} · FLOOR RECLAIM (R:R {wide_rr:.1f})",
                        f"flushed below Pine zone {lo:.2f}; widened {STOP_ATR_MIN:g}-ATR stop {wide_st:.2f} gives R:R {wide_rr:.2f} >= {floor:g}",
                    )
        why = "fade active" if faded else ("price below the Pine zone" if lo and px < lo else "no Pine zone")
        return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}", f"{why}; R:R {rr:.2f} at market is outside the measured in-zone rule")
    k = max(0.0, (px - limit) / a)
    odds = fill_odds_10d(k)
    if k > MAX_ARM_ATR:
        return out("NO_TRADE", f"NO TRADE · R:R {rr:.1f}",
                   f"R:R {rr:.2f} at market; R:R {floor:g} needs {limit:.2f}, {k:.1f} ATR below (~{odds}% fill in 10d)")
    why = "fade active" if faded else ("out of zone" if rr >= floor else f"R:R {rr:.2f} at market")
    return out("ARMED", f"ARMED {limit:.2f} · {odds}% fill",
               f"{why}; limit {limit:.2f} is {k:.1f} ATR below, ~{odds}% fill odds in 10 days, R:R >= {floor:g} there")
