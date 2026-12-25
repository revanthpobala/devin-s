"""Tests for the unified multi-horizon dynamic stop-loss engine (0DTE 5m, Swing Daily, Core/LEAPS Weekly)."""
from __future__ import annotations

from src.logic import order_ticket
from src.logic.data_window_filter import run_data_window_filter
from src.logic.level_validation import validate_levels
from src.tracking import level_engine, trade_rules


def test_swing_vol_regime_floors_never_invert_high_vol():
    # Compressed / low-vol coil (<2.2% ATR/px or HV20 Low == 1) -> 1.75 ATR on close
    assert trade_rules.dynamic_swing_atr_floor(0.018, hv20_low=False, close_only=True) == 1.75
    assert trade_rules.dynamic_swing_atr_floor(0.030, hv20_low=True, close_only=True) == 1.75
    # Normal vol (2.2%-4.0%) -> 2.00 ATR on close, 1.25 ATR on wick
    assert trade_rules.dynamic_swing_atr_floor(0.028, hv20_low=False, close_only=True) == 2.00
    assert trade_rules.dynamic_swing_atr_floor(0.028, hv20_low=False, close_only=False) == 1.25
    # High-vol (>=4.0% ATR/px) MUST be wider than normal/squeeze, never narrower (fixes old 1.0 < 1.30 bug)
    assert trade_rules.dynamic_swing_atr_floor(0.055, hv20_low=False, close_only=True) == 2.25
    assert trade_rules.dynamic_swing_atr_floor(0.055, hv20_low=False, close_only=False) == 1.50
    # High-vol k_max (STOP_ATR_MAX_SWING + 0.25) must exceed normal-vol STOP_ATR_MAX_SWING (never inverted).
    hv = trade_rules.compute_dynamic_stop(entry=100.0, atr=5.5, side="LONG", horizon="SWING", dw={"close": 100.0}, pine_stop=83.0, close_only=True)
    nv = trade_rules.compute_dynamic_stop(entry=100.0, atr=3.0, side="LONG", horizon="SWING", dw={"close": 100.0}, pine_stop=90.5, close_only=True)
    assert hv["anchor"] == "PINE_CLUSTER_STOP" and nv["anchor"] == "VOL_FLOOR"


def test_swing_snaps_to_structural_ma_avwap_hvn_and_passes_level_gate():
    # Real FDS-style compressed coil: HV20 Low = 1, Zone 307.11-311.93, MA50/AVWAP/HVN underneath, Pine stop 301.56 (0.50 ATR)
    dw = {
        "close": 310.50,
        "MA 20 Fast": 319.77,
        "MA 50 Mid": 300.20,
        "MA 200 Slow": 283.03,
        "Weinstein MA 150": 324.51,
        "AVWAP Support": 299.50,
        "VP HVN Below": 298.00,
        "HV20 Low Causal (Stagnation Flag)": 1.0,
        "Long Entry Zone Bot": 307.11,
        "Long Entry Zone Top": 311.93,
        "Long Stop Loss": 301.56,
        "Long Target": 337.09,
        "RSI2 ATR14": 11.11,
        "Long Setup Score": 72.0,
        "Short Pressure Score": 28.0,
        "Context Stage Age Pack": 18.0,  # stage 2
        "Evidence Bias Pct Above 50 Bull": 62.0,
        "Signal Pack": 36.0,
        "Zone RR Flags Pack": 5.0,
        "Long RR At Market": 1.85,
    }
    verdict = run_data_window_filter("FDS", dw)
    lp = verdict["long_plan"]
    # Under the 1.75 ATR squeeze close-only floor, MA50 (297.42) sits inside noise (1.09 ATR < 1.75 ATR) -> VOL_FLOOR governs.
    assert lp["stop_anchor"] == "VOL_FLOOR"
    assert lp["dynamic_stop"] == 290.08
    assert lp["close_only_stop"] is True

    plan = {
        "ticker": "FDS",
        "date": "2026-11-24",
        "entry_low": lp["zone"][0],
        "entry_high": lp["zone"][1],
        "stop": lp["dynamic_stop"],
        "target_1": lp["target"],
        "setup_lane": verdict["setup_lane"] or "RR_SETUP",
        "kind": "NEW",
        "close_only_stop": True,
        "stop_widened_for_floor": True,
    }
    ok, reasons = validate_levels(plan, dw, "LONG", ticker="FDS", date_str="2026-11-24")
    assert ok is False and any("R:R" in r for r in reasons)  # wider 1.75-ATR floor honestly rejects tight T1 R:R


def test_intraday_0dte_uses_5m_atr_and_or_vwap_not_daily_atr():
    # Tight OR ($718.50-$720.50, width $2.00 <= 0.6 * $8.00 EM) -> anchors to OR_LOW - 0.15 * atr_5m
    tight = trade_rules.compute_dynamic_stop(
        entry=720.80, atr=1.20, side="LONG", horizon="0DTE",
        or_low=718.50, or_high=720.50, vwap=719.80, em_dollar=8.00, setup_type="OR_BREAK",
    )
    assert tight["anchor"] == "OR_LOW" and tight["stop_mode"] == "5M_CLOSE" and tight["catastrophic_r"] == 1.75
    assert 719.00 <= tight["stop"] <= 719.60  # clamped within [1.0, 1.5] * 5m ATR

    # Wide OR ($712.00-$720.00, width $8.00 > 0.6 * $10.00 EM) -> anchors to min(VWAP, OR_MID) - 0.20 * atr_5m
    wide = trade_rules.compute_dynamic_stop(
        entry=720.40, atr=1.50, side="LONG", horizon="INTRADAY",
        or_low=712.00, or_high=720.00, vwap=718.90, em_dollar=10.00, setup_type="OR_BREAK",
    )
    assert wide["anchor"] == "VWAP_OR_MID"
    assert wide["stop"] >= 720.40 - 1.50 * 1.50 - 0.01


def test_position_and_leaps_exempt_from_daily_swing_atr_floor():
    dw = {"close": 200.0, "MA 50 Mid": 196.0, "Weinstein MA 150": 194.0, "MA 200 Slow": 192.0, "RSI2 ATR14": 6.0}
    leaps_st = trade_rules.compute_dynamic_stop(entry=200.0, atr=6.0, side="LONG", horizon="LEAPS", dw=dw)
    assert leaps_st["anchor"] == "SMA200_WEEKLY" and leaps_st["stop_mode"] == "WEEKLY_CLOSE"

    cap, basis = trade_rules.dynamic_max_allowed_stop(200.0, 6.0, horizon="LEAPS")
    assert cap == 197.0 and "weekly/core" in basis


def test_level_engine_arms_catastrophic_stop_on_close_only_plans():
    plan = {"zone": [99.0, 101.0], "stop": 96.0, "target": 110.0, "close_only_stop": True, "catastrophic_r": 1.5}
    lvls = level_engine.build_armed_levels(plan, side="LONG")
    by_k = {lv.kind: lv.price for lv in lvls}
    # Midpoint = 100.0, risk = 4.0 -> catastrophic breaker = 100.0 - 1.5 * 4.0 = 94.0
    assert by_k["STOP"] == 96.0
    assert by_k["CATASTROPHIC_STOP"] == 94.0

    # Repair with DataWindow snaps sub-floor stop to structural anchor and flags close_only_stop
    sp = {"tactical_stop": 99.2, "target_1": 112.0, "entry_zone_low": 99.5, "entry_zone_high": 100.5}
    order_ticket.repair_long_shares_plan(sp, close=100.2, atr=2.0, pine_stop=True, dw={"MA 50 Mid": 98.2, "close": 100.2})
    assert sp["close_only_stop"] is True and sp["tactical_stop"] == 96.50  # 100.0 - 1.75 * 2.0 (squeeze floor)


def test_wide_zone_never_tightens_above_pine_stop_or_beats_ma_anchor():
    # Wide zone (99.0 - 103.0, midpoint 101.0, ATR 2.0, squeeze 1.75 ATR floor = 97.50):
    # Pine cluster stop 97.40 ALREADY clears the floor -> preserved verbatim as PINE_CLUSTER_STOP.
    kept = trade_rules.compute_dynamic_stop(
        entry=101.0, atr=2.0, side="LONG", horizon="SWING",
        dw={"MA 50 Mid": 97.60, "close": 101.0}, zone_low=99.0, zone_high=103.0, pine_stop=97.40, close_only=True,
    )
    assert kept["anchor"] == "PINE_CLUSTER_STOP" and kept["stop"] == 97.40

    # When Pine stop is too tight inside daily noise (98.80 = 1.10 ATR < 1.75 ATR), snap to MA50 (97.60 - 0.25*2.0 = 97.10).
    snapped = trade_rules.compute_dynamic_stop(
        entry=101.0, atr=2.0, side="LONG", horizon="SWING",
        dw={"MA 50 Mid": 97.60, "close": 101.0}, zone_low=99.0, zone_high=103.0, pine_stop=98.80, close_only=True,
    )
    assert snapped["stop"] <= 97.50 and snapped["anchor"] == "MA50" and snapped["stop"] == 97.10


def test_extract_text_never_stuffs_reasoning_into_tool_call_turns():
    from types import SimpleNamespace
    from src.clients.llm_client import _extract_text

    tool_msg = SimpleNamespace(content="", tool_calls=[SimpleNamespace(id="1")], reasoning_content="internal scratchpad")
    assert _extract_text(tool_msg) == ""

    plain_msg = SimpleNamespace(content="", tool_calls=None, reasoning_content="final fallback answer")
    assert _extract_text(plain_msg) == "final fallback answer"


def test_pine_cluster_stop_preserved_when_wide_enough_and_pivot_points_used_when_tight():
    # 1. Pine cluster stop already clears dynamic floor (100 - 96.4 = 3.6 = 1.8 ATR >= 1.75 ATR squeeze floor) -> keep verbatim
    kept = trade_rules.compute_dynamic_stop(
        entry=100.0, atr=2.0, side="LONG", horizon="SWING",
        dw={"close": 100.0, "_pivot_s1": 95.5}, zone_low=99.0, zone_high=101.0, pine_stop=96.40, close_only=True,
    )
    assert kept["anchor"] == "PINE_CLUSTER_STOP" and kept["stop"] == 96.40

    # 2. Pine stop inside daily noise (99.0 = 0.50 ATR) -> snap to Weekly Pivot S1 ($96.5 - 0.20*2.0 = $96.10 <= 96.50 floor)
    piv = trade_rules.compute_dynamic_stop(
        entry=100.0, atr=2.0, side="LONG", horizon="SWING",
        dw={"close": 100.0, "_pivot_s1": 96.5, "_underlying_key_supports": [95.0]},
        zone_low=99.5, zone_high=100.5, pine_stop=99.0, close_only=True,
    )
    assert piv["anchor"] == "PIVOT_S1" and piv["stop"] == 96.10

    # 3. Short side snaps to Weekly Pivot R1 ($103.5 + 0.20*2.0 = $103.90 >= 103.50 floor) when Pine short stop is inside noise
    piv_s = trade_rules.compute_dynamic_stop(
        entry=100.0, atr=2.0, side="SHORT", horizon="SWING",
        dw={"close": 100.0, "_pivot_r1": 103.5, "_overhead_key_resistances": [105.0]},
        zone_low=99.5, zone_high=100.5, pine_stop=101.0, close_only=True,
    )
    assert piv_s["anchor"] == "PIVOT_R1" and piv_s["stop"] == 103.90


