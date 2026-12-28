"""tests/test_index_trade_engine.py — Index structure, timing gates, EM guard, spread math, dispatch dedupe."""
import json
from datetime import datetime
from unittest.mock import patch

import pytest

from src.logic import index_trade_engine as eng
from src.logic.order_ticket import evaluate_ticket, spread_math

ET = eng.ET
WED = dict(year=2026, month=1, day=7)   # Wednesday
SAT = dict(year=2026, month=1, day=10)  # Saturday


# ----------------------------------------------------------------- indicators

def test_rsi_atr_helpers():
    closes = [10, 11, 10, 9]           # two consecutive down moves -> RSI(2) = 0
    assert eng._rsi(closes, 2) == 0.0
    closes_up = [10, 9, 10, 11]        # two consecutive up moves -> RSI(2) = 100
    assert eng._rsi(closes_up, 2) == 100.0
    assert eng._rsi([10, 11], 2) is None
    bars = [{"high": 11.0, "low": 9.0, "close": 10.0} for _ in range(16)]
    assert eng._atr(bars, 14) == pytest.approx(2.0)


# ----------------------------------------------------------------- timing gates

def test_timing_gate_windows():
    g = eng.timing_gate(datetime(**WED, hour=9, minute=40, tzinfo=ET))
    assert g["code"] == "OR_FORMING" and not g["allowed"]
    g = eng.timing_gate(datetime(**WED, hour=10, minute=0, tzinfo=ET))
    assert g["code"] == "MORNING" and g["allowed"] and g["min_rvol"] == eng.MIN_RVOL
    g = eng.timing_gate(datetime(**WED, hour=12, minute=0, tzinfo=ET))
    assert g["code"] == "MIDDAY" and g["allowed"] and g["min_rvol"] == 1.5 and g["min_rr"] == 2.0
    # 14:45-15:00 index trend exception: blocked without accelerating trend + volume
    g = eng.timing_gate(datetime(**WED, hour=14, minute=50, tzinfo=ET), trend_15m="FLAT", vol_expanding=False)
    assert g["code"] == "POWER" and not g["allowed"]
    g = eng.timing_gate(datetime(**WED, hour=14, minute=50, tzinfo=ET), trend_15m="UP", vol_expanding=True)
    assert g["allowed"]
    g = eng.timing_gate(datetime(**WED, hour=15, minute=10, tzinfo=ET), trend_15m="UP", vol_expanding=True)
    assert g["code"] == "CUTOFF" and not g["allowed"]
    g = eng.timing_gate(datetime(**SAT, hour=12, minute=0, tzinfo=ET))
    assert g["code"] == "CLOSED" and not g["allowed"]


# ----------------------------------------------------------------- intraday plan

def _st(**kw):
    base = {"or_defined": True, "or_high": 101.0, "or_low": 99.0, "vwap": 100.0,
            "rvol": 1.4, "day_open": 100.0, "em": None}
    base.update(kw)
    return base


def _morning_gate():
    return eng.timing_gate(datetime(**WED, hour=10, minute=0, tzinfo=ET))


def test_intraday_armed_inside_or():
    plan = eng._intraday_plan("SPY", 100.5, _st(), _morning_gate())
    assert plan["state"] == "ARMED" and plan["measured"] is False
    assert plan["setup_type"] == "OR_BREAK_ARMED" and plan["armed_entry"] == 101.0
    assert plan["stop"] == 100.0 and plan["target_1"] == 103.0


def test_failed_or_breakdown_reclaim_waits_instead_of_rearming_short():
    bars = [
        {"close": 100.0, "high": 101.0, "low": 99.2, "ts": "09:30"},
        {"close": 100.2, "high": 100.8, "low": 99.0, "ts": "09:35"},
        {"close": 100.1, "high": 100.7, "low": 99.4, "ts": "09:40"},
        {"close": 98.8, "high": 99.1, "low": 98.7, "ts": "09:45"},
        {"close": 99.4, "high": 99.5, "low": 98.5, "ts": "09:50"},
    ]
    ev = eng._or_event_state(bars, 101.0, 99.0)
    assert ev["state"] == "FAILED_BREAKDOWN" and ev["extreme"] == 98.5
    assert ev["break_close"] == 98.8 and ev["reclaim_close"] == 99.4

    plan = eng._intraday_plan("SPY", 99.6, _st(or_event=ev), _morning_gate())
    assert plan["state"] == "WAIT" and plan["setup_type"] == "FAILED_BREAKDOWN"
    assert plan.get("armed_entry") is None and plan["invalidation_level"] == 98.5
    assert "reclaimed" in plan["why"] and "VWAP" in plan["why"]

    retest = eng._intraday_plan("SPY", 98.9, _st(or_event=ev), _morning_gate())
    assert retest["state"] == "WAIT" and "new low" in retest["why"]
    continuation_ev = {**ev, "state": "BREAKDOWN_CONTINUATION"}
    continuation = eng._intraday_plan("SPY", 98.4, _st(or_event=continuation_ev), _morning_gate())
    assert continuation["state"] == "TRIGGERED" and continuation["side"] == "SHORT"


def test_intraday_pinned_wall_fade_and_anti_chase_retest():
    # +GEX PINNED at put wall inside OR -> GEX_WALL_FADE LONG toward VWAP
    gex_pin = {"regime": "LONG_GAMMA", "gamma_flip": 98.0, "call_wall": 103.0, "put_wall": 99.2}
    fade = eng._intraday_plan("SPY", 99.25, _st(vwap=100.4, or_low=99.0, or_high=101.0), _morning_gate(), gex_pin)
    assert fade["state"] == "TRIGGERED" and fade["setup_type"] == "GEX_WALL_FADE"
    assert fade["side"] == "LONG" and fade["target_1"] == 100.4 and fade["rr"] >= 1.5

    # Extended far past ORL without EM exhaustion -> ARMED VWAP_RETEST instead of late market chase
    retest = eng._intraday_plan("SPY", 94.0, _st(vwap=98.0, lod=93.5, day_open=99.5), _morning_gate())
    assert retest["state"] == "ARMED" and retest["setup_type"] == "VWAP_RETEST"
    assert retest["retest_entry"] == 98.0 and retest["stop"] > retest["retest_entry"] > retest["target_1"]


def test_ivr_aware_intraday_option(monkeypatch):
    monkeypatch.setattr(eng, "_pick_spread", lambda *a, **k: {"structure": "BEAR_PUT_SPREAD", "priced": True, "cost_usd": 220.0})
    monkeypatch.setattr(eng, "_atm_leg", lambda *a, **k: {"structure": "LONG_PUT", "priced": True, "cost_usd": 480.0})
    assert eng._intraday_option("SPY", "SHORT", 715.0, 710.0, 720.0, "2026-11-20", iv_rank=95.0)["structure"] == "BEAR_PUT_SPREAD"
    assert eng._intraday_option("SPY", "SHORT", 715.0, 710.0, 720.0, "2026-11-20", iv_rank=25.0)["structure"] == "LONG_PUT"


def test_intraday_triggered_or_break():
    plan = eng._intraday_plan("SPY", 101.5, _st(), _morning_gate())
    assert plan["state"] == "TRIGGERED" and plan["side"] == "LONG"
    assert plan["stop"] == 100.0 and plan["rr"] >= 1.5
    assert plan["verdict"] == "UNMEASURED"


def test_intraday_volume_fail_stays_armed():
    plan = eng._intraday_plan("SPY", 101.5, _st(rvol=1.0), _morning_gate())
    assert plan["state"] == "ARMED" and "RVOL" in plan["why"]


def test_intraday_breakout_impulse_not_open_volume_confirms_or_break():
    # Low cumulative participation can still be confirmed by a real same-time directional impulse.
    plan = eng._intraday_plan("SPY", 101.5, _st(rvol=0.8, bar_rvol=1.6, long_impulse_rvol=1.7), _morning_gate())
    assert plan["state"] == "TRIGGERED" and plan["side"] == "LONG"

    # A large opposite-direction or non-directional volume print must not validate a LONG break.
    dead = eng._intraday_plan("SPY", 101.5, _st(rvol=0.8, bar_rvol=0.7, breakout_rvol=3.0,
                                                long_impulse_rvol=None, short_impulse_rvol=3.0), _morning_gate())
    assert dead["state"] == "ARMED" and "without volume confirmation" in dead["why"]


def test_volume_context_uses_completed_bars_and_multiday_time_of_day_median():
    def bar(d, h, m, volume):
        dt = datetime.strptime(f"{d} {h:02d}:{m:02d}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        return {"date": d, "session": "RTH", "ts": f"{d} {h:02d}:{m:02d}",
                "datetime": int(dt.timestamp() * 1000), "volume": volume,
                "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}

    today = [bar("2026-01-07", 9, 30, 100), bar("2026-01-07", 9, 35, 100),
             bar("2026-01-07", 10, 5, 160), bar("2026-01-07", 10, 10, 1000)]
    today[2].update({"open": 99.5, "high": 101.0, "low": 99.0, "close": 100.8})  # bullish range/close-confirmed impulse
    prior = []
    for d, scale in (("2026-01-06", 1), ("2026-01-05", 2), ("2026-01-02", 4)):
        prior.extend([bar(d, 9, 30, 100 * scale), bar(d, 9, 35, 100 * scale), bar(d, 10, 5, 40 * scale)])

    out = eng._volume_context(today, prior, datetime(2026, 1, 7, 10, 11, tzinfo=ET))
    assert out["volume_bars"] == 3  # the forming 10:10 bar is excluded
    assert out["rvol_baseline_sessions"] == 3
    assert out["rvol"] == pytest.approx(360 / 480, abs=0.01)  # median prior cumulative, not just yesterday
    assert out["bar_rvol"] == pytest.approx(160 / 80, abs=0.01)
    assert out["breakout_rvol"] == pytest.approx(160 / 80, abs=0.01)
    assert out["long_impulse_rvol"] == pytest.approx(2.0, abs=0.01)
    assert out["short_impulse_rvol"] is None


def test_intraday_blocked_or_forming():
    st = _st()
    st["or_defined"] = False
    gate = eng.timing_gate(datetime(**WED, hour=9, minute=40, tzinfo=ET))
    plan = eng._intraday_plan("SPY", 100.0, st, gate)
    assert plan["state"] == "WAIT"


def test_intraday_em_exhaustion_and_t1_cap():
    em = {"priced": True, "dollar": 1.0, "low": 102.0, "high": 104.0, "expiration": "2026-01-07"}
    plan = eng._intraday_plan("SPY", 103.0, _st(day_open=100.0, em=em), _morning_gate())
    assert plan["state"] == "EXHAUSTED_EM"
    # traveled 2 < dollar 2.1, but EM caps T1 below the 1.5R floor
    em2 = {"priced": True, "dollar": 2.1, "low": 99.4, "high": 103.6, "expiration": "2026-01-07"}
    plan2 = eng._intraday_plan("SPY", 101.5, _st(day_open=99.5, em=em2), _morning_gate())
    assert plan2["state"] == "EXHAUSTED_EM" and plan2["rr"] < 1.5


# ----------------------------------------------------------------- gex context

def test_gex_bias_classification():
    g = {"regime": "SHORT_GAMMA", "gamma_flip": 100.0, "call_wall": 110.0, "put_wall": 90.0}
    assert eng._gex_bias(101.0, g)["bias"] == "EXPANSION_UP"
    assert eng._gex_bias(99.0, g)["bias"] == "EXPANSION_DOWN"
    g2 = {"regime": "LONG_GAMMA", "gamma_flip": 100.0, "call_wall": 110.0, "put_wall": 90.0}
    assert eng._gex_bias(100.0, g2)["bias"] == "PINNED"
    assert eng._gex_bias(120.0, g2)["bias"] == "NEUTRAL"
    assert eng._gex_bias(100.0, None)["bias"] == "UNKNOWN"
    # -GEX regime known but flip unresolved -> directional bias is neutral, not up/down
    assert eng._gex_bias(100.0, {"regime": "SHORT_GAMMA", "gamma_flip": None})["bias"] == "NEUTRAL"


def test_intraday_t1_capped_by_wall():
    # LONG break at 101.5, risk=1.5 -> 2R target 104.5; call wall at 103 caps T1 -> rr 1.0 < 1.5
    gex = {"regime": "SHORT_GAMMA", "gamma_flip": 95.0, "call_wall": 103.0, "put_wall": 90.0}
    plan = eng._intraday_plan("SPY", 101.5, _st(), _morning_gate(), gex)
    assert plan["state"] in ("EXHAUSTED_EM", "STAND_ASIDE") and plan["rr"] < 1.5
    # Wall above the 2R target leaves T1 untouched -> still TRIGGERED
    gex_far = {**gex, "call_wall": 110.0}
    plan2 = eng._intraday_plan("SPY", 101.5, _st(), _morning_gate(), gex_far)
    assert plan2["state"] == "TRIGGERED" and plan2["target_1"] == 104.5
    assert plan2["gex_bias"] == "EXPANSION_UP" and "tailwind" in plan2["why"]


def test_next_session_plan_turns_levels_into_conditional_trades():
    """After the close the card must hand back tradable branches, not a bare BLOCKED."""
    gate = eng.timing_gate(datetime(**WED, hour=16, minute=30, tzinfo=ET))
    assert gate["code"] == "CLOSED"
    st = _st(vwap=724.19, hod=735.06, lod=715.65, day_open=737.46, session_date="2026-01-07")
    swing = {"pdc": 715.09, "pdh": 735.06, "pdl": 715.65, "atr14": 14.32}
    gex = {"regime": "SHORT_GAMMA", "gamma_flip": 757.92, "call_wall": 760.0, "put_wall": 700.0}
    plan = eng._intraday_plan("SPY", 715.09, st, gate, gex, swing=swing, rth_open=False)
    assert plan["state"] == "NEXT_SESSION" and plan["setup_type"] == "NEXT_SESSION"
    labels = {b["label"]: b for b in plan["branches"]}
    reclaim = labels["LONG RECLAIM"]
    assert reclaim["entry"] > 735.06 and reclaim["target_1"] == 760.0 and reclaim["rr"] >= 1.5
    assert "counter-regime" in reclaim["why"]
    # Both the VWAP retest (stop above PDH) and the PDL breakdown clear 1.5R into the 700 put wall
    retest = labels["SHORT RETEST"]
    assert retest["entry"] == 724.19 and retest["target_1"] == 700.0 and retest["stop"] > retest["entry"]
    assert retest["rr"] >= 1.5
    assert labels["SHORT BREAKDOWN"]["entry"] < 715.65 < labels["SHORT BREAKDOWN"]["stop"]
    assert isinstance(plan["rejected"], list)


def test_next_session_drops_branches_below_min_rr():
    gate = eng.timing_gate(datetime(**WED, hour=16, minute=30, tzinfo=ET))
    st = _st(vwap=724.19, hod=735.06, lod=715.65, day_open=737.46, session_date="2026-01-07")
    swing = {"pdc": 715.09, "pdh": 735.06, "pdl": 715.65, "atr14": 14.32}
    crushed = {"regime": "SHORT_GAMMA", "gamma_flip": 757.92, "call_wall": 716.0, "put_wall": 714.0}
    plan = eng._intraday_plan("SPY", 715.09, st, gate, crushed, swing=swing, rth_open=False)
    # Invariant: every emitted branch clears min_rr, and a wall sitting at price is never used as a target
    assert all(b["rr"] >= 1.5 for b in plan["branches"])
    assert not any(b["target_1"] == 714.0 for b in plan["branches"])
    assert plan["rejected"], "dropped branches must be reported with their R:R, not silently hidden"


def test_is_rth_gate_for_daily_bars():
    assert eng._is_rth(datetime(**WED, hour=11, minute=0, tzinfo=ET)) is True
    assert eng._is_rth(datetime(**WED, hour=16, minute=30, tzinfo=ET)) is False
    assert eng._is_rth(datetime(**WED, hour=9, minute=0, tzinfo=ET)) is False
    assert eng._is_rth(datetime(**SAT, hour=11, minute=0, tzinfo=ET)) is False


def test_daily_bars_drop_unfinalized_zero_close(monkeypatch):
    """Schwab returns today's daily bar with close=0 until it settles -- never trade off it."""
    from src.tracking import candle_service as cs

    monkeypatch.setattr(eng, "_DAILY_CACHE", {})
    monkeypatch.setattr(cs, "_schwab_daily_candles", lambda s, d: [
        {"date": "2026-11-18", "open": 730.0, "high": 735.0, "low": 726.0, "close": 730.2, "volume": 1000},
        {"date": "2026-11-19", "open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0, "volume": 0},
    ])
    monkeypatch.setattr(cs, "_daily_bars_fallback", lambda s, d: [])
    monkeypatch.setattr(eng, "_yf_daily_bars", lambda s: [])
    bars = eng._daily_bars("SPY")
    assert [b["date"] for b in bars] == ["2026-11-18"]


def test_daily_bars_fall_through_all_zero_source(monkeypatch):
    """A non-empty but all-zero provider response must not poison the chain (SMA200/ATR blanking)."""
    from src.tracking import candle_service as cs

    good = [{"date": f"2024-{i:03d}", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1}
            for i in range(80)]
    monkeypatch.setattr(eng, "_DAILY_CACHE", {})
    monkeypatch.setattr(cs, "_schwab_daily_candles", lambda s, d: [{"date": "2026-11-19", "open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0, "volume": 0}])
    monkeypatch.setattr(cs, "_daily_bars_fallback", lambda s, d: [])
    monkeypatch.setattr(eng, "_yf_daily_bars", lambda s: good)
    assert len(eng._daily_bars("SPY")) == 80


def test_next_session_uses_today_rth_structure(monkeypatch):
    """After the close the branches must come from today's RTH H/L/last close, not yesterday's bar."""
    gate = eng.timing_gate(datetime(**WED, hour=17, minute=0, tzinfo=ET))
    st = _st(vwap=724.19, hod=735.06, lod=714.5, last_close=715.09, session_date="2026-01-07")
    swing = {"pdc": 730.20, "pdh": 735.0, "pdl": 726.0, "atr14": 14.32}
    gex = {"regime": "SHORT_GAMMA", "gamma_flip": 757.92, "call_wall": 760.0, "put_wall": 700.0}
    plan = eng._intraday_plan("SPY", 715.09, st, gate, gex, swing=swing, rth_open=False)
    assert plan["pdc"] == 715.09 and plan["pdl"] == 714.5
    seen = {b["label"] for b in plan["branches"]} | {r["label"] for r in plan["rejected"]}
    assert seen >= {"SHORT RETEST", "SHORT BREAKDOWN"}


def test_swing_plan_uses_today_rth_bar_after_close(monkeypatch):
    """Schwab's today daily bar has a 0 close; the swing lane must complete it from RTH structure."""
    bars = _uptrend_bars(206)
    monkeypatch.setattr(eng, "_daily_bars", lambda s: bars)
    monkeypatch.setattr(eng, "_ivr", lambda s: 30.0)
    monkeypatch.setattr(eng, "_swing_expiries", lambda s: [])
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}
    now = datetime(2025, 1, 6, 17, 0, tzinfo=ET)
    st = {"session_date": "2025-01-06", "hod": 110.0, "lod": 104.0, "day_open": 109.0, "last_close": 105.0}
    plan = eng._swing_plan("SPY", 105.0, now, rth_open=False, st=st)
    assert plan["signal_date"] == "2025-01-06"
    assert plan["signal_close"] == 105.0 and plan["pdc"] == 105.0
    assert plan["pdh"] == 110.0 and plan["pdl"] == 104.0


def test_next_session_branches_survive_gex_outage():
    """No walls (GEX down) must still yield level branches on the ATR projection, never silence."""
    gate = eng.timing_gate(datetime(**WED, hour=16, minute=30, tzinfo=ET))
    st = _st(vwap=724.19, hod=735.06, lod=715.65, day_open=737.46, session_date="2026-01-07")
    swing = {"pdc": 715.09, "pdh": 735.06, "pdl": 715.65, "atr14": 14.32}
    plan = eng._intraday_plan("SPY", 715.09, st, gate, None, swing=swing, rth_open=False)
    assert plan["branches"], plan["why"]
    assert all(b["target_basis"] == "1.5ATR" for b in plan["branches"])


def test_next_session_rejects_inconsistent_close(monkeypatch):
    """A close outside [PDL, PDH] (stale spot during a quote outage) must fall back to the daily bar."""
    gate = eng.timing_gate(datetime(**WED, hour=16, minute=30, tzinfo=ET))
    st = _st(vwap=460.5, hod=479.96, lod=447.2, last_close=441.0, session_date="2026-01-07")
    swing = {"pdc": 447.54, "pdh": 479.96, "pdl": 447.2, "atr14": 27.46}
    plan = eng._intraday_plan("SMH", 441.0, st, gate, None, swing=swing, rth_open=False)
    assert plan["pdc"] == 447.54 and plan["pdl"] <= plan["pdc"] <= plan["pdh"]


def test_schwab_daily_candles_uses_every_day_helper(monkeypatch):
    """PriceHistory.Frequency has no EVERY_DAY -- the old call raised AttributeError every time."""
    import sys
    import types

    from src.tracking import candle_service as cs

    calls = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"candles": [{"datetime": 1795064400000, "open": 737.0, "high": 739.9,
                                 "low": 715.6, "close": 715.87, "volume": 1000}]}

    class _Client:
        def get_price_history_every_day(self, symbol, **kw):
            calls["symbol"], calls["kw"] = symbol, kw
            return _Resp()

        def get_price_history(self, *a, **k):  # the broken path must not be used
            raise AssertionError("must not call get_price_history with frequency enums")

    import src.clients

    stub = types.ModuleType("src.clients.schwab_client")
    stub.get_schwab_client = lambda *a, **k: _Client()
    monkeypatch.setitem(sys.modules, "src.clients.schwab_client", stub)
    monkeypatch.setattr(src.clients, "schwab_client", stub, raising=False)
    bars = cs._schwab_daily_candles("SPY", 260)
    assert calls["symbol"] == "SPY" and "start_datetime" in calls["kw"]
    assert bars and bars[-1]["close"] == 715.87
    # Daily bars are stamped 00:00 ET; the date must not shift with the host's local timezone
    assert bars[-1]["date"] == "2026-11-19"


def test_swing_plan_refuses_inverted_geometry(monkeypatch):
    """A zero/garbage daily bar must never emit a SHORT with Entry 0.0 and a negative target."""
    bars = _uptrend_bars(206)
    bars[-1]["close"] = bars[-1]["open"] = 0.0     # the real-world corruption
    monkeypatch.setattr(eng, "_daily_bars", lambda s: bars)
    monkeypatch.setattr(eng, "_ivr", lambda s: 30.0)
    monkeypatch.setattr(eng, "_swing_expiries", lambda s: [])
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}
    plan = eng._swing_plan("SPY", 0.0, datetime(2025, 1, 6, 17, 0, tzinfo=ET), rth_open=False)
    assert plan["state"] == "WAIT" and "rule" not in plan


def test_plan_summary_is_deterministic_and_never_invents_levels():
    ip = {"state": "NEXT_SESSION", "gex_bias": "EXPANSION_DOWN", "flip_dist_pct": -5.5,
          "put_wall": 715.0, "call_wall": 755.0, "em_used_pct": 217.0, "em_priced": True,
          "branches": [{"label": "SHORT BREAKDOWN", "side": "SHORT", "entry": 710.8, "stop": 720.5,
                        "target_1": 688.75, "rr": 2.27},
                       {"label": "LONG RECLAIM", "side": "LONG", "entry": 744.75, "stop": 735.05,
                        "target_1": 766.8, "rr": 2.27}],
          "rejected": [{"label": "SHORT RETEST", "rr": 0.43, "reason": "R:R 0.43 < 1.5 floor"}],
          "why": "Next-session prep"}
    st = {"last_close": 715.09, "day_open": 737.46, "em": {"priced": True, "dollar": 10.15}}
    sw = {"atr14": 14.7, "rsi2": 0.0, "sma200": 732.69, "signal_close": 715.87}
    gate = {"code": "CUTOFF", "label": ">= 15:00 ET entry cutoff", "why": "no new 0DTE", "allowed": False}
    out = eng._plan_summary("SPY", ip, sw, st, gate)
    titles = [b["title"] for b in out]
    assert titles == ["Dealer regime", "Plan read", "Volatility & context", "What to do"]
    joined = " ".join(b["text"] for b in out)
    # every number it states must come from the payload
    assert "710.80" in joined and "688.75" in joined and "720.50" in joined
    assert "put wall" in joined and "0.43R" in joined
    assert "moved $22.37 from the open; options price in ±$10.15 for the rest of the day" in joined
    out_1dte = eng._plan_summary("SPY", ip, sw, {**st, "em": {"priced": True, "dollar": 12.0, "dte": 1}}, gate)
    assert "moved $22.37 from the open; options price in ±$12.00 for the next session" in " ".join(b["text"] for b in out_1dte)
    assert eng._plan_summary("SPY", {"state": "BLOCKED", "why": "cutoff"}, {}, {}, gate)[1]["text"] == "cutoff"


def test_plain_english_summary_avoids_jargon_and_uses_payload_levels():
    ip = {"state": "ARMED", "side": "LONG", "rvol": 1.1, "gex_bias": "EXPANSION_DOWN", "em_used_pct": 58.0}
    sw = {"state": "TRIGGERED", "side": "SHORT", "entry": 718.78, "stop": 745.25,
          "target_1": 679.07, "rr": 1.5, "entry_method": "NEXT_OPEN", "signal_close": 718.78,
          "sma200": 733.04, "rsi2": 90.2}
    st = {"last_close": 699.5, "vwap": 701.01}
    cap = {"verdict": "NEUTRAL_OR_EARLY", "next_trigger": "reclaim VWAP $701.01"}
    out = eng._plain_english_summary("SPY", ip, sw, st, cap, measurement={"status": "FORWARD_LOG"},
                                     spot_override=699.5, gate={"min_rvol": 1.5})
    titles = [b["title"] for b in out]
    assert titles == ["Bottom line", "What is happening", "What to watch", "Multi-day plan", "Confidence"]
    joined = " ".join(b["text"] for b in out)
    assert "trading activity is only 1.1 times its typical level" in joined
    assert "$733.04" in joined and "$701.01" in joined and "$718.78" in joined and "$745.25" in joined and "$679.07" in joined
    assert "potential reward is about 1.5 times the risk" in joined
    for jargon in ("RSI", "GEX", "RVOL", "VWAP", "R:R"):
        assert jargon not in joined


def test_plain_english_summary_handles_bad_numbers_and_prioritizes_branch_trigger():
    ip = {"state": "NEXT_SESSION", "em_used_pct": float("nan"),
          "branches": [{"label": "BAD", "side": "LONG", "entry": float("nan")},
                       {"label": "LONG RECLAIM", "side": "LONG", "entry": 710.8, "stop": 705.0,
                        "target_1": 722.0, "rr": 2.0}]}
    sw = {"sma200": float("inf"), "signal_close": 700.0, "rsi2": float("nan")}
    st = {"last_close": 700.0, "vwap": 701.01}
    opp = {"status": "RE_ARMED", "side": "LONG", "entry": 698.0, "stop": 690.0, "target_1": 714.0}
    out = eng._plain_english_summary("SPY", ip, sw, st, opp=opp, spot_override=700.0)
    titles = [b["title"] for b in out]
    joined = " ".join(b["text"] for b in out)
    assert "preparation levels for the next trading session" in joined
    assert "Watch $710.80. That is the price that activates the idea" in joined
    assert "Patient plan" in titles and "$698.00" in joined
    assert "$nan" not in joined.lower() and "$inf" not in joined.lower()


def test_plain_english_active_condor_uses_profit_zone_not_breakevens_as_best_case():
    condor = {"state": "TRIGGERED", "horizon": "0DTE",
              "option": {"priced": True, "put_short_strike": 695.0, "call_short_strike": 705.0,
                         "lower_breakeven": 693.5, "upper_breakeven": 706.5}}
    out = eng._plain_english_summary("SPY", {"state": "WAIT"}, {}, {"last_close": 700.0},
                                     condor=condor, spot_override=700.0)
    bottom = out[0]["text"]
    assert "most money if SPY stays between $695.00 and $705.00" in bottom
    assert "At expiration, it starts losing money outside $693.50 to $706.50" in bottom


def test_plain_english_summary_includes_multi_day_sideways_plan():
    swing_condor = {"state": "ARMED", "horizon": "14-45 DTE",
                    "option": {"priced": True, "put_short_strike": 695.0, "call_short_strike": 705.0,
                               "lower_breakeven": 690.0, "upper_breakeven": 710.0}}
    out = eng._plain_english_summary(
        "SPY", {"state": "WAIT"}, {}, {"last_close": 700.0},
        condor={"state": "WAIT", "option": {"priced": False}},
        swing_condor=swing_condor, spot_override=700.0,
    )
    assert "Multi-day sideways plan" in [b["title"] for b in out]
    txt = next(b["text"] for b in out if b["title"] == "Multi-day sideways plan")
    assert "$695.00" in txt and "$705.00" in txt and "$690.00" in txt and "$710.00" in txt
    assert "not a bet on direction" in txt


def test_structure_state_flags_support_breaks():
    # SPY-style: closed a hair under the prior low, well above the 20-day low
    s = eng._structure_state(715.09, 715.65, 739.90, 700.20, 760.0, 732.69, 724.5)
    assert s["state"] == "BROKE_PDL" and s["below_200sma"] is True
    assert s["pct_vs_prior_low"] == -0.08
    # Below both the prior low and the 20-day low
    assert eng._structure_state(699.0, 715.65, 739.9, 700.2, 760.0, 732.69, 724.5)["state"] == "BROKE_PDL_AND_20D_LOW"
    # Inside the prior range
    assert eng._structure_state(645.04, 644.34, 676.49, 640.0, 690.0, 683.0, 660.0)["state"] == "INSIDE_PRIOR_RANGE"
    # Above the prior high
    assert eng._structure_state(800.0, 790.0, 795.0, 770.0, 810.0, 780.0, 790.0)["state"] == "BROKE_PDH"


# ----------------------------------------------------------------- spread math

def test_bear_put_spread_math():
    nums, why = spread_math("BEAR_PUT_SPREAD", 100, 95, 4.0, 2.0, t1=94.0, stop=105.0)
    assert why is None and nums["mid_debit"] == 2.0 and nums["max_loss"] == 200.0
    assert nums["max_profit"] == 300.0 and nums["breakeven"] == 98.0 and nums["r_at_t1"] == 1.5
    nums, why = spread_math("BEAR_PUT_SPREAD", 100, 93, 4.0, 2.0, t1=94.0, stop=105.0)
    assert nums is None and "below target" in why
    nums, why = spread_math("BEAR_PUT_SPREAD", 100, 95, 2.0, 4.0, t1=94.0, stop=105.0)
    assert nums is None and "bad put spread" in why


def test_bear_call_spread_math():
    nums, why = spread_math("BEAR_CALL_SPREAD", 110, 105, 1.5, 3.0, t1=95.0, stop=104.0)
    assert why is None and nums["mid_credit"] == 1.5 and nums["max_loss"] == 350.0
    assert nums["max_profit"] == 150.0 and nums["breakeven"] == 106.5
    nums, why = spread_math("BEAR_CALL_SPREAD", 110, 105, 2.0, 3.0, t1=95.0, stop=104.0)
    assert nums is None and "25%" in why
    nums, why = spread_math("BEAR_CALL_SPREAD", 110, 105, 1.5, 3.0, t1=95.0, stop=106.0)
    assert nums is None and "at or below stop" in why


# ----------------------------------------------------------------- SELL ticket evaluation

def test_evaluate_ticket_sell_next_open():
    t = {"entry_method": "NEXT_OPEN", "side": "SELL", "stop": 105.0, "target_1": 95.0,
         "limit_price": 100.0, "max_chase_price": 105.0}
    assert evaluate_ticket(t, 110.0)["verdict"] == "STAND DOWN"
    assert evaluate_ticket(t, 94.0)["verdict"] == "STAND DOWN"
    res = evaluate_ticket(t, 100.0)
    assert res["verdict"] == "GO" and res["rr_now"] == 1.0


# ----------------------------------------------------------------- swing plan

def _uptrend_bars(n=206):
    bars = []
    px = 100.0
    for i in range(n):
        px += 0.30
        bars.append({"date": f"2024-{(i // 21) % 12 + 1:02d}-{(i % 21) + 1:02d}",
                     "open": px - 0.1, "high": px + 0.4, "low": px - 0.4, "close": px, "volume": 1000})
    bars[-2]["close"] = bars[-2]["open"] = px - 0.30 - 3.0
    bars[-2]["high"], bars[-2]["low"] = px - 3.0, px - 3.4
    bars[-1]["close"] = bars[-1]["open"] = px - 0.30 - 5.0
    bars[-1]["high"], bars[-1]["low"] = px - 5.0, px - 5.4
    return bars


def test_swing_rsi2_pullback_rule_fires_unmeasured(monkeypatch):
    bars = _uptrend_bars()
    monkeypatch.setattr(eng, "_daily_bars", lambda s: bars)
    monkeypatch.setattr(eng, "_ivr", lambda s: 30.0)
    monkeypatch.setattr(eng, "_swing_expiries", lambda s: [])
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}
    now = datetime(2025, 1, 6, 10, 0, tzinfo=ET)
    plan = eng._swing_plan("SPY", bars[-1]["close"], now, rth_open=True)
    assert plan["state"] == "TRIGGERED" and plan["rule"] == "INDEX_RSI2_PULLBACK_LONG"
    assert plan["side"] == "LONG" and plan["measured"] is False and plan["verdict"] == "UNMEASURED"
    assert plan["stop"] < plan["entry"] < plan["target_1"] and plan["rr"] >= 1.5


def test_rule_is_measured_from_labels(tmp_path, monkeypatch):
    fp = tmp_path / "index_rule_labels.json"
    fp.write_text(json.dumps({"rules": {"INDEX_BEAR_RALLY_SHORT": {"measured": True}}}))
    monkeypatch.setattr(eng, "RULE_LABELS_PATH", fp)
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}
    assert eng.rule_is_measured("INDEX_BEAR_RALLY_SHORT") is True
    assert eng.rule_is_measured("INDEX_RSI2_PULLBACK_LONG") is False


# ----------------------------------------------------------------- dispatch dedupe

def test_dispatch_fires_once_per_rule_side_day(monkeypatch):
    calls = []
    monkeypatch.setattr(eng, "_dispatch_one", lambda s, d, st, p: calls.append((p["rule"], p["side"])))
    eng._FIRED.clear()
    setup_l = {"spot": 720.0,
               "intraday_plan": {"state": "TRIGGERED", "rule": "INDEX_INTRADAY_STRUCT", "side": "LONG"},
               "swing_plan": {"state": "FLAT"}}
    setup_s = {"spot": 710.0,
               "intraday_plan": {"state": "TRIGGERED", "rule": "INDEX_INTRADAY_STRUCT", "side": "SHORT"},
               "swing_plan": {"state": "FLAT"}}
    eng.dispatch_signals("SPY", setup_l)
    eng.dispatch_signals("SPY", setup_l)
    eng.dispatch_signals("SPY", setup_s)
    assert calls == [("INDEX_INTRADAY_STRUCT", "LONG"), ("INDEX_INTRADAY_STRUCT", "SHORT")]

    # GEX_WALL_FADE inside OR must not silence a subsequent OR_BREAK on the same side/day.
    fade_l = {"spot": 718.0, "intraday_plan": {"state": "TRIGGERED", "rule": "INDEX_INTRADAY_STRUCT",
              "setup_type": "GEX_WALL_FADE", "side": "LONG"}, "swing_plan": {"state": "FLAT"}}
    brk_l = {"spot": 722.0, "intraday_plan": {"state": "TRIGGERED", "rule": "INDEX_INTRADAY_STRUCT",
             "setup_type": "OR_BREAK", "side": "LONG"}, "swing_plan": {"state": "FLAT"}}
    eng.dispatch_signals("SPY", fade_l)
    eng.dispatch_signals("SPY", brk_l)
    assert len(calls) == 4


def test_ivr_backoff_and_intraday_gex_isolation(monkeypatch):
    from src.data import etf_flow_engine as efe

    # Stale non-null IVR backs off 45s on provider failure instead of retrying every poll.
    eng._IVR_CACHE["SPY"] = (0.0, 42.0)
    calls = {"n": 0}
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"enrich_with_tastytrade_metrics": lambda self, s: (calls.__setitem__("n", calls["n"] + 1) or {})})())
    eng.prefetch_ivr_batch(("SPY",))
    eng.prefetch_ivr_batch(("SPY",))
    assert calls["n"] == 1 and eng._IVR_CACHE["SPY"][1] == 42.0

    # prefer_intraday=True never splices a 45-DTE swing call_wall into 0DTE intraday_gex.
    _, _, cw, pw, _ = efe._resolve_gex_profile(
        {"intraday": {"regime": "LONG_GAMMA", "put_gex_wall": 710.0},
         "swing": {"regime": "LONG_GAMMA", "call_gex_wall": 760.0, "put_gex_wall": 700.0}},
        prefer_intraday=True,
    )
    assert cw is None and pw == 710.0

    # Wall-crushed VWAP_RETEST (< min_rr) drops retest_entry instead of arming 0.1R.
    crushed = eng._intraday_plan("SPY", 104.0, _st(vwap=101.0, hod=104.5, day_open=100.0), _morning_gate(),
                                 {"regime": "LONG_GAMMA", "call_wall": 101.1, "put_wall": 98.0})
    assert crushed.get("retest_entry") is None


def test_swing_ticket_spread_only():
    plan = {"rule": "INDEX_BEAR_RALLY_SHORT", "side": "SHORT", "entry": 700.0, "stop": 715.0,
            "target_1": 670.0, "rr": 2.0, "horizon": "14-45 DTE",
            "option": {"priced": True, "structure": "BEAR_PUT_SPREAD", "expiration": "2026-02-20",
                       "long_strike": 700, "short_strike": 680, "cost_usd": 800.0, "max_loss": 800.0,
                       "breakeven": 692.0, "r_at_t1": 1.5}}
    tk = eng._swing_ticket("SPY", plan, "2026-01-07")
    assert tk["side"] == "SELL" and tk["entry_method"] == "NEXT_OPEN"
    assert tk["levels_source"] == "index_measured" and tk["risk_usd"] == 800.0
    assert eng._swing_ticket("SPY", {**plan, "option": {"priced": False}}, "2026-01-07") is None


def test_build_index_opportunity_picks_structure_and_sizes(monkeypatch):
    """The engine, not a human, must pick credit-vs-debit from IVR and size to the VIX tranche."""
    import src.tracking.plan_outcome as po

    monkeypatch.setattr(po, "reevaluate_plan", lambda *a, **k: {
        "status": "RE_ARMED", "entry": 715.87, "stop": 700.32, "target_1": 749.11, "rr": 2.14,
        "why": "re-evaluated"})
    monkeypatch.setattr(eng, "_swing_expiries", lambda s: ["2026-12-18"])
    picked = {}

    def _fake_spread(sym, exp, structure, spot, t1, stop):
        picked["structure"] = structure
        return {"structure": structure, "priced": True, "expiration": exp,
                "long_strike": 700.0 if "PUT" in structure else 715.0,
                "short_strike": 695.0 if "PUT" in structure else 749.0,
                "mid_credit": 1.29 if "PUT" in structure else None,
                "mid_debit": None if "PUT" in structure else 15.56,
                "max_loss": 371.0 if "PUT" in structure else 1556.0,
                "max_profit": 129.0 if "PUT" in structure else 1844.0}

    monkeypatch.setattr(eng, "_pick_spread", _fake_spread)
    setup = {"spot": 715.87, "structure": {"state": "BROKE_PDL"}, "intraday_plan": {"gex_bias": "EXPANSION_DOWN"}}

    rich = eng.build_index_opportunity("SPY", setup, ivr=95.0, vix=28.44, equity=166226.0, dry_powder=12328.0)
    assert picked["structure"] == "BULL_PUT_SPREAD"          # IVR >= 50 sells premium
    assert rich["contracts"] == 2                            # min(risk 831, cap 4156, tranche 3698) / 371
    assert rich["tranche_usd"] == 3698.4 and rich["deploy_pct"] == 0.30

    cheap = eng.build_index_opportunity("SPY", setup, ivr=25.0, vix=28.44, equity=166226.0, dry_powder=12328.0)
    assert picked["structure"] == "BULL_CALL_SPREAD"         # cheap vol buys the debit spread
    # A $1,556 debit exceeds the $831 risk budget -> zero contracts is the honest answer, not a rounded-up bet
    assert cheap["contracts"] == 0 and cheap["budget_usd"] == 831.13


def test_monthly_opex_moc_flush_only_blocks_near_lows():
    opex_day = datetime(2026, 11, 20, 14, 50, tzinfo=ET)  # third Friday
    g = eng.timing_gate(opex_day, trend_15m="DOWN", vol_expanding=True, range_pos_pct=18.0)
    assert g["code"] == "OPEX_FLUSH" and g["allowed"] is False and g["is_monthly_opex"] is True

    # Same OpEx window but price has reclaimed the upper half of the range: normal trend exception applies.
    g2 = eng.timing_gate(opex_day, trend_15m="DOWN", vol_expanding=True, range_pos_pct=80.0)
    assert g2["code"] == "POWER" and g2["allowed"] is True

    # The day before OpEx is not OpEx, even at the same range low.
    g3 = eng.timing_gate(datetime(2026, 11, 19, 14, 50, tzinfo=ET),
                         trend_15m="DOWN", vol_expanding=True, range_pos_pct=18.0)
    assert g3["code"] == "POWER" and g3["allowed"] is True


def test_capitulation_requires_buyer_rejection_not_just_oversold():
    st = {"rvol": 2.0, "range_pos_pct": 12.0, "trend_15m": "DOWN", "vwap": 622.36, "lod": 606.23}
    cap = eng._capitulation_state("QQQ", st, {"rsi2": 5.0}, {"is_monthly_opex": False}, {"put_wall": 606.0})
    assert cap["verdict"] == "WAIT_BUYER_REJECTION" and cap["direction"] == "WAIT"

    st2 = {**st, "range_pos_pct": 55.0, "trend_15m": "UP"}
    cap2 = eng._capitulation_state("QQQ", st2, {"rsi2": 5.0}, {"is_monthly_opex": False}, {"put_wall": 606.0})
    assert cap2["verdict"] == "EXHAUSTION_CONFIRMED" and cap2["direction"] == "LONG_BOUNCE"

    st3 = {**st, "rvol": 0.8, "range_pos_pct": 55.0}
    cap3 = eng._capitulation_state("QQQ", st3, {"rsi2": 5.0}, {"is_monthly_opex": False}, {"put_wall": 606.0})
    assert cap3["verdict"] == "NEUTRAL_OR_EARLY"

    # Missing RSI2 / unrounded VWAP never leak literal 'None' or raw 4-decimal floats into the modal/chat text.
    cap_missing = eng._capitulation_state(
        "SPY", {"rvol": 0.0, "range_pos_pct": 33.74, "vwap": 700.3759, "lod": None},
        {"rsi2": None}, {"is_monthly_opex": False}, {},
    )
    assert "None" not in cap_missing["why"] and "None" not in cap_missing["next_trigger"]
    assert "RSI2=n/a" in cap_missing["why"] and "33.7%" in cap_missing["why"]
    assert cap_missing["next_trigger"] == "reclaim VWAP $700.38"


def test_pre_trade_check_blocks_dip_buy_without_rejection(monkeypatch):
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": {"allowed": True, "code": "MORNING"},
        "capitulation": {"direction": "WAIT", "verdict": "WAIT_BUYER_REJECTION",
                         "why": "no buyer rejection yet", "next_trigger": "reclaim VWAP"},
        "intraday_plan": {"state": "WAIT", "why": "not triggered"},
        "opportunity": {},
    })
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 612.0})()})())
    out = eng.pre_trade_check("QQQ", "LONG")
    assert out["permitted"] is False and out["verdict"] == "BLOCKED"
    assert out["next_trigger"] == "reclaim VWAP" and "plan" not in out


def test_pre_trade_check_permits_only_priced_defined_risk_plan(monkeypatch):
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": {"allowed": True, "code": "MORNING"},
        "capitulation": {"direction": "LONG_BOUNCE", "verdict": "EXHAUSTION_CONFIRMED", "why": "buyers reclaimed range"},
        "intraday_plan": {"state": "WAIT"},
        "opportunity": {"status": "RE_ARMED", "entry": 612.0, "stop": 606.0, "target_1": 622.0, "rr": 2.0,
                        "structure": "BULL_CALL_SPREAD", "contracts": 1, "risk_usd": 599.0,
                        "option": {"priced": True, "mid_debit": 5.99, "max_loss": 599.0}},
    })
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 612.0})()})())
    out = eng.pre_trade_check("QQQ", "LONG")
    assert out["permitted"] is True and out["plan"]["structure"] == "BULL_CALL_SPREAD"
    assert out["plan"]["risk_usd"] == 599.0 and out["plan"]["stop"] == 606.0


def test_next_session_honors_blocking_and_swing_walls_and_closed_session(monkeypatch):
    gate = eng.timing_gate(datetime(**WED, hour=17, minute=0, tzinfo=ET))
    # 1. Blocking support wall < 0.5 ATR below short entry rejects the short instead of projecting 1.5ATR through it.
    iwm_st = _st(vwap=264.85, hod=266.22, lod=262.86, last_close=265.76, session_date="2026-01-07")
    iwm_plan = eng._intraday_plan(
        "IWM", 265.76, iwm_st, gate,
        {"regime": "LONG_GAMMA", "call_wall": 271.0, "put_wall": 260.0},
        swing={"pdc": 265.76, "pdh": 266.22, "pdl": 262.86, "atr14": 6.76},
        rth_open=False,
    )
    assert "SHORT BREAKDOWN" not in {b["label"] for b in iwm_plan["branches"]}
    assert any(r["label"] == "SHORT BREAKDOWN" and "blocked by put wall $260" in r["reason"] for r in iwm_plan["rejected"])

    # 2. When 0-1DTE walls sit inside PDH/PDL, 45DTE swing walls still cap next-session targets.
    spy_st = _st(vwap=722.33, hod=727.98, lod=713.53, last_close=722.42, session_date="2026-01-07")
    spy_plan = eng._intraday_plan(
        "SPY", 724.14, spy_st, gate,
        {"regime": "LONG_GAMMA", "call_wall": 729.0, "put_wall": 717.0},
        swing={"pdc": 722.42, "pdh": 727.98, "pdl": 713.53, "atr14": 18.45},
        rth_open=False,
        swing_gex={"regime": "SHORT_GAMMA", "call_wall": 750.0, "put_wall": 700.0},
    )
    by_lbl = {b["label"]: b for b in spy_plan["branches"]}
    assert by_lbl["LONG RECLAIM"]["target_1"] == 750.0 and by_lbl["SHORT BREAKDOWN"]["target_1"] == 700.0

    # 3. Same-day 5m bars after 16:00 ET keep RTH levels as reference but label session CLOSED.
    eng._STRUCT_CACHE.clear()
    monkeypatch.setattr(eng, "_m5_bars", lambda sym, d: ([
        {"date": d, "session": "RTH", "open": 720.0, "high": 725.0, "low": 718.0, "close": 724.0, "volume": 1000},
        {"date": d, "session": "RTH", "open": 724.0, "high": 726.0, "low": 721.0, "close": 725.0, "volume": 1000},
        {"date": d, "session": "RTH", "open": 725.0, "high": 728.0, "low": 723.0, "close": 724.0, "volume": 1000},
    ], []))
    monkeypatch.setattr(eng, "_session_em", lambda *a, **k: None)
    st_closed = eng._structure("SPY", datetime(**WED, hour=17, minute=0, tzinfo=ET), 724.0, force=True)
    assert st_closed["session"] == "CLOSED" and st_closed["hod"] == 728.0


def test_pre_trade_check_guards_unsupported_stale_and_short_structure(monkeypatch):
    # 1. Stale quote is blocked (never enters off an old print).
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 612.0, "source": "YAHOO_STALE"})()})())
    stale = eng.pre_trade_check("QQQ", "LONG")
    assert stale["permitted"] is False and stale["verdict"] == "NO_DATA"

    # 2. Unsupported symbol returns UNSUPPORTED instead of NoneType AttributeError.
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 25200.0, "source": "SCHWAB"})()})())
    assert eng.pre_trade_check("NDX", "LONG")["verdict"] == "UNSUPPORTED"


def test_spx_cash_index_setup_without_volume_and_no_share_fallback(monkeypatch):
    """Cash SPX builds price-only OR/GEX/swing plan (VWAP/RVOL stay None) and refuses share fallback."""
    now = datetime(2026, 12, 28, 12, 45, tzinfo=eng.ET)
    # 5m bars with zero volume, failed OR breakout (high 7406 > orh 7402, then back inside)
    bars_5m = [
        {"date": "2026-12-28", "session": "RTH", "ts": "2026-12-28 09:30", "open": 7395, "high": 7400, "low": 7390, "close": 7398, "volume": 0},
        {"date": "2026-12-28", "session": "RTH", "ts": "2026-12-28 09:35", "open": 7398, "high": 7402, "low": 7394, "close": 7400, "volume": 0},
        {"date": "2026-12-28", "session": "RTH", "ts": "2026-12-28 09:40", "open": 7400, "high": 7401, "low": 7392, "close": 7396, "volume": 0},
        {"date": "2026-12-28", "session": "RTH", "ts": "2026-12-28 09:45", "open": 7396, "high": 7406, "low": 7396, "close": 7404, "volume": 0},
        {"date": "2026-12-28", "session": "RTH", "ts": "2026-12-28 09:50", "open": 7404, "high": 7404, "low": 7398, "close": 7399, "volume": 0},
    ]
    daily = [
        {"date": f"2026-01-{i+1:02d}" if i < 28 else f"2026-02-{(i-28)%28+1:02d}",
         "open": 7000 + i, "high": 7020 + i, "low": 6980 + i, "close": 7005 + i, "volume": 0}
        for i in range(220)
    ]
    monkeypatch.setattr(eng, "_STRUCT_CACHE", {})
    monkeypatch.setattr(eng, "_DAILY_CACHE", {})
    monkeypatch.setattr(eng, "_m5_bars", lambda sym, d: (bars_5m, []))
    monkeypatch.setattr(eng, "_daily_bars", lambda sym: daily)
    monkeypatch.setattr(eng, "_session_em", lambda sym, spot, anchor=None, now=None: {
        "expiration": "2026-12-28", "dte": 0, "strike": 7400.0, "priced": True,
        "dollar": 25.0, "anchor": 7395.0, "low": 7370.0, "high": 7420.0,
    })
    monkeypatch.setattr(eng, "_ivr", lambda sym: 22.6)
    monkeypatch.setattr(eng, "_swing_expiries", lambda sym: [])

    gx = {"regime": "LONG_GAMMA", "gamma_flip": 7350.0, "call_wall": 7450.0, "put_wall": 7390.0}
    setup = eng.get_index_setup("SPX", spot=7400.0, now=now, force=True, gex=gx, swing_gex=gx, equity=50000.0)
    assert setup is not None and setup["symbol"] == "SPX"
    assert setup["vwap"] is None and setup["rvol"] is None
    assert setup["intraday_plan"]["setup_type"] == "FAILED_BREAKOUT"
    assert setup["intraday_plan"]["confirmation_level"] == 7396.0  # OR mid fallback
    assert "no VWAP/volume tape" in setup["intraday_plan"]["why"]
    assert setup["plain_summary"] and setup["ai_summary"]

    # Cash index opportunity never falls back to shares when option legs are unpriced
    monkeypatch.setattr("src.tracking.plan_outcome.reevaluate_plan", lambda *a, **k: {
        "status": "WAIT_FOR_LEVEL", "entry": 7400.0, "stop": 7350.0, "target_1": 7500.0, "rr": 2.0, "why": "test"
    })
    opp = eng.build_index_opportunity("SPX", setup, ivr=22.6, equity=50000.0)
    assert opp is not None and opp["shares"] is None and opp["contracts"] is None
    summary = eng._plan_summary("SPX", setup["intraday_plan"], setup["swing_plan"], setup, setup["timing_gate"], opp=opp)
    trade_row = next(r for r in summary if r["title"] == "Trade the engine would take")
    assert "no share fallback" in trade_row["text"]

    # pre_trade_check refuses share-only execution on cash SPX
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 7400.0, "source": "SCHWAB"})()})())
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": {"allowed": True, "code": "MIDDAY"},
        "capitulation": {"direction": "LONG_BOUNCE", "verdict": "EXHAUSTION_CONFIRMED"},
        "intraday_plan": {"state": "ARMED"},
        "opportunity": {"status": "RE_ARMED", "structure": "BULL_CALL_SPREAD", "option": {"priced": False}, "contracts": None, "shares": None},
    })
    chk = eng.pre_trade_check("SPX", "LONG")
    assert chk["permitted"] is False and "no tradeable shares" in chk["why"]


def test_spx_audit_fixes(monkeypatch):
    """Covers PM-settled SPXW preference, OR_FORMING direction, IVR text, LOW_CONFIDENCE text, and ETF proxy badge."""
    from src.logic.option_legs import quotes_from_schwab

    # 1. quotes_from_schwab prefers PM-settled SPXW over AM-settled SPX on OpEx Friday
    raw = {
        "underlyingPrice": 7400.0,
        "callExpDateMap": {},
        "putExpDateMap": {
            "2027-01-15:18": {
                "7400.0": [
                    {"symbol": "SPX   270115P07400000", "settlementType": "A", "bid": 1.0, "ask": 2.0},
                    {"symbol": "SPXW  270115P07400000", "settlementType": "P", "bid": 3.0, "ask": 3.2},
                ]
            }
        },
    }
    _, q = quotes_from_schwab(raw, "2027-01-15")
    assert q["P"][7400.0] == {"bid": 3.0, "ask": 3.2}

    # 2. OR_FORMING uses day_open when vwap is None instead of hardcoding LONG
    monkeypatch.setattr(eng, "_intraday_option", lambda *a, **k: None)
    monkeypatch.setattr(eng, "_atm_leg", lambda *a, **k: None)
    or_gate = eng.timing_gate(datetime(2026, 12, 28, 9, 36, tzinfo=eng.ET))
    ip_dn = eng._intraday_plan("SPX", 7385.0, {"vwap": None, "day_open": 7400.0, "lod": 7382.0, "hod": 7402.0,
                                                "em": {"expiration": "2026-12-28", "priced": True, "dollar": 20.0}}, or_gate)
    assert ip_dn["armed_side"] == "SHORT"

    # 3. IVR renders its numeric value instead of 'IVR n/a -> debit spread'
    monkeypatch.setattr("src.tracking.plan_outcome.reevaluate_plan", lambda *a, **k: {
        "status": "WAIT_FOR_LEVEL", "entry": 7400.0, "stop": 7350.0, "target_1": 7500.0, "rr": 2.0, "why": "ok"
    })
    monkeypatch.setattr(eng, "_swing_expiries", lambda sym: [])
    opp = eng.build_index_opportunity("SPX", {"spot": 7400.0, "structure": {"state": "RANGE"}, "intraday_plan": {"gex_bias": "NEUTRAL"}}, ivr=22.6)
    assert "IVR 23 -> debit spread" in opp["why"]

    # 4. LOW_CONFIDENCE GEX does not claim 'GEX book unavailable'
    sum_rows = eng._plan_summary("SPX", {"gex_bias": "NEUTRAL", "gex_regime": "LOW_CONFIDENCE"}, {}, {}, {"code": "MIDDAY"}, spot_override=7400.0)
    assert "low-confidence" in next(r for r in sum_rows if r["title"] == "Dealer regime")["text"].lower()

    # 5. attach_measurement tags Big-4 index_rule_labels as ETF proxy for cash SPX
    monkeypatch.setattr("src.tracking.forward_log.get_lane_measurement", lambda rule: {
        "status": "MEASURED_NEGATIVE", "badge": "BLOCKED (NEG EV · -0.23R)", "source": "index_rule_labels", "n": 924,
    })
    p = eng.attach_measurement({"rule": "INDEX_INTRADAY_STRUCT", "state": "ARMED"}, sym="SPX")
    assert "ETF proxy" in p["measurement"]["badge"] and p["measurement"]["proxy_for"] == "SPX"


def test_volatility_telemetry_greeks_and_spx_short_gamma_guard(monkeypatch):
    """Covers ATM IV/25d skew, net Greeks, VRP summary display, and cash-SPX SHORT_GAMMA condor guard."""
    legs = {
        "legs": {
            ("C", 7400.0): {"iv": 12.0, "delta": 0.50, "gamma": 0.02, "theta": -2.0, "vega": 0.8},
            ("P", 7400.0): {"iv": 14.0, "delta": -0.50, "gamma": 0.02, "theta": -1.8, "vega": 0.8},
            ("C", 7440.0): {"iv": 10.5, "delta": 0.25, "gamma": 0.01, "theta": -0.9, "vega": 0.5},
            ("P", 7350.0): {"iv": 16.5, "delta": -0.25, "gamma": 0.01, "theta": -1.1, "vega": 0.6},
        }
    }
    atm_iv, skew = eng._chain_iv_skew(legs, 7400.0)
    assert atm_iv == 13.0 and skew == 6.0

    gr = eng._net_greeks([(1, legs["legs"][("C", 7400.0)]), (-1, legs["legs"][("C", 7440.0)])])
    assert gr == {"delta": 0.25, "gamma": 0.01, "theta_usd": -110.0, "vega_usd": 30.0}

    # Partial Greek missing on leg 2 must omit that Greek rather than summing leg 1 alone
    gr_partial = eng._net_greeks([(1, {"delta": 0.5, "theta": -2.0, "vega": 0.8}), (-1, {"delta": 0.25, "theta": None, "vega": 0.5})])
    assert gr_partial == {"delta": 0.25, "vega_usd": 30.0}

    # Stale _VOL_CACHE entry past IVR_TTL_SEC is ignored
    monkeypatch.setitem(eng._VOL_CACHE, "SPX", (0.0, {"hv30": 99.9, "iv_percentile": 99.0}))
    assert eng._vol_context("SPX", {"em": {"dte": 1}}, 22.5, 15.86)["hv30"] is None

    # Cash-SPX SHORT_GAMMA condor stands aside via EM/range expansion when rvol is None
    now = datetime(2026, 12, 28, 11, 30, tzinfo=eng.ET)
    st = {
        "or_defined": True, "or_low": 7380.0, "or_high": 7420.0, "day_open": 7400.0,
        "rvol": None, "range_expanding": True,
        "em": {"expiration": "2026-12-28", "dte": 0, "priced": True, "dollar": 20.0},
    }
    monkeypatch.setattr(eng, "_pick_condor", lambda *a, **k: {"structure": "IRON_CONDOR", "dte": 0, "priced": False, "why": "test"})
    cp = eng._condor_0dte_plan("SPX", 7405.0, now, st, {"allowed": True, "code": "MIDDAY"},
                               gex={"regime": "SHORT_GAMMA", "gamma_flip": 7410.0, "call_wall": 7450.0, "put_wall": 7360.0})
    assert cp["state"] == "STAND_ASIDE" and "price-range expansion" in cp["why"]

    # Summary renders VIX, IVR/IV30/HV30/IV-HV, 25d skew, and range expansion
    vc = {"vix": 15.86, "vix_band": "15-20", "iv_rank": 22.5, "atm_iv_30d": 14.2, "hv30": 28.8,
          "iv_hv_spread": -14.6, "vrp_label": "CHEAP_IV", "skew_25d_0dte": 6.0, "range_expanding": True}
    rows = eng._plan_summary("SPX", {"gex_bias": "NEUTRAL"}, {}, st, {"code": "MIDDAY"}, vol_ctx=vc)
    vol_txt = next(r["text"] for r in rows if r["title"] == "Volatility & context")
    for token in ("VIX 15.86 (15-20)", "IVR 22%", "IV30 14.2%", "HV30 28.8%", "IV-HV -14.6pt (CHEAP_IV)", "25Δ skew +6.0pt", "5m range expanding"):
        assert token in vol_txt, f"missing {token!r} in {vol_txt!r}"

    # 3. SHORT never inherits LONG opportunity's BULL_CALL_SPREAD.
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": {"allowed": True, "code": "MORNING"},
        "capitulation": {"direction": "WAIT", "verdict": "WAIT_BUYER_REJECTION"},
        "intraday_plan": {"state": "TRIGGERED", "side": "SHORT", "entry": 612.0, "stop": 615.0,
                          "target_1": 604.0, "rr": 2.67, "option": {"type": "PUT", "strike": 612.0, "mid": 2.50}},
        "opportunity": {"status": "RE_ARMED", "structure": "BULL_CALL_SPREAD", "contracts": 3},
    })
    sh = eng.pre_trade_check("QQQ", "SHORT", equity=100000.0)
    assert sh["permitted"] is True and sh["plan"]["structure"] == "LONG_PUT" and sh["plan"]["contracts"] == 2


def test_schwab_chain_allows_0dte_min_dte_zero(monkeypatch):
    """min_dte=0 must query from_date == today so daily-expiry ETFs return today's 0DTE chain."""
    import sys
    import types
    from datetime import date
    from types import SimpleNamespace
    from src.clients import options_client as oc

    captured = {}

    def _fake_chain(*a, **kw):
        captured.update(kw)
        exp = oc._et_today().isoformat()
        leg = [{"bid": 1.4, "ask": 1.6, "delta": 0.5, "totalVolume": 100, "openInterest": 500}]
        return SimpleNamespace(status_code=200, json=lambda: {
            "underlyingPrice": 722.0,
            "callExpDateMap": {f"{exp}:0": {"722.0": leg}},
            "putExpDateMap": {f"{exp}:0": {"722.0": leg}},
        })

    client = SimpleNamespace(Options=SimpleNamespace(ContractType=SimpleNamespace(ALL="ALL")),
                             get_option_chain=_fake_chain)
    stub = types.ModuleType("src.clients.schwab_client")
    stub.get_schwab_client = lambda force_new=False: client
    monkeypatch.setitem(sys.modules, "src.clients.schwab_client", stub)
    monkeypatch.setattr(oc, "_provider_down", lambda p: False)
    out = oc._fetch_schwab_chain("SPY", {"direction": "BOTH", "min_dte": 0, "max_dte": 0})
    assert out is not None and oc._et_today().isoformat() in out
    # min_dte=0 must OMIT from_date (Schwab rejects fromDate <= today with HTTP 400) and set to_date >= tomorrow
    assert "from_date" not in captured
    assert captured["to_date"] == oc._et_today() + __import__("datetime").timedelta(days=1)
    assert captured["strike_count"] == 60


def test_condor_math_and_0dte_condor_plan_outside_walls_and_or(monkeypatch):
    """0DTE Iron Condor anchors short strikes strictly outside Walls + OR, prices 4 legs, and enforces gates."""
    nums, why = eng.condor_math(708.0, 713.0, 725.0, 730.0, 0.35, 0.95, 1.05, 0.30)
    assert why is None
    assert nums["mid_credit"] == 1.35 and nums["max_profit"] == 135.0 and nums["max_loss"] == 365.0
    assert nums["lower_breakeven"] == 711.65 and nums["upper_breakeven"] == 726.35
    assert nums["take_profit_debit"] == 0.68

    # Rejects thin credit (<20% of width) and asymmetric wings ($5P vs $7C)
    bad, bwhy = eng.condor_math(708.0, 713.0, 725.0, 730.0, 0.40, 0.65, 0.60, 0.35)
    assert bad is None and "below 20%" in bwhy
    asym, awhy = eng.condor_math(708.0, 713.0, 725.0, 732.0, 0.35, 0.95, 1.05, 0.25)
    assert asym is None and "asymmetric" in awhy

    fake_legs = {
        "provider": "schwab", "spot": 721.9, "expiry": "2026-11-23", "dte": 0,
        "legs": {
            ("P", 708.0): {"bid": 0.32, "ask": 0.38, "mid": 0.35, "delta": -0.08},
            ("P", 711.0): {"bid": 0.58, "ask": 0.62, "mid": 0.60, "delta": -0.13},
            ("P", 713.0): {"bid": 0.90, "ask": 1.00, "mid": 0.95, "delta": -0.18},
            ("P", 716.0): {"bid": 1.50, "ask": 1.60, "mid": 1.55, "delta": -0.26},
            ("C", 725.0): {"bid": 1.00, "ask": 1.10, "mid": 1.05, "delta": 0.22},
            ("C", 727.0): {"bid": 0.68, "ask": 0.72, "mid": 0.70, "delta": 0.14},
            ("C", 730.0): {"bid": 0.28, "ask": 0.32, "mid": 0.30, "delta": 0.09},
        },
    }
    monkeypatch.setattr("src.clients.options_client.get_option_legs", lambda sym, exp, ttl=60: fake_legs)
    em = {"priced": True, "dollar": 11.6, "expiration": "2026-11-23", "dte": 0}
    st = _st(vwap=721.7, or_low=713.53, or_high=724.81, day_open=724.33, em=em)
    gex_0dte = {"regime": "LONG_GAMMA", "gamma_flip": 703.35, "put_wall": 716.0, "call_wall": 725.0}
    now_am = datetime(**WED, hour=10, minute=45, tzinfo=ET)
    gate = eng.timing_gate(now_am)

    cp = eng._condor_0dte_plan("SPY", 721.9, now_am, st, gate, gex_0dte, iv_rank=66.0, equity=160000.0)
    assert cp["state"] == "TRIGGERED" and cp["horizon"] == "0DTE"
    # Short put must sit <= min(ORL 713.53, PW 716.0) -> picks 713.0 (not 716.0 inside OR!)
    assert cp["option"]["put_short_strike"] == 713.0 and cp["option"]["call_short_strike"] == 725.0
    assert cp["contracts"] == 2 and cp["risk_usd"] == 730.0

    # Small account ($40k -> $200 risk budget): $5 wing ($365 loss) is skipped for $2 wing ($130 loss -> 1 ct)
    cp_small = eng._condor_0dte_plan("SPY", 721.9, now_am, st, gate, gex_0dte, iv_rank=66.0, equity=40000.0)
    assert cp_small["state"] == "TRIGGERED" and cp_small["option"]["wing_width"] == 2.0 and cp_small["contracts"] == 1

    # Tiny account ($10k -> $50 risk budget): 0 contracts must NEVER emit TRIGGERED
    cp_tiny = eng._condor_0dte_plan("SPY", 721.9, now_am, st, gate, gex_0dte, iv_rank=66.0, equity=10000.0)
    assert cp_tiny["state"] == "STAND_ASIDE" and cp_tiny["contracts"] == 0

    # Spot blown past 0DTE Call Wall inside a wide OR must downgrade to ARMED watch (not TRIGGERED)
    st_wide = _st(vwap=721.7, or_low=713.5, or_high=725.0, day_open=724.33, em=em)
    cp_breached = eng._condor_0dte_plan("SPY", 723.5, now_am, st_wide, gate,
                                        {**gex_0dte, "call_wall": 723.0}, iv_rank=66.0)
    assert cp_breached["state"] == "ARMED" and "outside 0DTE wall" in cp_breached["why"]

    # Wide 4-leg bid/ask where natural quote is a net debit is rejected even if mid_credit clears 20%
    debit_nat_legs = {
        "provider": "schwab", "spot": 721.9, "expiry": "2026-11-23", "dte": 0,
        "legs": {
            ("P", 712.0): {"bid": 0.30, "ask": 0.42, "mid": 0.36, "delta": -0.14},
            ("P", 713.0): {"bid": 0.40, "ask": 0.54, "mid": 0.47, "delta": -0.18},
            ("C", 725.0): {"bid": 0.40, "ask": 0.54, "mid": 0.47, "delta": 0.18},
            ("C", 726.0): {"bid": 0.30, "ask": 0.42, "mid": 0.36, "delta": 0.14},
        },
    }
    monkeypatch.setattr("src.clients.options_client.get_option_legs", lambda sym, exp, ttl=60: debit_nat_legs)
    bad_nat = eng._pick_condor("SPY", "2026-11-23", 721.9, 713.5, 725.0)
    assert bad_nat["priced"] is False and "natural" in bad_nat["why"]
    monkeypatch.setattr("src.clients.options_client.get_option_legs", lambda sym, exp, ttl=60: fake_legs)

    # Forward-log ship_date registered honestly for both condor rules
    from src.tracking.forward_log import UNMEASURED_RULES
    assert UNMEASURED_RULES["INDEX_0DTE_CONDOR"]["ship_date"] == "2026-11-23"
    assert UNMEASURED_RULES["INDEX_SWING_CONDOR"]["ship_date"] == "2026-11-23"

    # Late-day (>= 14:00 ET) blocks new 0DTE condor entries even when directional gate is still open
    now_late = datetime(**WED, hour=14, minute=10, tzinfo=ET)
    cp_late = eng._condor_0dte_plan("SPY", 721.9, now_late, st, eng.timing_gate(now_late), gex_0dte)
    assert cp_late["state"] == "BLOCKED" and "14:00" in cp_late["why"]

    # Spot breaking outside OR stands aside on neutral condor
    cp_out = eng._condor_0dte_plan("SPY", 726.0, now_am, st, gate, gex_0dte)
    assert cp_out["state"] == "STAND_ASIDE" and "outside OR" in cp_out["why"]

    # Unified active_trades surfaces BOTH the live 0DTE Condor AND the armed directional OR breakout
    ip = eng._intraday_plan("SPY", 721.9, st, gate, gex_0dte, iv_rank=66.0)
    all_t = eng._collect_active_trades("SPY", 721.9, ip, cp, {"state": "FLAT"}, {"state": "FLAT"}, None)
    lanes = [t["lane"] for t in all_t]
    assert lanes == ["0DTE_CONDOR", "INTRADAY_DIRECTIONAL"]
    assert all_t[0]["state"] == "TRIGGERED" and all_t[0]["structure"] == "IRON_CONDOR"

    # pre_trade_check("SPY", "CONDOR") permits the priced, sized 0DTE condor
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": gate, "capitulation": {"verdict": "NEUTRAL_OR_EARLY"},
        "intraday_plan": ip, "condor_plan": cp, "swing_condor": {"state": "FLAT"}, "opportunity": {},
    })
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 721.9, "source": "SCHWAB"})()})())
    chk = eng.pre_trade_check("SPY", "CONDOR", equity=160000.0)
    assert chk["permitted"] is True and chk["plan"]["structure"] == "IRON_CONDOR" and chk["plan"]["contracts"] == 2


def test_open_0930_0dte_quotes_v_recovery_and_past_earnings_guard(monkeypatch):
    """09:30-09:45 ET prices live 0DTE Call/Put + provisional Condor; V-recovery reclaim fires convex longs;
    and past earnings dates never masquerade as imminent 0-day binaries."""
    from src.data import etf_flow_engine as efe

    fake_legs = {
        "provider": "schwab", "spot": 722.0, "expiry": "2026-11-23", "dte": 0,
        "legs": {
            ("P", 708.0): {"bid": 0.32, "ask": 0.38, "mid": 0.35, "delta": -0.08},
            ("P", 713.0): {"bid": 0.90, "ask": 1.00, "mid": 0.95, "delta": -0.18},
            ("P", 722.0): {"bid": 3.10, "ask": 3.30, "mid": 3.20, "delta": -0.50},
            ("C", 722.0): {"bid": 3.20, "ask": 3.40, "mid": 3.30, "delta": 0.50},
            ("C", 727.0): {"bid": 1.05, "ask": 1.15, "mid": 1.10, "delta": 0.22},
            ("C", 732.0): {"bid": 0.28, "ask": 0.32, "mid": 0.30, "delta": 0.09},
        },
    }
    monkeypatch.setattr("src.clients.options_client.get_option_legs", lambda sym, exp, ttl=60: fake_legs)
    em = {"priced": True, "dollar": 11.6, "expiration": "2026-11-23", "dte": 0}

    # 1. At 09:35 ET (OR_FORMING): both 0DTE Opening Drive Call/Put menu AND provisional 0DTE Condor are priced!
    now_open = datetime(**WED, hour=9, minute=35, tzinfo=ET)
    gate_open = eng.timing_gate(now_open)
    assert gate_open["code"] == "OR_FORMING"
    st_open = {"or_defined": False, "vwap": 720.0, "day_open": 719.0, "lod": 717.5, "hod": 723.0, "em": em}
    gex_open = {"regime": "LONG_GAMMA", "gamma_flip": 703.0, "put_wall": 714.0, "call_wall": 727.0}

    ip_open = eng._intraday_plan("SPY", 722.0, st_open, gate_open, gex_open, iv_rank=35.0)
    assert ip_open["state"] == "WAIT" and ip_open["setup_type"] == "OPENING_DRIVE"
    assert ip_open["option"]["priced"] is True and ip_open["zero_dte_menu"]["call"]["priced"] is True
    assert ip_open["zero_dte_menu"]["put"]["priced"] is True

    cp_open = eng._condor_0dte_plan("SPY", 722.0, now_open, st_open, gate_open, gex_open, iv_rank=66.0)
    assert cp_open["state"] == "ARMED" and cp_open["setup_type"] == "0DTE_OPENING_CONDOR"
    assert cp_open["option"]["priced"] is True and cp_open["option"]["legs_label"] == "708/713P · 727/732C"

    trades_open = eng._collect_active_trades("SPY", 722.0, ip_open, cp_open, {"state": "FLAT"}, {"state": "FLAT"}, None)
    assert len(trades_open) == 2 and {t["lane"] for t in trades_open} == {"0DTE_CONDOR", "INTRADAY_DIRECTIONAL"}

    # /options-flow modal at 09:35 ET (OR_FORMING) surfaces the live 0DTE condor instead of BLOCKED
    efe._CACHED_MATRIX = {"etfs": {"SPY": {"index_setup": {"timing_gate": gate_open, "condor_plan": cp_open}}}}
    z_open = efe.extract_0dte_action_setup("SPY", 722.0, [], "LONG_GAMMA", 703.0, 727.0, 714.0, 0.84, 44)
    assert z_open["verdict"] == "TAKE_CONDOR" and "OR FORMING" in z_open["verdict_label"]

    # 2. V-shaped recovery intraday reclaim: washed-out prior RSI2=0 reclaiming VWAP inside OR triggers V_RECLAIM_LONG
    now_rth = datetime(**WED, hour=10, minute=15, tzinfo=ET)
    st_v = _st(vwap=720.0, or_low=713.5, or_high=726.0, range_pos_pct=70.0, rvol=1.6, em=em)
    ip_v = eng._intraday_plan("SPY", 722.0, st_v, eng.timing_gate(now_rth), gex_open, iv_rank=35.0,
                              swing={"rsi2": 0.0, "pdc": 689.81})
    assert ip_v["state"] == "TRIGGERED" and ip_v["setup_type"] == "V_RECLAIM_LONG" and ip_v["option"]["priced"] is True

    # 3. Swing V-shaped capitulation bounce below SMA200 (RSI2 <= 5 reclaiming prior low & close -> BULL_CALL_SPREAD)
    bars_down = [{"date": f"2024-{(i // 21) % 12 + 1:02d}-{(i % 21) + 1:02d}",
                  "open": 800.0 - i * 0.5, "high": 801.0 - i * 0.5,
                  "low": 798.0 - i * 0.5, "close": 799.0 - i * 0.5, "volume": 1000}
                 for i in range(210)]
    bars_down[-2].update({"open": 705.0, "high": 706.0, "low": 692.0, "close": 693.0})
    bars_down[-1].update({"open": 692.0, "high": 694.0, "low": 686.0, "close": 689.0})
    monkeypatch.setattr(eng, "_daily_bars", lambda s: bars_down)
    monkeypatch.setattr(eng, "_ivr", lambda s: 70.0)
    monkeypatch.setattr(eng, "_swing_expiries", lambda s: [])
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}
    sw_v = eng._swing_plan("SPY", 722.0, now_rth, rth_open=True)
    assert sw_v["state"] == "TRIGGERED" and sw_v["rule"] == "INDEX_CAPITULATION_RECLAIM_LONG"
    assert sw_v["option"]["structure"] == "BULL_CALL_SPREAD"  # convex debit spread even at IVR 70%
    assert isinstance(sw_v["structure"], dict) and sw_v["structure"].get("state")  # market-structure dict must survive TRIGGERED


def test_negative_ev_rules_blocked_and_synthetic_condor_not_measured(monkeypatch):
    """MEASURED_NEGATIVE rules demote TRIGGERED -> ARMED + block pre_trade_check, and synthetic BS 0DTE condor stays FORWARD_LOG."""
    from src.data import etf_flow_engine as efe
    from src.tracking import forward_log as fl

    fl._LANE_MEASUREMENT_CACHE[0], fl._LANE_MEASUREMENT_CACHE[1] = 0.0, {}
    eng._LABELS_CACHE[0], eng._LABELS_CACHE[1] = 0.0, {}

    # 1. Synthetic BS 0DTE condor study must NOT promote INDEX_0DTE_CONDOR to MEASURED without n>=200 live observations
    m_condor = fl.get_lane_measurement("INDEX_0DTE_CONDOR")
    assert m_condor["status"] == "FORWARD_LOG" and eng.rule_is_measured("INDEX_0DTE_CONDOR") is False

    # 2. Empirically negative INDEX_INTRADAY_STRUCT (n=924, -0.234R) is blocked from emitting TRIGGERED
    assert eng.rule_is_blocked("INDEX_INTRADAY_STRUCT") is True
    neg_plan = eng.attach_measurement({
        "rule": "INDEX_INTRADAY_STRUCT", "state": "TRIGGERED", "side": "SHORT",
        "entry": 640.0, "stop": 643.0, "target_1": 634.0, "rr": 2.0,
    })
    assert neg_plan["state"] == "ARMED" and neg_plan["blocked_by_measurement"] is True
    assert neg_plan["verdict"] == "MEASURED_NEGATIVE" and neg_plan["armed_entry"] == 640.0

    # 3. pre_trade_check blocks standalone entry on a MEASURED_NEGATIVE intraday short
    monkeypatch.setattr(eng, "get_index_setup", lambda *a, **k: {
        "timing_gate": {"allowed": True, "code": "MORNING"},
        "capitulation": {"direction": "WAIT", "verdict": "WAIT_BUYER_REJECTION"},
        "intraday_plan": neg_plan, "opportunity": {},
    })
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 640.0, "source": "SCHWAB"})()})())
    chk_neg = eng.pre_trade_check("QQQ", "SHORT", equity=100000.0)
    assert chk_neg["permitted"] is False and chk_neg["verdict"] == "BLOCKED" and "negative OOS" in chk_neg["why"]

    # 4. Null 0DTE gamma_flip in SHORT_GAMMA never claims spot is "below 0-1 DTE Gamma Flip"
    code, msg = efe._classify_intraday_regime(
        {"SPY": {"spot": 718.0, "intraday_gex": {"regime": "SHORT_GAMMA", "gamma_flip": None}}},
        spy_chg=-0.60,
    )
    assert code == "EXPANSION_BEARISH" and "no nearby flip" in msg and "below 0-1 DTE Gamma Flip" not in msg





def test_redispatched_condor_does_not_log_diverging_forward_observation(monkeypatch):
    """A restart re-dispatches the day's condor with a LATER plan; the audit row already holds the first trigger,
    so the forward ledger must not record a second, different snapshot."""
    from src.logic import index_trade_engine as ite
    from src.tracking import alert_db, forward_log, suggested_trades_auditor as sta

    seen = []
    monkeypatch.setattr(alert_db, "record_alert", lambda *a, **k: None)
    monkeypatch.setattr(alert_db, "update_alert_llm", lambda *a, **k: None)
    monkeypatch.setattr(ite, "_playbook_text", lambda *a, **k: "")
    monkeypatch.setattr(sta, "record_index_trade_to_audit", lambda *a, **k: True)
    monkeypatch.setattr(forward_log, "record_forward_observation", lambda rule, sym, plan: seen.append(rule))
    plan = {"rule": "INDEX_0DTE_CONDOR", "side": "CONDOR", "state": "TRIGGERED", "horizon": "0DTE"}

    monkeypatch.setattr(sta, "index_trade_already_audited", lambda *a, **k: False)
    ite._dispatch_one("SPY", "2026-12-03", {"spot": 700.0}, plan)
    assert seen == ["INDEX_0DTE_CONDOR"]

    monkeypatch.setattr(sta, "index_trade_already_audited", lambda *a, **k: True)
    ite._dispatch_one("SPY", "2026-12-03", {"spot": 700.0}, plan)
    assert seen == ["INDEX_0DTE_CONDOR"]


def test_valid_daily_dedupes_dates_and_drops_non_trading_days():
    """Drops Sunday 2026-12-06 / holiday 2026-12-25 and keeps one bar per date (last wins)."""
    bars = [
        {"date": "2026-12-04", "open": 7290.0, "high": 7305.0, "low": 7285.0, "close": 7296.0, "volume": 0},
        {"date": "2026-12-04", "open": 7290.0, "high": 7305.0, "low": 7285.0, "close": 7297.07, "volume": 0},
        {"date": "2026-12-06", "open": 7297.07, "high": 7297.07, "low": 7297.07, "close": 7297.07, "volume": 0},
        {"date": "2026-12-24", "open": 7400.0, "high": 7435.0, "low": 7395.0, "close": 7430.93, "volume": 0},
        {"date": "2026-12-25", "open": 7430.93, "high": 7430.93, "low": 7430.93, "close": 7430.93, "volume": 0},
    ]
    cleaned = eng._valid_daily(bars)
    assert [(b["date"], b["close"]) for b in cleaned] == [
        ("2026-12-04", 7297.07),
        ("2026-12-24", 7430.93),
    ]
