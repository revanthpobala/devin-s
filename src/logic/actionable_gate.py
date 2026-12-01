"""
Single actionable gate for long setups.

A row passes only if ALL of:
  - long_in_zone == 1
  - Long RR At Market >= rr_config.min_rr() (unrounded comparison)
  - stop width (entry - stop) / ATR >= STOP_ATR_MIN (0.7)
  - Signal Pack bit 5 (PB funnel) set
  - Fade off: Signal Pack bit 2 set (Pine NOT-fade, i.e. fade_long == 0.0)
  - Action code not in (17, 18) (PARABOLIC / TOXIC RISK)
  - Ext Z Self Relative < 2.5
  - Long side

Any missing or failing field produces a reason string.  The caller uses the boolean
to decide whether the row is actionable; the reasons are surfaced in the UI so the
reader sees exactly why a setup did not clear.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from src.tracking import rr_config

logger = logging.getLogger(__name__)

# Re-export for callers that want the constant without importing rr_config.
STOP_ATR_MIN: float = rr_config.STOP_ATR_MIN

MEAN_REVERSION_LANES = frozenset({"RSI2", "RSI2_PULLBACK", "OVERSOLD"})
BOTTOM_FISH_LANES = frozenset({"QUALITY_BOTTOM_FISH"})
BOTTOM_FISH_HOLD_BARS: int = 42
MEAN_REVERSION_MAX_RR: float = 2.0
MEAN_REVERSION_MAX_BARS: int = 5


def clamp_mean_reversion_t1(
    entry: float,
    stop: float,
    t1: float,
    side: str = "LONG",
    max_rr: float = MEAN_REVERSION_MAX_RR,
) -> float:
    """Cap mean-reversion T1 to <= max_rr * risk so 3–5d bounces don't wait for +14% swing targets."""
    if not (entry and stop and t1 and max_rr > 0):
        return t1
    if str(side).upper() == "SHORT":
        return round(max(t1, entry - max_rr * (stop - entry)), 2) if stop > entry > t1 else t1
    return round(min(t1, entry + max_rr * (entry - stop)), 2) if t1 > entry > stop else t1


def gate_inputs_from_datawindow(dw: Dict[str, Any]) -> Dict[str, Any]:
    """Map parsed or raw Data Window fields to canonical gate input keys.

    Keys returned:
      - atr14: float | None
      - fade_long: float | None (0.0 = fade off, 1.0 = fade active)
      - long_in_zone: float | None (1.0 = in zone, 0.0 = not in zone)
      - signal_pack: float | None
      - action_long: float | None
      - ext_z_self: float | None
      - price: float | None
      - long_rr_at_market: float | None
      - long_stop_loss: float | None

    Fails closed: missing fields return None, never synthetic defaults.
    """
    if not isinstance(dw, dict):
        return {
            "atr14": None,
            "fade_long": None,
            "long_in_zone": None,
            "signal_pack": None,
            "action_long": None,
            "ext_z_self": None,
            "price": None,
            "long_rr_at_market": None,
            "long_stop_loss": None,
        }

    def _to_float(val: Any) -> Optional[float]:
        if val is None or val == "" or val == "N/A" or val == "null":
            return None
        try:
            s = str(val).replace(",", "").replace("$", "").strip()
            return float(s)
        except (ValueError, TypeError):
            return None

    def _lookup(*needles: str) -> Optional[Any]:
        for n in needles:
            if n in dw and dw[n] is not None:
                return dw[n]
        norm_map = {str(k).lower().replace(" ", "").replace("_", ""): v for k, v in dw.items()}
        for n in needles:
            nk = n.lower().replace(" ", "").replace("_", "")
            if nk in norm_map and norm_map[nk] is not None:
                return norm_map[nk]
        return None

    # 1. atr14 (from rsi2_atr14, RSI2 ATR14, atr14, ATR14, or computed ATR14)
    atr14_raw = _lookup("rsi2_atr14", "RSI2 ATR14", "atr14", "ATR14", "ATR 14", "atr_14", "atr_at_signal", "atr")
    atr14 = _to_float(atr14_raw)

    # 2. signal_pack
    sig_pack_raw = _lookup("signal_pack", "Signal Pack", "signal_pack_num")
    signal_pack = _to_float(sig_pack_raw)

    # 3. fade_long (explicit in dw, or Signal Pack bit 2 inverted)
    # Pine exports 'not fadeZoneLong ? 4 : 0'. Bit 2 (4) set means NOT-fade (fade off -> 0.0).
    # Bit 2 unset means fade ACTIVE (fade on -> 1.0).
    fade_long: Optional[float] = None
    if "fade_long" in dw and dw["fade_long"] is not None:
        val = dw["fade_long"]
        fade_long = 1.0 if val in (1, 1.0, True, "1", "true", "True") else (0.0 if val in (0, 0.0, False, "0", "false", "False") else None)
    elif "fade_gate" in dw and dw["fade_gate"] is not None:
        val = dw["fade_gate"]
        fade_long = 1.0 if val in (1, 1.0, True, "1", "true", "True") else (0.0 if val in (0, 0.0, False, "0", "false", "False") else None)
    elif signal_pack is not None:
        try:
            m = int(round(signal_pack))
            fade_long = 0.0 if (m & 4) else 1.0
        except Exception:
            fade_long = None

    # 4. long_in_zone (Zone RR Flags Pack bit 0)
    # Bit 0 (1) set means long_in_zone == 1.0
    long_in_zone: Optional[float] = None
    zr_flags_raw = _lookup("zone_rr_flags", "Zone RR Flags Pack", "zone_rr_flags_pack")
    if zr_flags_raw is not None:
        zr_num = _to_float(zr_flags_raw)
        if zr_num is not None:
            try:
                m_zr = int(round(zr_num))
                long_in_zone = 1.0 if (m_zr & 1) else 0.0
            except Exception:
                long_in_zone = None
    if long_in_zone is None:
        iz_raw = _lookup("long_in_zone", "Long in Zone", "in_zone")
        if iz_raw is not None:
            if iz_raw in (1, 1.0, True, "1", "1.0", "true", "True"):
                long_in_zone = 1.0
            elif iz_raw in (0, 0.0, False, "0", "0.0", "false", "False"):
                long_in_zone = 0.0

    # 5. action_long (action_long or Action Long Code or Context Action Pack % 32)
    act_raw = _lookup("action_long", "Action Long Code", "action_code")
    action_long = _to_float(act_raw)
    if action_long is None:
        cap_raw = _lookup("context_action_pack", "Context Action Pack")
        if cap_raw is not None:
            cap_num = _to_float(cap_raw)
            if cap_num is not None:
                try:
                    action_long = float(int(round(cap_num)) % 32)
                except Exception:
                    action_long = None

    # 6. ext_z_self
    ext_z_raw = _lookup("ext_z_self", "Ext Z Self Relative", "ext_z", "ext_z_self_relative")
    ext_z_self = _to_float(ext_z_raw)

    # 7. price
    px_raw = _lookup("price", "close", "Close", "last_price", "spot")
    price = _to_float(px_raw)

    # 8. long_rr_at_market
    rr_mkt_raw = _lookup("long_rr_at_market", "Long RR At Market", "rr_at_market", "rr_at_market_at_signal")
    long_rr_at_market = _to_float(rr_mkt_raw)

    # 9. long_stop_loss
    stop_raw = _lookup("long_stop_loss", "Long Stop Loss", "tactical_stop", "stop")
    long_stop_loss = _to_float(stop_raw)

    return {
        "atr14": atr14,
        "fade_long": fade_long,
        "long_in_zone": long_in_zone,
        "signal_pack": signal_pack,
        "action_long": action_long,
        "ext_z_self": ext_z_self,
        "price": price,
        "long_rr_at_market": long_rr_at_market,
        "long_stop_loss": long_stop_loss,
    }


def _is_short_actionable(
    g: Dict[str, Any],
    dw: Dict[str, Any],
    plan_dict: Dict[str, Any],
    spy_above_ema20: Optional[bool],
) -> Tuple[bool, List[str]]:
    """Symmetric gate for SHORT plans when explicit short levels (stop > entry > t1) are provided."""
    fails: List[str] = []
    in_zone = plan_dict.get("in_zone")
    if in_zone is None and isinstance(dw, dict):
        in_zone = dw.get("short_in_zone")
    try:
        in_zone_f = float(in_zone) if in_zone is not None else None
    except (TypeError, ValueError):
        in_zone_f = None
    if in_zone_f != 1.0:
        fails.append("not in the short zone")

    entry = plan_dict.get("entry") if plan_dict.get("entry") is not None else g.get("price")
    stop = plan_dict.get("stop") if plan_dict.get("stop") is not None else (
        plan_dict.get("tactical_stop") if plan_dict.get("tactical_stop") is not None else _dw_float(dw, "short_stop_loss", "Short Stop Loss")
    )
    t1 = plan_dict.get("t1") if plan_dict.get("t1") is not None else (
        plan_dict.get("target_1") if plan_dict.get("target_1") is not None else _dw_float(dw, "short_target", "Short Target")
    )
    atr = plan_dict.get("atr") if plan_dict.get("atr") is not None else (
        plan_dict.get("atr14") if plan_dict.get("atr14") is not None else g.get("atr14")
    )

    try:
        e_f = float(entry) if entry is not None else None
        s_f = float(stop) if stop is not None else None
        t_f = float(t1) if t1 is not None else None
        a_f = float(atr) if atr is not None else None
    except (TypeError, ValueError):
        e_f = s_f = t_f = a_f = None

    if not (e_f and s_f and t_f and s_f > e_f > t_f > 0):
        fails.append("invalid short geometry (need stop > entry > T1)")
    else:
        rr = (e_f - t_f) / (s_f - e_f)
        floor = rr_config.min_rr()
        if rr < floor:
            fails.append(f"RR@mkt {round(rr, 2)} < {floor} floor")
        if a_f is None or a_f <= 0:
            fails.append("atr14 missing for stop-width check")
        else:
            width = (s_f - e_f) / a_f
            if width < STOP_ATR_MIN:
                fails.append(f"stop width {width:.3f} ATR < {STOP_ATR_MIN} floor (inside noise)")

    if spy_above_ema20 is True:
        fails.append("SPY above 20 EMA (bullish tide — shorts gated)")

    return (not fails), fails


def is_actionable(dw: Dict[str, Any], plan: Optional[Dict[str, Any]] = None) -> Tuple[bool, List[str]]:
    """Return (passes, reasons_for_failure).

    `dw` is either normalized gate inputs or the parsed data-window dict.
    `plan` is the side plan dict (output of ``_plan`` or equivalent).
    Fails closed: missing fields emit named rejection reasons; no defaults anywhere.
    """
    g = gate_inputs_from_datawindow(dw)
    fails: List[str] = []
    plan_dict = plan if isinstance(plan, dict) else {}
    spy_above_ema20 = plan_dict.get("spy_above_ema20")
    if spy_above_ema20 is None and isinstance(dw, dict):
        spy_above_ema20 = dw.get("spy_above_ema20")

    side = plan_dict.get("side") or (dw.get("side") if isinstance(dw, dict) else None)
    if not side:
        fails.append("missing side")
    elif str(side).lower() == "short":
        has_short_levels = (
            plan_dict.get("stop") is not None
            or plan_dict.get("tactical_stop") is not None
            or (isinstance(dw, dict) and _dw_float(dw, "short_stop_loss", "Short Stop Loss") is not None)
        )
        if has_short_levels:
            return _is_short_actionable(g, dw if isinstance(dw, dict) else {}, plan_dict, spy_above_ema20)
        fails.append(f"not a long plan (side={side!r})")
    elif str(side).lower() != "long":
        fails.append(f"not a long plan (side={side!r})")

    # in-zone bit.
    in_zone = g.get("long_in_zone")
    if in_zone is None and plan_dict.get("in_zone") is not None:
        try:
            in_zone = float(plan_dict.get("in_zone"))
        except (ValueError, TypeError):
            in_zone = None

    if in_zone is None:
        fails.append("long_in_zone missing")
    elif in_zone != 1 and in_zone != 1.0:
        fails.append("not in the long zone")

    # Long RR At Market >= min_rr (unrounded).
    rr_at_market = 1.0 if plan_dict.get("one_r_target") else g.get("long_rr_at_market")
    if rr_at_market is None and plan_dict.get("rr") is not None:
        try:
            rr_at_market = float(plan_dict.get("rr"))
        except (ValueError, TypeError):
            rr_at_market = None

    if rr_at_market is None:
        px = plan_dict.get("entry") if plan_dict.get("entry") is not None else g.get("price")
        st = plan_dict.get("stop") if plan_dict.get("stop") is not None else (plan_dict.get("tactical_stop") if plan_dict.get("tactical_stop") is not None else g.get("long_stop_loss"))
        tgt = plan_dict.get("t1") if plan_dict.get("t1") is not None else (plan_dict.get("target_1") if plan_dict.get("target_1") is not None else (plan_dict.get("target") if plan_dict.get("target") is not None else None))
        if px is not None and st is not None and tgt is not None:
            try:
                px_f, st_f, tgt_f = float(px), float(st), float(tgt)
                if px_f > st_f and tgt_f > px_f:
                    rr_at_market = round((tgt_f - px_f) / (px_f - st_f), 2)
            except (ValueError, TypeError):
                pass

    if rr_at_market is None:
        fails.append("long_rr_at_market missing")
    else:
        floor = rr_config.min_rr()
        if rr_at_market < floor:
            fails.append(f"RR@mkt {rr_at_market} < {floor} floor")

    # Stop width (entry - stop) / ATR >= STOP_ATR_MIN.
    entry = plan_dict.get("entry") if plan_dict.get("entry") is not None else g.get("price")
    stop = plan_dict.get("stop") if plan_dict.get("stop") is not None else (plan_dict.get("tactical_stop") if plan_dict.get("tactical_stop") is not None else g.get("long_stop_loss"))
    atr = plan_dict.get("atr") if plan_dict.get("atr") is not None else (plan_dict.get("atr14") if plan_dict.get("atr14") is not None else g.get("atr14"))

    if entry is None:
        fails.append("price missing for stop-width check")
    if stop is None:
        fails.append("long_stop_loss missing for stop-width check")
    if atr is None:
        fails.append("atr14 missing for stop-width check")
    elif atr <= 0:
        fails.append("ATR <= 0")

    if entry is not None and stop is not None and atr is not None and atr > 0:
        try:
            e_num, s_num, a_num = float(entry), float(stop), float(atr)
        except (TypeError, ValueError):
            e_num = s_num = a_num = 0.0
        if e_num > 0 and a_num > 0:
            width = (e_num - s_num) / a_num
            eff_floor = STOP_ATR_MIN
            if plan_dict.get("close_only_stop"):
                from src.tracking import trade_rules as _tr
                eff_floor = _tr.dynamic_swing_atr_floor(
                    a_num / e_num,
                    hv20_low=_tr._is_compressed_dw(dw if isinstance(dw, dict) else None),
                    close_only=True,
                )
            if width < eff_floor - 1e-6:
                fails.append(
                    f"stop width {width:.3f} ATR < {eff_floor} floor "
                    "(inside noise: setup has no room to be wrong; widen stop + shrink size, convert to defined-risk, or pass)"
                )

    # PB bit (Signal Pack bit 5).
    sig_pack = g.get("signal_pack")
    if sig_pack is None:
        fails.append("signal_pack missing")
    else:
        try:
            m = int(round(float(sig_pack)))
        except (TypeError, ValueError):
            fails.append("signal_pack unparseable")
        else:
            if not (m & 32):
                fails.append("not PB funnel")

    # Fade off: Signal Pack bit 2 set (Pine NOT-fade, i.e. fade_long == 0.0).
    fade_long = g.get("fade_long")
    if fade_long is None:
        fails.append("fade_long missing")
    elif fade_long:
        fails.append("fade gate active (do not chase)")

    # Action codes 17/18 off.
    action_code_raw = g.get("action_long")
    if action_code_raw is None:
        fails.append("action_long missing")
    else:
        try:
            act_code = int(round(float(action_code_raw)))
        except (TypeError, ValueError):
            fails.append("action_long unparseable")
        else:
            if act_code in (17, 18):
                fails.append(f"action code {act_code} (PARABOLIC/TOXIC)")

    # Ext Z < 2.5.
    ext_z = g.get("ext_z_self")
    if ext_z is None:
        fails.append("ext_z_self missing")
    elif ext_z >= 2.5:
        fails.append(f"ext_z_self {ext_z} >= 2.5")

    if spy_above_ema20 is False:
        # 10y replay: SPY <= 20 EMA splits into REBOUND_RECOVERY (200 SMA rising, SPY > 5 EMA,
        # >= +2% off the 10d low — Stage-2 RS leaders +2.31%/21d at 64.9% win) vs ACTIVE_WATERFALL /
        # SECULAR_BEAR (55.3% / 47.1% win). Only the waterfall/bear phases gate long dip-buys.
        try:
            from src.screener.rs_core_engine import spy_regime
            _reg = spy_regime() or {}
        except Exception:
            _reg = {}
        if not _reg.get("swing_gate_open"):
            _ph = _reg.get("phase") or "SPY <= 20 EMA"
            fails.append(f"SPY tide gate closed ({_ph} — long dip-buys gated)")

    # Relative-strength floor: buying a pullback in a name already losing to SPY is a falling knife.
    # research_scorecard: run_bucket FELL (10d rel <= -5%) = -0.547R on limits (n=279) vs +0.006R for
    # RAN; research_pattern_lab rel10_pre >= +2% cut 87% of net R drawdown. Mean-reversion lanes
    # (OVERSOLD / RSI2) are exempt -- they buy oversold by design.
    lane = str(plan_dict.get("setup_lane") or (dw.get("setup_lane") if isinstance(dw, dict) else "") or "").upper()
    rel10 = plan_dict.get("rel10_pre")
    if rel10 is None and isinstance(dw, dict):
        rel10 = dw.get("rel10_pre")
    try:
        rel10_f = float(rel10) if rel10 is not None else None
    except (TypeError, ValueError):
        rel10_f = None
    if rel10_f is not None and rel10_f <= -0.05 and lane not in (MEAN_REVERSION_LANES | BOTTOM_FISH_LANES):
        fails.append(f"falling knife: 10d rel strength {rel10_f*100:.1f}% <= -5% vs SPY")

    return (not fails), fails


LEVEL_MISMATCH_PCT: float = 2.0


def _dw_float(dw: Dict[str, Any], *needles: str) -> Optional[float]:
    norm = {str(k).lower().replace(" ", "").replace("_", ""): v for k, v in dw.items()}
    for n in needles:
        val = norm.get(n.lower().replace(" ", "").replace("_", ""))
        if val is None or val == "" or val == "N/A" or val == "null":
            continue
        try:
            return float(str(val).replace(",", "").replace("$", "").strip())
        except (ValueError, TypeError):
            continue
    return None


def dw_long_levels(dw: Optional[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    """Data Window Long Entry / Stop / Target plus close. Missing fields stay None."""
    dw = dw if isinstance(dw, dict) else {}
    return {
        "entry": _dw_float(dw, "long_entry", "Long Entry"),
        "stop": _dw_float(dw, "long_stop_loss", "Long Stop Loss"),
        "target": _dw_float(dw, "long_target", "Long Target"),
        "price": _dw_float(dw, "price", "close", "Close"),
    }


def dw_rr_at_market(levels: Dict[str, Optional[float]], price: Optional[float] = None) -> Optional[float]:
    """Unrounded (target - price) / (price - stop) from Data Window levels; None if undefined."""
    px = price if price else levels.get("price")
    stop, target = levels.get("stop"), levels.get("target")
    if not px or stop is None or target is None or px <= stop or target <= px:
        return None
    return (target - px) / (px - stop)


def level_mismatch(
    dw_levels: Dict[str, Optional[float]],
    other: Dict[str, Optional[float]],
    ref_price: Optional[float],
) -> Optional[str]:
    """Reason string when `other` levels (entry/stop/target) disagree materially with the
    Data Window, or the Data Window stop/target are missing. None when they agree."""
    if dw_levels.get("stop") is None or dw_levels.get("target") is None:
        return "Data Window stop/target missing"
    ref = ref_price or dw_levels.get("price")
    if not ref:
        return "Data Window price missing"
    diffs = []
    for name in ("entry", "stop", "target"):
        o, d = other.get(name), dw_levels.get(name)
        if o and d and abs(o - d) / ref * 100.0 > LEVEL_MISMATCH_PCT:
            diffs.append(f"{name} {o:.2f} vs DW {d:.2f}")
    if diffs:
        return "levels disagree with Data Window (" + ", ".join(diffs) + ")"
    return None


def diagnose_tight_stop_resolution(
    entry: float,
    stop: float,
    target: float,
    atr: float,
    structural_floor: Optional[float] = None,
    options_spread: Optional[Dict[str, Any]] = None,
    earnings_in_window: bool = False,
    iv_rank: Optional[float] = None,
    risk_budget_usd: float = 500.0,
) -> Dict[str, Any]:
    """Evaluates the 3 legitimate institutional fixes when a stop is tighter than STOP_ATR_MIN:
    1. Fix 1: Widen stop to >= STOP_ATR_MIN + shrink share count (respect volatility, keep $ risk constant).
    2. Fix 2: Defined-risk vertical options spread (contractual max loss eliminates wick-out).
    3. Fix 3: Floor credit (CSP) if IV rank is elevated and price sits on support.
    4. Fix 0: Pass (if none produce >= 2.0:1 R:R with a valid stop).
    """
    if atr <= 0 or entry <= stop:
        return {"status": "INVALID", "reason": "invalid ATR or stop >= entry"}

    raw_width = (entry - stop) / atr
    is_tight = raw_width < STOP_ATR_MIN

    widened_stop = round(entry - STOP_ATR_MIN * atr, 2)
    widened_risk = entry - widened_stop
    widened_rr = round((target - entry) / widened_risk, 2) if widened_risk > 0 else 0.0

    breaks_structure = structural_floor is not None and widened_stop < structural_floor

    from src.tracking.trade_rules import compute_position_shares

    desized_shares = compute_position_shares(entry, widened_stop, risk_budget_usd=risk_budget_usd)

    fix1_viable = (widened_rr >= rr_config.min_rr()) and not breaks_structure
    fix2_viable = (
        options_spread is not None
        and not earnings_in_window
        and float(options_spread.get("r_at_t1") or 0.0) >= 1.5
    )
    fix3_viable = (
        iv_rank is not None
        and iv_rank >= 50.0
        and not earnings_in_window
        and not breaks_structure
    )

    recommended_action = "PASS"
    if fix1_viable and not earnings_in_window:
        recommended_action = "FIX_1_WIDEN_AND_DESIZE"
    elif fix2_viable:
        recommended_action = "FIX_2_DEFINED_RISK_SPREAD"
    elif fix3_viable:
        recommended_action = "FIX_3_FLOOR_CREDIT_CSP"

    return {
        "is_tight": is_tight,
        "raw_width_atr": round(raw_width, 3),
        "widened_stop": widened_stop,
        "widened_rr": widened_rr,
        "recommended_shares": desized_shares,
        "breaks_structure": breaks_structure,
        "fix1_viable": fix1_viable,
        "fix2_viable": fix2_viable,
        "fix3_viable": fix3_viable,
        "recommended_action": recommended_action,
        "diagnosis": (
            f"Stop is inside noise floor (<{STOP_ATR_MIN:g} ATR). The setup has no room to be wrong."
            if is_tight
            else f"Stop width is statistically viable (>={STOP_ATR_MIN:g} ATR)."
        ),
    }
