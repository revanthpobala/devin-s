import pytest
from src.logic.deep_research import deterministic as det
from src.logic.level_validation import validate_levels, _pine_drift
from src.logic.data_window_filter import run_data_window_filter

def test_stx_registry_outlier_stop_protection():
    """Verify that an ancient Pine stop (e.g. $296 on a $461 stock with null zone) is not adopted."""
    dw = {
        "Close": 460.99,
        "atr14": 54.53,
        "Long Stop Loss": 296.37,
        "Long Target": 634.94,
        "Long Entry Zone Bot": None,
        "Long Entry Zone Top": None,
    }
    reg = det.registry(dw, 54.53)
    
    from src.tracking.rr_config import STOP_ATR_MIN
    expected_floor = round(460.99 - STOP_ATR_MIN * 54.53, 2)
    assert reg["ATR_FLOOR_STOP"]["price"] == expected_floor
    assert reg["ATR_FLOOR_STOP"]["source"] == f"computed: CLOSE - {STOP_ATR_MIN:g} x ATR14"
    # Ensure it did NOT take 296.37
    assert reg["ATR_FLOOR_STOP"]["price"] != 296.37


def test_as_list_string_protection():
    """Verify that strings are coerced to a 1-element list instead of iterating character-by-character."""
    text = "Both reports agree the fundamentals are intact."
    res = det._as_list(text)
    assert res == [text]
    assert len(res) == 1
    assert res != list(text)

    # List is unchanged
    assert det._as_list(["item1", "item2"]) == ["item1", "item2"]
    # None or empty string becomes empty list
    assert det._as_list("") == []
    assert det._as_list(None) == []


def test_level_validation_ignores_phantom_pine_stop():
    """Verify that a tactical stop (e.g. 433.33) is not rejected when Pine has no active entry zone."""
    dw = {
        "Close": 460.99,
        "atr14": 54.53,
        "Long Stop Loss": 296.37,
        "Long Target": 634.94,
        "Long Entry Zone Bot": None,
        "Long Entry Zone Top": None,
    }
    plan = {
        "side": "LONG",
        "entry_type": "LIMIT",
        "spot": 461.23,
        "entry_zone_low": 452.0,
        "entry_zone_high": 466.0,
        "tactical_stop": 380.0,
        "target_1": 555.0,
        "target_2": 634.94,
        "breakout_level": 0.0,
    }
    
    # Drift check should pop 'stop' and not report drift on stop against 296.37
    drifts = _pine_drift(plan, dw, "LONG")
    drift_fields = [d["field"] for d in drifts]
    assert "stop" not in drift_fields

    # validate_levels should not fail on 'exceeds max allowed stop $296.37'
    ok, reasons = validate_levels(plan, dw, "LONG")
    stop_reasons = [r for r in reasons if "exceeds max allowed stop" in r or "pine drift on stop" in r]
    assert stop_reasons == []


def test_oversold_lane_clamps_outlier_stop():
    """Verify that oversold_lane clamps a detached 35% outlier stop to tight_stop."""
    import json
    import os
    stx_dw_path = os.path.join("data", "triage", "2026-11-08", "force", "STX", "STX_datawindow.json")
    if os.path.exists(stx_dw_path):
        with open(stx_dw_path) as f:
            raw_dw = json.load(f)
    else:
        raw_dw = {
            "time": "2026-11-06",
            "close": "460.99",
            "high": "508.00",
            "low": "449.28",
            "open": "505.53",
            "MA 20 Fast": "640.61",
            "MA 50 Mid": "729.93",
            "MA 200 Slow": "679.23",
            "Weinstein MA 150": "746.86",
            "AVWAP Resistance": "810.83",
            "AVWAP Support": "463.97",
            "RSI2 ATR14": "54.53",
            "Ext Z Self Relative": "-3.20",
            "Long Stop Loss": "296.37",
            "Long Target": "634.94",
            "Context Action Pack": "490", # action code 10 (WAIT)
            "Signal Pack": "52",
            "Long Rev Zone": "0",
            "Context Stage Age Pack": "204", # Stage 4
        }
    verdict = run_data_window_filter("STX", raw_dw)
    
    # Stop should not be 296.37
    assert verdict["long_plan"]["stop"] != 296.37
    # Should be clamped to tight_stop (≈ 433.33)
    assert abs(verdict["long_plan"]["stop"] - 433.33) < 1.0


def test_scenario_normalize_rejects_phantom_pine_stop():
    """Verify that normalize in scenario_plans does not adopt a 35% detached Pine stop."""
    from datetime import date
    from src.logic.scenario_plans import normalize
    
    flat = {
        "kind": "PULLBACK",
        "trigger": 450.0,
        "stop": 412.0,
        "target": 634.94,
        "zone_low": 440.0,
        "window_end": "2026-11-20",
    }
    spot = 460.99
    atr = 54.53
    em_pct = 25.0
    today = date(2026, 11, 8)
    # Pass phantom pine stop 296.37
    sc, why = normalize(flat, spot, atr, em_pct, today, earnings=None, pine_stop=296.37)
    assert sc is not None
    # Stop should be 412.0 (or at least close to 440 - 0.7 * 54.53 = 401.83), NOT moved to 296.37
    assert sc["stop"] > 350.0
    assert sc["stop"] != 296.37
