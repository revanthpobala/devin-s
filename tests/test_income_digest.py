"""
INCOME tier and after-close digest.

The load-bearing property under test: the INCOME body must never claim an expectancy. There is no
options price data in this pipeline, so any "this pays" framing is unsupported, and a body that
implies one is worse than no body at all.
"""

from __future__ import annotations

from datetime import datetime

import pytest

import src.tracking.notify as notify_mod
from src.tracking.entry_risk_alerts import Onset
from src.tracking.income_digest import (
    CLIMAX_RELATIVE_DRIFT_PCT,
    POST_CRASH_DRAWDOWN_PCT,
    TOUCH_PROB_BASELINE,
    TOUCH_PROB_WITH_EXT_Z_GATE,
    build_digest,
    collect_income,
    covered_call_candidate,
    fire_income,
    income_body,
    run_digest,
)


def _extended(ticker="HELD", ext_z=2.6, regime=0, close=100.0, em=7.0, action=1):
    return Onset(
        ticker=ticker, date="2026-09-30", close=close, stop=94.0, target=115.0, atr=5.0,
        ext_z=ext_z, regime=regime, exp_move_pct=em, action_code=action,
        long_in_zone=True, long_rr_valid=True, fade_long=False, pb_funnel=True,
        packs_present=True,
    )


@pytest.fixture
def quiet_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_mod, "_DEDUPE_DB", None)
    monkeypatch.setattr(notify_mod, "_dedupe_db_path", lambda: tmp_path / "d.db")
    monkeypatch.setattr(notify_mod, "_ntfy_configured", lambda: False)
    monkeypatch.setattr(notify_mod, "_smtp_configured", lambda: False)
    monkeypatch.setattr(notify_mod.config, "GMAIL_EMAIL", "")
    monkeypatch.setattr(notify_mod.config, "GMAIL_APP_PASSWORD", "")
    yield


def _capture(monkeypatch):
    sent = []
    monkeypatch.setattr(notify_mod, "_dispatch",
                        lambda tier, title, body: (sent.append((tier, title, body)) or ["x"]))
    return sent


# --- candidacy ------------------------------------------------------------------------------

def test_extended_name_in_a_healthy_regime_is_a_candidate():
    sig = covered_call_candidate(_extended())
    assert sig is not None
    assert sig.blocked is False
    assert "covered-call candidate" in income_body(sig)


def test_nonextended_name_is_not_a_candidate():
    assert covered_call_candidate(_extended(ext_z=1.2)) is None
    assert covered_call_candidate(_extended(ext_z=None)) is None


def test_ext_z_exactly_at_the_gate_qualifies():
    assert covered_call_candidate(_extended(ext_z=2.0)) is not None
    assert covered_call_candidate(_extended(ext_z=1.99)) is None


# --- the two hard blocks -------------------------------------------------------------------------

def test_regime_2_climax_is_a_do_not_sell():
    sig = covered_call_candidate(_extended(regime=2))
    assert sig.blocked is True
    body = income_body(sig)
    assert "do NOT sell calls" in body
    assert f"{CLIMAX_RELATIVE_DRIFT_PCT:+.1f}%" in body
    assert "No strike suggested" in body


def test_climax_push_carries_the_block(quiet_channel, monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(notify_mod, "_mountain_now",
                        lambda: datetime(2026, 9, 28, 9, 30))
    fire_income([covered_call_candidate(_extended(ticker="CLMX", regime=2))], "2026-09-28")
    assert len(sent) == 1
    assert "DO NOT sell calls" in sent[0][1]
    assert sent[0][0] == "INCOME"


def test_strike_is_at_least_one_expected_move():
    sig = covered_call_candidate(_extended(close=100.0, em=7.0))
    assert sig.strike == pytest.approx(107.0)
    body = income_body(sig)
    assert "$107.00" in body
    assert "do NOT place the strike at the Short Stop Loss" in body
    assert "63%-73%" in body


def test_post_crash_regime_shortens_the_expiry():
    sig = covered_call_candidate(_extended(), index_drawdown_pct=POST_CRASH_DRAWDOWN_PCT)
    assert sig.is_post_crash is True
    assert sig.bars_to_expiry == 5
    assert "5-10 bars (post-crash)" == sig.expiry_window
    assert "index is 15% off its high" in income_body(sig)


def test_normal_regime_keeps_the_21_bar_window():
    sig = covered_call_candidate(_extended(), index_drawdown_pct=8.0)
    assert sig.is_post_crash is False
    assert sig.bars_to_expiry == 21
    assert "21 bars (standard)" == sig.expiry_window


# --- the honesty requirement ------------------------------------------------------------------

def test_body_states_a_touch_probability_not_an_expectancy():
    body = income_body(covered_call_candidate(_extended()))
    assert f"{TOUCH_PROB_WITH_EXT_Z_GATE:.1%}" in body
    assert f"{TOUCH_PROB_BASELINE:.1%}" in body
    assert "touch probability, not an expectancy" in body
    for forbidden in ("expectancy of", "expected profit", "win rate", "edge of"):
        assert forbidden not in body.lower(), f"body implies {forbidden!r}, which is unmeasured"


def test_body_says_the_gate_is_an_exclusion_not_an_edge():
    body = income_body(covered_call_candidate(_extended()))
    assert "EXCLUSION, not an edge" in body
    assert TOUCH_PROB_WITH_EXT_Z_GATE < TOUCH_PROB_BASELINE, "the measured gate is worse than baseline"


# --- collection and push dedupe -----------------------------------------------------------------

def test_collect_income_filters_to_candidates():
    sigs = collect_income([
        _extended(ticker="A", ext_z=2.5),
        _extended(ticker="B", ext_z=0.5),
        _extended(ticker="C", ext_z=2.1),
    ], holdings=["A", "B", "C"])
    assert [s.ticker for s in sigs] == ["A", "C"]


def test_income_pushes_once_per_ticker_per_day(quiet_channel, monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(notify_mod, "_mountain_now", lambda: datetime(2026, 9, 28, 9, 30))
    sigs = collect_income([_extended(ticker="HELD", ext_z=2.5)], holdings=["HELD"])
    fire_income(sigs, "2026-09-28")
    fire_income(sigs, "2026-09-28")
    fire_income(sigs, "2026-09-29")
    assert len(sent) == 2


# =====================================================================================
# DIGEST
# =====================================================================================

def _watch(ticker, rr_target, ext_z=0.3, action=1, packs=True):
    from src.tracking.rr_config import STOP_ATR_MIN

    o = Onset(
        ticker=ticker, date="2026-09-30", close=100.0, stop=round(100.0 - STOP_ATR_MIN * 5.0, 2), target=rr_target, atr=5.0,
        ext_z=ext_z, regime=0, exp_move_pct=7.0, action_code=action,
        long_in_zone=True, long_rr_valid=True, fade_long=False, pb_funnel=True,
        packs_present=packs,
    )
    return o


def test_digest_carries_non_pb_onsets():
    body = build_digest(
        "2026-09-30",
        onsets=[],
        entry_digest_candidates=[
            {"ticker": "NOPB", "rr_at_market": 3.2, "pb": False,
             "stop_width_atr": 0.9, "reasons": ["not PB funnel"]},
        ],
    )
    assert "Non-PB R:R onsets" in body
    assert "NOPB" in body
    assert "no push" in body


def test_digest_carries_code20_as_a_secondary_lane():
    body = build_digest("2026-09-30", onsets=[_watch("RV20", 110.0, action=20)],
                        code20_on_action=["RV20"])
    assert "Code 20 REVERSAL BUY" in body
    assert "RV20" in body
    assert "secondary lane" in body
    assert "+0.05R" in body


def _tight_watch(ticker="TIGHT", target=125.0):
    """Stop 0.1 below a 100 close on a 5 ATR name: 0.02 ATR, deep inside daily noise."""
    return Onset(
        ticker=ticker, date="2026-09-30", close=100.0, stop=99.9, target=target, atr=5.0,
        ext_z=0.3, regime=0, exp_move_pct=7.0, action_code=1,
        long_in_zone=True, long_rr_valid=True, fade_long=False, pb_funnel=True,
        packs_present=True,
    )


def test_digest_ranks_the_watch_list_by_rr_with_stop_width():
    body = build_digest("2026-09-30", onsets=[
        _watch("LOWRR", 112.0),
        _watch("HIGHRR", 130.0),
        _tight_watch("TIGHTSTOP"),
    ])
    watch = body.split("Watch list by RR@mkt")[1]
    assert watch.index("HIGHRR") < watch.index("LOWRR") < watch.index("TIGHTSTOP"), (
        "a stop inside noise must never outrank a row with a measurable stop, however big its RR"
    )
    from src.tracking.rr_config import STOP_ATR_MIN

    assert "inside noise" in watch
    assert f"{STOP_ATR_MIN:.2f} ATR" in watch, "and a sane stop still shows its measured width"


def test_a_noise_stop_cannot_take_the_top_slot():
    """The live defect: SWKS/QRVO at 0.2 ATR showed RR 14-16 and sorted to the top."""
    assert _tight_watch("TIGHT").rr_at_market > 200
    body = build_digest("2026-09-30", onsets=[_tight_watch("TIGHT"), _watch("SANE", 118.0)])
    watch = body.split("Watch list by RR@mkt")[1]
    assert watch.index("SANE") < watch.index("TIGHT")


def test_digest_does_not_flag_a_stop_exactly_at_the_threshold():
    """STOP_ATR_MIN is the noise threshold, not a defect. The flag is for strictly narrower."""
    from src.tracking.rr_config import STOP_ATR_MIN

    body = build_digest("2026-09-30", onsets=[_watch("MEDIAN", 125.0)])
    assert "inside noise" not in body
    assert f"{STOP_ATR_MIN:.2f} ATR" in body


def test_digest_flags_a_stop_inside_noise():
    tight = _tight_watch("TIGHT")
    assert tight.stop_tight is True
    assert tight.rr_at_market > 100, "the R:R here is an artifact of the tiny denominator"
    body = build_digest("2026-09-30", onsets=[tight])
    assert "inside noise" in body


def test_digest_lists_held_names_that_reached_their_zone():
    o = _watch("HELD", 125.0)
    o.long_in_zone = True
    body = build_digest("2026-09-30", onsets=[o], holdings=["HELD"])
    assert "Held names now in zone" in body
    assert "HELD" in body


def test_digest_does_not_list_unheld_names_as_in_zone():
    body = build_digest("2026-09-30", onsets=[_watch("NOTMINE", 125.0)], holdings=["SOMETHINGELSE"])
    assert "Held names now in zone" not in body


def test_digest_includes_the_scoreboard_delta():
    body = build_digest("2026-09-30", onsets=[], scoreboard_delta="swing RR_SETUP n 35 -> 41, mean +0.42R")
    assert "Scoreboard delta" in body
    assert "mean +0.42R" in body


def test_quiet_session_says_so():
    body = build_digest("2026-09-30", onsets=[])
    assert "Quiet session" in body


def test_run_digest_end_to_end(quiet_channel, monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(notify_mod, "_mountain_now", lambda: datetime(2026, 9, 28, 17, 30))
    import src.tracking.income_digest as mod
    monkeypatch.setattr(mod, "load_onsets_for_date",
                        lambda date: [_watch("GLW", 125.0), _extended("HELD", ext_z=2.5)])

    out = run_digest(date="2026-09-28", holdings=["HELD"], notify_enabled=True)
    assert out["onsets_scanned"] == 2
    assert out["income_candidates"] == ["HELD"]
    assert out["digest_sent"] is True
    tiers = [t for t, _, _ in sent]
    assert "INCOME" in tiers and "DIGEST" in tiers
    assert "HELD" in out["digest_body"]


def test_enrich_income_attaches_live_ticket_without_breaking_honesty_contract():
    from datetime import date, timedelta
    import pandas as pd
    from src.tracking.income_digest import enrich_income_with_live_chains

    sig = covered_call_candidate(_extended(ticker="GOOGL", close=292.0, em=10.0))
    exp_30d = (date.today() + timedelta(days=30)).isoformat()
    calls = pd.DataFrame([{"strike": 325.0, "bid": 1.40, "ask": 1.50}, {"strike": 340.0, "bid": 0.70, "ask": 0.76}])
    enrich_income_with_live_chains(
        [sig],
        held_map={"GOOGL": {"available_cc_lots": 1, "cc_lot_avg_price": 161.03}},
        chain_loader=lambda tk: ([exp_30d], lambda e: (calls, pd.DataFrame()), "Schwab"),
    )
    body = income_body(sig)
    assert "Live deliverable ticket: sell 1x" in body
    assert sig.live_cc is not None and sig.live_cc["structure"] == "COVERED_CALL"
    assert "touch probability, not an expectancy" in body
    assert "EXCLUSION, not an edge" in body
    for forbidden in ("expectancy of", "expected profit", "win rate", "edge of"):
        assert forbidden not in body.lower()


def test_covered_call_audited_marked_and_scored_at_75_pct_btc(monkeypatch):
    from datetime import date, timedelta
    from unittest.mock import patch
    from src.tracking import option_quote_log as oq
    from src.tracking import suggested_trades_auditor as sta
    from src.tracking.watch_manager import _db_lock, _get_connection

    today = date.today().isoformat()
    exp_future = (date.today() + timedelta(days=30)).isoformat()
    cc = {"structure": "COVERED_CALL", "expiration": exp_future, "short_strike": 315.0,
          "mid_credit": 2.0, "contracts": 1}

    assert sta.record_covered_call_to_audit("GOOGL", today, 290.0, cc) is True
    # Duplicate on same (ticker, date) preserves the first-trigger snapshot.
    assert sta.record_covered_call_to_audit("GOOGL", today, 295.0, {**cc, "short_strike": 330.0}) is True
    live = oq.live_suggestions(today)
    assert any(r["ticker"] == "GOOGL" and r["trade_structure"] == "COVERED_CALL" and r["short_strike"] == 315.0 for r in live)

    # Reset row to STALKING with pullback zone well below spot to confirm CCs never gate on zone entry.
    with _db_lock, _get_connection() as conn:
        conn.execute(
            "UPDATE suggested_trades_audit SET status='STALKING', entry_zone_low=250.0, entry_zone_high=255.0 "
            "WHERE ticker='GOOGL' AND trade_structure='COVERED_CALL'"
        )
        conn.commit()

    # 60% captured ($0.80 buyback vs $2.00 credit): stays IN_TRADE because CCs harvest at 75%.
    with patch.object(sta, "_option_structure_net", return_value=(-0.80, "test")):
        sta.evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    with _db_lock, _get_connection() as conn:
        row = conn.execute(
            "SELECT status, dollar_pnl, vehicle_tier FROM suggested_trades_audit WHERE ticker='GOOGL' AND trade_structure='COVERED_CALL'"
        ).fetchone()
    assert tuple(row) == ("IN_TRADE", 120.0, "income_digest")

    # 80% captured ($0.40 buyback vs $2.00 credit): TARGET_HIT at +$160.
    with patch.object(sta, "_option_structure_net", return_value=(-0.40, "test")):
        sta.evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    with _db_lock, _get_connection() as conn:
        row = conn.execute(
            "SELECT status, dollar_pnl FROM suggested_trades_audit WHERE ticker='GOOGL' AND trade_structure='COVERED_CALL'"
        ).fetchone()
    assert tuple(row) == ("TARGET_HIT", 160.0)


def test_run_digest_audits_live_covered_call(quiet_channel, monkeypatch):
    import src.tracking.income_digest as mod

    _capture(monkeypatch)
    monkeypatch.setattr(notify_mod, "_mountain_now", lambda: datetime(2026, 9, 28, 17, 30))
    monkeypatch.setattr(mod, "load_onsets_for_date", lambda date: [_extended("HELD", ext_z=2.5, close=100.0)])

    def _fake_enrich(signals, held_map=None, chain_loader=None):
        for s in signals:
            s.live_cc = {"structure": "COVERED_CALL", "expiration": "2026-10-30", "short_strike": 110.0,
                         "mid_credit": 1.5, "contracts": 1}
            s.live_ticket = "sell 1x 2026-10-30 110 call"

    monkeypatch.setattr(mod, "enrich_income_with_live_chains", _fake_enrich)
    out = run_digest(date="2026-09-28", holdings=["HELD"], notify_enabled=True)
    assert out["income_audited"] == ["HELD"]
