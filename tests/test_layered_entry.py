from src.logic.layered_entry import build_layers, layers_markdown, layers_text


def test_rklb_2026_10_26_gets_a_starter():
    """RKLB: spot 53.82, zone 52.40-53.37, stop 51.04, T1 63.12. The zone top missed by 20c and the
    stock ran +10%; R:R at market was 3.35, so the plan must start a position now."""
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    assert lay["mode"] == "STARTER_PLUS_LIMITS"
    assert lay["rr_at_market"] == 3.35
    kinds = [t["type"] for t in lay["tranches"]]
    prices = [t["price"] for t in lay["tranches"]]
    assert kinds == ["MARKET", "LIMIT", "LIMIT"]
    assert prices == [53.82, 53.37, 52.40]
    assert lay["tranches"][0]["limit_cap"] == 54.07
    assert lay["risk_usd_if_all_fill"] <= 500
    assert all(t["shares"] == lay["tranches"][0]["shares"] for t in lay["tranches"])


def test_low_rr_at_market_is_limits_only():
    lay = build_layers(107.54, 105.80, 106.99, 104.50, 110.20, atr=2.9, risk_budget_usd=500)
    assert lay["rr_at_market"] < 1.5
    assert lay["mode"] == "LIMITS_ONLY"
    assert [t["type"] for t in lay["tranches"]] == ["LIMIT", "LIMIT", "LIMIT"]
    assert [t["price"] for t in lay["tranches"]] == [106.99, 106.39, 105.80]


def test_earnings_inside_block_window_has_no_starter():
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500,
                       earnings_days=0, earnings_block_days=7)
    assert lay["mode"] == "LIMITS_ONLY"
    assert "earnings" in lay["why"]


def test_spot_inside_zone_only_layers_below_spot():
    lay = build_layers(52.90, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    assert [t["type"] for t in lay["tranches"]] == ["MARKET", "LIMIT"]
    assert all(t["price"] <= 52.90 for t in lay["tranches"])


def test_no_layers_for_broken_geometry_or_spot_through_stop():
    assert build_layers(50.90, 52.40, 53.37, 51.04, 63.12, 2.5, 500) is None   # spot under stop
    assert build_layers(64.00, 52.40, 53.37, 51.04, 63.12, 2.5, 500) is None   # spot over T1
    assert build_layers(53.82, 52.40, 53.37, 53.50, 63.12, 2.5, 500) is None   # stop inside zone
    assert build_layers(53.82, None, 53.37, 51.04, 63.12, 2.5, 500) is None    # missing level


def test_averaging_down_never_exceeds_the_risk_budget():
    lay = build_layers(200.0, 190.0, 195.0, 180.0, 260.0, atr=6.0, risk_budget_usd=500)
    assert lay["risk_usd_if_all_fill"] <= 500
    assert lay["total_shares"] == 3 * lay["tranches"][0]["shares"]


def test_text_and_markdown_render():
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    assert layers_text(lay).startswith("LAYERED ")
    md = layers_markdown(lay, "RKLB")
    # The label is the LIVE measurement registry badge (MEASURED · ..R · n=.. / FWD LOG · n=x/200),
    # never a hardcoded UNMEASURED string.
    assert "BUY NOW" in md and (lay["label"] in md)
    assert lay["label"].startswith(("MEASURED", "FWD LOG", "BLOCKED", "CONTEXT"))
    assert "display only" in layers_markdown(lay, "RKLB", rejected=True)


def test_ticket_carries_layers_and_total_risk(monkeypatch):
    from src.logic import order_ticket

    monkeypatch.setattr(order_ticket, "ticket_blocker", lambda *a, **k: None)
    monkeypatch.setattr(order_ticket, "price_option", lambda *a: (None, "no option"))
    sp = {"tactical_stop": 51.04, "target_1": 63.12, "entry_zone_low": 52.40, "entry_zone_high": 53.37}
    sp["layers"] = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500)
    w = {"ticker": "RKLB", "side": "LONG", "verdict": "STALK", "actionable": 1, "setup_lane": "JUDGE",
         "levels_source": "llm", "shares_plan": sp, "options_plan": {}}
    t = order_ticket.build_ticket(w, spot=53.82, date_str="2026-10-26")
    assert t["order_type"] == "LAYERED"
    assert t["qty"] == sp["layers"]["total_shares"]
    assert t["risk_usd"] == sp["layers"]["risk_usd_if_all_fill"]
    txt = order_ticket.ticket_text(t)
    assert "now (cap 54.07)" in txt and "@ 53.37" in txt and "@ 52.4" in txt


# --- position target sizing (held names) ---------------------------------------------------

from src.logic.layered_entry import cap_layers_to_position, layers_line


def _googl_layers():
    # GOOGL 2026-10-29 research: limits only (R:R at market 1.28), stop repaired to 258.17
    return build_layers(282.82, 265.64, 268.31, 258.17, 312.38, atr=10.675, risk_budget_usd=500)


def test_held_name_is_sized_to_the_gap_to_target():
    lay = cap_layers_to_position(_googl_layers(), held=191.8084, target=200)
    assert lay["total_shares"] == 8
    assert [t["shares"] for t in lay["tranches"]] == [3, 3, 2]
    assert lay["tranches"][0]["price"] == 268.31
    assert "200" in lay["why"] and "add 8" in lay["position_note"]


def test_at_target_means_no_adds():
    lay = cap_layers_to_position(_googl_layers(), held=200.0, target=200)
    assert lay["mode"] == "AT_TARGET" and lay["tranches"] == [] and lay["total_shares"] == 0
    assert "no adds" in layers_line(lay)
    assert "no adds" in layers_markdown(lay, "GOOGL")


def test_small_gap_fills_top_tranche_first():
    lay = cap_layers_to_position(_googl_layers(), held=198.6, target=200)
    assert lay["total_shares"] == 1 and len(lay["tranches"]) == 1 and lay["tranches"][0]["price"] == 268.31


def test_not_held_or_no_target_leaves_plan_unchanged():
    base = _googl_layers()
    assert cap_layers_to_position(base, held=0, target=200) == base
    assert cap_layers_to_position(base, held=None, target=None) == base
    held_no_target = cap_layers_to_position(base, held=50, target=None)
    assert held_no_target["total_shares"] == base["total_shares"]
    assert "no target" in held_no_target["position_note"]


# --- stop repair measured from the lowest fill (GOOGL 2026-10-29 gate rejection) ------------

def test_repair_widens_stop_below_zone_low_so_the_gate_passes():
    from src.logic import order_ticket

    sp = {"tactical_stop": 260.30, "target_1": 312.38, "entry_zone_low": 265.64, "entry_zone_high": 268.31}
    notes = order_ticket.repair_long_shares_plan(sp, close=282.82, atr=10.675, pine_stop=True)
    assert sp["tactical_stop"] == 252.30          # 265.64 - 1.25 * 10.675 (STOP_ATR_MIN = 1.25)
    assert any("lowest fill" in n for n in notes)
    assert "repair_rejected" not in sp


def test_binding_block_carries_the_layered_line():
    from src.logic import report_consistency as rc

    lay = cap_layers_to_position(_googl_layers(), held=191.8084, target=200)
    wd = {"levels_source": "pine", "level_gate_rejected": True,
          "shares_plan": {"entry_zone_low": 265.64, "entry_zone_high": 268.31, "tactical_stop": 258.17,
                          "target_1": 312.38, "layers": lay}}
    blk = rc.binding_block(wd, [], {})
    assert "🪜 Layered entry: LAYERED 8: 3 @ 268.31 + 3 @ 266.98 + 2 @ 265.64" in blk
    assert "display only" in blk


def test_stateful_tranche_engine_and_alpha_upgrades(tmp_path, monkeypatch):
    """End-to-end offline tests for stateful L1/L2/L3 recalibration, invariants, level_engine disarm,
    watch_manager sync protection, alpha queue ranking, close-only 1.5R breaker, and regime_snapshot."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.logic.layered_entry import evaluate_and_recalibrate_layers
    from src.tracking.level_engine import build_armed_levels
    from src.logic.data_window_filter import deep_research_sort_key
    from src.tracking.execution_validator import evaluate_setup_lifecycle_bars

    ET = ZoneInfo("America/New_York")
    now_rth = datetime(2026, 11, 23, 10, 30, tzinfo=ET)
    confirmed_5m = [
        {"low": 98.30, "high": 98.80, "close": 98.50},
        {"low": 98.20, "high": 98.70, "close": 98.60},  # pivot low bar (high=98.70)
        {"low": 98.40, "high": 98.90, "close": 98.75},
        {"low": 98.60, "high": 99.10, "close": 98.95},  # 2 bars off low, close > 98.70 -> CONFIRMED
    ]

    lay0 = build_layers(105.0, 97.68, 98.40, 93.00, 115.0, atr=3.0, risk_budget_usd=500, stage=2, pyramid=True)
    init_stop = lay0["initial_stop"]
    assert init_stop == 93.00 and len(lay0["tranches"]) == 3

    # 1. Opening-10m noise guard (09:35 ET) holds off on dip entries
    early = evaluate_and_recalibrate_layers("EW", lay0, 98.30, daily_atr=3.0, now_et=datetime(2026, 11, 23, 9, 35, tzinfo=ET))
    assert early["action"] == "HOLD_OPENING_NOISE" and early["changed"] is False

    # 2. Waterfall through L1 (RVOL 2.6x, -0.25 ATR past L1, no 5m bounce) -> DEFER L1 & roll into L2 <= 1R
    wf = evaluate_and_recalibrate_layers("EW", lay0, 97.60, daily_atr=3.0, rvol=2.6, now_et=now_rth)
    assert wf["action"] == "DEFER_WATERFALL" and wf["changed"] is True
    assert wf["layers"]["tranches"][0]["status"] == "DEFERRED"
    assert wf["layers"]["risk_usd_if_all_fill"] <= 500.0 + 1e-6
    # level_engine must disarm the DEFERRED L1 rung automatically
    kinds_after_defer = [lv.kind for lv in build_armed_levels({"layers": wf["layers"], "tactical_stop": 93.0, "target_1": 115.0})]
    assert "LAYER_1" not in kinds_after_defer and "LAYER_2" in kinds_after_defer

    # 3. Clean normal pullback into L1 -> FILLED, then deeper L2 fill with 5m confirmation -> recalibrates T1 >= 1.5R, stop NEVER drops!
    r1 = evaluate_and_recalibrate_layers("EW", lay0, 98.40, daily_atr=3.0, rvol=1.1, now_et=now_rth)
    assert r1["action"] == "FILL_TRANCHE" and r1["layers"]["filled_shares"] == lay0["tranches"][0]["shares"]
    assert r1["layers"]["stop"] >= init_stop
    l2_px = r1["layers"]["tranches"][1]["price"]
    conf_l2 = [
        {"low": l2_px - 0.1, "high": l2_px + 0.3, "close": l2_px + 0.05},
        {"low": l2_px - 0.2, "high": l2_px + 0.2, "close": l2_px + 0.10},
        {"low": l2_px, "high": l2_px + 0.4, "close": l2_px + 0.25},
        {"low": l2_px + 0.1, "high": l2_px + 0.5, "close": l2_px + 0.35},
    ]
    r2 = evaluate_and_recalibrate_layers("EW", r1["layers"], l2_px, bars_5m=conf_l2, daily_atr=3.0, daily_ema20=102.0, now_et=now_rth)
    assert r2["action"] == "FILL_TRANCHE" and r2["layers"]["stop"] == init_stop  # one-way stop ratchet!
    b_avg = r2["layers"]["blended_avg"]
    assert r2["layers"]["target_1"] >= round(b_avg + 1.5 * (b_avg - init_stop), 2) - 0.02
    assert r2["layers"]["open_risk_usd"] <= 500.0 + 1e-6

    # 4. +1.0R pump after L1 fill -> ratchets stop to breakeven, cancels deep L2/L3, arms house-money add if >=2R
    r_pump = evaluate_and_recalibrate_layers("EW", r1["layers"], 104.0, daily_atr=3.0, target_2=122.0, now_et=now_rth)
    assert r_pump["action"] == "RATCHET_BE" and r_pump["layers"]["stop"] == 98.40
    assert r_pump["layers"]["tranches"][1]["status"] == "CANCELED"

    # 5. T1 hit -> scales 50% and trails runner stop to +0.5R
    r_t1 = evaluate_and_recalibrate_layers("EW", r_pump["layers"], 115.20, daily_atr=3.0, now_et=now_rth)
    assert r_t1["action"] == "SCALE_T1" and r_t1["layers"]["scaled_50_at_t1"] is True
    assert r_t1["layers"]["stop"] > 98.40 and r_t1["layers"]["realized_r"] > 0

    # 6. Fresh adverse news veto -> ABORT cancels unfilled rungs & flags scratch on filled probe
    r_veto = evaluate_and_recalibrate_layers("EW", r1["layers"], 97.90, veto_reason="SEC probe 8-K", now_et=now_rth)
    assert r_veto["action"] == "ABORT_EXIT" and r_veto["alert_type"] == "TRANCHE_ABORT_VETO"
    assert all(tr["status"] != "ARMED" for tr in r_veto["layers"]["tranches"])

    # 7. 6-bar time-decay review cancels lower adds when flat/red after 6 bars
    stalled = {**r1["layers"], "bars_since_fill": 6}
    r_time = evaluate_and_recalibrate_layers("EW", stalled, 98.60, daily_atr=3.0, now_et=now_rth)
    assert r_time["action"] == "TIME_DECAY_REVIEW" and r_time["alert_type"] == "TRANCHE_TIME_REVIEW"

    # 8. Alpha-ranked deep_research_sort_key: Quiet Base + RS Leader outranks Falling Knife
    quiet_leader = {"triage": "PASS", "chosen_side": "long", "ret_10d": 1.2, "ext_pct": -2.0, "rel10_pre": 0.04, "iv_rank": 22.0, "rr_at_market": 2.2}
    falling_knife = {"triage": "PASS", "chosen_side": "long", "ret_10d": -12.5, "ext_pct": -14.0, "rel10_pre": -0.08, "iv_rank": 75.0, "rr_at_market": 2.2}
    assert deep_research_sort_key(quiet_leader) > deep_research_sort_key(falling_knife)

    # 9. Close-only stop with 1.5R catastrophic breaker: survives a -1.1R wick that closes above stop, cuts a -1.6R crash!
    import pandas as pd
    bars_wick = pd.DataFrame([
        {"open": 100.0, "high": 101.0, "low": 99.5, "close": 100.0},
        {"open": 100.0, "high": 100.5, "low": 94.5, "close": 98.5},  # wick below 95 stop (-1.1R), closes 98.5 -> survives!
        {"open": 98.5, "high": 111.0, "low": 98.0, "close": 110.5},  # rallies to 110 T1 -> TARGET_HIT!
    ], index=pd.to_datetime(["2026-11-10", "2026-11-11", "2026-11-12"]))
    ev_wick = evaluate_setup_lifecycle_bars(
        bars_wick, setup_date="2026-11-09", side="LONG", entry_type="LIMIT",
        entry_low=99.0, entry_high=100.5, stop_loss=95.0, target_1=110.0,
        close_only_stop=True, catastrophic_r=1.5,
    )
    assert ev_wick["status"] == "TARGET_HIT"

    bars_crash = pd.DataFrame([
        {"open": 100.0, "high": 101.0, "low": 99.5, "close": 100.0},
        {"open": 99.0, "high": 99.5, "low": 92.0, "close": 96.0},   # -1.6R intraday crash <= 92.5 -> circuit breaker cuts!
    ], index=pd.to_datetime(["2026-11-10", "2026-11-11"]))
    ev_crash = evaluate_setup_lifecycle_bars(
        bars_crash, setup_date="2026-11-09", side="LONG", entry_type="LIMIT",
        entry_low=99.0, entry_high=100.5, stop_loss=95.0, target_1=110.0,
        close_only_stop=True, catastrophic_r=1.5,
    )
    assert ev_crash["status"] == "STOP_BREACHED"

    # 10. Tight-stop guard (CoreWeave-style $5.82 ATR with limit only $1.85 off stop -> 0.31 ATR rejected by pyramid!)
    crwv_tight = build_layers(49.0, 46.28, 46.74, 44.89, 60.0, atr=5.82, risk_budget_usd=500, stage=2, pyramid=True)
    assert crwv_tight is None or all((t["price"] - 44.89) >= 0.50 * 5.82 for t in crwv_tight["tranches"])

    # 11. Defined-risk debit vertical (stop_loss=0.0) survives an NVDA-style -17% Friday crash and hits T1 on Monday!
    nvda_whipsaw = pd.DataFrame([
        {"open": 152.9, "high": 158.1, "low": 145.7, "close": 146.0},  # Nov 19 fills @ 150.01
        {"open": 143.5, "high": 143.7, "low": 124.5, "close": 125.6},  # Nov 20 -17% CEO resignation dump
        {"open": 167.0, "high": 171.5, "low": 157.0, "close": 165.2},  # Nov 23 +31.5% snapback -> T1 $170 HIT!
    ], index=pd.to_datetime(["2026-11-19", "2026-11-20", "2026-11-23"]))
    ev_spread = evaluate_setup_lifecycle_bars(
        nvda_whipsaw, setup_date="2026-11-18", side="LONG", entry_type="LIMIT",
        entry_low=147.59, entry_high=150.01, stop_loss=0.0, target_1=170.0,
    )
    assert ev_spread["status"] == "TARGET_HIT" and ev_spread["was_filled"] is True

    # 12. MARKET starter fills cleanly up to limit_cap, and bars_since_fill auto-computes from filled_at!
    lay_mkt = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500, stage=2, pyramid=True)
    assert lay_mkt["tranches"][0]["type"] == "MARKET"
    cap_px = lay_mkt["tranches"][0]["limit_cap"]
    m_fill = evaluate_and_recalibrate_layers("RKLB", lay_mkt, round(cap_px - 0.02, 2), daily_atr=2.5, rvol=1.1, now_et=datetime(2026, 11, 10, 10, 30, tzinfo=ET))
    assert m_fill["action"] == "FILL_TRANCHE" and m_fill["layers"]["filled_shares"] > 0
    # 7 business days later still flat -> auto-computed bars_since_fill >= 6 fires TIME_DECAY_REVIEW!
    m_time = evaluate_and_recalibrate_layers("RKLB", m_fill["layers"], round(cap_px, 2), daily_atr=2.5, now_et=datetime(2026, 11, 20, 10, 30, tzinfo=ET))
    assert m_time["action"] == "TIME_DECAY_REVIEW" and m_time["layers"]["bars_since_fill"] >= 6


def test_arrival_catalyst_check_strict_verdicts_grounding_and_cache(tmp_path):
    """Strict 3-verdict arrival_catalyst_check: zero-news bypass, verbatim post-t1 headline verification,
    anti-hallucination downgrade, CATALYST_WAIT deferral, LLM outage fail-safe, and SHA-1 caching."""
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.logic.layered_entry import _ARRIVAL_CACHE_MEM, arrival_catalyst_check, evaluate_and_recalibrate_layers

    _ARRIVAL_CACHE_MEM.clear()
    cache_fp = tmp_path / "arrival_cache.json"
    ET = ZoneInfo("America/New_York")
    now_rth = datetime(2026, 11, 23, 10, 30, tzinfo=ET)
    calls = {"n": 0}

    # 1. Zero post-t1 news -> instant THESIS_INTACT, zero LLM calls
    r0 = arrival_catalyst_check("NVDA", "2026-11-18", "", llm_fn=lambda s, u: (_ for _ in ()).throw(AssertionError("should not call LLM")), cache_path=cache_fp)
    assert r0["verdict"] == "THESIS_INTACT" and r0["llm_called"] is False

    # 2. Verbatim post-t1 adverse headline -> THESIS_BROKEN -> triggers ABORT inside evaluate_and_recalibrate_layers
    news_bad = "2026-11-20: NVIDIA CEO Jensen Huang resigns effective immediately amid board dispute."
    def _llm_broken(sys_p, usr_p):
        calls["n"] += 1
        return json.dumps({
            "verdict": "THESIS_BROKEN",
            "cited_headline": "NVIDIA CEO Jensen Huang resigns effective immediately",
            "reason": "Sudden CEO departure invalidates leadership thesis",
        })
    r_bad = arrival_catalyst_check("NVDA", "2026-11-18", news_bad, llm_fn=_llm_broken, cache_path=cache_fp)
    assert r_bad["verdict"] == "THESIS_BROKEN" and r_bad["grounded"] is True and calls["n"] == 1
    # SHA-1 cache hit: identical headlines must NOT call LLM again
    r_bad_cached = arrival_catalyst_check("NVDA", "2026-11-18", news_bad, llm_fn=_llm_broken, cache_path=cache_fp)
    assert r_bad_cached["cached"] is True and r_bad_cached["verdict"] == "THESIS_BROKEN" and calls["n"] == 1

    lay0 = build_layers(105.0, 97.68, 98.40, 93.00, 115.0, atr=3.0, risk_budget_usd=500, stage=2, pyramid=True)
    ab = evaluate_and_recalibrate_layers("NVDA", lay0, 98.40, daily_atr=3.0, catalyst_check=r_bad, now_et=now_rth)
    assert ab["action"] == "ABORT_CANCEL" and ab["alert_type"] == "TRANCHE_ABORT_VETO"
    assert all(tr["status"] == "CANCELED" for tr in ab["layers"]["tranches"])

    # 3. Hallucinated / red-candle panic THESIS_BROKEN (citation NOT in news) -> code REJECTS & downgrades to THESIS_INTACT!
    news_noise = "2026-11-21: Semiconductor stocks slip 2% alongside broader Nasdaq pullback."
    def _llm_hallucinate(sys_p, usr_p):
        return json.dumps({
            "verdict": "THESIS_BROKEN",
            "cited_headline": "Company files emergency bankruptcy protection",
            "reason": "Stock dropped to L1, momentum looks weak",
        })
    r_hal = arrival_catalyst_check("NVDA", "2026-11-18", news_noise, llm_fn=_llm_hallucinate, cache_path=cache_fp)
    assert r_hal["verdict"] == "THESIS_INTACT" and r_hal["grounded"] is False and "ungrounded" in r_hal["reason"]
    ok_fill = evaluate_and_recalibrate_layers("NVDA", lay0, 98.40, daily_atr=3.0, rvol=1.1, catalyst_check=r_hal, now_et=now_rth)
    assert ok_fill["action"] == "FILL_TRANCHE"

    # 4. CATALYST_WAIT -> holds fire on L1 without 5m pivot; fills cleanly once 5m pivot confirms!
    news_rumor = "2026-11-21: Unconfirmed report suggests export curbs may expand next month."
    r_wait = arrival_catalyst_check(
        "NVDA", "2026-11-18", news_rumor,
        llm_fn=lambda s, u: json.dumps({"verdict": "CATALYST_WAIT", "cited_headline": "Unconfirmed report suggests export curbs", "reason": "Await 5m buyer confirmation"}),
        cache_path=cache_fp,
    )
    assert r_wait["verdict"] == "CATALYST_WAIT"
    w_res = evaluate_and_recalibrate_layers("NVDA", lay0, 98.40, daily_atr=3.0, rvol=1.0, catalyst_check=r_wait, now_et=now_rth)
    assert w_res["action"] == "WAIT_5M_PIVOT" and w_res["changed"] is False
    conf_5m = [
        {"low": 98.20, "high": 98.60, "close": 98.45},
        {"low": 98.10, "high": 98.50, "close": 98.40},
        {"low": 98.35, "high": 98.75, "close": 98.65},
        {"low": 98.55, "high": 98.95, "close": 98.85},
    ]
    w_ok = evaluate_and_recalibrate_layers("NVDA", lay0, 98.40, bars_5m=conf_5m, daily_atr=3.0, rvol=1.0, catalyst_check=r_wait, now_et=now_rth)
    assert w_ok["action"] == "FILL_TRANCHE"

    # 5. LLM outage -> fails safe to THESIS_INTACT (never blocks valid L1 entry)
    r_err = arrival_catalyst_check(
        "NVDA", "2026-11-18", "2026-11-22: Routine conference presentation announced.",
        llm_fn=lambda s, u: (_ for _ in ()).throw(ConnectionError("local LLM down")),
        cache_path=cache_fp,
    )
    assert r_err["verdict"] == "THESIS_INTACT" and r_err.get("llm_unavailable") is True

    # 6. Pre-t1 stale headline (< plan_date) is stripped BEFORE LLM -> zero LLM call, never aborts on old news!
    r_old = arrival_catalyst_check(
        "NVDA", "2026-11-18", "[2026-11-10] Old pre-plan CEO rumor from last week.",
        llm_fn=lambda s, u: (_ for _ in ()).throw(AssertionError("stale pre-plan news must be stripped")),
        cache_path=cache_fp,
    )
    assert r_old["verdict"] == "THESIS_INTACT" and r_old["llm_called"] is False

    # 7. Repeated ABORT poll is idempotent (ALREADY_ABORTED, changed=False) and safe even if blended_avg is None!
    ab2 = evaluate_and_recalibrate_layers("NVDA", ab["layers"], 97.50, daily_atr=3.0, catalyst_check=r_bad, now_et=now_rth)
    assert ab2["action"] == "ALREADY_ABORTED" and ab2["changed"] is False
    corrupt_lay = {**lay0, "filled_shares": 10, "blended_avg": None}
    ab_none_basis = evaluate_and_recalibrate_layers("NVDA", corrupt_lay, 97.50, daily_atr=3.0, catalyst_check=r_bad, now_et=now_rth)
    assert ab_none_basis["action"] == "ABORT_EXIT" and "basis n/a" in ab_none_basis["message"]

    # 8. V-shaped intraday flush (>0.25 ATR below L1, still above stop) + 2-bar reclaim now CONFIRMS instead of FAILED!
    v_flush_5m = [
        {"low": 97.20, "high": 98.50, "close": 97.40},  # deep flush -1.00 below L1=98.40, still > stop=93.00!
        {"low": 97.10, "high": 98.10, "close": 97.90},  # pivot low bar (high=98.10)
        {"low": 97.80, "high": 98.40, "close": 98.25},  # bar 1 off low
        {"low": 98.15, "high": 98.70, "close": 98.55},  # bar 2 off low, close > 98.10 -> CONFIRMED!
    ]
    v_ok = evaluate_and_recalibrate_layers("NVDA", lay0, 98.35, bars_5m=v_flush_5m, daily_atr=3.0, rvol=2.5, catalyst_check=r_wait, now_et=now_rth)
    assert v_ok["action"] == "FILL_TRANCHE"

    # 9. L2 dip-add with bars_5m=None & missing/elevated RVOL waits for 5m confirmation instead of blindly filling!
    l2_px = v_ok["layers"]["tranches"][1]["price"]
    l2_no_bars = evaluate_and_recalibrate_layers("NVDA", v_ok["layers"], l2_px, bars_5m=None, daily_atr=3.0, rvol=1.8, now_et=now_rth)
    assert l2_no_bars["action"] == "WAIT_5M_PIVOT"


def test_empirical_registry_sqlite_sync_and_iron_condor_db_scoring(tmp_path, monkeypatch):
    """Verify empirical_rule_registry syncs all rules/vehicles into SQLite and IRON_CONDOR rows
    recorded via record_index_trade_to_audit() are scored accurately in suggested_trades_audit."""
    import sqlite3
    import pandas as pd
    from src.tracking.forward_log import sync_empirical_registry_to_db
    from src.tracking import suggested_trades_auditor as sta
    from src.tracking import watch_manager as wm

    db_p = tmp_path / "emp_test.db"
    def _mk_conn():
        c = sqlite3.connect(str(db_p))
        c.row_factory = sqlite3.Row
        return c
    monkeypatch.setattr(wm, "_get_connection", _mk_conn)
    monkeypatch.setattr(sta, "_get_connection", _mk_conn)
    wm.init_watch_db()

    # 1. Sync empirical_rule_registry table into SQLite
    with sqlite3.connect(str(db_p)) as conn:
        n_synced = sync_empirical_registry_to_db(conn)
        conn.commit()
        assert n_synced >= 14
        ic_row = conn.execute("SELECT status, measured, sample_n FROM empirical_rule_registry WHERE rule_name = 'INDEX_0DTE_CONDOR'").fetchone()
        assert ic_row is not None and ic_row[0] == "FORWARD_LOG" and ic_row[1] == 0 and ic_row[2] < 200
        lay_row = conn.execute("SELECT status, measured, sample_n FROM empirical_rule_registry WHERE rule_name = 'LAYERED_ENTRY'").fetchone()
        assert lay_row is not None and lay_row[0] == "MEASURED" and lay_row[1] == 1 and lay_row[2] >= 200

    # 2. Record a triggered 0DTE Iron Condor into suggested_trades_audit & score it offline!
    ok = sta.record_index_trade_to_audit(
        "QQQ", "2025-01-15", {"spot": 650.0},
        {
            "state": "TRIGGERED", "rule": "INDEX_0DTE_CONDOR", "side": "CONDOR", "structure": "IRON_CONDOR",
            "option": {
                "priced": True, "structure": "IRON_CONDOR", "expiration": "2025-01-15",
                "put_long_strike": 636.0, "put_short_strike": 641.0,
                "call_short_strike": 661.0, "call_long_strike": 666.0,
                "legs_label": "636/641P · 661/666C",
                "mid_credit": 2.00, "max_profit": 200.0, "max_loss": 300.0,
            },
        },
    )
    assert ok is True
    # Patch bars & sync steps so evaluate_all_suggested_trades scores the expired OTM condor purely offline
    monkeypatch.setattr(sta, "sync_suggested_trades_from_watch_targets", lambda: 0)
    monkeypatch.setattr("src.tracking.execution_validator.prefetch_bars_batch", lambda *a, **k: None)
    bars_pin = pd.DataFrame(
        [{"Open": 649.0, "High": 654.0, "Low": 646.0, "Close": 651.0}],
        index=pd.to_datetime(["2025-01-15"]),
    )
    monkeypatch.setattr("src.tracking.execution_validator.get_bars_since_date", lambda *a, **k: bars_pin)
    monkeypatch.setattr("src.tracking.suggestion_scorer.evaluate_all_suggestions", lambda **k: {"scored": 0})

    sta.evaluate_all_suggested_trades(refresh_quotes=False, window=50)
    with sqlite3.connect(str(db_p)) as conn:
        conn.row_factory = sqlite3.Row
        r_ic = dict(conn.execute("SELECT status, r_multiple, dollar_pnl FROM suggested_trades_audit WHERE ticker = 'QQQ'").fetchone())
        # Expired OTM between 641 and 661 -> full $200 credit banked (+0.67R = $200 / $300 max_loss) -> TARGET_HIT!
        assert r_ic["status"] == "TARGET_HIT" and r_ic["dollar_pnl"] == 200.0 and r_ic["r_multiple"] == 0.67


def test_amzn_v_recovery_stage4_glitch_guard_and_ma_reclaim_lane():
    """Real AMZN 2026-11-23 geometry: price ($255.39) > MA200 ($247.81) & near MA50 ($256.62 > MA200)
    with a 1-bar Stage-4 blip (Context Stage Age Pack = 12 -> stage=4, age=1) must NOT get penalized
    with `stage_lag` or dead `NONE` — reclassifies to Stage 2 `MA_RECLAIM` with structural posture,
    unlock trigger, and 10y measured BULL_CALL_SPREAD vehicle routing!"""
    from src.logic.data_window_filter import run_data_window_filter

    amzn_dw = {
        "close": 255.39,
        "MA 20 Fast": 258.16,
        "MA 50 Mid": 256.62,
        "Weinstein MA 150": 257.43,
        "MA 200 Slow": 247.81,
        "Long Setup Score": 27.2,
        "Short Pressure Score": 62.0,
        "Context Stage Age Pack": 12,   # stage = 12 % 8 = 4, age = 12 // 8 = 1 bar!
        "Context Action Pack": 330,
        "Action Long Code": 10,
        "Action Short Code": 10,
        "Evidence Bias Pct Above 50 Bull": 3.37,
        "Regime 0 Hlt 1 Ext 2 Clmx 3 Dist 4 Dn 5 Ign 6 Sqz": 4.0,
        "Ext Pct Vs MA200": 3.06,
        "Exhaustion Gradient": 0.1,
        "Long Rev Zone": 3.5,
        "Short Rev Zone": 1.0,
        "Long Stop Loss": 247.06,
        "Long Target": 266.63,
        "RSI2 ATR14": 10.38,
        "Energy IVRank": 39.7,
        "Signal Pack": 4,               # fade_long = 0 (not faded)
    }
    v = run_data_window_filter("AMZN", amzn_dw)
    assert v["stage"] == 2
    assert "stage_lag" not in v["flags"]
    assert v["setup_lane"] == "MA_RECLAIM"
    assert v["long_plan"]["zone"][0] is not None and v["long_plan"]["zone"][1] is not None
    assert "200 SMA" in v["structural_posture"]
    assert "20 EMA" in v["unlock_trigger"]
    assert v["recommended_vehicle"] == "BULL_CALL_SPREAD"
    assert v["vehicle_badge"].startswith("MEASURED")

    # False-positive guards:
    # A) Waterfall -12% 10d knife crashing into MA50 must NOT be misclassified as `MA_RECLAIM`!
    v_knife = run_data_window_filter("AMZN", amzn_dw, ret_10d=-12.0)
    assert v_knife["setup_lane"] != "MA_RECLAIM"
    # B) True Stage-4 downtrend below MA200 with SPY <= 20 EMA routes to BEAR_PUT_SPREAD (never bullish LAYERED_ENTRY / BULL_CALL_SPREAD)!
    s4_dw = {**amzn_dw, "close": 210.0, "MA 50 Mid": 225.0, "Weinstein MA 150": 238.0, "MA 200 Slow": 247.81,
             "Context Stage Age Pack": 44, "SPY Above 20 EMA (Swing Gate)": 0}
    v_s4 = run_data_window_filter("SYY", s4_dw)
    assert v_s4["stage"] == 4 and v_s4["recommended_vehicle"] == "BEAR_PUT_SPREAD"
    # C) CSP_THETA must NEVER be recommended when SPY <= 20 EMA even if IVR >= 45!
    high_iv_bear_spy = {**amzn_dw, "Energy IVRank": 65.0, "SPY Above 20 EMA (Swing Gate)": 0}
    v_no_csp = run_data_window_filter("TTC", high_iv_bear_spy)
    assert v_no_csp["recommended_vehicle"] != "CSP_THETA"












def test_notional_cap_limits_total_shares_to_equity_pct():
    # spot 400, zone below, wide stop -> risk-budget math wants many shares, but 5% of a 100k
    # account at ~$400 top fill is 12 shares total (3 tranches x 4).
    lay = build_layers(400.0, 388.0, 392.0, 380.0, 460.0, atr=12.0, risk_budget_usd=500,
                       equity_usd=100_000)
    assert lay["size_cap"] == "notional"
    assert lay["total_shares"] <= int(100_000 * 0.05 / 392.0)  # top fill
    assert "equity" in lay["why"]


def test_earnings_gap_cap_binds_when_earnings_in_window():
    # earnings in 3 days, implied move 8%: a 2x gap on a $110 stock loses ~$17.6/share, so a
    # $1000 gap budget caps total shares near 56 regardless of the risk-budget count.
    lay = build_layers(110.0, 106.0, 108.0, 104.0, 125.0, atr=5.0, risk_budget_usd=500,
                       earnings_days=3, earnings_block_days=7, implied_move_pct=8.0, equity_usd=1_000_000)
    assert lay["size_cap"] == "earnings_gap"
    assert lay["total_shares"] <= int(1000 / (110.0 * 0.16)) + 2
    assert "earnings gap" in lay["why"]


def test_no_earnings_cap_outside_window():
    lay = build_layers(110.0, 106.0, 108.0, 104.0, 125.0, atr=5.0, risk_budget_usd=500,
                       earnings_days=40, implied_move_pct=8.0, equity_usd=1_000_000)
    assert lay["size_cap"] in (None, "notional")


def test_binding_block_tags_non_actionable_stalk_without_gate_flag():
    # The live NOW bug: a STALK verdict with pine levels, level_gate_rejected not set in the JSON,
    # LIMITS_ONLY layers. The layered line must still be tagged, not read as 'buy 85 now'.
    from src.logic import report_consistency as rc

    lay = build_layers(111.80, 110.33, 112.42, 103.86, 120.17, atr=8.36, risk_budget_usd=500,
                       equity_usd=1_000_000)
    assert lay["mode"] == "LIMITS_ONLY"
    wd = {"levels_source": "pine", "verdict": "STALK",
          "shares_plan": {"entry_zone_low": 110.33, "entry_zone_high": 112.42, "tactical_stop": 103.86,
                          "target_1": 120.17, "target_2": 136.54, "layers": lay}}
    blk = rc.binding_block(wd, [], {})
    assert "not actionable at market now" in blk


def test_binding_block_flags_invalidation_below_sizing_stop():
    from src.logic import report_consistency as rc

    wd = {"levels_source": "pine", "atr14": 8.36,
          "shares_plan": {"tactical_stop": 103.86, "target_1": 120.17},
          "invalidation": {"price_level": 99.5}}
    issues = rc.check("stop 103.86 T1 120.17", wd, {}, spot=111.80)
    assert any("invalidation" in i and "99.5" in i for i in issues)


def test_spot_below_zone_gets_no_starter():
    from src.logic.layered_entry import build_layers

    assert build_layers(98, 100, 102, 95, 115, 2, 500.0, equity_usd=170000.0) is None


def test_gap_to_target_never_exceeds_the_plan_total():
    from src.logic.layered_entry import build_layers

    lay = build_layers(104, 100, 102, 95, 115, 2, 500.0, equity_usd=170000.0)
    capped = cap_layers_to_position(lay, held=10, target=1000)
    assert capped["total_shares"] <= lay["total_shares"]
    assert capped["risk_usd_if_all_fill"] <= lay["risk_usd_if_all_fill"] + 1e-6


def test_amh_2026_11_01_one_cent_zone_is_one_order():
    lay = build_layers(31.60, 31.47, 31.48, 31.09, 32.25, 0.56, 500.0, earnings_days=2, equity_usd=170000)
    assert [t["price"] for t in lay["tranches"]] == [31.48]


def test_prose_veto_fact_is_read_when_json_says_none():
    from src.logic.deep_research.arbitration import prose_veto_fact

    assert "Culper" in prose_veto_fact("* **Final Verdict:** **ARMED**, plus the veto fact: **Earnings Nov 12 (8d) and live Culper short report.**")
    assert prose_veto_fact("* **Final Verdict:** **ARMED**, plus the veto fact if any: none") == ""
    assert prose_veto_fact("* **Final Verdict:** **ARMED**") == ""
    # 2026-11-02 misfires: next line, "(None)", "(None - ...)" were read as vetoes (QQQ, GOOGL, LRCX, MRVL, ABNB, HPE)
    assert prose_veto_fact("* **Final Verdict:** **ARMED**, plus the veto fact if any\n\n## \U0001F3AF FINAL ACTIONABLE DIRECTIVES") == ""
    assert prose_veto_fact("* **Final Verdict:** **ARMED**, plus the veto fact if any (None)") == ""
    assert prose_veto_fact("* **Final Verdict:** **ARMED**, plus the veto fact if any (None - no hard fundamental break)") == ""


def test_event_risk_is_limits_only_and_gap_capped():
    lay = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500,
                       implied_move_pct=15.0, equity_usd=170000, event_risk=True)
    assert lay["mode"] == "LIMITS_ONLY" and "event" in lay["why"] and lay["size_cap"] == "earnings_gap"


def test_intc_gap_cap_uses_forecast_full_move():
    lay = build_layers(92.0, 88.0, 90.0, 85.0, 100.0, atr=3.0, risk_budget_usd=500,
                       earnings_days=2, equity_usd=170000, gap_pct=34.3)
    assert lay["size_cap"] == "earnings_gap"
    assert 0 < lay["total_shares"] <= 31
