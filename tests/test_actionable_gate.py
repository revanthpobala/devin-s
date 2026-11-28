"""
Table tests for src/logic/actionable_gate.py.

Every row in the table is a minimal data-window + plan pair.  The gate must fail
with the expected reason strings, and must pass only when every condition is
met exactly.
"""

from __future__ import annotations

import pytest

from src.logic.actionable_gate import is_actionable, STOP_ATR_MIN, gate_inputs_from_datawindow
from src.tracking import rr_config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dw(**overrides):
    """Minimal data-window dict that clears the gate when every field is set."""
    base = {
        "long_in_zone": 1.0,
        "long_rr_at_market": 2.5,
        "long_stop_loss": 92.5,
        "atr14": 5.0,
        "price": 100.0,
        "signal_pack": 36.0,   # bit2 (fade off) + bit5 (PB)
        "fade_long": 0.0,      # bit2 set -> fade off
        "action_long": 1.0,    # not 17/18
        "ext_z_self": 0.0,
    }
    base.update(overrides)
    return base


def _plan(side="long", entry=None):
    p = {"side": side}
    if entry is not None:
        p["entry"] = entry
    return p


# ---------------------------------------------------------------------------
# Pass cases
# ---------------------------------------------------------------------------

class TestGatePasses:
    def test_all_gates_clear(self):
        dw = _dw()
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True
        assert fails == []

    def test_stop_width_exactly_at_floor(self):
        """(entry - stop) / ATR == 1.25 is the floor, not below it."""
        dw = _dw(long_stop_loss=93.75, atr14=5.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True

    def test_rr_at_min_floor(self):
        """RR == min_rr() is >= floor."""
        dw = _dw(long_rr_at_market=rr_config.min_rr())
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True

    def test_ext_z_below_cap(self):
        """Ext Z < 2.5 passes; exactly 2.4 is fine."""
        dw = _dw(ext_z_self=2.4)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True


# ---------------------------------------------------------------------------
# Failure cases
# ---------------------------------------------------------------------------

class TestGateFails:
    def test_missing_in_zone(self):
        dw = _dw(long_in_zone=0.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert "not in the long zone" in fails

    def test_missing_rr(self):
        dw = _dw(long_rr_at_market=None)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert "long_rr_at_market missing" in fails

    def test_rr_below_floor(self):
        from src.tracking.rr_config import min_rr
        dw = _dw(long_rr_at_market=min_rr() - 0.01)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("RR@mkt" in f for f in fails)

    def test_stop_width_below_floor(self):
        """0.4 ATR stop: (100 - 98) / 5 = 0.4 < 0.7."""
        dw = _dw(long_stop_loss=98.0, atr14=5.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("stop width" in f and "0.4" in f for f in fails), fails

    def test_missing_entry_stop_or_atr(self):
        for missing in ("stop", "atr"):
            dw = _dw()
            plan = _plan(entry=100.0)
            if missing == "stop":
                dw["long_stop_loss"] = None
            elif missing == "atr":
                dw["atr14"] = None
            ok, fails = is_actionable(dw, plan)
            assert ok is False
            assert any("missing" in f for f in fails), f"missing={missing}"

    def test_missing_entry_falls_back_to_price(self):
        """When the plan has no entry, the gate falls back to dw['price']."""
        dw = _dw()
        plan = {"side": "long"}   # no entry key, but side is correct
        ok, fails = is_actionable(dw, plan)
        assert ok is True, f"price fallback should clear: {fails}"

    def test_atr_zero(self):
        dw = _dw(atr14=0.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("ATR" in f for f in fails)

    def test_pb_bit_off(self):
        dw = _dw(signal_pack=4.0)   # bit2 only (fade off), no PB
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("not PB funnel" in f for f in fails), fails

    def test_fade_long_is_true(self):
        """fade_long=True means the fade gate is active."""
        dw = _dw(fade_long=True)   # explicit True, not derived from signal_pack
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("fade" in f.lower() for f in fails), fails

    def test_action_code_17_parabolic(self):
        dw = _dw(action_long=17.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("PARABOLIC" in f for f in fails), fails

    def test_action_code_18_toxic(self):
        dw = _dw(action_long=18.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("TOXIC" in f for f in fails), fails

    def test_ext_z_at_cap(self):
        """Ext Z >= 2.5 fails; exactly 2.5 is the hard cap."""
        dw = _dw(ext_z_self=2.5)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("ext_z_self" in f for f in fails), fails

    def test_short_plan_rejected(self):
        plan = _plan(side="short", entry=100.0)
        ok, fails = is_actionable(_dw(), plan)
        assert ok is False
        assert any("not a long plan" in f for f in fails), fails

    def test_long_gated_when_spy_below_ema20(self, monkeypatch):
        # 4-phase regime: waterfall / secular-bear (or unavailable regime data — fail closed) gates
        # longs; REBOUND_RECOVERY leaves the swing gate open for RS leaders. spy_regime must be
        # patched: the test host may carry live bars in data/, where the gate is genuinely open.
        import src.screener.rs_core_engine as rce
        monkeypatch.setattr(rce, "spy_regime", lambda: {"phase": "ACTIVE_WATERFALL", "swing_gate_open": False})
        ok, fails = is_actionable(_dw(), {**_plan(entry=100.0), "spy_above_ema20": False})
        assert ok is False
        assert any("SPY tide gate closed" in f for f in fails), fails

    def test_long_passes_in_rebound_recovery(self, monkeypatch):
        import src.screener.rs_core_engine as rce
        monkeypatch.setattr(rce, "spy_regime", lambda: {"phase": "REBOUND_RECOVERY", "swing_gate_open": True})
        ok, fails = is_actionable(_dw(), {**_plan(entry=100.0), "spy_above_ema20": False})
        assert ok is True and not any("tide gate" in f for f in fails), fails

    def test_short_passes_in_bearish_tide_and_fails_in_bullish_tide(self):
        from src.logic.actionable_gate import clamp_mean_reversion_t1
        short_plan = {"side": "short", "entry": 100.0, "stop": 107.0, "t1": 85.0, "atr": 5.0, "in_zone": 1.0}
        ok_bear, fails_bear = is_actionable({}, {**short_plan, "spy_above_ema20": False})
        assert ok_bear is True and fails_bear == []
        ok_bull, fails_bull = is_actionable({}, {**short_plan, "spy_above_ema20": True})
        assert ok_bull is False and any("SPY above 20 EMA" in f for f in fails_bull)
        assert clamp_mean_reversion_t1(100.0, 95.0, 120.0, "LONG") == 110.0
        assert clamp_mean_reversion_t1(100.0, 105.0, 80.0, "SHORT") == 90.0

    def test_falling_knife_blocked_except_mean_reversion(self):
        ok_fk, fails_fk = is_actionable(_dw(), {**_plan(entry=100.0), "rel10_pre": -0.06, "setup_lane": "RR_SETUP"})
        assert ok_fk is False and any("falling knife" in f for f in fails_fk)
        ok_ov, fails_ov = is_actionable(_dw(), {**_plan(entry=100.0), "rel10_pre": -0.08, "setup_lane": "OVERSOLD"})
        assert ok_ov is True and fails_ov == []
        ok_rs, fails_rs = is_actionable(_dw(), {**_plan(entry=100.0), "rel10_pre": 0.03, "setup_lane": "RR_SETUP"})
        assert ok_rs is True and fails_rs == []

    def test_10y_validated_rules_short_shadow_and_continuation_t1_cap(self, monkeypatch):
        import sys, types
        if "src.clients.schwab_client" not in sys.modules:
            stub = types.ModuleType("src.clients.schwab_client")
            stub.get_schwab_client = lambda *a, **k: None
            monkeypatch.setitem(sys.modules, "src.clients.schwab_client", stub)
        from src.screener.schwab_pre_move_scan import stage1_short_filter, evaluate_short_setup, evaluate_technical_coiling
        from src.logic.data_window_filter import deep_research_sort_key

        # 1. Stage 1 no longer accepts Stage-4 bear-flag candidates (Mode B removed: 10y PF 0.74/0.79)
        quotes = {
            "BEAR": {
                "quote": {"lastPrice": 60.0, "52WeekHigh": 100.0, "52WeekLow": 40.0, "totalVolume": 1_500_000, "netPercentChange": -1.5},
                "fundamental": {"avg10DaysVolume": 2_000_000, "peRatio": 18.0},
            }
        }
        assert stage1_short_filter(quotes, set()) == []

        # 2. Stage 2 rejects the same downtrend rally that Mode B used to accept
        candles = []
        px = 110.0
        for i in range(60):
            if i < 54:
                px = max(55.0, px - 0.9)
            else:
                px += 1.05
            candles.append({"open": px - 0.3, "high": px + 0.9, "low": px - 0.9, "close": px, "volume": 1_500_000})
        monkeypatch.setattr("src.screener.schwab_pre_move_scan.detect_candlestick_pattern_talib", lambda *a, **k: "Bearish Engulfing")
        monkeypatch.setattr(
            "src.screener.pine_screener_engine.evaluate_pine_screener_model",
            lambda df, side="SHORT": {"weinstein_stage": 4, "priority_score": 72.0, "priority_tier": "MEDIUM_PRIORITY", "is_extreme_reversal": False},
        )
        assert evaluate_short_setup(candles, spy_ret_20d=0.0) is None

        # 3. deep_research_sort_key: a long RS leader must outrank a short in EVERY tape
        sh_rec = {"triage": "PASS", "chosen_side": "short", "reason": "short_rr_lane", "in_zone": True, "rr": 2.4, "ev_r": 0.4}
        lg_rec = {"triage": "PASS", "chosen_side": "long", "reason": "rr_at_market_lane", "in_zone": True,
                  "pb_funnel": 1.0, "rr_at_market": 2.4, "ev_r": 0.4, "rel10_pre": 0.05, "b1_n": 3}
        for spy_bull in (True, False):
            assert deep_research_sort_key(lg_rec, spy_bull=spy_bull) > deep_research_sort_key(sh_rec, spy_bull=spy_bull)

        # 4. CONTINUATION exit target is capped at 2.5R while the R:R gate keeps the uncapped target
        up = []
        p0 = 100.0
        for i in range(205):
            p0 += 0.22 if i < 200 else 0.05
            up.append({"open": p0 - 0.1, "high": p0 + 0.35, "low": p0 - 0.35, "close": p0, "volume": 2_000_000})
        monkeypatch.setattr(
            "src.screener.pine_screener_engine.evaluate_pine_screener_model",
            lambda df, side="LONG": {"weinstein_stage": 2, "priority_score": 70.0, "priority_tier": "MEDIUM_PRIORITY", "is_extreme_reversal": False},
        )
        mc = evaluate_technical_coiling(up, 0.0, lane="CONTINUATION")
        if mc is not None:
            entry = up[-1]["close"]
            risk = max(0.50, entry - mc["stop_level"])
            assert mc["target_level"] <= round(entry + 2.5 * risk, 2) + 0.01

        # 5. 0DTE regime gate blocks LONG calls in SPY <= 20 EMA + below VWAP, allows SHORT puts
        from src.tracking.position_monitor import intraday_regime_blocks_entry
        monkeypatch.setattr("src.ui.services.opportunity_service._spy_above_ema20", lambda: False)
        assert intraday_regime_blocks_entry("LONG", {"context": "bear · below vwap"}) is not None
        assert intraday_regime_blocks_entry("SHORT", {"context": "bear · below vwap"}) is None

    def test_missing_signal_pack(self):
        dw = _dw()
        del dw["signal_pack"]
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("signal_pack missing" in f for f in fails), fails

    def test_google_sept_30_stays_blocked(self):
        """GOOGL 2026-09-30: ext_z >= 2.5 blocks the row."""
        dw = _dw(
            price=170.0,
            long_stop_loss=165.0,
            atr14=5.0,
            long_rr_at_market=3.0,
            ext_z_self=2.6,
        )
        plan = _plan(entry=170.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("ext_z_self" in f for f in fails), fails


class TestUnroundedComparison:
    def test_rr_below_floor_unrounded(self):
        """Unrounded comparison means floor - 0.004 does not pass."""
        from src.tracking.rr_config import min_rr
        floor = min_rr()
        val = round(floor - 0.004, 3)
        dw = _dw(long_rr_at_market=val)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("RR@mkt" in f and str(val) in f for f in fails), fails

    def test_rr_at_floor_passes(self):
        """floor >= floor: passes the RR check."""
        from src.tracking.rr_config import min_rr
        dw = _dw(long_rr_at_market=min_rr())
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True


class TestStopWidthPrecision:
    def test_width_0_69_fails(self):
        """0.69 ATR < 0.7 floor: fails."""
        dw = _dw(long_stop_loss=96.55, atr14=5.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is False
        assert any("0.69" in f for f in fails), fails

    def test_width_0_70_passes(self):
        """1.25 ATR == floor: passes."""
        dw = _dw(long_stop_loss=93.75, atr14=5.0)
        plan = _plan(entry=100.0)
        ok, fails = is_actionable(dw, plan)
        assert ok is True


class TestRawDataWindowMapping:
    def test_real_datawindow_row_passes(self):
        """A full raw Data Window payload with TradingView / Pine indicator names maps correctly and passes."""
        raw_dw = {
            "Signal Pack": 36.0,
            "Zone RR Flags Pack": 1.0,
            "Context Action Pack": 20.0,
            "Ext Z Self Relative": 0.5,
            "RSI2 ATR14": 2.5,
            "Long RR At Market": 2.5,
            "Long Stop Loss": 95.0,
            "Close": 100.0,
        }
        mapped = gate_inputs_from_datawindow(raw_dw)
        ok, fails = is_actionable(mapped, {"side": "long", "entry": 100.0})
        assert ok is True, f"Expected pass, got fails: {fails}"
        assert fails == []

    def test_each_missing_input_fails_closed_with_explicit_reason(self):
        """Every required gate input fails closed with an explicit reason string when missing."""
        test_cases = [
            ("long_in_zone", "long_in_zone missing"),
            ("long_rr_at_market", "long_rr_at_market missing"),
            ("long_stop_loss", "long_stop_loss missing for stop-width check"),
            ("atr14", "atr14 missing for stop-width check"),
            ("signal_pack", "signal_pack missing"),
            ("fade_long", "fade_long missing"),
            ("action_long", "action_long missing"),
            ("ext_z_self", "ext_z_self missing"),
        ]
        for field, expected_reason in test_cases:
            dw = _dw()
            dw[field] = None
            if field == "fade_long":
                # Ensure fade_long cannot be derived from signal_pack
                dw["signal_pack"] = None
            ok, fails = is_actionable(dw, {"side": "long", "entry": 100.0})
            assert ok is False, f"Field {field} was None but gate passed!"
            assert expected_reason in fails, f"Field {field}: expected {expected_reason!r} in {fails}"


class TestSchwStyleRowBlocked:
    def test_schw_no_entry_in_zone_blocked_in_evaluator(self):
        """SCHW-style setup with entry_type=NO_ENTRY arriving in zone must NEVER return ACTIONABLE_BUY."""
        from src.logic.zone_arrival_evaluator import evaluate_target_on_zone_arrival
        target = {
            "ticker": "SCHW",
            "side": "LONG",
            "entry_type": "NO_ENTRY",
            "entry_zone_low": 68.0,
            "entry_zone_high": 70.0,
            "tactical_stop": 65.0,
            "target_1": 80.0,
            "signal_pack": 4,  # Not PB funnel (missing bit 5)
            "action_long": 10,
            "atr_at_signal": 2.28,
            "fade": 0.0,
            "ext_z": 0.0,
        }
        res = evaluate_target_on_zone_arrival("SCHW", 69.0, target)
        assert res["is_actionable_now"] is False
        assert res["verdict"] != "ACTIONABLE_BUY"
        assert "ACTIONABLE_BUY" not in res.get("verdict_label", "")

    def test_schw_no_entry_rejected_by_geometry(self, tmp_path, monkeypatch):
        """upsert_watch_target for a NO_ENTRY setup is rejected by geometry gate and never persisted."""
        from pathlib import Path
        import sqlite3
        import src.tracking.watch_manager as wm

        test_db = Path(tmp_path / "test_watch.db")
        monkeypatch.setattr(wm, "DB_PATH", test_db)
        wm.init_watch_db()

        watch_payload = {
            "ticker": "SCHW",
            "date": "2026-10-05",
            "status": "IN_ZONE",
            "verdict": "STALK",
            "last_price": 69.0,
            "shares_plan": {
                "entry_type": "NO_ENTRY",
                "entry_zone_low": 68.0,
                "entry_zone_high": 70.0,
                "tactical_stop": 65.0,
                "target_1": 80.0,
            },
            "signal_pack": 4,
            "fade": 0.0,
            "action_long": 10,
            "ext_z": 0.0,
            "atr_at_signal": 2.28,
            "rr_at_market_at_signal": 2.75,
        }
        wm.upsert_watch_target(watch_payload)

        with sqlite3.connect(test_db) as conn:
            row = conn.execute("SELECT ticker FROM watch_targets WHERE ticker = 'SCHW'").fetchone()
            assert row is None, "NO_ENTRY setup should be rejected by geometry and not persisted"

    def test_schw_gate_failing_limit_persists_with_actionable_zero(self, tmp_path, monkeypatch):
        """A setup with entry_type=LIMIT that fails the actionable gate persists with actionable=0."""
        from pathlib import Path
        import sqlite3
        import src.tracking.watch_manager as wm

        test_db = Path(tmp_path / "test_watch.db")
        monkeypatch.setattr(wm, "DB_PATH", test_db)
        wm.init_watch_db()

        watch_payload = {
            "ticker": "SCHW",
            "date": "2026-10-05",
            "status": "IN_ZONE",
            "verdict": "STALK",
            "last_price": 69.0,
            "shares_plan": {
                "entry_type": "LIMIT",
                "entry_zone_low": 68.0,
                "entry_zone_high": 70.0,
                "tactical_stop": 65.0,
                "target_1": 80.0,
            },
            "signal_pack": 4,  # Missing PB funnel bit 5
            "fade": 0.0,
            "action_long": 10,
            "ext_z": 0.0,
            "atr_at_signal": 2.28,
            "rr_at_market_at_signal": 2.75,
        }
        wm.upsert_watch_target(watch_payload)

        with sqlite3.connect(test_db) as conn:
            row = conn.execute("SELECT ticker, actionable, status FROM watch_targets WHERE ticker = 'SCHW'").fetchone()
            assert row is not None
            assert row[1] == 0, f"Expected actionable=0, got {row[1]}"


class TestTickerValidation:
    def test_valid_tickers_pass(self):
        from src.ui.routes.research import validate_ticker
        for sym in ("AAPL", "BRK/B", "GOOGL", "SPY", "QQQ", "TSLA", "A"):
            assert validate_ticker(sym) == sym.upper()

    def test_invalid_tickers_rejected(self):
        from fastapi import HTTPException
        from src.ui.routes.research import validate_ticker
        for bad in ("../../etc/passwd", "AAPL;DROP", "VERYLONGTICKERNAME", "AAPL$", "<script>", ""):
            with pytest.raises(HTTPException) as exc:
                validate_ticker(bad)
            assert exc.value.status_code == 400


