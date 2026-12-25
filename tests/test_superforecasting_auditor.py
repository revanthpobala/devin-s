from unittest.mock import patch

import pandas as pd

from src.tracking.superforecasting_auditor import (
    evaluate_prediction_outcome,
    parse_event_condition,
)


def test_parse_event_condition_touch_direction_vs_spot():
    assert parse_event_condition({"type": "touch", "level": 90}, spot=100.0) == ("BELOW", 90.0, "TOUCH", None)
    assert parse_event_condition({"type": "touch", "level": 110}, spot=100.0) == ("ABOVE", 110.0, "TOUCH", None)
    assert parse_event_condition({"type": "touch", "level": 100}, spot=100.0) == ("ABOVE", 100.0, "TOUCH", None)


def test_evaluate_prediction_outcome_touch_below_spot_not_hit_on_bar1():
    hist = pd.DataFrame(
        {"Open": [100.0, 99.0], "High": [102.0, 101.0], "Low": [95.0, 96.0], "Close": [99.0, 100.5]},
        index=pd.to_datetime(["2026-10-02", "2026-10-05"]),
    )
    with patch("src.tracking.superforecasting_auditor.get_report_date_close", return_value=100.0), \
         patch("src.tracking.superforecasting_auditor.get_historical_price_history", return_value=hist) as mock_hist:
        outcome, eval_px = evaluate_prediction_outcome(
            ticker="TST",
            pred_data={"type": "touch", "level": 90},
            report_date_str="2026-10-01",
            target_date_str="2026-10-15",
        )
        assert outcome == 0
        assert eval_px == 100.5
        mock_hist.assert_called_once_with("TST", "2026-10-01", "2026-10-15")


def test_evaluate_prediction_outcome_touch_above_spot_hits():
    hist = pd.DataFrame(
        {"Open": [100.0, 102.0], "High": [104.0, 111.0], "Low": [99.0, 101.0], "Close": [102.0, 109.0]},
        index=pd.to_datetime(["2026-10-02", "2026-10-05"]),
    )
    with patch("src.tracking.superforecasting_auditor.get_report_date_close", return_value=100.0), \
         patch("src.tracking.superforecasting_auditor.get_historical_price_history", return_value=hist):
        outcome, eval_px = evaluate_prediction_outcome(
            ticker="TST",
            pred_data={"type": "touch", "level": 110},
            report_date_str="2026-10-01",
            target_date_str="2026-10-15",
        )
        assert outcome == 1
        assert eval_px == 109.0
