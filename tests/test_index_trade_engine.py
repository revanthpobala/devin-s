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
    assert gate["code"] == "CUTOFF"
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

    stub = types.ModuleType("src.clients.schwab_client")
    stub.get_schwab_client = lambda *a, **k: _Client()
    monkeypatch.setitem(sys.modules, "src.clients.schwab_client", stub)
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
    assert eng._plan_summary("SPY", {"state": "BLOCKED", "why": "cutoff"}, {}, {}, gate)[1]["text"] == "cutoff"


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


def test_pre_trade_check_guards_unsupported_stale_and_short_structure(monkeypatch):
    # 1. Stale quote is blocked (never enters off an old print).
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 612.0, "source": "YAHOO_STALE"})()})())
    stale = eng.pre_trade_check("QQQ", "LONG")
    assert stale["permitted"] is False and stale["verdict"] == "NO_DATA"

    # 2. Non-Big-4 symbol returns UNSUPPORTED instead of NoneType AttributeError.
    monkeypatch.setattr("src.clients.quote_router.get_quote_router",
                        lambda: type("R", (), {"get_watchlist_quote": lambda self, s: type("Q", (), {"last_price": 6910.0, "source": "SCHWAB"})()})())
    assert eng.pre_trade_check("SPX", "LONG")["verdict"] == "UNSUPPORTED"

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
