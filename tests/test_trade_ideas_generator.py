"""
tests/test_trade_ideas_generator.py
===================================
Unit tests for institutional trade ideas generator across:
1. Open positions (scale out, capital defense, covered call)
2. Disciplined wait / anti-chase (NO_ENTRY, pullback limit ceiling)
3. Momentum breakout trigger (BREAKOUT)
4. Resting limit buy in accumulation zone
5. Genuine invalid geometry rejection
"""

import pytest
from src.logic.trade_ideas_generator import generate_trade_ideas_for_target


def test_qqq_disciplined_wait_anti_chase():
    """QQQ has entry_type='NO_ENTRY' because spot R:R is 0.20:1, with entry_max=651.79."""
    target = {
        "ticker": "QQQ",
        "entry_type": "NO_ENTRY",
        "entry_zone_low": 0.0,
        "entry_zone_high": 0.0,
        "tactical_stop": 642.43,
        "target_1": 670.50,
        "entry_max": 651.79,
        "last_price": 665.86,
        "options_summary": "2026-12-24 656/670 call spread, debit 7.68",
        "options_structure": "BULL_CALL_SPREAD",
    }
    ideas = generate_trade_ideas_for_target(target)
    assert len(ideas) == 3

    wait_card = ideas[0]
    assert wait_card["category"] == "DISCIPLINED WAIT"
    assert wait_card["badge"] == "NO CHASE"
    assert "651.79" in wait_card["action"]
    assert "670.50" in wait_card["action"]
    assert "665.86" in wait_card["action"]
    assert "Wait for Pullback: ≤ $651.79" in wait_card["metrics"]

    opt_card = ideas[1]
    assert opt_card["category"] == "LEVERAGED VEHICLE"
    assert opt_card["badge"] == "DEFINED RISK"

    inv_card = ideas[2]
    assert inv_card["category"] == "RISK DEFENSE"
    assert "642.43" in inv_card["metrics"]


def test_breakout_momentum_trigger():
    """ALNY has entry_type='BREAKOUT' at $160.72 with stop $146.89 and target $192.27."""
    target = {
        "ticker": "ALNY",
        "entry_type": "BREAKOUT",
        "breakout_level": 160.72,
        "tactical_stop": 146.89,
        "target_1": 192.27,
        "options_summary": "Defined-risk call debit spread",
    }
    ideas = generate_trade_ideas_for_target(target)
    assert len(ideas) == 3
    assert ideas[0]["badge"] == "BUY STOP"
    assert "160.72" in ideas[0]["action"]
    assert "1:2.28" in ideas[0]["metrics"]


def test_standard_limit_buy():
    """CAT has limit zone $555.07 - $561.30, stop $535.16, target $613.57."""
    target = {
        "ticker": "CAT",
        "entry_type": "LIMIT",
        "entry_zone_low": 555.07,
        "entry_zone_high": 561.30,
        "tactical_stop": 535.16,
        "target_1": 613.57,
        "options_summary": "Bull call spread",
    }
    ideas = generate_trade_ideas_for_target(target)
    assert len(ideas) == 3
    assert ideas[0]["badge"] == "LIMIT BUY"
    assert "555.07" in ideas[0]["metrics"]
    assert "1:2.00" in ideas[0]["metrics"]


def test_genuine_invalid_geometry():
    """Levels are genuinely invalid when stop >= target or stop >= entry_low."""
    target = {
        "ticker": "BAD",
        "entry_type": "LIMIT",
        "entry_zone_low": 100.0,
        "entry_zone_high": 105.0,
        "tactical_stop": 110.0,  # stop above entry
        "target_1": 120.0,
    }
    ideas = generate_trade_ideas_for_target(target)
    assert len(ideas) == 1
    assert ideas[0]["category"] == "INVALID GEOMETRY"
    assert ideas[0]["badge"] == "INVALID SETUP"


def test_open_position_separates_share_avg_from_cc_lot_avg():
    """Share scale-out math uses blended average_price while covered-call basis uses cc_lot_avg_price."""
    target = {"ticker": "XYZ", "last_price": 105.0, "tactical_stop": 95.0, "target_1": 120.0}
    pos = {
        "has_position": True,
        "quantity": 150,
        "average_price": 100.0,
        "cc_lot_avg_price": 125.0,
        "available_cc_lots": 1,
        "deliverable_cc_lots": 1,
        "accounts": [{"account": "...111", "quantity": 100}, {"account": "...222", "quantity": 50}],
        "side": "LONG",
    }
    ideas = {i["id"]: i for i in generate_trade_ideas_for_target(target, position=pos)}
    assert "breakeven ($100.00)" in ideas["scale_out"]["action"]
    assert "$125.00+" in ideas["options_yield"]["action"]
    assert "cost basis ($125.00)" in ideas["options_yield"]["action"]
