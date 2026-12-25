from datetime import date, datetime

from src.logic.deep_research import deterministic as c

DW = {"close": 100.0, "Long Entry Zone Bot": 95.0, "Long Entry Zone Top": 97.0, "Long Stop Loss": 90.0,
      "Long Target": 115.0, "MA 50 Mid": 92.0, "VP VAH": 120.0, "bar_date": "2026-11-02"}
ATR = 2.0
TODAY = date(2026, 11, 2)


def _obj(**kw):
    o = {"side": "LONG", "verdict": "ARMED", "veto": "NONE", "veto_fact": "",
         "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
         "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "VP_VAH", "scenarios": [],
         "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["trend intact above MA200"],
         "case_against": ["sector distribution"]}
    o.update(kw)
    return o


SECTIONS = [("Code facts", "ATR14 2.00\nNext earnings 2026-11-05"), ("Fundamentals", "Q3 revenue $1,234.5M, up 12.4% year over year")]


def _check(obj, **kw):
    args = dict(side="LONG", reg=c.registry(DW, ATR), atr=ATR, em_pct=10.0, forming=False, state="ARMED",
                rsi2_ready=False, earnings_days=None, earnings_date=None, block_days=7, today=TODAY,
                sections=SECTIONS, dw=DW)
    args.update(kw)
    return c.check(obj, **args)


def test_numbers_skip_dates_and_identifiers():
    assert c.numbers("held MA200 into the 8-K on 2026-11-05; Q3 guide intact") == []
    assert c.numbers("stop at 60.99, a 4x move, $1,234.5M, S&P 500") == ["60.99", "4", "1234.5", "500"]


def test_trace_requires_matching_citation():
    reg = c.registry(DW, ATR)
    rows, fails = c.trace("t", "revenue $1,234.5M [S1] grew 12% [S1], stop 90.00 [L:PINE_STOP], VAH 120 [DW:VP VAH]",
                          SECTIONS, DW, reg)
    assert fails == [] and [r["number"] for r in rows] == ["1234.5", "12", "90.00", "120"]
    assert rows[0]["source"] == "Fundamentals"
    assert c.trace("t", "reports 2026-11-05 [S0]", SECTIONS, DW, reg) == ([{"field": "t", "number": "2026-11-05", "cite": "S0", "fell_back": False, "source": "Code facts"}], [])
    rows, fails = c.trace("t", "grew 12 [S0], reports 2026-11-05", SECTIONS, DW, reg)
    assert fails == [] and [r["cite"] for r in rows] == ["S1", "S0"]
    assert any("not in cited S0" in f for f in c.trace("t", "grew 12.4% [S0], reports 2026-11-05", SECTIONS, DW, reg)[1])
    for text in ("grew 15% [S1]", "grew 15%", "grew 15% [S9]", "close 101 [L:CLOSE]", "reports 2026-11-06 [S0]"):
        fails = c.trace("t", text, SECTIONS, DW, reg)[1]
        assert any("appears in no source" in f or "not in cited" in f for f in fails), text


def test_registry_spans_non_pine_research():
    dw = {**DW, "options_put_wall": 94.0, "conformal_90_floor_21d": 88.2, "_underlying_key_supports": [93.1, 91.0],
          "_htf_levels": {"Weekly 20 EMA": 96.4}, "unfilled_gaps": ["Gap Up [$91.55 – $92.28]"]}
    bars = [{"high": 100 + i % 3, "low": 95 - i % 4, "close": 98} for i in range(60)]
    reg = c.registry(dw, ATR, bars)
    assert reg["OPT_PUT_WALL"]["source"] == "options_put_wall" and reg["CONF_FLOOR_21D"]["price"] == 88.2
    assert reg["KEY_SUPPORT_2"]["price"] == 91.0 and reg["HTF_WEEKLY_20_EMA"]["price"] == 96.4
    assert (reg["GAP_UP_1_LOW"]["price"], reg["GAP_UP_1_HIGH"]["price"]) == (91.55, 92.28)
    assert reg["SWING_LOW_20"]["price"] == 92.0 and reg["PREV_HIGH"]["price"] == 100 + 58 % 3
    assert c.atr_from_bars(bars) > 0


def test_registry_drops_invalid_pine_and_stale_rsi2_levels():
    reg = c.registry({**DW, "Long Entry Zone Bot": 85.0, "Long Entry Zone Top": 88.0, "RSI2 Fixed Stop": 80.0,
                      "RSI2 Events Pack": 2 * 1024}, ATR)
    assert "PINE_ZONE_LOW" not in reg and "RSI2_STOP" not in reg and reg["PINE_STOP"]["price"] == 90.0
    reg = c.registry({**DW, "Long Target": 99.0}, ATR)
    assert "PINE_TARGET" not in reg and "PINE_STOP" not in reg


def test_registry_effective_stop_and_floor_limit():
    reg = c.registry(DW, ATR)
    assert reg["ATR_FLOOR_STOP"]["price"] == 90.0 and reg["ATR_FLOOR_STOP"]["source"].startswith("PINE_STOP")
    assert reg["RR_FLOOR_LIMIT"]["price"] == round((115 + 2 * 90) / 3, 2)
    from src.tracking.trade_rules import STOP_ATR_MIN
    tight = c.registry({**DW, "Long Stop Loss": 94.5}, ATR)
    assert tight["ATR_FLOOR_STOP"]["price"] == round(95.0 - STOP_ATR_MIN * ATR, 2)


def test_valid_armed_plan_resolves_with_provenance():
    res, fails = _check(_obj())
    assert fails == []
    assert res["levels"]["stop"] == {"level": "PINE_STOP", "price": 90.0, "source": "Long Stop Loss"}
    assert res["rr_at_entry"] == round(18 / 7, 2)


def test_numeric_level_is_banned():
    _, fails = _check(_obj(stop=90.0))
    assert any("numeric level is banned" in f for f in fails)
    _, fails = _check(_obj(stop="88.5"))
    assert any("numeric level is banned" in f for f in fails)


def test_inverted_geometry_fails():
    _, fails = _check(_obj(target_1="MA50"))
    assert any("inverted geometry" in f for f in fails)


def test_tight_stop_fails_not_repaired():
    dw = {**DW, "Long Stop Loss": 94.5}
    _, fails = _check(_obj(), reg=c.registry(dw, ATR))
    assert any("tighter than" in f for f in fails)


def test_enter_on_forming_bar_and_wrong_state_fail():
    # close inside the zone: no drift rescue — forming-bar and wrong-state ENTERs still fail
    dw = {**DW, "close": 96.0}
    _, fails = _check(_obj(verdict="ENTER"), reg=c.registry(dw, ATR), dw=dw, forming=True)
    assert any("forming" in f for f in fails) and any("Pine state is ARMED" in f for f in fails)


def test_enter_above_zone_downgrades_to_armed():
    # close 100 drifted above the 95-97 zone: the plan demotes to a resting ARMED limit
    # instead of dying as CASH_SKIP (the approved rescue for mid-research price drift).
    res, fails = _check(_obj(verdict="ENTER"), forming=True)
    assert res["verdict"] == "ARMED"
    assert not any("Pine state" in f or "outside the entry" in f or "forming" in f for f in fails)
    assert any("downgraded to ARMED" in w for w in res["withheld"])


def _xe_lane(**kw):
    xe = {"verdict": "ARMED", "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
          "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "VP_VAH",
          "read": "absent the print the repair thesis holds above MA200"}
    xe.update(kw)
    return xe


def test_earnings_inside_block_requires_event_risk_and_stance():
    _, fails = _check(_obj(), earnings_days=3)
    assert any("block 7" in f for f in fails) and any("earnings_stance NONE" in f for f in fails)
    _, fails = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                           earnings_stance="EXIT_BEFORE", ex_earnings=_xe_lane()), earnings_days=3)
    assert fails == []


def test_ex_earnings_lane_resolves_levels_and_rr():
    res, fails = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                             earnings_stance="EXIT_BEFORE", ex_earnings=_xe_lane()), earnings_days=3)
    assert fails == []
    xe = res["ex_earnings"]
    assert xe["verdict"] == "ARMED"
    assert xe["levels"]["entry_low"]["price"] == 95.0 and xe["levels"]["stop"]["price"] == 90.0
    assert xe["levels"]["target_1"]["price"] == 115.0
    assert xe["rr_at_entry"] == round(18 / 7, 2)


def test_ex_earnings_lane_missing_inside_block_is_a_fail_but_not_outside():
    _, fails = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                           earnings_stance="EXIT_BEFORE"), earnings_days=3)
    assert any(f.startswith("ex_earnings: missing") for f in fails)
    res, fails = _check(_obj(), earnings_days=10)
    assert not any(f.startswith("ex_earnings") for f in fails) and "ex_earnings" not in res


def _xe_check(lane, **kw):
    return _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                       earnings_stance="EXIT_BEFORE", ex_earnings=lane), **{"earnings_days": 3, **kw})


def test_ex_earnings_lane_dropped_outside_window_and_over_hard_fundamental():
    res, fails = _check(_obj(ex_earnings=_xe_lane()), earnings_days=10)
    assert "ex_earnings" not in res and any(w.startswith("ex_earnings: dropped") for w in res["withheld"])
    res, fails = _check(_obj(verdict="CASH_SKIP", veto="HARD_FUNDAMENTAL", veto_fact="guidance cut 2026-11-01 [S0]",
                             entry={"kind": "NONE"}, stop=None, target_1=None, target_2=None,
                             earnings_stance="EXIT_BEFORE", ex_earnings=_xe_lane()), earnings_days=3)
    assert "ex_earnings" not in res and not any(f.startswith("ex_earnings") for f in fails)


def test_ex_earnings_lane_price_sanity_mirrors_main_plan():
    # R:R below the floor: wide stop
    res, _ = _xe_check(_xe_lane(stop="ATR_FLOOR_STOP", target_1="MA50"))
    assert "ex_earnings" not in res
    # resting ARMED entry at/above close is not resting
    dw = {**DW, "close": 96.0}
    res, _ = _xe_check(_xe_lane(), reg=c.registry(dw, ATR), dw=dw)
    assert "ex_earnings" not in res and any("not below close" in w for w in res["withheld"])
    # ARMED without an entry
    res, _ = _xe_check(_xe_lane(entry={"kind": "NONE"}))
    assert "ex_earnings" not in res and any("without an entry" in w for w in res["withheld"])
    # a clean lane still passes
    res, fails = _xe_check(_xe_lane())
    assert fails == [] and res["ex_earnings"]["rr_at_entry"] == round(18 / 7, 2)


def test_ex_earnings_lane_snaps_slightly_tight_stop_and_reports_unavailable_reason():
    # stop 0.2 inside the noise floor: snaps to the legal ATR_FLOOR_STOP, R:R still clears the floor
    dw = {**DW, "Long Stop Loss": 92.7}
    res, fails = _xe_check(_xe_lane(), reg=c.registry(dw, ATR), dw=dw)
    assert fails == []
    xe = res["ex_earnings"]
    assert xe["levels"]["stop"]["level"] == "ATR_FLOOR_STOP" and xe["levels"]["stop"]["price"] == 92.5
    assert xe["rr_at_entry"] == round(18 / 4.5, 2)
    assert any(w.startswith("ex_earnings: stop snapped PINE_STOP -> ATR_FLOOR_STOP") for w in res["withheld"])
    assert "ex_earnings_unavailable" not in res
    # far too tight (gap > 0.35 ATR): no snap, lane rejected, and the reason is surfaced
    dw2 = {**DW, "Long Stop Loss": 94.5}
    res, _ = _xe_check(_xe_lane(), reg=c.registry(dw2, ATR), dw=dw2)
    assert "ex_earnings" not in res
    assert "no legal ladder stop" in res["ex_earnings_unavailable"]
    # report object carries the reason for the UI
    rep = c.build_report_obj("T", "2026-11-02", "LONG", {"verdict": "WATCH (EVENT RISK)"}, res, [], "", {"close": 100.0}, {}, None, [])
    assert rep["ex_earnings"] is None and "no legal ladder stop" in rep["ex_earnings_unavailable"]
    # missing lane carries its own reason
    res, fails = _xe_check(None)
    assert res["ex_earnings_unavailable"] == "the writer did not produce the lane"


def test_ex_earnings_lane_dynamic_stop_uses_regime_floor_like_main_plan():
    # a close-confirmed DYNAMIC_* stop is judged by the regime floor off the zone midpoint (squeeze 1.75 ATR here:
    # 96 - 3.5 = 92.5), a plain stop by the legacy 1.25 ATR wick floor off the fill (95 - 2.5 = 92.5)
    reg = c.registry(DW, ATR)
    reg["DYNAMIC_STRUCTURAL_STOP"] = {"price": 92.5, "source": "dynamic: test"}
    reg["OPT_PUT_WALL"] = {"price": 93.5, "source": "put wall"}
    res, fails = _xe_check(_xe_lane(stop="DYNAMIC_STRUCTURAL_STOP"), reg=reg)
    assert fails == [] and res["ex_earnings"]["levels"]["stop"]["price"] == 92.5
    res, _ = _xe_check(_xe_lane(stop="OPT_PUT_WALL"), reg=reg)
    assert "ex_earnings" not in res and "noise floor" in res["ex_earnings_unavailable"]


def test_dual_lens_lane2_shows_anchored_levels_instead_of_rerun_placeholder():
    from src.ui.routes.research import _build_dual_lens_decision

    wl = {"side": "LONG", "verdict": "WATCH (EVENT RISK)", "veto": "EVENT_RISK", "spot_price": 193.13, "atr14": 5.0,
          "shares_plan": {"side": "LONG", "entry_type": "NO_ENTRY", "entry_zone_low": 0.0, "entry_zone_high": 0.0,
                          "tactical_stop": 180.0, "target_1": 200.39, "target_2": 212.03}}
    rep = {"veto": "EVENT_RISK", "ex_earnings": {"verdict": "CASH_SKIP", "read": ""}}
    sa = _build_dual_lens_decision("T", 192.81, wl, report=rep)["without_position"]
    assert sa["verdict"] == "NO RESTING ENTRY — EVENT RISK"
    assert "Run fresh Deep Research" not in sa["summary"]
    assert "stop $180.00" in sa["summary"] and "T1 $200.39" in sa["summary"]
    assert sa["stop"] == 180.0 and sa["target_1"] == 200.39
    # nothing anchored at all: the placeholder is still honest
    sa2 = _build_dual_lens_decision("T", 192.81, {"side": "LONG", "verdict": "WATCH"}, report={})["without_position"]
    assert sa2["verdict"] == "STAND ASIDE / AWAIT LEVELS" and "Deep Research" in sa2["summary"]
    # event risk wins over the generic gate-rejection wording when the levels are anchored
    wl_rej = {**wl, "verdict": "AVOID"}
    sa3 = _build_dual_lens_decision("T", 192.81, wl_rej, report=rep)["without_position"]
    assert sa3["verdict"] == "NO RESTING ENTRY — EVENT RISK" and "stop $180.00" in sa3["summary"]


def test_ex_earnings_lane_short_side_snap():
    dw = {"close": 100.0, "Short Entry Zone Bot": 103.0, "Short Entry Zone Top": 105.0, "Short Stop Loss": 107.2,
          "Short Target": 90.0, "bar_date": "2026-11-02"}
    obj = {"side": "SHORT", "verdict": "WATCH (EVENT RISK)", "veto": "EVENT_RISK", "veto_fact": "earnings on 2026-11-05 [S0]",
           "entry": {"kind": "NONE"}, "stop": None, "target_1": None, "target_2": None, "scenarios": [],
           "earnings_stance": "EXIT_BEFORE", "earnings_rationale": "", "thesis": ["t"], "case_against": ["c"],
           "ex_earnings": {"verdict": "ARMED", "entry": {"kind": "ZONE", "low": "PINE_SHORT_ZONE_LOW", "high": "PINE_SHORT_ZONE_HIGH"},
                           "stop": "PINE_SHORT_STOP", "target_1": "PINE_SHORT_TARGET", "target_2": None, "read": "absent the print the fade holds"}}
    res, fails = c.check(obj, side="SHORT", reg=c.registry(dw, ATR), atr=ATR, em_pct=10.0, forming=False, state="NO_TRADE",
                         rsi2_ready=False, earnings_days=3, earnings_date="2026-11-05", block_days=7, today=TODAY,
                         sections=SECTIONS, dw=dw)
    assert fails == []
    xe = res["ex_earnings"]
    assert xe["levels"]["stop"]["level"] == "ATR_CEILING_STOP" and xe["levels"]["stop"]["price"] == 107.5
    assert xe["rr_at_entry"] == round(13 / 4.5, 2)


def test_ex_earnings_lane_bad_content_quarantines_without_hard_fail():
    # inverted geometry: lane drops into withheld, never a hard fail, never a retry trigger
    bad = _xe_lane(stop="PINE_TARGET", target_1="PINE_STOP")
    res, fails = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                             earnings_stance="EXIT_BEFORE", ex_earnings=bad), earnings_days=3)
    assert fails == [] and "ex_earnings" not in res
    assert any(w.startswith("ex_earnings") and "inverted geometry" in w for w in res["withheld"])
    # non-ladder level in the lane: same quarantine
    bad2 = _xe_lane(stop="88.5")
    res2, fails2 = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                               earnings_stance="EXIT_BEFORE", ex_earnings=bad2), earnings_days=3)
    assert fails2 == [] and "ex_earnings" not in res2
    assert any("ex_earnings stop" in w for w in res2["withheld"])
    # bad verdict: quarantined too
    bad3 = _xe_lane(verdict="WATCH (EVENT RISK)")
    res3, _ = _check(_obj(verdict="WATCH (EVENT RISK)", veto="EVENT_RISK", veto_fact="earnings on 2026-11-05 [S0]",
                          earnings_stance="EXIT_BEFORE", ex_earnings=bad3), earnings_days=3)
    assert "ex_earnings" not in res3


def test_prose_with_price_and_side_mismatch_fail():
    res, fails = _check(_obj(thesis=["buy near 97.50"], side="SHORT"))
    assert any("document side" in f for f in fails) and any("97.50 appears in no source" in w for w in res["withheld"])
    _, fails = _check(_obj(veto_fact="buy near 97.50"))
    assert any("97.50 appears in no source" in f for f in fails)
    res, fails = _check(_obj(thesis=["zone top 97.00 [L:PINE_ZONE_HIGH]"]))
    assert fails == [] and res["traces"][0]["cite"] == "L:PINE_ZONE_HIGH"


def test_cash_skip_with_plan_and_missing_atr_fail():
    _, fails = _check(_obj(verdict="CASH_SKIP"))
    assert any("CASH_SKIP with entry kind ZONE" in f for f in fails)
    assert _check(_obj(), atr=None)[1] == ["ATR14 unavailable: stop width cannot be asserted"]


def test_enter_needs_rr_at_market_with_chosen_levels():
    dw = {**DW, "close": 96.0}
    _, fails = _check(_obj(verdict="ENTER"), reg=c.registry(dw, ATR), state="ACTIONABLE")
    assert fails == []
    dw = {**DW, "close": 96.0, "Long Target": 104.0}
    _, fails = _check(_obj(verdict="ENTER", target_2=None), reg=c.registry(dw, ATR), state="ACTIONABLE")
    assert any("R:R at market" in f for f in fails)


def test_hard_veto_forces_cash_skip_without_scenarios():
    sc = [{"kind": "PULLBACK", "trigger": "PINE_ZONE_HIGH", "zone_low": "PINE_ZONE_LOW", "stop": "PINE_STOP",
           "target": "PINE_TARGET", "window_end": "2026-11-30", "confirm": ["holds MA50"]}]
    _, fails = _check(_obj(veto="HARD_FUNDAMENTAL", veto_fact="restatement", scenarios=sc))
    assert any("HARD_FUNDAMENTAL" in f for f in fails)


def test_no_object_fails_closed():
    assert _check(None)[1] == ["writer emitted no parseable JSON object"]


def test_adversary_is_pass_or_fail_only():
    assert c.adversary_verdict(" PASS ") == "PASS"
    for s in ("", "pass, but", "PASS with notes", "FAIL", None):
        assert c.adversary_verdict(s) == "FAIL"


def test_side_none_without_plan_and_forming_bar():
    from src.utils.market_calendar import ET

    assert c.choose_side({"close": 100.0, "Long Stop Loss": 101.0, "Long Target": 110.0}, "RR_SETUP") is None
    assert c.choose_side(DW, "RR_SETUP") == "LONG"
    assert c.bar_is_forming("2026-11-02", datetime(2026, 11, 2, 15, 59, tzinfo=ET))
    assert not c.bar_is_forming("2026-11-02", datetime(2026, 11, 2, 16, 2, tzinfo=ET))


def test_rsi2_pending_is_live_only_on_its_signal_bar():
    from src.logic.pine_levels import rsi2_order_live

    assert rsi2_order_live({"RSI2 Events Pack": 2 * 1024 + 3})
    assert not rsi2_order_live({"RSI2 Events Pack": 2 * 1024})


def test_live_quote_outside_stop_target_fails():
    assert c.live_last([("Live quote", "- Last: 89.50\n- Bid/Ask")]) == 89.5
    _, fails = _check(_obj(), live=89.5)
    assert any("live quote 89.5 outside" in f for f in fails)
    assert _check(_obj(), live=99.0)[1] == []


def test_annotate_marks_only_untraceable_dollar_prices():
    allowed = [90.0, 115.0, 3715.0]
    text = "stop $90.00, target $115, invented $132.40, revenue $3.7 billion, raised to $3,715 million"
    out, n = c.annotate(text, allowed)
    assert n == 1 and "$132.40 ⚠️" in out and "$90.00 ⚠️" not in out and "$115 ⚠️" not in out


def test_humanize_swaps_level_names_for_prices_and_tags_for_source_names():
    from src.logic.deep_research.deterministic import humanize

    reg = {"PINE_TARGET": {"price": 517.35}, "ATR_FLOOR_STOP": {"price": 437.57}, "KEY_SUPPORT_1": {"price": 483.9}}
    secs = [("Code facts and level ladder", ""), ("Fresh news", ""), ("Judge research (fetch_sec_filings {})", "")]
    out = humanize("Stop ATR_FLOOR_STOP [L:ATR_FLOOR_STOP], target PINE_TARGET [L:PINE_TARGET], KEY_SUPPORT_1 holds, "
                   "RSI2 and UNKNOWN_NAME stay. Beat [S1][S2] and flow 1.29 [DW:x] [L:PINE_TARGET].", reg, secs)
    assert out == ("Stop ATR-floor stop $437.57, target Pine target $517.35, key support 1 $483.90 holds, "
                   "RSI2 and UNKNOWN_NAME stay. Beat (Fresh news, Judge research) and flow 1.29 (Data Window).")
    assert "[" not in out



def test_render_leads_with_plain_decision_and_flags_spent_target():
    lv = {"entry_low": {"level": "PINE_ZONE_LOW", "price": 459.04, "source": "Pine"},
          "entry_high": {"level": "PINE_ZONE_HIGH", "price": 464.16, "source": "Pine"},
          "stop": {"level": "ATR_FLOOR_STOP", "price": 437.57, "source": "code"},
          "target_1": {"level": "PINE_TARGET", "price": 517.35, "source": "Pine"}}
    facts = {"bar_date": "2026-11-03", "close": 483.9, "live": 521.05, "atr": 24.0, "forming": False}
    watch = {"verdict": "CASH_SKIP", "veto": "EVENT_RISK", "veto_fact": "earnings tonight",
             "adversary_reason": "the plan ignores the post-earnings gap [S1]"}
    md = c.render("AMD", "2026-11-03", "LONG", watch, {"levels": lv, "entry_kind": "ZONE"}, ["adversarial pass: FAIL"], "FAIL",
                  facts, {"thesis": ["trend intact"]}, display=({}, [("Live quote", ""), ("Fresh news", "")]))
    head = md.split("## ⚖️ THE JUDGE'S FINAL RULING")[0]
    assert "## 🧭 DECISION: AVOID" in head
    assert "already reached target 1 ($517.35)" in head
    assert "independent reviewer rejected the plan: the plan ignores the post-earnings gap (Fresh news)" in head
    assert "Buy zone:** $459.04 – $464.16" in head and "[L:" not in md and "ATR_FLOOR_STOP" not in md
    assert md.index("## ⚖️ THE JUDGE'S FINAL RULING") < md.index("## 🔒 Audit trail")
    assert c.adversary_reason("FAIL: guidance cut [S3].") == "guidance cut [S3]."


def test_qqq_capitulation_floor_stop_widening_and_lazy_cash_skip_rescue():
    """1) Friday QQQ $608.45 flush below Pine zone ($615.72) widens ATR_FLOOR_STOP & keeps trade_state ARMED (4.1R).
    2) Monday QQQ $649.83 lazy CASH_SKIP (veto=NONE) while STATE=ARMED restores the $617.95-$625.32 resting limit."""
    from src.logic.trade_state import trade_state

    # 1. Friday capitulation flush: close $608.45 < zone_low $615.72, raw Pine stop $606.78 (only 0.08 ATR away)
    dw_fri = {
        "close": 608.45,
        "Long Entry Zone Bot": 615.72,
        "Long Entry Zone Top": 620.19,
        "Long Stop Loss": 606.78,
        "Long Target": 668.57,
    }
    reg_fri = c.registry(dw_fri, 20.94)
    # CAPITULATION_FLOOR_STOP widens 1.25 ATR below $608.45 ($582.28 -> 2.30R to $668.57) instead of 0.08-ATR noise ($606.78)
    assert reg_fri["CAPITULATION_FLOOR_STOP"]["price"] == 582.28
    ts_fri = trade_state(608.45, 615.72, 620.19, 606.78, 668.57, atr=20.94, fade=0.0)
    assert ts_fri["state"] == "ARMED" and "FLOOR RECLAIM" in ts_fri["label"]

    # 2. Monday QQQ: writer lazily emits CASH_SKIP with veto=NONE while Pine state is ARMED ->
    # when within the half-move pullback window (close $638.00), rescues to simultaneous
    # (RR_FLOOR_LIMIT $615.00, RR_FLOOR_STOP $588.82) clearing BOTH 2.0R AND 1.25-ATR; once price
    # has already covered >50% of the move to T1 ($649.83 -> validate_levels rejects at-market R:R 0.29),
    # rescue preserves clean CASH_SKIP instead of self-rejecting at the level gate.
    from src.logic.level_validation import validate_levels

    dw_mon = {
        "close": 638.00,
        "RSI2 ATR14": 20.94,
        "Long Entry Zone Bot": 617.95,
        "Long Entry Zone Top": 625.32,
        "Long Stop Loss": 607.74,
        "Long Target": 667.36,
    }
    reg_mon = c.registry(dw_mon, 20.94)
    ts_mon = trade_state(638.00, 617.95, 625.32, 607.74, 667.36, atr=20.94, fade=0.0)
    assert ts_mon["state"] == "ARMED"
    res_lazy = {"verdict": "CASH_SKIP", "veto": "NONE", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_lazy, reg_mon, ts_mon, {"close": 638.00, "live": 638.00}, e_days=None, block=3,
                             dw=dw_mon, ticker="QQQ", date_str="2026-11-24")
    assert res_lazy["verdict"] == "ARMED" and res_lazy["entry_kind"] == "LIMIT"
    assert res_lazy["levels"]["entry_low"]["price"] == 615.00
    assert res_lazy["levels"]["stop"]["price"] == 588.82
    assert res_lazy["levels"]["target_1"]["price"] == 667.36
    ok_q, why_q = validate_levels({
        "ticker": "QQQ", "date": "2026-11-24", "side": "LONG", "kind": "NEW", "setup_lane": "RR_SETUP",
        "source": "contract", "is_judge": True, "spot": 638.00, "entry_type": "LIMIT",
        "entry_zone_low": 615.00, "entry_zone_high": 615.00, "tactical_stop": 588.82, "target_1": 667.36,
    }, dw_mon, "LONG")
    assert ok_q, f"rescued QQQ plan must pass validate_levels: {why_q}"

    dw_mon_chase = {**dw_mon, "close": 649.83}
    ts_chase = trade_state(649.83, 617.95, 625.32, 607.74, 667.36, atr=20.94, fade=0.0)
    res_chase = {"verdict": "CASH_SKIP", "veto": "NONE", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_chase, reg_mon, ts_chase, {"close": 649.83, "live": 649.84}, e_days=None, block=3,
                             dw=dw_mon_chase, ticker="QQQ", date_str="2026-11-24")
    assert res_chase["verdict"] == "CASH_SKIP"

    # 3. Stage-4 SOXQ ($64 flush -> $72.41 rebound): rescues in REBOUND_RECOVERY (swing_gate_open=True),
    # stays clean CASH_SKIP in ACTIVE_WATERFALL (swing_gate_open=False).
    dw_soxq = {
        "close": 72.41, "RSI2 ATR14": 5.0656, "Context Stage Age Pack": 252,  # 252 % 8 == 4 (Stage 4)
        "Long Entry Zone Bot": 68.89, "Long Entry Zone Top": 70.15,
        "Long Stop Loss": 68.06, "Long Target": 79.57,
    }
    reg_soxq = c.registry(dw_soxq, 5.0656)
    ts_soxq = trade_state(72.41, 68.89, 70.15, 68.06, 79.57, atr=5.0656, fade=0.0)
    res_rebound = {"verdict": "CASH_SKIP", "veto": "NONE", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_rebound, reg_soxq, ts_soxq, {"close": 72.41, "live": 72.41}, e_days=None, block=3,
                             dw=dw_soxq, quant={"spy_regime": {"phase": "REBOUND_RECOVERY", "swing_gate_open": True}},
                             ticker="SOXQ", date_str="2026-11-28")
    assert res_rebound["verdict"] == "ARMED"
    assert (res_rebound["levels"]["entry_low"]["price"], res_rebound["levels"]["stop"]["price"]) == (66.89, 60.55)

    res_wfall = {"verdict": "CASH_SKIP", "veto": "NONE", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_wfall, reg_soxq, ts_soxq, {"close": 72.41, "live": 72.41}, e_days=None, block=3,
                             dw=dw_soxq, quant={"spy_regime": {"phase": "ACTIVE_WATERFALL", "swing_gate_open": False}},
                             ticker="SOXQ", date_str="2026-11-28")
    assert res_wfall["verdict"] == "CASH_SKIP"

    # 4. Exhausted setup where spot already ran >50% to T1 (ORLY $96.28 vs T1 $96.52) stays clean CASH_SKIP
    dw_orly = {"close": 96.28, "RSI2 ATR14": 2.0976, "Long Entry Zone Bot": 93.44, "Long Entry Zone Top": 94.60,
               "Long Stop Loss": 92.80, "Long Target": 96.52}
    reg_orly = c.registry(dw_orly, 2.0976)
    ts_orly = trade_state(96.28, 93.44, 94.60, 92.80, 96.52, atr=2.0976, fade=0.0)
    res_orly = {"verdict": "CASH_SKIP", "veto": "NONE", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_orly, reg_orly, ts_orly, {"close": 96.28, "live": 96.28}, e_days=None, block=3,
                             dw=dw_orly, ticker="ORLY", date_str="2026-11-28")
    assert res_orly["verdict"] == "CASH_SKIP"

    # Genuine HARD_FUNDAMENTAL CASH_SKIP is never overridden
    res_veto = {"verdict": "CASH_SKIP", "veto": "HARD_FUNDAMENTAL", "entry_kind": "NONE", "levels": {}}
    c._rescue_lazy_cash_skip(res_veto, reg_mon, ts_mon, {"close": 649.83, "live": 649.84}, e_days=None, block=3)
    assert res_veto["verdict"] == "CASH_SKIP"


def test_short_contract_rejects_stop_as_entry_and_fantasy_rally():
    # Regression for AAOI (2026-11-24): close=$38.52, ATR=$7.07 — LLM picked PINE_SHORT_STOP ($49.91, +29.6%)
    # as its short entry and MA150 ($60.57, +57.2% above spot) as stop. Must fail validation on all three counts.
    dw = {
        "close": 38.52,
        "Short Stop Loss": 49.91,
        "Short Target": 26.56,
        "Weinstein MA 150": 60.57,
        "RSI2 ATR14": 7.07,
        "bar_date": "2026-11-24",
    }
    reg = c.registry(dw, 7.07)
    obj = _obj(
        side="SHORT",
        verdict="ARMED",
        entry={"kind": "LIMIT", "low": "PINE_SHORT_STOP", "high": "PINE_SHORT_STOP"},
        stop="MA150",
        target_1="PINE_SHORT_TARGET",
        target_2=None,
        wrong_if="Daily close above 60.57.",
    )
    _, fails = _check(obj, side=c.SIDE_SHORT, reg=reg, atr=7.07, dw=dw)
    assert any("cannot use stop level PINE_SHORT_STOP" in f for f in fails), fails
    assert any("too far above close" in f for f in fails), fails
    assert any("too detached from short entry" in f for f in fails), fails


def test_report_obj_uses_gated_verdict_and_rejects_scratchpad_model_a(tmp_path, monkeypatch):
    import json
    from src import config
    from src.logic import morning_briefing as mb
    from src.logic.deep_research.output_writer import save_model_a_report

    # 1. build_report_obj must publish watch['verdict'] (post-gate), never raw pre-gate res['verdict']
    watch = {"ticker": "HOOD", "verdict": "CASH_SKIP", "level_gate_rejected": True, "shares_plan": {}}
    res = {"verdict": "ARMED", "veto": "NONE", "levels": {}}
    rep = c.build_report_obj("HOOD", "2026-11-24", "LONG", watch, res, ["stop tighter than 1.25 ATR"], "FAIL",
                             {"close": 65.65, "bar_date": "2026-11-24"}, {}, {}, [])
    assert rep["verdict"] == "CASH_SKIP" and rep["judge_verdict"] == "ARMED" and rep["level_gate_rejected"] is True

    # 2. save_model_a_report rejects headingless chain-of-thought scratchpad (MO regression)
    class _NoopDrift:
        def check_and_write(self, *a, **kw):
            pass

    scratchpad = (
        "Need to produce the full report. Let me quickly check prior plan outcome tool? "
        "Already provided in prompt. Maybe check candles for levels? Let's do a quick check on 75.66, 72.36, 79.70. "
        * 2
    )
    txt, _ = save_model_a_report("MO", "2026-11-24", scratchpad, tmp_path, tmp_path / "mo.md", tmp_path, _NoopDrift())
    assert txt == ""

    # 3. morning_briefing blocks CASH_SKIP/zero-entry/gate-rejected, while evaluating held names on Lane 2 (standalone_plan)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    rdir = tmp_path / "reports" / "2026-11-24"
    rdir.mkdir(parents=True)
    cases = {
        "EHC": {"verdict": "ENTER (Limit @ Floor)", "conviction": 6, "setup_lane": "RR_SETUP_STRONG",
                "shares_plan": {"side": "LONG", "entry_zone_low": 134.0, "entry_zone_high": 135.0,
                                "tactical_stop": 131.0, "target_1": 144.0}},
        "SKIP": {"verdict": "CASH_SKIP", "conviction": 7, "level_gate_rejected": True,
                 "gate_reasons": ["stop tighter than 1.25 ATR"],
                 "shares_plan": {"side": "LONG", "entry_zone_low": 60.0, "entry_zone_high": 62.0,
                                 "tactical_stop": 59.0, "target_1": 86.0}},
        "ZERO": {"verdict": "WATCH", "conviction": 7,
                 "shares_plan": {"side": "LONG", "entry_zone_low": 0.0, "entry_zone_high": 0.0,
                                 "tactical_stop": 10.8, "target_1": 15.0}},
        "HELD_NOZONE": {"verdict": "HOLD", "status": "IN_TRADE", "kind": "MANAGE", "conviction": 8,
                        "shares_plan": {"side": "LONG", "entry_zone_low": 0.0, "entry_zone_high": 0.0,
                                        "tactical_stop": 47.0, "target_1": 57.0}},
        "HELD_SA": {"verdict": "HOLD", "status": "IN_TRADE", "kind": "MANAGE", "conviction": 7, "setup_lane": "COIL",
                    "shares_plan": {"side": "LONG", "entry_zone_low": 0.0, "entry_zone_high": 0.0,
                                    "tactical_stop": 60.0, "target_1": 70.0},
                    "standalone_plan": {"side": "LONG", "entry_zone_low": 63.0, "entry_zone_high": 64.0,
                                        "tactical_stop": 60.0, "target_1": 73.0, "standalone_gate_passed": True}},
        "HELD_BAD_SA": {"verdict": "HOLD", "status": "IN_TRADE", "kind": "MANAGE", "conviction": 7, "setup_lane": "COIL",
                        "shares_plan": {"side": "LONG", "entry_zone_low": 0.0, "entry_zone_high": 0.0,
                                        "tactical_stop": 60.4, "target_1": 67.48},
                        "standalone_plan": {"side": "LONG", "entry_zone_low": 63.29, "entry_zone_high": 63.95,
                                            "tactical_stop": 60.4, "target_1": 67.48, "standalone_gate_passed": False}},
    }
    for sym, payload in cases.items():
        (rdir / f"{sym}_arbitration.md").write_text(f"# {sym}\n", encoding="utf-8")
        (rdir / f"{sym}_watch_levels.json").write_text(json.dumps({"ticker": sym, "date": "2026-11-24", **payload}), encoding="utf-8")
    monkeypatch.setattr(mb, "get_current_prices_batch",
                        lambda syms, **kw: {"EHC": 134.5, "SKIP": 61.0, "ZERO": 11.2, "HELD_NOZONE": 50.0,
                                            "HELD_SA": 63.5, "HELD_BAD_SA": 63.5})
    out = mb.generate_morning_briefing(target_date="2026-11-24", force_live_quotes=True, lookback_days=7)
    assert sorted(s["ticker"] for s in out["tier1_actionable"]) == ["EHC", "HELD_SA"]
    assert out["tier2_stalking"] == []
    by_tk = {s["ticker"]: s for s in out["all_setups"]}
    assert by_tk["SKIP"]["level_gate_rejected"] is True and by_tk["SKIP"]["tier"] == "TIER_3_MONITOR"
    assert by_tk["ZERO"]["live_rr"] == 0.0 and by_tk["ZERO"]["state"] == "NO_PLAN"
    assert by_tk["HELD_NOZONE"]["state"] == "IN_TRADE" and by_tk["HELD_NOZONE"]["tier"] == "TIER_3_MONITOR"
    assert by_tk["HELD_BAD_SA"]["level_gate_rejected"] is True and by_tk["HELD_BAD_SA"]["tier"] == "TIER_3_MONITOR"

    # 5. _build_dual_lens_decision never recommends BUY ON PULLBACK on gate-rejected or sub-2.0R setups
    from src.ui.routes.research import _build_dual_lens_decision

    dl_hood = _build_dual_lens_decision("HOOD", 65.25, cases["SKIP"])
    assert "AVOID" in dl_hood["without_position"]["verdict"] and dl_hood["without_position"]["tranches"] == []
    dl_uber = _build_dual_lens_decision("UBER", 64.73, cases["HELD_BAD_SA"])
    assert "AVOID" in dl_uber["without_position"]["verdict"] or "SUB-2.0R" in dl_uber["without_position"]["verdict"]

    # 6. AMZN regression: never leave a resting buy limit above live spot ($252.29 > live $251.50);
    # either clamp below live to the 2.0R ceiling ($249.76) when R:R@live < 2, or say EXECUTE NOW when R:R@live >= 2.
    amzn_wl = {
        "ticker": "AMZN", "verdict": "HOLD", "kind": "MANAGE", "status": "IN_TRADE", "atr14": 9.99,
        "shares_plan": {"side": "LONG", "entry_type": "LIMIT", "entry_zone_low": 247.75, "entry_zone_high": 252.29,
                        "tactical_stop": 242.81, "target_1": 263.65, "target_2": 265.44},
    }
    dl_amzn_sub = _build_dual_lens_decision("AMZN", 251.50, amzn_wl)
    assert dl_amzn_sub["without_position"]["entry_zone_high"] == 249.76 < 251.50
    dl_amzn_exec = _build_dual_lens_decision("AMZN", 249.00, amzn_wl)
    assert "EXECUTE NOW" in dl_amzn_exec["without_position"]["verdict"]
    _, f_above = _check(_obj(verdict="ARMED", entry={"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "CLOSE"}), live=99.0)
    assert any("at or above live/close" in f for f in f_above)
    from src.logic.deep_research.output_writer import _strip_tool_artifacts
    assert len(_strip_tool_artifacts("SPOT $251.50 " + ("▓" * 5000))) < 100

    # 4. MANAGE mode forbids CASH_SKIP & WATCH even when has_entry_plan=True, and schwab_plugin states 0 option legs + both lanes
    from src.plugins.schwab_plugin import format_active_position_block

    _, f_cs = _check(_obj(verdict="CASH_SKIP", entry={"kind": "NONE"}), manage=True, has_entry_plan=True)
    assert any("not in" in f for f in f_cs)
    pos_txt = format_active_position_block("GOOGL", {"has_position": True, "quantity": 194.8, "average_price": 163.0, "options": []})
    assert "0 option contracts currently held" in pos_txt and "LANE 1" in pos_txt and "LANE 2" in pos_txt


def test_short_dynamic_stop_floor_fantasy_rally_low_vol_guard_and_short_scenarios():
    from datetime import date
    from src.logic import scenario_plans as sp_mod

    # 1. Hairline DYNAMIC_SHORT_STRUCTURAL_STOP (AAOI: entry 48.22-48.35, stop 49.91 = 0.24 ATR on ATR=6.75) fails stop width
    aaoi_dw = {"close": 39.40, "RSI2 ATR14": 6.749, "Short Stop Loss": 49.91, "Short Target": 32.60}
    reg = c.registry(aaoi_dw, 6.749)
    reg["KEY_RESISTANCE_1"] = {"price": 48.22, "source": "key res"}
    reg["VP_HVN_ABOVE"] = {"price": 48.35, "source": "hvn"}
    reg["DYNAMIC_SHORT_STRUCTURAL_STOP"] = {"price": 49.91, "source": "dynamic"}
    sh_obj = _obj(
        side="SHORT", verdict="ARMED",
        entry={"kind": "ZONE", "low": "KEY_RESISTANCE_1", "high": "VP_HVN_ABOVE"},
        stop="DYNAMIC_SHORT_STRUCTURAL_STOP", target_1="PINE_SHORT_TARGET", target_2=None,
    )
    _, f_tight = c.check(sh_obj, side="SHORT", reg=reg, atr=6.749, em_pct=44.7, forming=True, state="NO_TRADE",
                         rsi2_ready=False, earnings_days=60, earnings_date="2027-02-25", block_days=21,
                         today=date(2026, 11, 27), sections=[("S0", "trend intact; sector distribution")], dw=aaoi_dw, live=39.67)
    assert any("tighter than" in f for f in f_tight)

    # 2. Low-volatility coil (close $200, ATR $1.50 = 0.75%): a +2.25% bounce ($204.50 = 3.0 ATR, <= 5%) is NOT a fantasy rally
    lv_dw = {"close": 200.0, "RSI2 ATR14": 1.50, "Short Stop Loss": 207.0, "Short Target": 195.0}
    lv_reg = c.registry(lv_dw, 1.50)
    lv_reg["KEY_RESISTANCE_1"] = {"price": 204.40, "source": "key res"}
    lv_reg["VP_HVN_ABOVE"] = {"price": 204.50, "source": "hvn"}
    lv_reg["ATR_CEILING_STOP"] = {"price": 206.50, "source": "computed"}
    lv_reg["PINE_SHORT_TARGET"] = {"price": 195.0, "source": "Short Target"}
    lv_short = _obj(
        side="SHORT", verdict="ARMED",
        entry={"kind": "ZONE", "low": "KEY_RESISTANCE_1", "high": "VP_HVN_ABOVE"},
        stop="ATR_CEILING_STOP", target_1="PINE_SHORT_TARGET", target_2=None,
    )
    _, f_lowvol = c.check(lv_short, side="SHORT", reg=lv_reg, atr=1.50, em_pct=6.0, forming=True, state="NO_TRADE",
                          rsi2_ready=False, earnings_days=60, earnings_date="2027-02-25", block_days=21,
                          today=date(2026, 11, 27), sections=[("S0", "trend intact; sector distribution")], dw=lv_dw, live=200.0)
    assert f_lowvol == []

    # 3. SHORT conditional scenarios normalize & attach as defined-risk puts only (never arming naked equity shares)
    wd = {"side": "SHORT", "verdict": "WATCH", "veto": "NONE", "shares_plan": {"entry_type": "NO_ENTRY"},
          "scenarios": [{"kind": "PULLBACK", "trigger": 250.0, "zone_low": 249.0, "stop": 257.0, "target": 232.0}]}
    kept = sp_mod.attach_scenarios(wd, "PSX", spot=242.0, atr=4.0, em_pct=15.0, today=date(2026, 11, 27),
                                   chain=([], lambda e: None, "empty"), persist=False)
    assert len(kept) == 1 and kept[0]["side"] == "SHORT" and kept[0]["paper_only"] is True
    assert wd["shares_plan"].get("entry_type") == "NO_ENTRY"  # naked shares never armed


def test_ws1_to_ws4_regressions_telemetry_ladder_snap_and_live_guard(monkeypatch):
    # 1. Decoded Pine telemetry rounds floats cleanly, omits None fields, and uses [S0] header
    dw_tel = {
        **DW,
        "Signal Pack": 36,  # bit 32 PB_FUNNEL + bit 4 NOT-fade
        "Buy Sigma Evidence": 1.19965188,
        "VP POC": 96.44444,
        "AVWAP Support": 94.12345,
        "MTF Long Aligned (0 to 3)": 3,
    }
    s0 = c.code_facts(dw_tel, c.registry(dw_tel, ATR), ATR, False, None, None, {"label": "ARMED"}, setup_lane="RR_SETUP")
    assert "DECODED PINE TELEMETRY" in s0 and "--- 1b-ii." not in s0
    assert "PB_FUNNEL=YES" in s0 and "fade_active=no" in s0
    assert "buy 1.20" in s0 and "POC 96.44" in s0 and "support 94.12" in s0 and "None" not in s0
    assert "RR_SETUP [" in s0

    # 2. ladder() uses STOP_ATR_MIN (1.25 ATR), not hardcoded 0.7 ATR: a level 0.9 ATR below close is ENTRY/SUPPORT ONLY
    reg_l = c.registry(DW, ATR)
    reg_l["NEAR_SUPPORT"] = {"price": 98.2, "source": "test"}  # 0.9 ATR below close 100 (inside 1.25 ATR noise)
    lad = c.ladder(reg_l, ATR, pine_target=115.0)
    assert "NEAR_SUPPORT 98.20" in lad and "[ENTRY/SUPPORT ONLY" in lad.split("NEAR_SUPPORT")[1].splitlines()[0]
    assert "[LEGAL LONG STOP]" in lad and "R:R from close" in lad

    # 3. Mechanical stop snap (<= 0.35 ATR inside noise) updates L["stop"], p["stop"], AND obj["stop"]
    # Zone 95-97, ATR=2.0 -> 1.25 ATR floor = 92.50. Stop at 92.90 is 0.20 ATR inside -> snaps to ATR_FLOOR_STOP (92.50).
    dw_snap = {**DW, "Long Stop Loss": 92.90}
    reg_snap = c.registry(dw_snap, ATR)
    o_snap = _obj(stop="PINE_STOP")
    res_snap, fails_snap = _check(o_snap, reg=reg_snap, dw=dw_snap)
    assert fails_snap == []
    assert res_snap["levels"]["stop"]["level"] in ("ATR_FLOOR_STOP", "DYNAMIC_STRUCTURAL_STOP")
    assert o_snap["stop"] == res_snap["levels"]["stop"]["level"]
    assert any("stop snapped PINE_STOP" in w for w in res_snap["withheld"])

    # 4. ENTER -> ARMED rescue must NOT fire when live quote is already inside/below entry_high (would create illegal ARMED above live)
    res_live, fails_live = _check(_obj(verdict="ENTER"), live=96.5)
    assert res_live["verdict"] == "ENTER"
    assert any("Pine state is ARMED" in f for f in fails_live)

    # 5. 4-phase spy_regime() TTL cache + phase classification
    from src.screener import rs_core_engine as rce
    import datetime as _dt

    def _mk_bars(closes):
        d0 = _dt.date(2025, 1, 1)
        dates = [(d0 + _dt.timedelta(days=i)).isoformat() for i in range(len(closes))]
        return {"SPY": {"date": dates, "close": closes}}, {}

    calls = {"n": 0}
    # Rising 200 SMA, flush to 540 then +4.4% rebound to 564 (above 5 EMA, still below 20 EMA) -> REBOUND_RECOVERY
    seq = [500.0 + 0.5 * i for i in range(215)] + [590.0, 575.0, 560.0, 550.0, 540.0, 546.0, 554.0, 560.0, 562.0, 564.0]
    def _fake_loader():
        calls["n"] += 1
        return _mk_bars(seq)
    monkeypatch.setattr(rce, "_load_merged_bars_and_sectors", _fake_loader)
    monkeypatch.setattr(rce, "_REGIME_MEMO", {"ts": 0.0, "date": None, "out": None})
    r1 = rce.spy_regime()
    r2 = rce.spy_regime()
    assert r1 and r1["phase"] == "REBOUND_RECOVERY" and r1["swing_gate_open"] is True
    assert r2 == r1 and calls["n"] == 1  # TTL memo avoids reloading 10y pickle


def test_adversary_revision_rebuilds_watch_and_stamps_1m_conflict(tmp_path, monkeypatch):
    # First writer emits ARMED with PINE_STOP, adversary returns FAIL:, revised writer moves stop to
    # ATR_FLOOR_STOP & marks 1M=UNFAVORABLE, adversary returns PASS -> watch must persist the REVISED
    # levels/thesis + adversary_revised=True + horizon_1m_conflict=True.
    import json as _json

    dw_r = {
        **DW,
        "close": 100.0, "Long In Zone": 0, "Long RR At Market": 1.5,
        "Signal Pack": 36, "Action Long Code": 1, "Ext Z Self Relative": 0.2,
    }
    first_obj = {
        "side": "LONG", "verdict": "ARMED", "veto": "NONE", "veto_fact": "",
        "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
        "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "VP_VAH", "scenarios": [],
        "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["trend intact"],
        "case_against": ["sector risk"],
        "horizons": {k: {"stance": "FAVORABLE", "why": f"reason {k}"} for k in c.HORIZON_KEYS},
    }
    # Revised plan moves stop to ATR_FLOOR_STOP and switches 1M horizon to UNFAVORABLE
    rev_obj = {
        **first_obj,
        "stop": "ATR_FLOOR_STOP",
        "thesis": ["revised thesis after adversary critique"],
        "horizons": {**first_obj["horizons"], "1M": {"stance": "UNFAVORABLE", "why": "near-term pullback risk"}},
    }
    writer_calls = iter([_json.dumps(first_obj), _json.dumps(rev_obj)])
    adv_calls = iter(["FAIL: tighten review of stop level [S0]", "PASS"])
    monkeypatch.setattr(c, "_writer", lambda *a, **kw: next(writer_calls))
    monkeypatch.setattr(c, "_llm", lambda *a, **kw: next(adv_calls))
    monkeypatch.setattr("src.tracking.watch_manager.upsert_watch_target", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.sync_suggested_trades_from_watch_targets", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.options_menu.attach_options_menu", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.scenario_plans.cancel_unfilled", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.order_ticket.void_ticket", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.log_rejected_plan", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.append_suggestion", lambda *a, **kw: None)
    monkeypatch.setattr(c, "atr_from_bars", lambda *a, **kw: ATR)
    monkeypatch.setattr("src.clients.earnings_client.resolve_next_earnings_date", lambda *a, **kw: (None, None))
    monkeypatch.setattr("src.clients.earnings_client.trading_days_to_earnings", lambda *a, **kw: None, raising=False)
    val_calls = []
    monkeypatch.setattr("src.logic.level_validation.validate_levels", lambda plan, *a, **kw: (val_calls.append(dict(plan)), (True, []))[1])
    dw_r["RSI2 ATR14"] = ATR

    c._run_contract(
        "TEST", "2026-11-02", dw_r, side="LONG", setup_lane="RR_SETUP", kind="SWING",
        captured_at=datetime(2026, 11, 2, 17, 0), inputs_md="", sources=[], position_block="",
        tdir=tmp_path / "t", raw_dir=tmp_path / "r", reports_dir=tmp_path / "rep",
    )
    w = _json.loads((tmp_path / "rep" / "TEST_watch_levels.json").read_text(encoding="utf-8"))
    assert len(val_calls) == 2  # initial plan AND adversary-revised plan both passed through validate_levels
    assert w.get("adversary") == "PASS"
    assert w.get("adversary_revised") is True
    assert w.get("levels_provenance", {}).get("stop", {}).get("level") == "ATR_FLOOR_STOP"
    assert w.get("thesis") == ["revised thesis after adversary critique"]
    assert w.get("horizon_1m_conflict") is True


def test_sequencing_invariants_no_bogus_retry_post_snap_vs_alt_and_no_1m_badge_on_fail(tmp_path, monkeypatch):
    import json as _json

    # 1. Post-snap _stop_ref_bad: vs_alternatives citing pre-snap PINE_STOP must be withheld once stop snaps to ATR_FLOOR_STOP
    dw_snap = {**DW, "Long Stop Loss": 92.90, "RSI2 ATR14": ATR}
    reg_snap = c.registry(dw_snap, ATR)
    o_vs = _obj(stop="PINE_STOP", vs_alternatives="better than peers using stop PINE_STOP [L:PINE_STOP]")
    res_vs, fails_vs = _check(o_vs, reg=reg_snap, dw=dw_snap)
    assert fails_vs == [] and o_vs["stop"] != "PINE_STOP"
    assert o_vs["vs_alternatives"] == ""
    assert any("vs_alternatives withheld" in w for w in res_vs["withheld"])

    # 2. ENTER -> ARMED rescue must NOT mutate verdict when a hard non-drift failure (earnings block) already fired
    res_eb, fails_eb = _check(_obj(verdict="ENTER"), earnings_days=3)
    assert res_eb["verdict"] == "ENTER"
    assert any("block 7" in f for f in fails_eb)

    # 3. Mechanically rescued plan (fails == []) must NOT trigger a bogus second _writer call
    #    AND a failed plan with 1M=UNFAVORABLE must NOT stamp horizon_1m_conflict on CASH_SKIP
    dw_r = {**dw_snap, "close": 100.0, "Long In Zone": 0, "Long RR At Market": 1.5,
            "Signal Pack": 36, "Action Long Code": 1, "Ext Z Self Relative": 0.2}
    _hz_reasons = {"1W": "near term pullback", "1M": "swing trend intact", "3M": "quarter momentum",
                   "6M": "half year base", "1Y": "annual compounding", "MULTI_YEAR": "secular leader"}
    snapped_obj = {
        "side": "LONG", "verdict": "ENTER", "veto": "NONE", "veto_fact": "",
        "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
        "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "VP_VAH", "scenarios": [],
        "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["trend intact"],
        "case_against": ["sector risk"],
        "horizons": {k: {"stance": "FAVORABLE", "why": _hz_reasons[k]} for k in c.HORIZON_KEYS},
    }
    writer_n = {"n": 0}
    def _one_writer(*a, **kw):
        writer_n["n"] += 1
        return _json.dumps(snapped_obj)
    monkeypatch.setattr(c, "_writer", _one_writer)
    monkeypatch.setattr(c, "_llm", lambda *a, **kw: "PASS")
    monkeypatch.setattr("src.tracking.watch_manager.upsert_watch_target", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.sync_suggested_trades_from_watch_targets", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.options_menu.attach_options_menu", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.scenario_plans.cancel_unfilled", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.order_ticket.void_ticket", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.log_rejected_plan", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.append_suggestion", lambda *a, **kw: None)
    monkeypatch.setattr(c, "atr_from_bars", lambda *a, **kw: ATR)
    monkeypatch.setattr("src.clients.earnings_client.resolve_next_earnings_date", lambda *a, **kw: (None, None))
    monkeypatch.setattr("src.clients.earnings_client.trading_days_to_earnings", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr("src.logic.level_validation.validate_levels", lambda *a, **kw: (True, []))

    c._run_contract(
        "SNAP1", "2026-11-02", dw_r, side="LONG", setup_lane="RR_SETUP", kind="SWING",
        captured_at=datetime(2026, 11, 2, 17, 0), inputs_md="", sources=[], position_block="",
        tdir=tmp_path / "t1", raw_dir=tmp_path / "r1", reports_dir=tmp_path / "rep1",
    )
    assert writer_n["n"] == 1  # mechanical stop snap + ENTER->ARMED must NOT trigger a retry
    w1 = _json.loads((tmp_path / "rep1" / "SNAP1_watch_levels.json").read_text(encoding="utf-8"))
    assert w1["verdict"] == "STALK" and not w1.get("contract_failures")

    # 4. Failed plan (adversary rejects with no usable revision) must NOT carry horizon_1m_conflict
    fail_obj = {**snapped_obj, "horizons": {**snapped_obj["horizons"], "1M": {"stance": "UNFAVORABLE", "why": "chop"}}}
    monkeypatch.setattr(c, "_writer", lambda *a, **kw: _json.dumps(fail_obj))
    monkeypatch.setattr(c, "_llm", lambda *a, **kw: "FAIL: broken thesis [S0]")
    c._run_contract(
        "FAIL1", "2026-11-02", dw_r, side="LONG", setup_lane="RR_SETUP", kind="SWING",
        captured_at=datetime(2026, 11, 2, 17, 0), inputs_md="", sources=[], position_block="",
        tdir=tmp_path / "t2", raw_dir=tmp_path / "r2", reports_dir=tmp_path / "rep2",
    )
    w2 = _json.loads((tmp_path / "rep2" / "FAIL1_watch_levels.json").read_text(encoding="utf-8"))
    assert w2["verdict"] == "CASH_SKIP" and not w2.get("horizon_1m_conflict")


def test_synthetic_rr_limit_not_emitted_past_setup_stop():
    # SPY 2026-12-19 case: real short stop (ATR_CEILING_STOP 750.27) sits below
    # PINE_SHORT_TARGET + 2 * 1.25 * ATR (752.18) — do not invent a fake short past the stop.
    dw_spy = {
        "close": 727.39,
        "Short Entry Zone Bot": 729.85,
        "Short Entry Zone Top": 733.25,
        "Short Stop Loss": 740.06,
        "Short Target": 718.12,
    }
    reg_s = c.registry(dw_spy, 13.6161)
    assert reg_s["ATR_CEILING_STOP"]["price"] == 750.27
    assert "RR_CEILING_LIMIT" not in reg_s and "RR_CEILING_STOP" not in reg_s

    # Symmetric LONG case: target too close to zone low for 2:1 with a 1.25-ATR stop.
    dw_l = {
        "close": 100.0,
        "Long Entry Zone Bot": 98.0,
        "Long Entry Zone Top": 99.0,
        "Long Stop Loss": 96.0,
        "Long Target": 103.0,
    }
    reg_l = c.registry(dw_l, 5.0)
    assert "RR_FLOOR_LIMIT" not in reg_l and "RR_FLOOR_STOP" not in reg_l

    # AMZN borderline case: RR_CEILING_LIMIT (276.98) sits >1.0 ATR above short zone top (266.54).
    dw_amzn = {
        "close": 264.38,
        "Short Entry Zone Bot": 264.44,
        "Short Entry Zone Top": 266.54,
        "Short Stop Loss": 270.75,
        "Short Target": 255.96,
    }
    reg_a = c.registry(dw_amzn, 8.41)
    assert reg_a["PINE_SHORT_TARGET"]["price"] == 255.96
    assert reg_a["ATR_CEILING_STOP"]["price"] == 277.05
    assert "RR_CEILING_LIMIT" not in reg_a and "RR_CEILING_STOP" not in reg_a

    # LNG case: raw RR_FLOOR_LIMIT (307.36) above close (306.63) must not emit a LONG LIMIT above spot.
    dw_lng = {
        "close": 306.63,
        "Long Stop Loss": 296.16,
        "Long Target": 329.99,
    }
    reg_lng = c.registry(dw_lng, 8.47)
    assert reg_lng["PINE_TARGET"]["price"] == 329.99
    assert reg_lng["ATR_FLOOR_STOP"]["price"] == 296.04
    assert "RR_FLOOR_LIMIT" not in reg_lng


def test_wrong_if_ignores_stage_rvol_52w_and_dw_cites():
    dw_s = {
        "close": 50.0,
        "Short Entry Zone Bot": 50.5,
        "Short Entry Zone Top": 51.5,
        "Short Stop Loss": 55.0,
        "Short Target": 42.0,
        "RSI2 ATR14": 2.0,
    }
    reg_s = c.registry(dw_s, 2.0)
    for wi in (
        "Daily close above L:PINE_SHORT_STOP on RVOL >= 1.5 signals a Stage-4-to-Stage-1 transition",
        "Daily close above [L:PINE_SHORT_STOP] on RVOL above 1.0 proves Stage 4-to-1 repair",
        "Daily close above $55.00 (52W high) proves Stage-2 recovery [DW:MA 20 Fast]",
    ):
        o = {
            "side": "SHORT", "verdict": "ARMED", "veto": "NONE", "veto_fact": "",
            "entry": {"kind": "ZONE", "low": "PINE_SHORT_ZONE_LOW", "high": "PINE_SHORT_ZONE_HIGH"},
            "stop": "PINE_SHORT_STOP", "target_1": "PINE_SHORT_TARGET", "target_2": "",
            "scenarios": [], "earnings_stance": "NONE", "earnings_rationale": "",
            "thesis": ["fade bounce"], "case_against": ["squeeze risk"], "wrong_if": wi,
            "horizons": {k: {"stance": "FAVORABLE", "why": "short context"} for k in c.HORIZON_KEYS},
        }
        _, fails = _check(o, side="SHORT", dw=dw_s, reg=reg_s, sections=[("Quote", "close 50.0")], atr=2.0)
        assert not any("wrong_if" in f for f in fails), f"{wi!r} -> {fails}"

    # Real price below the short zone must still fail.
    o_bad = {
        "side": "SHORT", "verdict": "ARMED", "veto": "NONE", "veto_fact": "",
        "entry": {"kind": "ZONE", "low": "PINE_SHORT_ZONE_LOW", "high": "PINE_SHORT_ZONE_HIGH"},
        "stop": "PINE_SHORT_STOP", "target_1": "PINE_SHORT_TARGET", "target_2": "",
        "scenarios": [], "earnings_stance": "NONE", "earnings_rationale": "",
        "thesis": ["fade bounce"], "case_against": ["squeeze risk"],
        "wrong_if": "Daily close above $49.00 invalidates short.",
        "horizons": {k: {"stance": "FAVORABLE", "why": "short context"} for k in c.HORIZON_KEYS},
    }
    _, fails_bad = _check(o_bad, side="SHORT", dw=dw_s, reg=reg_s, sections=[("Quote", "close 50.0, low 49.0")], atr=2.0)
    assert any("wrong_if 49.0" in f for f in fails_bad)


def test_options_audit_ignores_zero_expiration_and_contract_defaults_not_run(tmp_path, monkeypatch):
    import json as _json

    md = (
        "```json:watch_levels\n"
        '{"options_menu": {"leaps": {"structure": "BULL_CALL_SPREAD", "expiration": "0.0", "summary": "deferred"},'
        ' "income_or_csp": {"structure": "CSP", "expiration": "1970-01-01", "summary": "deferred"}}}\n'
        "```"
    )
    findings = c.audit_independent_narrative(md, date_str="2026-12-21", dw={})
    assert not any("invalid expiration date" in f for f in findings)
    assert not any("< 180 DTE" in f for f in findings)

    # Deferred LEAPS with placeholder short expiry (e.g. 2027-02-19, 60 DTE) must not trigger < 180 DTE false alarm.
    md_def = (
        "```json:watch_levels\n"
        '{"options_menu": {"leaps": {"structure": "LONG_CALL", "expiration": "2027-02-19",'
        ' "long_strike": 0.0, "target_debit": 0.0, "summary": "deferred — no >=180 DTE chain fetched"}}}\n'
        "```"
    )
    assert not any("< 180 DTE" in f for f in c.audit_independent_narrative(md_def, date_str="2026-12-21", dw={}))

    # Non-deferred 60-DTE LEAPS with real strike/debit must still be flagged.
    md_bad_leaps = (
        "```json:watch_levels\n"
        '{"options_menu": {"leaps": {"structure": "LONG_CALL", "expiration": "2027-02-19",'
        ' "long_strike": 100.0, "target_debit": 5.0, "summary": "active LEAPS"}}}\n'
        "```"
    )
    assert any("< 180 DTE" in f for f in c.audit_independent_narrative(md_bad_leaps, date_str="2026-12-21", dw={}))

    # Structural 200-day / 200 SMA numbers keep cross-section fallback (matching _specific docstring).
    rows_200, fails_200 = c.trace(
        "vs_alternatives", "above the 200-day average [S1]",
        [("Code facts", "MA 200 Slow 90.00"), ("Fundamentals", "Q3 revenue $1,234.5M")],
        DW, c.registry(DW, ATR),
    )
    assert fails_200 == [] and rows_200[0]["number"] == "200" and rows_200[0]["fell_back"] is True

    # Deterministic failure before adversary runs -> adversary must be NOT_RUN (not fake FAIL)
    # and passed source_links must populate report.json["sources"].
    bad_obj = {
        "side": "LONG", "verdict": "CASH_SKIP", "veto": "NONE", "veto_fact": "",
        "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
        "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "", "scenarios": [],
        "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["x"], "case_against": ["y"],
        "horizons": {k: {"stance": "FAVORABLE", "why": "ok"} for k in c.HORIZON_KEYS},
    }
    monkeypatch.setattr(c, "_writer", lambda *a, **kw: _json.dumps(bad_obj))
    monkeypatch.setattr(c, "_llm", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("adversary must not run")))
    monkeypatch.setattr("src.tracking.watch_manager.upsert_watch_target", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.sync_suggested_trades_from_watch_targets", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.options_menu.attach_options_menu", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.scenario_plans.cancel_unfilled", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.order_ticket.void_ticket", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.log_rejected_plan", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.append_suggestion", lambda *a, **kw: None)
    monkeypatch.setattr(c, "atr_from_bars", lambda *a, **kw: ATR)
    monkeypatch.setattr("src.clients.earnings_client.resolve_next_earnings_date", lambda *a, **kw: (None, None))
    monkeypatch.setattr("src.clients.earnings_client.trading_days_to_earnings", lambda *a, **kw: None, raising=False)

    links = [{"title": "Example News", "url": "https://example.com/article", "topic": "results"}]
    c._run_contract(
        "NR1", "2026-12-21", DW, side="LONG", setup_lane="RR_SETUP", kind="SWING",
        captured_at=datetime(2026, 12, 21, 9, 0), inputs_md="", sources=[], position_block="",
        tdir=tmp_path / "t", raw_dir=tmp_path / "r", reports_dir=tmp_path / "rep",
        source_links=links,
    )
    rep = _json.loads((tmp_path / "rep" / "NR1_report.json").read_text(encoding="utf-8"))
    assert rep["audit"]["adversary"] == "NOT_RUN"
    assert len(rep["sources"]) == 1
    assert rep["sources"][0]["url"] == "https://example.com/article"


def test_forming_bar_registry_and_watch_levels_bar_date(tmp_path, monkeypatch):
    import csv as _csv
    import json as _json

    prev_bar = {
        "time": "2026-12-23", "open": "99", "high": "101", "low": "95", "close": "96",
        "Long Entry Zone Bot": "95", "Long Entry Zone Top": "97",
        "Long Stop Loss": "92", "Long Target": "108",
        "Short Entry Zone Bot": "102", "Short Entry Zone Top": "104",
        "Short Stop Loss": "106", "Short Target": "90",
    }
    form_bar = {
        "time": "2026-12-24", "open": "98", "high": "100", "low": "97", "close": "99",
        "Long Entry Zone Bot": "97.5", "Long Entry Zone Top": "99.5",
        "Long Stop Loss": "96", "Long Target": "115",
        "Short Entry Zone Bot": "101", "Short Entry Zone Top": "103",
        "Short Stop Loss": "105", "Short Target": "88",
    }
    dw_form = {**DW, **form_bar, "bar_date": "2026-12-24"}
    reg_form = c.registry(dw_form, ATR, [prev_bar, form_bar], forming=True)
    assert reg_form["PINE_STOP"]["price"] == 92.0 and reg_form["PINE_TARGET"]["price"] == 108.0
    assert reg_form["PINE_ZONE_LOW"]["price"] == 95.0 and reg_form["PINE_ZONE_HIGH"]["price"] == 97.0
    assert reg_form["PINE_SHORT_STOP"]["price"] == 106.0 and reg_form["PINE_SHORT_TARGET"]["price"] == 90.0

    reg_closed = c.registry(dw_form, ATR, [prev_bar, form_bar], forming=False)
    assert reg_closed["PINE_STOP"]["price"] == 96.0 and reg_closed["PINE_TARGET"]["price"] == 115.0

    # _run_contract saves levels_bar_date of the closed bar in watch_levels.json when forming=True
    csv_fp = tmp_path / "r" / "FM1" / "FM1_datawindow.csv"
    csv_fp.parent.mkdir(parents=True, exist_ok=True)
    with csv_fp.open("w", newline="", encoding="utf-8") as fh:
        w = _csv.DictWriter(fh, fieldnames=list(prev_bar.keys()))
        w.writeheader()
        w.writerows([prev_bar, form_bar])
    bad_obj = {
        "side": "LONG", "verdict": "CASH_SKIP", "veto": "NONE", "veto_fact": "",
        "entry": {"kind": "ZONE", "low": "PINE_ZONE_LOW", "high": "PINE_ZONE_HIGH"},
        "stop": "PINE_STOP", "target_1": "PINE_TARGET", "target_2": "", "scenarios": [],
        "earnings_stance": "NONE", "earnings_rationale": "", "thesis": ["x"], "case_against": ["y"],
        "horizons": {k: {"stance": "FAVORABLE", "why": "ok"} for k in c.HORIZON_KEYS},
    }
    monkeypatch.setattr(c, "_writer", lambda *a, **kw: _json.dumps(bad_obj))
    monkeypatch.setattr("src.tracking.watch_manager.upsert_watch_target", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.sync_suggested_trades_from_watch_targets", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.options_menu.attach_options_menu", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.scenario_plans.cancel_unfilled", lambda *a, **kw: None)
    monkeypatch.setattr("src.logic.order_ticket.void_ticket", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.log_rejected_plan", lambda *a, **kw: None)
    monkeypatch.setattr("src.tracking.suggestions_ledger.append_suggestion", lambda *a, **kw: None)
    monkeypatch.setattr(c, "atr_from_bars", lambda *a, **kw: ATR)
    monkeypatch.setattr("src.clients.earnings_client.resolve_next_earnings_date", lambda *a, **kw: (None, None))
    monkeypatch.setattr("src.clients.earnings_client.trading_days_to_earnings", lambda *a, **kw: None, raising=False)
    c._run_contract(
        "FM1", "2026-12-24", dw_form, side="LONG", setup_lane="RR_SETUP", kind="NEW",
        captured_at=datetime(2026, 12, 24, 11, 0), inputs_md="", sources=[], position_block="",
        tdir=tmp_path / "t", raw_dir=tmp_path / "r", reports_dir=tmp_path / "rep", csv_path=csv_fp,
    )
    wl = _json.loads((tmp_path / "rep" / "FM1_watch_levels.json").read_text(encoding="utf-8"))
    assert wl["bar_forming"] is True
    assert wl["levels_bar_date"] == "2026-12-23"


def test_live_ok_min_stop_distance_and_rsi2_exempt():
    # Tight 0.08% stop: live=100.0, stop=99.92, target_1=105.0 (high R:R but < 0.5% stop distance)
    dw_tight = {**DW, "close": 100.0, "Long Entry Zone Bot": 99.95, "Long Entry Zone Top": 100.1,
                "Long Stop Loss": 99.92, "Long Target": 105.0}
    reg_tight = c.registry(dw_tight, 0.05)
    _, fails_tight = _check(_obj(verdict="ENTER"), reg=reg_tight, dw=dw_tight, atr=0.05,
                            forming=True, state="ACTIONABLE", live=100.0, setup_lane="RR_SETUP")
    assert any("forming" in f for f in fails_tight)

    # 0.6% stop: live=100.0, stop=99.40, target_1=105.0 -> passes live_ok
    dw_ok = {**DW, "close": 100.0, "Long Entry Zone Bot": 99.5, "Long Entry Zone Top": 100.1,
             "Long Stop Loss": 99.40, "Long Target": 105.0}
    reg_ok = c.registry(dw_ok, 0.4)
    _, fails_ok = _check(_obj(verdict="ENTER"), reg=reg_ok, dw=dw_ok, atr=0.4,
                         forming=True, state="ACTIONABLE", live=100.0, setup_lane="RR_SETUP")
    assert not any("forming" in f for f in fails_ok)

    # RSI2 (NEXT_OPEN / setup_lane="RSI2") is unaffected by the 0.5% minimum stop distance
    _, fails_rsi2 = _check(_obj(verdict="ENTER"), reg=reg_tight, dw=dw_tight, atr=0.05,
                           forming=True, state="ACTIONABLE", live=100.0, setup_lane="RSI2")
    assert not any("forming" in f for f in fails_rsi2)


