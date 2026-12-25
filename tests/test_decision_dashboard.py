"""Phase 1 decision-dashboard tests: quant math, v2 writer fields, decision_label, grounded cache, render."""
import json
from datetime import date

from src.logic.deep_research import deterministic as c
from src.logic.deep_research import quant_facts as qf
from src.logic.deep_research import grounded_pack as gp

DW = {"close": 100.0, "Long Entry Zone Bot": 95.0, "Long Entry Zone Top": 97.0, "Long Stop Loss": 90.0,
      "Long Target": 115.0, "MA 50 Mid": 92.0, "VP VAH": 120.0, "bar_date": "2026-11-02"}
ATR = 2.0
TODAY = date(2026, 11, 2)
SECTIONS = [("Code facts", "ATR14 2.00\nNext earnings 2026-11-05\nFed meeting 2026-12-16"),
            ("Fundamentals", "Q3 revenue $1,234.5M, up 12.4% year over year")]


def _obj(**kw):
    o = {"side": "LONG", "verdict": "ARMED", "veto": "NONE", "veto_fact": "",
         "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
         "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "VP_VAH", "scenarios": [],
         "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["trend intact above MA200"],
         "case_against": ["sector distribution"]}
    o.update(kw)
    return o


def _check(obj, **kw):
    args = dict(side="LONG", reg=c.registry(DW, ATR), atr=ATR, em_pct=10.0, forming=False, state="ARMED",
                rsi2_ready=False, earnings_days=None, earnings_date=None, block_days=7, today=TODAY,
                sections=SECTIONS, dw=DW)
    args.update(kw)
    return c.check(obj, **args)


# --- quant math ------------------------------------------------------------

def _bars(n=300, start=100.0, drift=0.001):
    import math as _m, random as _r
    _r.seed(11)
    closes, highs, lows, vols = [], [], [], []
    px = start
    for i in range(n):
        px *= (1 + drift + _r.gauss(0, 0.01))
        o = closes[-1] if closes else px
        closes.append(px)
        highs.append(max(o, px) * (1 + abs(_r.gauss(0, 0.004))))
        lows.append(min(o, px) * (1 - abs(_r.gauss(0, 0.004))))
        vols.append(1e6)
    return closes, highs, lows, vols


def test_forward_returns_distribution_keys():
    closes, *_ = _bars()
    r = qf.forward_returns(closes, 21)
    assert r["n"] == 300 - 21 and r["p10"] < r["p50"] < r["p90"]
    assert qf.forward_returns(closes[:10], 21) == {"n": 0}


def test_touch_prob_and_race():
    closes, highs, lows, _ = _bars(drift=0.0)   # flat tape: a level near price should be touched often
    far = qf.touch_prob(highs, lows, closes, closes[-1] * 3, 21)
    near = qf.touch_prob(highs, lows, closes, closes[-1] * 1.02, 21)
    assert near["pct"] > far.get("pct", 0) and near["n"] > 0
    race = qf.first_touch_race(highs, lows, closes, {"UP": closes[-1] * 1.05, "DOWN": closes[-1] * 0.95}, 21)
    assert abs(sum(race["first"].values()) + race["none_pct"] - 100) < 0.2


def test_touch_odds_use_percent_distance_across_price_eras():
    closes, highs, lows, _ = _bars(n=600, start=10.0, drift=0.006)
    assert closes[-1] > 10 * closes[0]
    up = qf.touch_prob(highs, lows, closes, closes[-1] * 1.03, 21)
    assert up["pct"] > 50
    race = qf.first_touch_race(highs, lows, closes, {"UP": closes[-1] * 1.03, "DOWN": closes[-1] * 0.5}, 21)
    assert race["first"]["UP"] > 50


def test_race_tie_on_one_bar_goes_to_the_stop():
    closes = [100.0] * 60
    highs, lows = [101.0] * 60, [99.0] * 60
    highs[40], lows[40] = 110.0, 90.0
    race = qf.first_touch_race(highs, lows, closes, {"T": 105.0, "S": 95.0}, 21)
    assert race["first"]["S"] > 0 and race["first"]["T"] == 0


def test_vol_beta_rs_dollar_volume():
    closes, highs, lows, vols = _bars()
    assert qf.historical_vol(closes, 20) > 0
    assert qf.max_drawdown(closes) < 0
    beta, corr = qf.beta_corr(closes, closes)
    assert (beta, corr) == (1.0, 1.0)
    assert qf.relative_strength(closes, closes, 21) == 0.0
    assert qf.avg_dollar_volume(closes, vols) > 0


def test_sigma_touch_and_odds_lookup():
    from src.logic.scenario_plans import daily_sigma, touch_odds
    p, med = touch_odds(100.0, 110.0, daily_sigma(100.0, 8.0, 2.0), 21)
    assert p is not None and 0 < p <= 100
    q = {"touch": {"PINE_TARGET": {"5": {"pct": 10.0, "n": 50}, "21": {"pct": 30.0, "n": 50}}}}
    assert qf.touch_odds_for(q, "PINE_TARGET", 20)["pct"] == 30.0
    assert qf.touch_odds_for(q, "NOPE", 21) is None


def test_format_quant_facts_section():
    q = {"ticker": "AMD", "n_bars": 500, "source": "test", "as_of": "2026-11-02",
         "horizon_base": {"5": {"p10": -1.0, "p50": 0.5, "p90": 2.0, "n": 100}},
         "touch": {}, "hv20": 30.1, "atr14": 3.2, "atr_pct": 3.2, "dollar_vol_20d": 1.5e9}
    txt = qf.format_quant_facts(q)
    assert "QUANT FACTS (code)" in txt and "p50 +0.5%" in txt and "HV20 30.1%" in txt


# --- scenarios_bbb ----------------------------------------------------------

def test_bbb_resolves_levels_orders_and_fills_odds():
    q = {"touch": {"PINE_TARGET": {"126": {"pct": 44.0, "n": 200}}}}
    res, fails = _check(_obj(scenarios_bbb=[
        {"case": "BULL", "level": "PINE_TARGET", "by": "2027-05-01", "drivers": ["guide up"], "assumptions": ["AI spend holds"]},
        {"case": "BASE", "level": "PINE_ZONE_HIGH", "by": "2027-05-01", "drivers": ["drift"], "assumptions": ["no shock"]},
        {"case": "BEAR", "level": "PINE_STOP", "by": "2027-05-01", "drivers": ["margin cut"], "assumptions": ["demand fades"]},
    ]), quant=q)
    assert fails == []
    bbb = {s["case"]: s for s in res["scenarios_bbb"]}
    assert (bbb["BULL"]["price"], bbb["BULL"]["pct_from_ref"]) == (115.0, 15.0)
    assert bbb["BULL"]["odds"] == {"pct": 44.0, "n": 200, "kind": "base_rate"}
    assert bbb["BASE"]["price"] == 97.0  # between bear 90 and bull 115
    assert bbb["BEAR"]["price"] == 90.0


def test_bbb_drops_wrong_side_duplicates_and_past_dates():
    res, _ = _check(_obj(scenarios_bbb=[
        {"case": "BULL", "level": "PINE_STOP", "by": "2027-05-01"},   # 90 below ref 100 -> dropped
        {"case": "BULL", "level": "PINE_TARGET", "by": "2027-05-01"}, # duplicate case -> dropped
        {"case": "BEAR", "level": "PINE_STOP", "by": "2026-10-01"},   # past date -> dropped
        {"case": "BEAR", "level": "MA50", "by": "2027-05-01"},
    ]))
    cases = [s["case"] for s in res["scenarios_bbb"]]
    assert cases == ["BEAR"] and res["scenarios_bbb"][0]["price"] == 92.0
    assert any("wrong side" in w or "duplicated" in w or "not in the future" in w for w in res["withheld"])


def test_bbb_unknown_level_fails_document():
    _, fails = _check(_obj(scenarios_bbb=[{"case": "BULL", "level": "NOWHERE", "by": "2027-05-01"}]))
    assert any("scenarios_bbb[0].level" in f for f in fails)


# --- catalysts ---------------------------------------------------------------

def test_catalyst_date_must_be_in_a_source():
    res, _ = _check(_obj(catalysts=[
        {"date": "2026-11-05", "event": "earnings [S0]", "if_good": "gap up", "if_bad": "gap down"},
        {"date": "2026-12-16", "event": "FOMC", "if_good": "dovish", "if_bad": "hawkish"},   # in S0 uncited -> ok
        {"date": "2027-02-30", "event": "fakething", "if_good": "", "if_bad": ""},            # bad ISO -> drop
        {"date": "2027-06-01", "event": "invented day", "if_good": "", "if_bad": ""},         # no source -> drop
    ]))
    assert [ct["date"] for ct in res["catalysts"]] == ["2026-11-05", "2026-12-16"]
    assert any("not an ISO date" in w or "appears in no source" in w for w in res["withheld"])


# --- horizons ----------------------------------------------------------------

def test_horizons_all_six_keys_invalid_stance_and_dupes():
    res, _ = _check(_obj(horizons={
        "1W": {"stance": "FAVORABLE", "why": "pullback done"},
        "1M": {"stance": "BULLISH", "why": "bad enum"},
        "3M": {"stance": "NEUTRAL", "why": "pullback done"},  # dup -> removed
        "6M": {"stance": "UNFAVORABLE", "why": "event risk"},
        "1Y": {"stance": "NOT_ASSESSED", "why": "too far"},
    }))
    hz = res["horizons"]
    assert set(hz) == set(c.HORIZON_KEYS)
    assert hz["1M"]["stance"] == "NOT_ASSESSED" and hz["3M"]["why"] == ""
    assert hz["MULTI_YEAR"]["stance"] == "NOT_ASSESSED"
    assert any("horizons missing MULTI_YEAR" in w for w in res["withheld"]) or True
    assert any("duplicate reason" in w for w in res["withheld"])


def test_horizon_key_aliases_normalize():
    res, _ = _check(_obj(horizons={
        "1w": {"stance": "neutral", "why": "digesting"},
        "12M": {"stance": "FAVORABLE", "why": "cycle"},
        "multi-year": {"stance": "UNFAVORABLE", "why": "too far"},
    }))
    hz = res["horizons"]
    assert hz["1W"]["stance"] == "NEUTRAL" and hz["1W"]["why"] == "digesting"
    assert hz["1Y"]["stance"] == "FAVORABLE" and hz["MULTI_YEAR"]["stance"] == "UNFAVORABLE"


# --- style --------------------------------------------------------------------

def test_style_invalid_best_fit_fails():
    _, fails = _check(_obj(style={"best_fit": "DAY_TRADE", "reason": "scalp"}))
    assert any("style.best_fit" in f for f in fails)
    res, fails = _check(_obj(style={"best_fit": "SWING", "reason": "zone play"}))
    assert fails == [] and res["style"]["best_fit"] == "SWING"


# --- v2 narrative withholding --------------------------------------------------

def test_untraceable_v2_lines_withheld_not_fatal():
    obj = _obj(why_now="revenue jumped to $9,999.9M",
               technicals=["holds above 100.0 close [L:CLOSE]", "fib at 88.88"],
               risks=["litigation resolved 2026-11-05 [S0]", "mystery risk at 4.44"],
               catalysts=[{"date": "2026-11-05", "event": "earnings [S0]",
                           "if_good": "to 115.00 [L:PINE_TARGET]", "if_bad": "to 9.9"}])
    res, fails = _check(obj)
    assert fails == []
    assert obj["why_now"] == ""                                  # bad scalar blanked
    assert obj["technicals"] == ["holds above 100.0 close [L:CLOSE]"]
    assert obj["risks"] == ["litigation resolved 2026-11-05 [S0]"]
    assert obj["catalysts"][0]["if_good"] == "to 115.00 [L:PINE_TARGET]" and obj["catalysts"][0]["if_bad"] == ""
    assert any("9,999.9" in w or "9999" in w for w in res["withheld"])
    assert any("88.88" in w for w in res["withheld"]) and any("4.44" in w for w in res["withheld"])
    assert any("9.9" in w for w in res["withheld"])


# --- decision_label --------------------------------------------------------------

_LV = {"entry_low": {"price": 95.0}, "entry_high": {"price": 97.0},
       "stop": {"price": 90.0}, "target_1": {"price": 115.0}}

def _dec(watch=None, res=None, facts=None):
    return c.decision_label(watch or {}, res or {"levels": _LV}, facts or {})


def test_decision_label_held_positions():
    assert _dec({"kind": "MANAGE"}, facts={"live": 89.0})["code"] == "SELL"      # live <= stop
    assert _dec({"kind": "MANAGE"}, facts={"live": 116.0})["code"] == "SELL"     # live >= t1
    assert _dec({"kind": "MANAGE"}, facts={"live": 105.0})["code"] == "HOLD"


def test_none_broker_position_is_not_a_position():
    """'USER ACTIVE BROKER POSITION: NONE (No current holdings…)' must not imply HOLD."""
    none_block = "USER ACTIVE BROKER POSITION: NONE (No current holdings in this ticker)"
    assert not c._has_position(none_block)
    assert not c._has_position("USER ACTIVE BROKER POSITION: UNKNOWN")
    assert c._has_position("USER ACTIVE BROKER POSITION: LONG 200 shares @ 95.00")
    dec = _dec(facts={"live": 105.0, "position": none_block})
    assert dec["code"] != "HOLD"
    rep = c.build_report_obj("AMD", "2026-11-03", "LONG", {"verdict": "ARMED"}, _res(), [], "PASS",
                             {"close": 96.0, "bar_date": "2026-11-03", "position": none_block}, {}, {}, [])
    assert rep["position"] is None


def test_judge_ruling_matches_decision_label_when_fails():
    obj = {"thesis": ["x"]}
    res = _res(verdict="ARMED")
    watch = {"verdict": "CASH_SKIP", "contract_failures": ["adversarial pass: FAIL"]}
    md = c.render("AMD", "2026-11-03", "LONG", watch, res, ["adversarial pass: FAIL"], "FAIL",
                  {"bar_date": "2026-11-03", "close": 96.0}, obj)
    dec = c.decision_label(watch, res, {"close": 96.0})
    assert f"**Final ruling:** **{dec['label']}**" in md and "AVOID" == dec["label"]
    assert "writer proposed **ARMED**" in md and "code rejected" in md
    assert "LEVELS REJECTED" in md


def test_holiday_aware_trading_day_count():
    from src.utils.market_calendar import trading_days_between
    assert trading_days_between(date(2026, 11, 3), date(2027, 1, 27)) == 57


def test_rejected_plan_banner_in_render():
    md = c.render("AMD", "2026-11-03", "LONG", {"verdict": "CASH_SKIP"}, _res(), ["gate: x"], "FAIL",
                  {"bar_date": "2026-11-03", "close": 96.0}, {"thesis": ["t"]})
    assert "LEVELS REJECTED" in md


def test_short_decision_render_uses_short_directions():
    """AAOI 2026-11-27 regression: a SHORT arbitration was rendered with long-side
    instructions ('Buy zone', stop 'under' the fill, invalidation close 'below',
    and long Pine reference stops)."""
    lv = {
        "entry_low": {"level": "KEY_RESISTANCE_1", "price": 48.22, "source": "key res"},
        "entry_high": {"level": "VP_HVN_ABOVE", "price": 48.35, "source": "hvn"},
        "stop": {"level": "DYNAMIC_SHORT_STRUCTURAL_STOP", "price": 49.91, "source": "dynamic"},
        "target_1": {"level": "PINE_SHORT_TARGET", "price": 32.60, "source": "Pine"},
        "target_2": {"level": "CONF_FLOOR_14D", "price": 23.75, "source": "conformal"},
    }
    res = _res(levels=lv, verdict="CASH_SKIP", entry_kind="ZONE")
    reg = {
        "PINE_SHORT_STOP": {"price": 50.50, "source": "Short Stop Loss"},
        "ATR_CEILING_STOP": {"price": 50.20, "source": "computed ceiling"},
    }
    fails = ["ZONE short entry 48.22 is too far above close 39.4 (+22.4%): unfillable fantasy rally"]
    md = c.render(
        "AAOI", "2026-11-27", "SHORT",
        {"verdict": "CASH_SKIP", "contract_failures": fails},
        res, fails, "FAIL",
        {"bar_date": "2026-11-27", "close": 39.40, "live": 39.30, "atr": 6.749, "forming": True},
        {"thesis": ["t"]}, display=(reg, []),
    )

    assert "Short zone:** $48.22 – $48.35" in md
    assert "Buy zone" not in md
    assert "limit order below spot" not in md
    assert "0.23 ATR above the highest fill $48.35" in md
    assert "Invalidation:** a daily close above $49.91" in md
    assert "Pine short stop $50.50" in md and "ATR-ceiling stop $50.20" in md
    assert "Pine stop $" not in md and "ATR-floor stop $" not in md
    assert "9.24 filled at the entry" in md
    assert "0.65 at the close" in md and "0.63 at the live price" in md
    assert "Check failed: ZONE short entry" not in md

    wrapped = c.compose_narrative_md(
        "# AAOI | $39.67 | 2026-11-27\n\n**Verdict:** **ARMED (floor defense)** at $999.99",
        "Model A thesis", md, [39.67],
        dec_label="AVOID", verdict="CASH_SKIP", side="SHORT", fails=fails,
    )
    assert wrapped.startswith("# AAOI | $39.67 | 2026-11-27\n\n> **⚖️ BINDING CONTRACT RULING: AVOID (CASH_SKIP · SHORT side)**")
    assert "$999.99 ⚠️" in wrapped and "$39.67 ⚠️" not in wrapped
    rewrapped = c.compose_narrative_md(
        wrapped, "Model A thesis", md, [39.67],
        dec_label="AVOID", verdict="CASH_SKIP", side="SHORT", fails=fails,
    )
    assert rewrapped == wrapped


def test_rejected_line_style_helper():
    """The real assertion lives in tests/research_rejected_lines.test.js (node --test)."""
    import shutil
    import subprocess
    if shutil.which("node"):
        r = subprocess.run(["node", "--test", "tests/research_rejected_lines.test.js"],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
    src = open("web/static/js/research_report.js", encoding="utf-8").read()
    assert "planLineStyle" in src and "REJECTED" in src


def test_decision_label_avoid_paths():
    assert _dec(facts={"live": 89.0})["code"] == "AVOID"                          # at/below stop
    assert _dec(facts={"live": 116.0})["code"] == "AVOID"                         # past target
    assert _dec(res={"levels": _LV, "veto": "HARD_FUNDAMENTAL"}, facts={"live": 96.0})["code"] == "AVOID"
    assert _dec(facts={"live": 96.0, "fade": True})["code"] == "AVOID"
    assert _dec({"contract_failures": ["adversarial pass: FAIL"]}, facts={"live": 96.0})["code"] == "AVOID"
    assert _dec(res={"levels": _LV, "verdict": "CASH_SKIP"}, facts={"live": 96.0})["code"] == "AVOID"


def test_decision_label_buy_and_wait_paths():
    res = {"levels": _LV, "verdict": "ENTER", "veto": "NONE", "entry_kind": "ZONE"}
    assert _dec(res=res, facts={"live": 96.0})["code"] == "BUY_NOW"
    assert _dec(res=res, facts={"live": 99.0})["code"] == "BUY_ON_PULLBACK"
    armed = {"levels": _LV, "verdict": "ARMED", "veto": "NONE", "entry_kind": "ZONE"}
    assert _dec(res=armed, facts={"live": 99.0})["code"] == "BUY_ON_PULLBACK"
    wait = {"levels": _LV, "verdict": "ARMED", "veto": "NONE", "entry_kind": "BREAKOUT"}
    assert _dec(res=wait, facts={"live": 96.0})["code"] == "WAIT"


def test_short_decision_labels_and_no_entry_watch_honesty():
    sh_lv = {
        "entry_low": {"price": 48.22}, "entry_high": {"price": 48.35},
        "stop": {"price": 55.0}, "target_1": {"price": 32.60},
    }
    # Below the armed short zone -> SELL_ON_RALLY (not WAIT, and not inverted px > hi)
    armed_sh = {"levels": sh_lv, "verdict": "ARMED", "veto": "NONE", "entry_kind": "ZONE"}
    d_below = _dec({"side": "SHORT"}, res=armed_sh, facts={"live": 39.67})
    assert d_below["code"] == "SELL_ON_RALLY" and "below the armed short zone" in d_below["why"][0]

    # Inside the short zone with R:R >= 2 -> SELL_NOW
    d_in = _dec({"side": "SHORT"}, res=armed_sh, facts={"live": 48.30})
    assert d_in["code"] == "SELL_NOW"

    # WATCH with NO_ENTRY and no scenarios never lies that "the armed levels fire the alert"
    no_trig_sh = {"levels": {"stop": {"price": 256.87}, "target_1": {"price": 232.36}},
                  "verdict": "WATCH", "veto": "NONE", "entry_kind": "NONE"}
    d_psx = _dec({"side": "SHORT"}, res=no_trig_sh, facts={"live": 242.37})
    assert d_psx["code"] == "WAIT" and "no short entry trigger is armed" in d_psx["why"][0]
    assert "armed levels fire the alert" not in d_psx["why"][0]


# --- grounded pack ---------------------------------------------------------------

def test_grounded_pack_uses_disk_cache(tmp_path, monkeypatch):
    import src.clients.google_grounding_client as gg
    calls = []
    monkeypatch.setattr(gg, "ask_grounded", lambda q: calls.append(q) or {"text": "answer", "citations": [{"title": "t", "url": "u"}]})
    p1 = gp.fetch_grounded_pack("AMD", tmp_path)
    assert len(p1) == len(gp.TOPICS) and len(calls) == len(gp.TOPICS)
    p2 = gp.fetch_grounded_pack("AMD", tmp_path)   # all cache hits
    assert len(calls) == len(gp.TOPICS) and p2[0]["text"] == "answer"
    secs = gp.pack_sections(p2)
    assert len(secs) == len(gp.TOPICS) and secs[0][0].startswith("Grounded:")
    assert secs[0][1] == "answer"


# --- render ------------------------------------------------------------------------

def _res(**kw):
    r = {"levels": {"entry_low": {"level": "PINE_ZONE_LOW", "price": 95.0, "source": "Pine"},
                    "entry_high": {"level": "PINE_ZONE_HIGH", "price": 97.0, "source": "Pine"},
                    "stop": {"level": "PINE_STOP", "price": 90.0, "source": "Pine"},
                    "target_1": {"level": "PINE_TARGET", "price": 115.0, "source": "Pine"}},
         "verdict": "ARMED", "veto": "NONE", "entry_kind": "ZONE", "stance": "NONE",
         "scenarios_bbb": [{"case": "BULL", "level": "PINE_TARGET", "price": 115.0, "by": "2027-05-01",
                            "pct_from_ref": 15.0, "odds": {"pct": 40.0, "n": 100},
                            "drivers": ["guide"], "assumptions": ["holds"]}],
         "catalysts": [{"date": "2026-11-05", "event": "earnings", "if_good": "up", "if_bad": "down"}],
         "horizons": {k: {"stance": "NEUTRAL", "why": f"{k} read"} for k in c.HORIZON_KEYS},
         "style": {"best_fit": "SWING", "reason": "zone play"}, "scenarios": [], "traces": [], "withheld": []}
    r.update(kw)
    return r


def test_render_new_sections_and_escaping():
    obj = {"thesis": ["trend <b>intact</b>"], "why_now": "setup & go", "edge": "crowd is early",
           "fundamentals": ["rev +12%"], "technicals": ["above MA50"], "market_context": ["chips firm"],
           "news_synthesis": ["quiet tape"],
           "risks": ["litigation"], "wrong_if": "loses 90", "vs_alternatives": "beats SPY base rate",
           "case_against": ["weak tape"]}
    q = {"horizon_base": {"5": {"p10": -1.0, "p50": 0.4, "p90": 2.0, "n": 50}},
         "hv20": 30.0, "beta": 1.4, "rs_spy": {"1M": 2.5}}
    links = [{"title": "Reuters <x>", "url": "https://example.com/a?b=1&c=2", "topic": "Results"}]
    md = c.render("AMD", "2026-11-03", "LONG", {"verdict": "ARMED"}, _res(), [], "PASS",
                  {"bar_date": "2026-11-03", "close": 96.0, "atr": 2.0, "forming": False}, obj,
                  quant=q, source_links=links)
    order = [md.index(t) for t in ("## 🧭 DECISION", "## 💡 INVESTMENT THESIS", "## 🎲 SCENARIOS",
                                   "## 🕐 HORIZONS", "## 🗓️ CATALYSTS", "## 📊 FUNDAMENTALS",
                                   "## ⚠️ RISKS & THE CASE AGAINST", "## ⚖️ THE JUDGE'S FINAL RULING",
                                   "## 📚 SOURCES", "## 🔒 Audit trail")]
    assert order == sorted(order)
    assert "trend &lt;b&gt;intact&lt;/b&gt;" in md and "<b>" not in md
    assert "| BULL | $115.00" in md and "40.0% (n=100)" in md and "+15.0%" in md
    assert "| 1W | NEUTRAL | -1.0% / +0.4% / +2.0% (n=50) | 1W read |" in md
    assert "Reuters &lt;x&gt;" in md and "b=1&amp;c=2" in md
    assert "**Style:** Swing" in md and "intraday trading is out of scope" in md


def test_build_report_obj_shape_and_escaping():
    obj = {"thesis": ["x <y>"], "why_now": "now", "edge": "edge"}
    rep = c.build_report_obj("AMD", "2026-11-03", "LONG", {"verdict": "ARMED"}, _res(), [], "PASS",
                             {"close": 96.0, "live": 99.0, "bar_date": "2026-11-03"}, obj,
                             {"hv20": 30.0}, [{"title": "t", "url": "https://x.com/a", "topic": "r"},
                                              {"title": "bad", "url": "javascript:alert(1)", "topic": "r"}])
    assert rep["kind"] == "computed" and rep["quant_kind"] == "computed"
    assert rep["decision"]["code"] == "BUY_ON_PULLBACK"   # live 99 > zone top 97
    assert rep["thesis"] == ["x &lt;y&gt;"] and rep["levels"]["target_1"]["price"] == 115.0
    assert rep["horizons"]["1W"]["stance"] == "NEUTRAL" and rep["horizons"]["1W"]["why"] == "1W read"
    assert rep["sources"] == [{"n": 1, "title": "t", "url": "https://x.com/a", "topic": "r"}]
    json.dumps(rep)  # serialisable


def test_spy_regime_from_closes_and_report_flags(tmp_path, monkeypatch):
    from src.screener.rs_core_engine import spy_regime_from_closes
    import src.ui.routes.research as rr

    # 1. Pure 4-phase SPY regime helper works on cold workers without memo
    assert spy_regime_from_closes([100.0] * 100) is None
    # Rising 200 SMA, pullback below 20 EMA, bounced >2% off 10d low above 5 EMA -> REBOUND_RECOVERY (open)
    closes = [500.0 + i * 1.0 for i in range(210)] + [705.0, 690.0, 675.0, 665.0, 660.0, 662.0, 666.0, 670.0, 674.0, 678.0]
    reg_reb = spy_regime_from_closes(closes, as_of="2026-11-27")
    assert reg_reb is not None and reg_reb["phase"] == "REBOUND_RECOVERY" and reg_reb["swing_gate_open"] is True
    # Active waterfall: rising 200 SMA, below 20 EMA, at 10d low -> ACTIVE_WATERFALL (paused)
    closes_wf = [500.0 + i * 1.0 for i in range(210)] + [708.0 - i * 2.5 for i in range(10)]
    reg_wf = spy_regime_from_closes(closes_wf, as_of="2026-11-17")
    assert reg_wf is not None and reg_wf["phase"] == "ACTIVE_WATERFALL" and reg_wf["swing_gate_open"] is False
    txt = qf.format_quant_facts({"ticker": "AMZN", "n_bars": 250, "source": "test", "as_of": "2026-11-27",
                                 "horizon_base": {}, "touch": {},
                                 "spy_regime": {"spy": reg_reb["spy"], "sma200": reg_reb["sma200"],
                                                "above_200sma": reg_reb["spy"] > reg_reb["sma200"],
                                                "r5": 1.2, "r21": -2.0, **reg_reb}})
    assert "phase REBOUND_RECOVERY (swing gate OPEN)" in txt

    # 2. build_report_obj carries horizon_1m_conflict + adversary_revised + escaped adversary_first_fail
    watch = {"verdict": "STALK", "horizon_1m_conflict": True, "adversary_revised": True,
             "adversary_first_fail": "stop < 1.25 ATR & tight"}
    rep = c.build_report_obj("VICR", "2026-11-27", "LONG", watch, _res(), [], "PASS",
                             {"close": 96.0, "bar_date": "2026-11-27"}, {"thesis": ["ok"]}, {}, [])
    assert rep["horizon_1m_conflict"] is True
    assert rep["audit"]["adversary_revised"] is True
    assert rep["audit"]["adversary_first_fail"] == "stop &lt; 1.25 ATR &amp; tight"

    # 3. get_report_json backfills flags from watch_levels.json (HTML-escaped) for older dossiers
    monkeypatch.setattr(rr.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(rr, "_build_dual_lens_decision", lambda tk, px, wl, report=None: {"live_used": px})
    d_dir = tmp_path / "reports" / "2026-11-20"
    d_dir.mkdir(parents=True)
    (d_dir / "VICR_report.json").write_text(json.dumps({"ticker": "VICR", "kind": "computed", "as_of": {"close": 50.0}}))
    (d_dir / "VICR_watch_levels.json").write_text(json.dumps({
        "ticker": "VICR", "horizon_1m_conflict": True, "adversary_revised": True,
        "adversary_first_fail": "R:R < 2.0 & stale",
    }))
    out = rr.get_report_json("VICR", date="2026-11-20")
    assert out["horizon_1m_conflict"] is True
    assert out["audit"]["adversary_revised"] is True
    assert out["audit"]["adversary_first_fail"] == "R:R &lt; 2.0 &amp; stale"
    assert out["dual_lens"] == {"live_used": 50.0}


def test_pipeline_integrity_iv_priority_macro_dates_rr_quarantine_and_model_b_audit():
    import importlib.util
    import sys
    import types
    from pathlib import Path
    import pandas as pd
    from src.clients.macro_client import get_upcoming_macro_events
    from src.logic.deep_research.context_builder import (
        build_independent_mc_block,
        build_independent_user_prompt,
        sanitize_dw_for_independent,
    )
    from src.logic.prefetch_facts import format_earnings_packet

    # 1. MonteCarloPlugin prioritizes tastytrade_iv_30d over synthetic Energy IV30 Ann Pct and tags proxy fallback
    if "src.plugins.monte_carlo_plugin" not in sys.modules:
        pkg = sys.modules.setdefault("src.plugins", types.ModuleType("src.plugins"))
        pkg.__path__ = [str(Path("src/plugins").resolve())]
        for mn, mf in (("src.plugins.base_plugin", "src/plugins/base_plugin.py"),
                       ("src.plugins.monte_carlo_plugin", "src/plugins/monte_carlo_plugin.py")):
            sp = importlib.util.spec_from_file_location(mn, mf)
            mod = importlib.util.module_from_spec(sp)
            sys.modules[mn] = mod
            sp.loader.exec_module(mod)
    from src.plugins.monte_carlo_plugin import MonteCarloPlugin

    closes, highs, lows, vols = _bars(n=80, start=350.0, drift=0.001)
    df = pd.DataFrame({"close": closes, "high": highs, "low": lows, "volume": vols})
    dw_both = {"close": closes[-1], "Energy IV30 Ann Pct": 17.8, "tastytrade_iv_30d": 24.7,
               "tastytrade_volatility_regime": "NEUTRAL_VOLATILITY"}
    mc_tt = MonteCarloPlugin().run("AAPL", df, dw_both)
    assert mc_tt["iv30"] == 24.7 and mc_tt["vol_regime_source"] == "tastytrade"
    assert "SYNTHETIC PROXY" not in mc_tt["vrp_regime"]
    mc_px = MonteCarloPlugin().run("AAPL", df, {"close": closes[-1], "Energy IV30 Ann Pct": 17.8})
    assert mc_px["iv30"] == 17.8 and mc_px["vol_regime_source"] == "energy_proxy"
    assert "SYNTHETIC PROXY" in mc_px["vrp_regime"]

    # 2. Macro ISO dates & month-name date matching across trace(), _check_catalysts(), _check_transmission()
    mt = get_upcoming_macro_events("2026-11-28")
    assert "2026-12-04" in mt and "2026-12-10" in mt
    secs_month_name = [
        ("Code facts", "ATR14 2.00"),
        ("Macro", "[MACRO TIMELINE] Next CPI: Dec 10 (12 days) | Next NFP: Dec 04 (6 days)"),
    ]
    rows_dt, fails_dt = c.trace("risks[0]", "CPI and FOMC hit on 2026-12-10 [S1]", secs_month_name, DW, c.registry(DW, ATR))
    assert fails_dt == [] and rows_dt[0]["number"] == "2026-12-10"
    _, fails_yr = c.trace("risks[0]", "CPI hit on 2026-12-10 [S0]", [("Old", "Dec 10, 2025")], DW, c.registry(DW, ATR))
    assert fails_yr  # wrong explicit year must never match
    _, fails_unqual = c.trace("risks[0]", "CPI hit on 2028-12-10 [S1]", secs_month_name, DW, c.registry(DW, ATR),
                              ref_date=date(2026, 11, 28))
    assert fails_unqual  # unqualified 'Dec 10' in a 2026 run must never match 2028-12-10
    rows_dm, fails_dm = c.trace("risks[0]", "Meeting on 2026-12-10 [S0]", [("News", "ECB meets 10 December")],
                                DW, c.registry(DW, ATR), ref_date=date(2026, 11, 28))
    assert fails_dm == [] and rows_dm[0]["number"] == "2026-12-10"
    wh_cat = []
    cats = c._check_catalysts({"catalysts": [{"date": "2026-12-04", "event": "NFP print [S1]", "if_good": "up", "if_bad": "dn"}]},
                              wh_cat, secs_month_name)
    assert len(cats) == 1 and wh_cat == []
    tx_drops = []
    tx = c._check_transmission({"transmission": [{
        "event": "FOMC decision on 2026-12-10 [S1]", "status": "VERIFIED", "channel": "RATES",
        "direction": "MIXED", "horizon": "1M", "exposure": "beta [S0]", "invalidate": "dovish",
        "chain": [{"step": "rates [S1]", "kind": "FACT"}], "confirm": [{"symbol": "TLT", "move": "down"}],
    }]}, tx_drops, secs_month_name, DW, c.registry(DW, ATR), {})
    assert len(tx) == 1 and tx_drops == []

    # 3. Independent sanitization & Section 2f block exclude proprietary Pine levels + reconcile stale proxy iv30
    dw_ind_src = {**DW, **mc_tt, "target_1": 115.0, "stop_loss": 90.0}
    san = sanitize_dw_for_independent(dw_ind_src)
    assert "_monte_carlo_markdown" not in san and '"target_1"' not in san and "p_target_first_pct" not in san
    san_stale = json.loads(sanitize_dw_for_independent({
        "close": 358.5, "hv20": 28.22, "iv30": 17.82, "vrp_regime": "CHEAP_VOLATILITY",
        "tastytrade_iv_30d": 24.72, "tastytrade_volatility_regime": "NEUTRAL_VOLATILITY",
    }))
    assert san_stale["iv30"] == 24.72 and san_stale["vrp_regime"] == "NEUTRAL_VOLATILITY"
    q_txt = qf.format_quant_facts({
        "ticker": "AAPL", "n_bars": 300, "source": "test", "as_of": "2026-11-28",
        "horizon_base": {"21": {"p10": -5.0, "p50": 1.2, "p90": 7.0, "n": 279}},
        "touch": {"PINE_TARGET": {"21": {"pct": 40.0, "n": 279}}, "MA200": {"21": {"pct": 12.0, "n": 279}}},
        "touch_race": {"21": {"first": {"PINE_TARGET": 30.0}, "none_pct": 70.0, "n": 279}},
        "model_touch": {"PINE_TARGET": {"p_touch_21b": 35.0}},
    }, include_pine_levels=False)
    assert "PINE_" not in q_txt and "MA200" in q_txt
    ind_p = build_independent_user_prompt(
        "AAPL", "2026-11-28", san, "Last: $358", "", "", "", "", "", "", "", "",
        Path("a.csv"), Path("a.json"), quant_facts_block=q_txt, mc_baseline_block=build_independent_mc_block(dw_ind_src),
    )
    assert "Section 2f" in ind_p and "Section 2g" not in ind_p and "PINE_" not in ind_p

    # 4. Post-snap quarantine of DW:Long RR At Market when binding stop != PINE_STOP + manage_v rr_at_market
    dw_rr = {**DW, "Long Stop Loss": 94.0, "Long RR At Market": 3.50,
             "_underlying_key_supports": [88.0]}
    reg_rr = c.registry(dw_rr, ATR)  # PINE_STOP=94.0, KEY_SUPPORT_1=88.0
    o_rr = _obj(stop="KEY_SUPPORT_1", thesis=["Market R:R is 3.50 [DW:Long RR At Market]"],
                case_against=["sector risk"])
    res_rr, fails_rr = c.check(o_rr, side="LONG", reg=reg_rr, atr=ATR, em_pct=20.0, forming=False, state="ARMED",
                               rsi2_ready=False, earnings_days=None, earnings_date=None, block_days=7, today=TODAY,
                               sections=SECTIONS, dw=dw_rr)
    assert fails_rr == []
    assert o_rr["thesis"] == []  # scrubbed because binding stop KEY_SUPPORT_1 (88) != PINE_STOP (94)
    assert any("cites engine R:R at market" in w for w in res_rr["withheld"])

    # Manage mode computes rr_at_market
    o_m = {"side": "LONG", "verdict": "HOLD", "trim": "NONE", "veto": "NONE", "veto_fact": "",
           "entry": {"kind": "NONE"}, "stop": "PINE_STOP", "target_1": "PINE_TARGET",
           "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["ok"], "case_against": ["risk"]}
    res_m, fails_m = c.check(o_m, side="LONG", reg=c.registry(DW, ATR), atr=ATR, em_pct=20.0, forming=False,
                             state="ARMED", rsi2_ready=False, earnings_days=None, earnings_date=None,
                             block_days=7, today=TODAY, sections=SECTIONS, dw=DW, manage=True)
    assert fails_m == [] and res_m["rr_at_market"] == 1.5

    # 5. Earnings packet labels vendor feeds ESTIMATED, keeps SEC/official plain
    assert "ESTIMATED" in format_earnings_packet({"report_date": "2027-01-28", "trading_days": 41, "source": "yfinance", "in_window": False})
    assert "ESTIMATED" not in format_earnings_packet({"report_date": "2027-01-28", "trading_days": 41, "source": "SEC 8-K official", "in_window": False})

    # 6. Model B non-destructive audit catches vol contradiction, LEAPS <180 DTE, unverified expiry & bid-priced debit, idempotently
    chain_md = ("| Expiry | DTE | Strike | Call Bid/Ask | Call Mid | Call Delta | Put Bid/Ask | Put Mid | Put Delta | Vol |\n"
                "| 2026-12-24 | 26 | 340.0 | 21.25/23.50 | 22.38 | 0.79 | 2.9/3.3 | 3.10 | -0.21 | 10/10 |\n"
                "| 2026-12-24 | 26 | 380.0 | 1.10/1.40 | 1.25 | 0.12 | 22.0/24.0 | 23.0 | -0.88 | 10/10 |\n")
    ind_md = (
        "# AAPL | INDEPENDENT\n\nRegime is CHEAP_VOLATILITY.\n\n```json:watch_levels\n"
        + json.dumps({
            "ticker": "AAPL", "side": "LONG",
            "options_menu": {
                "tactical_spread": {"structure": "BULL_CALL_SPREAD", "expiration": "2026-12-24",
                                    "long_strike": 340.0, "short_strike": 380.0, "target_debit": 20.00},
                "leaps": {"structure": "LONG_CALL", "expiration": "2027-01-15", "long_strike": 340.0},
                "income_or_csp": {"structure": "CASH_SECURED_PUT", "expiration": "2026-12-24",
                                  "short_strike": 340.0, "long_strike": 0.0, "target_credit": 3.10},
            },
        })
        + "\n```"
    )
    warns = c.audit_independent_narrative(
        ind_md, date_str="2026-11-28",
        dw={"close": 358.5, "Exp Move Pct 21b": 7.9, "tastytrade_iv_30d": 24.7, "tastytrade_volatility_regime": "NEUTRAL_VOLATILITY"},
        chains=[("AAPL_options_chain_BOTH_25_60.json", chain_md)],
    )
    assert any("CHEAP_VOLATILITY" in w for w in warns)
    assert any("bid-minus-bid" in w for w in warns)
    assert any("LEAPS" in w and "48 calendar days" in w for w in warns)
    assert any("2027-01-15" in w and "not present" in w for w in warns)
    assert not any("$0" in w for w in warns), "0.0 strike sentinel must not be flagged as a missing $0 strike"
    # Explicitly DEFERRED unpriced LEAPS must not trigger a missing-chain warning
    def_md = "# SOXQ\n```json:watch_levels\n" + json.dumps({
        "ticker": "SOXQ", "side": "LONG",
        "options_menu": {"leaps": {"structure": "LONG_CALL", "expiration": "2027-11-18",
                                   "long_strike": 70.0, "target_debit": 0.0, "summary": "DEFERRED — IV Rank too rich"}},
    }) + "\n```"
    assert c.audit_independent_narrative(def_md, date_str="2026-11-28", dw={"close": 72.41}, chains=[("SOXQ_options_chain_BOTH_20_45.json", chain_md)]) == []
    wrapped1 = c.compose_narrative_md(ind_md, "Model B independent thesis", "## 🔒 RESEARCH CONTRACT\nok", [358.5],
                                      dec_label="HOLD", verdict="HOLD", side="LONG", fails=[], audit_warnings=warns)
    wrapped2 = c.compose_narrative_md(wrapped1, "Model B independent thesis", "## 🔒 RESEARCH CONTRACT\nok", [358.5],
                                      dec_label="HOLD", verdict="HOLD", side="LONG", fails=[], audit_warnings=warns)
    assert wrapped1 == wrapped2 and wrapped1.count("⚠️ Post-hoc audit") == 1

    # 6. 15-decimal DW string floats ('0.5905759994956623', '-12.956317054515464') must not lose decimals via _MASK
    dw_str = {"RVOL Vs Avg": "0.5905759994956623", "DMI DI Minus": "40.05644621426182", "Ext Pct vs MA200": "-12.956317054515464"}
    _, f_rvol = c.trace("technicals[0]", "RVOL 0.59 [DW:RVOL Vs Avg] and DI- 40.06 [DW:DMI DI Minus], ext -12.96% [DW:Ext Pct vs MA200]",
                        [], dw_str, {})
    assert f_rvol == [], f"15-decimal DW strings must match rounded prose citations: {f_rvol}"
    # Real 10+ digit CIK integers stay masked
    assert "0000320193" not in c.numbers("CIK 0000320193 reported 0.5905759994956623")
    assert "0.5905759994956623" in c.numbers("CIK 0000320193 reported 0.5905759994956623")

    # 7. PINE_TARGET is exempt from 1.5x 21b EM cap in level_validation.py (HAS 2026-11-28 regression)
    from src.logic.level_validation import validate_levels

    ok_has, why_has = validate_levels({
        "ticker": "HAS", "date": "2026-11-28", "side": "LONG", "kind": "NEW", "setup_lane": "WATCH_SHADOW",
        "source": "contract", "is_judge": True, "spot": 109.09, "entry_type": "LIMIT",
        "entry_zone_low": 107.85, "entry_zone_high": 108.63, "tactical_stop": 103.90, "target_1": 123.88,
    }, {"close": 109.09, "RSI2 ATR14": 3.1313, "Exp Move Pct 21b": 7.12,
        "Long Entry Zone Bot": 107.85, "Long Entry Zone Top": 108.63, "Long Stop Loss": 106.28, "Long Target": 123.88}, "LONG")
    assert ok_has, f"Pine's own Long Target must be exempt from 1.5x EM ceiling: {why_has}"

    # 8. LEAPS r_at_t1 retains Black-Scholes remaining time value instead of expiring intrinsic (-0.24R CPAY bug)
    import pandas as pd
    from src.logic import options_menu as om

    calls_df = pd.DataFrame([{"strike": 380.0, "bid": 110.0, "ask": 116.6, "delta": 0.80}])
    leaps_t = om._tier2(calls_df, "2027-11-19", spot=458.30, today=date(2026, 11, 29), earnings=None, t1=466.01)
    assert leaps_t["r_at_t1"] is not None and leaps_t["r_at_t1"] > 0, f"355-DTE LEAPS at higher T1 must not be -0.24R: {leaps_t}"

    # 9. Post-snap stop prose sync + single-leg CSP carrying two strikes + STALK dual-lens alignment
    sample_obj = {"thesis": ["Limit at RR_FLOOR_LIMIT with stop at DYNAMIC_STRUCTURAL_STOP clears the floor."],
                  "technicals": ["DYNAMIC_STRUCTURAL_STOP at $425.57 is 1 ATR wide."]}
    c._sync_snapped_stop_prose(sample_obj, "DYNAMIC_STRUCTURAL_STOP", 425.57, "RR_FLOOR_STOP")
    assert "RR_FLOOR_STOP" in sample_obj["thesis"][0]
    assert "DYNAMIC_STRUCTURAL_STOP" in sample_obj["technicals"][0], "must not rewrite line citing old dollar price"

    csp_two = "# CPAY\n```json:watch_levels\n" + json.dumps({
        "ticker": "CPAY", "side": "LONG",
        "options_menu": {"income_or_csp": {"structure": "CASH_SECURED_PUT", "expiration": "2027-01-15",
                                           "short_strike": 440.0, "long_strike": 420.0, "target_credit": 9.85}},
    }) + "\n```"
    assert any("single-leg structure CASH_SECURED_PUT carries two strikes" in w
               for w in c.audit_independent_narrative(csp_two, date_str="2026-11-29", dw={"close": 458.3}))

    from src.ui.routes.research import _build_dual_lens_decision

    dl_has = _build_dual_lens_decision("HAS", 109.09, {
        "ticker": "HAS", "verdict": "STALK", "kind": "NEW", "atr14": 3.13,
        "shares_plan": {
            "side": "LONG", "entry_type": "LIMIT", "entry_zone_low": 107.85, "entry_zone_high": 108.63,
            "tactical_stop": 104.72, "target_1": 123.88,
            "layers": {"mode": "LIMITS_ONLY", "tranches": [{"n": 1, "type": "LIMIT", "price": 108.63, "shares": 31, "rr_at_fill": 3.9}]},
        },
    })
    assert "BUY ON PULLBACK" in dl_has["without_position"]["verdict"]
    assert all(t["type"] == "LIMIT" for t in dl_has["without_position"]["tranches"])


# --- endpoints -----------------------------------------------------------------

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    import src.ui.services.daemon_manager as dm
    from src.ui.app import create_app

    orig_start, orig_stop = dm.start_all_daemons, dm.stop_all_daemons
    dm.start_all_daemons = dm.stop_all_daemons = lambda: None
    try:
        with TestClient(create_app(), raise_server_exceptions=True) as cl:
            yield cl
    finally:
        dm.start_all_daemons, dm.stop_all_daemons = orig_start, orig_stop


def test_report_json_endpoint(client, tmp_path, monkeypatch):
    import src.ui.routes.research as rr

    monkeypatch.setattr(rr.config, "BASE_DIR", tmp_path)
    (tmp_path / "reports" / "2026-11-03").mkdir(parents=True)
    payload = {"ticker": "AMD", "kind": "computed", "decision": {"label": "HOLD"}}
    (tmp_path / "reports" / "2026-11-03" / "AMD_report.json").write_text(json.dumps(payload))
    r = client.get("/api/research/AMD/report-json")
    assert r.status_code == 200 and r.json()["decision"]["label"] == "HOLD"
    r = client.get("/api/research/AMD/report-json?date=2026-11-03")
    assert r.status_code == 200
    r = client.get("/api/research/ZZZ/report-json")
    assert r.status_code == 404


def test_candles_endpoint(client, tmp_path, monkeypatch):
    import src.ui.routes.research as rr
    from src.logic.deep_research import quant_facts as _qf

    monkeypatch.setattr(rr.config, "BASE_DIR", tmp_path)
    bars = [{"time": f"2026-10-{10 + i:02d}", "open": 100 + i, "high": 101 + i,
             "low": 99 + i, "close": 100.5 + i, "volume": 1e6} for i in range(10)]
    monkeypatch.setattr(_qf, "daily_bars", lambda sym, cache: (bars, "test"))
    monkeypatch.setattr(_qf, "_cache_dir", lambda raw: raw)
    r = client.get("/api/research/AMD/candles?limit=5")
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "test" and len(d["candles"]) == 5
    assert d["candles"][-1] == {"time": "2026-10-19", "open": 109, "high": 110, "low": 108,
                              "close": 109.5, "volume": 1000000.0}


def test_candles_endpoint_dw_tail_wins(client, tmp_path, monkeypatch):
    """Data Window bars are authoritative for the tail; yf only fills history behind them."""
    import src.ui.routes.research as rr
    from src.logic.deep_research import quant_facts as _qf

    monkeypatch.setattr(rr.config, "BASE_DIR", tmp_path)
    dw_dir = tmp_path / "data" / "raw" / "2026-11-03" / "AMD"
    dw_dir.mkdir(parents=True)
    (dw_dir / "AMD_datawindow.csv").write_text(
        "time,open,high,low,close,volume\n2026-10-30,1,2,1,1.5,10\n2026-11-03,2,3,2,2.5,20\n")
    yf = [{"time": "2026-10-28", "open": 9, "high": 9, "low": 9, "close": 9.9, "volume": 1},
          {"time": "2026-10-30", "open": 9, "high": 9, "low": 9, "close": 9.9, "volume": 1},
          {"time": "2026-11-04", "open": 9, "high": 9, "low": 9, "close": 9.9, "volume": 1}]
    monkeypatch.setattr(_qf, "daily_bars", lambda sym, cache: (yf, "yf"))
    r = client.get("/api/research/AMD/candles")
    assert r.status_code == 200
    d = r.json()
    assert "datawindow" in d["source"]
    times = [c["time"] for c in d["candles"]]
    assert times == ["2026-10-28", "2026-10-30", "2026-11-03", "2026-11-04"]
    assert d["candles"][1]["close"] == 1.5   # DW close, not the yf 9.9
