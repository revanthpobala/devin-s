from unittest.mock import patch

from src.ui.services.action_engine import get_bat_signal


def test_shadow_rows_do_not_count_as_actionable_or_in_zone():
    opportunities = [
        {
            "ticker": "NFLX",
            "in_zone": True,
            "is_actionable": False,
            "needs_deep_research": True,
            "priority_tier": 0,
        },
        {
            "ticker": "MSFT",
            "in_zone": True,
            "is_actionable": True,
            "needs_deep_research": False,
            "priority_tier": 0,
        },
    ]
    with patch("src.ui.services.action_engine._holdings_by_underlying", return_value={}), \
         patch("src.ui.services.action_engine._days_to_earnings", return_value=None):
        sig = get_bat_signal(opportunities=opportunities, regime={}, open_positions=[])

    assert sig["counts"]["actionable"] == 1
    assert sig["counts"]["in_zone"] == 1
    assert sig["counts"]["shadow_candidates"] == 1
    assert "1 in zone" in sig["headline"]
