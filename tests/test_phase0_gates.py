"""Phase 0 gate changes: Pine-stop rule, zone-top R:R for waiting limits, earnings as flag vs reject."""

from unittest.mock import patch

import pytest

from src.logic import level_validation as lv
from src.logic.level_validation import validate_levels


def _plan(**kw):
    p = {
        "entry_type": "LIMIT", "entry_zone_low": 98.0, "entry_zone_high": 100.0,
        "tactical_stop": 95.0, "target_1": 112.0, "target_2": 118.0,
        "setup_lane": "JUDGE", "source": "judge", "kind": "NEW",
    }
    p.update(kw)
    return p


def _dw(**kw):
    d = {"Close": 100.0, "RSI2 ATR14": 2.0, "Long Stop Loss": 95.5}
    d.update(kw)
    return d


def _run(plan, dw, earn=None):
    with patch.object(lv, "earnings_days_for", return_value=earn), \
         patch.object(lv, "_signal_bar_low", return_value=0.0):
        return validate_levels(plan, dw, "LONG", ticker="TEST", date_str="2026-10-15")


def _stop_msgs(reasons):
    return [r for r in reasons if "max allowed stop" in r]


def test_stop_at_or_below_pine_stop_passes_even_when_inside_one_atr():
    # fill 98, ATR 2: the old rule needed stop <= 96. Pine stop is 95.5, stop 95 is below it.
    ok, reasons = _run(_plan(), _dw())
    assert not _stop_msgs(reasons), reasons


def test_stop_tighter_than_pine_stop_fails():
    ok, reasons = _run(_plan(tactical_stop=96.5), _dw())
    assert _stop_msgs(reasons)


def test_no_pine_stop_uses_atr_noise_floor():
    from src.tracking.trade_rules import STOP_ATR_MIN

    dw = _dw()
    dw.pop("Long Stop Loss")
    limit = 98.0 - STOP_ATR_MIN * 2.0  # fill 98, ATR 2: the regime noise floor below the fill
    ok, reasons = _run(_plan(tactical_stop=round(limit + 0.2, 2)), dw)
    assert _stop_msgs(reasons)
    ok, reasons = _run(_plan(tactical_stop=round(limit, 2)), dw)
    assert not _stop_msgs(reasons)


def test_waiting_limit_uses_zone_top_rr_not_at_market():
    # spot 103 above the zone; at market (112-103)/(103-95)=1.1, at zone top (112-100)/(100-95)=2.4
    plan = _plan()
    ok, reasons = _run(plan, _dw(Close=103.0))
    assert plan["deferred"] is True
    assert plan["rr_at_zone"] == pytest.approx(2.4)
    assert not any("R:R" in r and "below" in r and "floor" in r and "planned" not in r for r in reasons), reasons


def test_chase_beyond_half_the_move_is_not_deferred():
    plan = _plan()
    _run(plan, _dw(Close=107.0))  # 7 > 0.5 * 12
    assert plan["deferred"] is False
    assert plan["rr_at_zone"] is None


def test_market_entry_keeps_at_market_rr():
    plan = _plan(entry_type="MARKET")
    ok, reasons = _run(plan, _dw(Close=103.0))
    assert plan["deferred"] is False
    assert any("at-market R:R" in r for r in reasons)


def test_earnings_is_not_a_blackout_when_stance_declared():
    plan = _plan(entry_zone_high=104.0, earnings_stance="hold through")
    ok, reasons = _run(plan, _dw(Close=103.0), earn=10)
    assert plan["earnings_stance"] == "HOLD_THROUGH"
    assert not any("earnings" in r for r in reasons)


def test_judge_plan_inside_earnings_window_must_declare_stance():
    plan = _plan(entry_zone_high=104.0)
    ok, reasons = _run(plan, _dw(Close=103.0), earn=10)
    assert any("earnings_stance missing" in r for r in reasons)


def test_no_stance_needed_outside_window():
    ok, reasons = _run(_plan(), _dw(), earn=40)
    assert not any("earnings" in r for r in reasons)


def test_earnings_days_ride_on_a_waiting_plan():
    plan = _plan(earnings_stance="EXIT_BEFORE")
    ok, reasons = _run(plan, _dw(Close=103.0), earn=10)
    assert plan["deferred"] is True
    assert plan["earnings_days"] == 10
    assert not any("earnings" in r for r in reasons)


def test_replay_rejected_plans_snapshot():
    """Replays the rejected_plans copy when present; every plan must run through the validator without error."""
    import json
    import sqlite3
    from pathlib import Path

    db = Path("/tmp/rw/research_watch.db")
    if not db.exists():
        pytest.skip("rejected_plans snapshot not available")
    rows = sqlite3.connect(db).execute(
        "select ticker, date, plan_json from rejected_plans where date >= '2026-10-05'"
    ).fetchall()
    seen, passed = set(), 0
    for t, d, pj in rows:
        if (t, d) in seen or not pj:
            continue
        seen.add((t, d))
        plan = json.loads(pj)
        plan.pop("rr_at_market", None)
        dw = {"Close": plan.get("spot") or 0.0}
        with patch.object(lv, "earnings_days_for", return_value=None):
            ok, _ = validate_levels(plan, dw, "LONG", ticker=t, date_str=d)
        passed += bool(ok)
    assert len(seen) > 0


def test_same_day_earnings_count_as_released_after_1630_et_only():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    with patch("src.clients.earnings_client.get_next_earnings_days", return_value=0):
        assert lv.earnings_days_for("AMD", "2026-11-03", {}, now_et=datetime(2026, 11, 3, 15, 0, tzinfo=et)) == 0
        assert lv.earnings_days_for("AMD", "2026-11-03", {}, now_et=datetime(2026, 11, 3, 16, 29, tzinfo=et)) == 0
        assert lv.earnings_days_for("AMD", "2026-11-03", {}, now_et=datetime(2026, 11, 3, 16, 31, tzinfo=et)) is None
        assert lv.earnings_days_for("AMD", "2026-11-02", {}, now_et=datetime(2026, 11, 3, 16, 31, tzinfo=et)) == 0

