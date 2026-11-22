"""A plan with no entry zone has nothing to arrive at: in_zone must be False.

Regression: entry_mid falls back to spot_price when a zone bound is missing, so the
old proximity check compared spot against itself (0%) and reported in_zone=True for
every zone-less plan -- a false "you can enter here" feeding the actionable gate.
"""

from src.logic.zone_arrival_evaluator import evaluate_target_on_zone_arrival


def test_no_zone_never_reports_in_zone():
    target = {
        "ticker": "TEST",
        "side": "LONG",
        "entry_zone_low": 0.0,
        "entry_zone_high": 0.0,
        "tactical_stop": 90.0,
        "target_1": 130.0,
        "target_2": 140.0,
    }
    res = evaluate_target_on_zone_arrival("TEST", 100.0, target)

    assert res["in_zone"] is False
    assert res["is_actionable_now"] is False
    assert res["verdict"] != "ACTIONABLE_BUY"
    assert "NO ENTRY ZONE" in res["verdict_label"]


def test_real_zone_still_reports_in_zone():
    """Guard against over-correcting: a genuine zone must still read as in zone."""
    target = {
        "ticker": "TEST",
        "side": "LONG",
        "entry_zone_low": 98.0,
        "entry_zone_high": 102.0,
        "tactical_stop": 90.0,
        "target_1": 130.0,
        "target_2": 140.0,
    }
    res = evaluate_target_on_zone_arrival("TEST", 100.0, target)

    assert res["in_zone"] is True
