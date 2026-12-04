from datetime import date

import pandas as pd

from src.logic.options_menu import attach_options_menu, build_options_menu


def _df(strikes, spot, put=False):
    rows = []
    for k in strikes:
        intrinsic = max(0.0, (k - spot) if put else (spot - k))
        mid = intrinsic + max(0.5, 4.0 - abs(k - spot) * 0.15)
        rows.append({"strike": k, "bid": mid - 0.2, "ask": mid + 0.2, "impliedVolatility": 0.4})
    return pd.DataFrame(rows)


def _chain(spot):
    strikes = [spot + d for d in range(-40, 45, 5)]
    exps = ["2026-11-27", "2027-06-17"]
    return exps, (lambda e: (_df(strikes, spot), _df(strikes, spot, put=True)))


PLAN = {"tactical_stop": 95.0, "target_1": 115.0}


def test_three_tiers_built_regardless_of_edge():
    m = build_options_menu("X", 100.0, PLAN, today=date(2026, 10, 25), chain=_chain(100.0), earnings="2026-11-12")
    assert m["tactical_spread"]["structure"] == "BULL_CALL_SPREAD"
    assert m["tactical_spread"]["short_strike"] <= 115.0 and m["tactical_spread"]["long_strike"] <= 100.0
    assert m["leaps"]["structure"] == "LONG_CALL" and 0.7 < m["leaps"]["delta"] < 0.9
    assert m["income_or_csp"]["structure"] == "CASH_SECURED_PUT" and m["income_or_csp"]["short_strike"] <= 95.0
    assert all("defined-risk" in m[k]["summary"] for k in ("tactical_spread", "leaps", "income_or_csp"))
    assert "spans earnings" in m["tactical_spread"]["summary"]


def test_levels_fallback_when_plan_empty():
    m = build_options_menu("X", 100.0, {}, em_pct=10.0, today=date(2026, 10, 25), chain=_chain(100.0))
    assert m["levels_used"] == {"stop": 95.0, "t1": 110.0}


def test_no_expiry_gives_none_not_crash():
    m = build_options_menu("X", 100.0, PLAN, today=date(2026, 10, 25), chain=([], lambda e: None))
    assert m["tactical_spread"]["structure"] == "NONE"


def test_attach_builds_put_menu_for_short(monkeypatch):
    from datetime import timedelta

    from src.logic import options_menu as om

    strikes = [100 + d for d in range(-40, 45, 5)]
    exps = [str(date.today() + timedelta(days=35)), str(date.today() + timedelta(days=270))]
    monkeypatch.setattr(om, "load_chain",
                        lambda t: (exps, lambda e: (_df(strikes, 100.0), _df(strikes, 100.0, put=True))))
    wd = {"side": "SHORT", "shares_plan": {"tactical_stop": 110.0, "target_1": 88.0}}
    attach_options_menu(wd, "X", 100.0)
    assert wd["options_menu"]["tactical_spread"]["structure"] == "BEAR_PUT_SPREAD"
    assert wd["options_menu"]["levels_used"] == {"stop": 110.0, "t1": 88.0}


def test_broker_grid_feeds_menu_and_beats_yfinance(monkeypatch):
    from src.clients import options_client as oc

    spot = 100.0
    grid = {}
    for exp, dte in (("2026-11-27", 33), ("2027-06-17", 235)):
        for k in range(60, 145, 5):
            tv = max(0.5, 4.0 - abs(k - spot) * 0.15)
            c = max(0.0, spot - k) + tv
            p = max(0.0, k - spot) + tv
            grid[(exp, float(k))] = {
                "exp": exp, "dte": dte, "strike": float(k),
                "calls": {"bid": c - 0.2, "ask": c + 0.2, "mid": c, "delta": None, "oi": 10},
                "puts": {"bid": p - 0.2, "ask": p + 0.2, "mid": p, "delta": None, "oi": 10}}

    def fake_schwab(ticker, intent):
        return oc._render_chain(ticker, grid, {"2026-11-27", "2027-06-17"}, "BOTH", None, spot, "Schwab")

    monkeypatch.setattr(oc, "_fetch_schwab_chain", fake_schwab)
    monkeypatch.setattr(oc, "_fetch_tastytrade_chain", lambda *a: None)
    monkeypatch.setattr(oc, "_fetch_alpaca_chain", lambda *a: None)
    import yfinance
    monkeypatch.setattr(yfinance, "Ticker", lambda *a: (_ for _ in ()).throw(AssertionError("yfinance used")))
    m = build_options_menu("X", spot, PLAN, today=date(2026, 10, 25))
    assert m["source"] == "Schwab"
    assert m["tactical_spread"]["structure"] == "BULL_CALL_SPREAD"
    assert m["leaps"]["structure"] == "LONG_CALL" and 0.7 < m["leaps"]["delta"] < 0.9
    assert m["income_or_csp"]["structure"] == "CASH_SECURED_PUT"


def test_no_broker_returns_none(monkeypatch):
    from src.clients import options_client as oc

    oc._GRID_CACHE.clear()
    for n in ("_fetch_schwab_chain", "_fetch_tastytrade_chain", "_fetch_alpaca_chain"):
        monkeypatch.setattr(oc, n, lambda *a: None)
    assert oc.fetch_chain_grid("X") is None


def test_per_account_cc_lots_never_sum_across_accounts_or_double_sell(monkeypatch):
    from datetime import timedelta
    from src.logic import options_menu as om
    from src.tracking.position_targets import deliverable_cc_lots_for_position

    pos_multi = {
        "quantity": 206.72,
        "average_price": 163.03,
        "accounts": [
            {"account": "***6929", "quantity": 176.72, "average_price": 161.03},
            {"account": "***9638", "quantity": 25.0, "average_price": 175.97},
            {"account": "***2422", "quantity": 5.0, "average_price": 294.50},
        ],
        "options": [],
    }
    lots = deliverable_cc_lots_for_position("GOOGL", pos_multi)
    assert lots["deliverable_lots"] == 1 and lots["available_lots"] == 1
    assert abs(lots["avg_cost"] - 161.03) < 0.01

    exp_30d = (date.today() + timedelta(days=30)).isoformat()
    monkeypatch.setattr(
        om,
        "load_chain",
        lambda t: ([exp_30d], lambda e: (_df([300.0, 320.0, 340.0], 292.0), pd.DataFrame())),
    )
    wd = {"side": "LONG", "verdict": "HOLD", "shares_plan": {"target_1": 295.43}}
    om.attach_options_menu(wd, "GOOGL", 292.0, 12.0, None, kind="MANAGE", position=pos_multi)
    assert wd["options_menu"]["covered_call"]["contracts"] == 1

    pos_already_short = {**pos_multi, "options": [{"symbol": "GOOGL 261231C00340000", "quantity": -1, "option_type": "CALL"}]}
    wd2 = {"side": "LONG", "verdict": "HOLD", "shares_plan": {"target_1": 295.43}}
    om.attach_options_menu(wd2, "GOOGL", 292.0, 12.0, None, kind="MANAGE", position=pos_already_short)
    assert wd2["options_menu"]["covered_call"]["structure"] == "NONE"
    assert "already covered" in wd2["options_menu"]["covered_call"]["summary"]

    # Bull call vertical spread (+1 295C / -1 305C in same account) covers its own short wing and leaves the 100-sh CC lot free
    pos_with_spread = {
        **pos_multi,
        "options": [
            {"symbol": "GOOGL 261231C00295000", "quantity": 1, "option_type": "CALL", "account": "***6929"},
            {"symbol": "GOOGL 261231C00305000", "quantity": -1, "option_type": "CALL", "account": "***6929"},
        ],
    }
    spread_lots = deliverable_cc_lots_for_position("GOOGL", pos_with_spread)
    assert spread_lots["deliverable_lots"] == 1 and spread_lots["available_lots"] == 1 and spread_lots["open_short_calls"] == 0

    # Shorter-dated weekly long call (Dec 04 < Dec 31) or bear-call higher strike (315C > 305C) does NOT cover a Dec 31 305C
    pos_shorter_long = {
        **pos_multi,
        "options": [
            {"symbol": "GOOGL 261204C00295000", "quantity": 1, "option_type": "CALL", "account": "***6929"},
            {"symbol": "GOOGL 261231C00305000", "quantity": -1, "option_type": "CALL", "account": "***6929"},
        ],
    }
    assert deliverable_cc_lots_for_position("GOOGL", pos_shorter_long)["available_lots"] == 0

    pos_bear_call = {
        **pos_multi,
        "options": [
            {"symbol": "GOOGL 261231C00315000", "quantity": 1, "option_type": "CALL", "account": "***6929"},
            {"symbol": "GOOGL 261231C00305000", "quantity": -1, "option_type": "CALL", "account": "***6929"},
        ],
    }
    assert deliverable_cc_lots_for_position("GOOGL", pos_bear_call)["available_lots"] == 0

    # Pre-earnings window: 14-60 DTE crosses earnings ("NONE"), 5-13 DTE weekly clears earnings and MUST still attach options_menu
    exp_7d = (date.today() + timedelta(days=7)).isoformat()
    exp_28d = (date.today() + timedelta(days=28)).isoformat()
    earn_14d = (date.today() + timedelta(days=14)).isoformat()
    wk_df = pd.DataFrame([{"strike": 310.0, "bid": 1.15, "ask": 1.25}, {"strike": 325.0, "bid": 0.50, "ask": 0.56}])
    mo_df = pd.DataFrame([{"strike": 320.0, "bid": 3.25, "ask": 3.50}, {"strike": 340.0, "bid": 0.70, "ask": 0.76}])
    frames_pre_earn = {exp_7d: (wk_df, pd.DataFrame()), exp_28d: (mo_df, pd.DataFrame())}
    monkeypatch.setattr(om, "load_chain", lambda t: (sorted(frames_pre_earn), lambda e: frames_pre_earn[e], "Schwab"))
    wd_pre = {"side": "LONG", "verdict": "HOLD", "shares_plan": {"target_1": 295.43}}
    om.attach_options_menu(wd_pre, "GOOGL", 292.0, 12.0, earn_14d, kind="MANAGE", position=pos_multi)
    assert wd_pre["options_menu"]["covered_call"]["structure"] == "NONE"
    assert wd_pre["options_menu"]["weekly_covered_call"]["structure"] == "COVERED_CALL"
    assert wd_pre["options_menu"]["weekly_covered_call"]["expiration"] == exp_7d


def test_underwater_cost_basis_guard_and_touch_cap():
    from src.logic.options_menu import _covered_call

    calls = pd.DataFrame([
        {"strike": 62.0, "bid": 1.40, "ask": 1.50},
        {"strike": 70.0, "bid": 0.45, "ask": 0.55},
        {"strike": 76.0, "bid": 0.25, "ask": 0.35},
    ])
    cc_above = _covered_call(
        ["2026-12-18"], lambda e: (calls, None), 59.36, 103, 12.0, 2.5,
        date(2026, 11, 27), None, target=100.0, avg_cost=75.21,
    )
    assert cc_above["short_strike"] == 76.0 and not cc_above["below_cost_basis"]

    deep_underwater = _covered_call(
        ["2026-12-18"], lambda e: (calls, None), 59.36, 103, 12.0, 2.5,
        date(2026, 11, 27), None, target=100.0, avg_cost=95.00,
    )
    assert deep_underwater["below_cost_basis"] and "below $95.00 basis" in deep_underwater["summary"]
    assert deep_underwater["touch_pct"] <= 30.0


def test_core_compounder_trade_ideas_shows_cc_first_without_share_dump():
    from src.logic.trade_ideas_generator import generate_trade_ideas_for_target

    target = {
        "ticker": "GOOGL",
        "last_price": 292.38,
        "tactical_stop": 258.67,
        "target_1": 295.43,
        "target_2": 306.88,
        "parsed_json": {
            "options_menu": {
                "covered_call": {
                    "structure": "COVERED_CALL",
                    "expiration": "2026-12-24",
                    "short_strike": 340.0,
                    "credit_total": 73.0,
                    "touch_pct": 16.9,
                    "summary": "sell 1x 2026-12-24 340 call (24d), credit 0.73 ($73)",
                }
            }
        },
    }
    pos = {
        "has_position": True,
        "quantity": 194.81,
        "average_price": 161.03,
        "portfolio_weight_pct": 32.9,
        "deliverable_cc_lots": 1,
        "available_cc_lots": 1,
        "accounts": [
            {"account": "***6929", "quantity": 176.72},
            {"account": "***9638", "quantity": 17.08},
            {"account": "***2422", "quantity": 1.0},
        ],
    }
    ideas = generate_trade_ideas_for_target(target, position=pos)
    assert ideas[0]["id"] == "options_yield"
    assert ideas[0]["badge"] == "COVERED CALL (1x)"
    assert "***6929" in ideas[0]["title"] and "(1x" in ideas[0]["title"]
    assert all(i["id"] != "scale_out" for i in ideas)


def test_copilot_covered_call_sanitizer_clamps_19x_hallucination():
    from src.logic.anti_hallucination import sanitize_covered_call_sizing
    from src.ui.services.copilot_context import _CC_INTENT_RE, _STRONG_PORTFOLIO_RE

    assert _STRONG_PORTFOLIO_RE.search("Any covered call opportunities")
    assert _CC_INTENT_RE.search("Any covered call opportunities")

    bad = (
        "**1. GOOGL — 193.8 shares**\n"
        "- Sell **19 contracts GOOGL 2026-12-31 300C** (31 DTE): mid $9.43, delta 0.43 → ~$2,829 credit\n"
        "- More conservative: **305C** mid $7.42, delta 0.37 → ~$2,226, keeps more upside\n"
        "- GOOGL 300C x19 @ $9.43 limit-mid\n"
        "- Sell 2 contracts DIS 2026-12-31 140C"
    )
    held = {
        "GOOGL": {"quantity": 194.81, "available_cc_lots": 1},
        "DIS": {"quantity": 9.51, "available_cc_lots": 0},
    }
    fixed, violations = sanitize_covered_call_sizing(bad, held_map=held)
    assert "1 contract GOOGL 2026-12-31 300C" in fixed
    assert "$943 credit" in fixed and "$2,829" not in fixed
    assert "$742," in fixed and "$2,226" not in fixed
    assert "300C x1 @" in fixed and "x19" not in fixed
    assert "UNCOVERED" in fixed
    assert len(violations) >= 3

    # Spreads, long calls, and 'T: $310' target labels must NEVER be misclassified as AT&T ('T') or uncovered CCs
    safe_lines = (
        "**NVDA — Bull Call Spread**\n"
        "- Buy 2 contracts NVDA 160C / sell 2 contracts NVDA 175C @ $4.20 debit | E: $160 | S: $150 | T: $175\n"
        "- Buy NVDA 170C x2 @ $5.10"
    )
    held_edge = {
        "NVDA": {"quantity": 2.0, "available_cc_lots": 0},
        "T": {"quantity": 135.3, "available_cc_lots": 1},
    }
    untouched, v2 = sanitize_covered_call_sizing(safe_lines, held_map=held_edge)
    assert untouched == safe_lines and v2 == []



def test_dual_lens_handles_missing_rr_at_zone_and_underwater_scale_out():
    from src.ui.routes.research import _build_dual_lens_decision
    from src.logic.trade_ideas_generator import generate_trade_ideas_for_target

    # T regression: rr_at_zone is None while entry zone exists -> must not raise TypeError on f"{rr_zone:.2f}"
    t_wl = {
        "ticker": "T", "verdict": "HOLD", "kind": "MANAGE", "atr14": 0.45,
        "shares_plan": {"side": "LONG", "entry_zone_low": 22.5, "entry_zone_high": 22.8,
                        "tactical_stop": 22.22, "target_1": 23.74, "target_2": 24.46,
                        "rr_at_zone": None, "rr_at_market": 0.4},
    }
    d = _build_dual_lens_decision("T", 23.10, t_wl)
    assert d["with_position"]["held"] is True

    # INTC regression: T1 below basis must never emit a "Scale Profit" share-dump at a loss
    ideas = generate_trade_ideas_for_target(
        {"ticker": "INTC", "last_price": 59.22, "tactical_stop": 48.76, "target_1": 59.77,
         "target_2": 62.21, "parsed_json": {"options_menu": {"covered_call": {
             "structure": "COVERED_CALL", "expiration": "2026-12-18", "short_strike": 70.0,
             "credit_total": 92.0, "touch_pct": 58.6, "summary": "sell 1x 2026-12-18 70 call"}}}},
        position={"has_position": True, "quantity": 103.0, "average_price": 75.21,
                  "cc_lot_avg_price": 75.21, "available_cc_lots": 1, "deliverable_cc_lots": 1,
                  "accounts": [{"account": "***2422", "quantity": 103.0}]},
    )
    assert all(i["id"] != "scale_out" for i in ideas)
    assert ideas[0]["id"] == "options_yield"

    from datetime import datetime
    from unittest.mock import patch
    from src.logic.options_menu import build_options_menu, _covered_call

    calls_wk = pd.DataFrame([{"strike": 310.0, "bid": 1.15, "ask": 1.25}, {"strike": 325.0, "bid": 0.45, "ask": 0.55}])
    calls_mo = pd.DataFrame([{"strike": 320.0, "bid": 3.25, "ask": 3.50}, {"strike": 340.0, "bid": 0.70, "ask": 0.76}])
    frames = {"2026-12-08": (calls_wk, pd.DataFrame()), "2026-12-31": (calls_mo, pd.DataFrame())}
    menu = build_options_menu(
        "GOOGL", 292.0, {"target_1": 295.43}, em_pct=12.0, today=date(2026, 11, 30),
        chain=(sorted(frames), lambda e: frames[e], "Schwab"), kind="MANAGE", held_qty=176.72,
        income_only=True, avg_cost=161.03, cc_contracts=1,
    )
    assert menu["covered_call"]["expiration"] == "2026-12-31"
    assert menu["weekly_covered_call"]["expiration"] == "2026-12-08"
    assert menu["weekly_covered_call"]["contracts"] == 1

    # Ex-div guard: $0.28 dividend on T exceeds $0.25 thin extrinsic on 2026-12-18, so picks safer strike or flags ex-div risk
    div_calls = pd.DataFrame([{"strike": 24.0, "bid": 0.24, "ask": 0.26}])
    cc_div = _covered_call(
        ["2026-12-18"], lambda e: (div_calls, None), 23.10, 135, 6.0, 0.45,
        date(2026, 11, 30), None, ex_div_date="2026-12-10", div_amount=0.28,
    )
    assert cc_div["ex_dividend_risk"] is True and "ex-div 2026-12-10" in cc_div["summary"]

    # Open short-call lifecycle alerts (+75% BTC harvest + roll defense)
    import run_watch_alerts as rwa
    emitted = []
    with patch.object(rwa, "_emit_level_alert", side_effect=lambda tk, tr, m, px: emitted.append((tk, tr, m)) or True), \
         patch("src.tracking.notify.notify"), patch("src.tracking.notification_center.add"):
        positions = [
            {"asset_type": "EQUITY", "symbol": "AMZN", "underlying_symbol": "AMZN", "account_number_masked": "***6929", "quantity": 123.0},
            {"asset_type": "OPTION", "symbol": "AMZN  261218C00285000", "underlying_symbol": "AMZN", "account_number_masked": "***6929",
             "option_type": "CALL", "option_strike": 285.0, "option_expiration": "2026-12-18", "quantity": -1.0, "average_price": 1.20, "current_price": 0.20},
            {"asset_type": "EQUITY", "symbol": "GOOGL", "underlying_symbol": "GOOGL", "account_number_masked": "***6929", "quantity": 176.72},
            {"asset_type": "OPTION", "symbol": "GOOGL 261224C00300000", "underlying_symbol": "GOOGL", "account_number_masked": "***6929",
             "option_type": "CALL", "option_strike": 300.0, "option_expiration": "2026-12-24", "quantity": -1.0, "average_price": 4.00, "current_price": 6.50},
        ]
        fired = rwa._evaluate_open_short_calls({"AMZN": 259.0, "GOOGL": 297.0}, datetime(2026, 11, 30, 11, 0), positions=positions)
    kinds = {f["kind"] for f in fired}
    assert "CC_PROFIT_HARVEST" in kinds and "CC_ROLL_DEFENSE" in kinds


def test_core_and_underwater_never_relax_touch_cap_for_income():
    from src.logic.options_menu import _covered_call

    # Only high-delta (0.30Δ and 0.44Δ) strikes exist; core compounder must take 0.30Δ (lowest), not the richer 0.44Δ
    calls = pd.DataFrame([
        {"strike": 312.0, "bid": 3.10, "ask": 3.30, "delta": 0.30},
        {"strike": 305.0, "bid": 5.70, "ask": 5.90, "delta": 0.44},
    ])
    cc = _covered_call(
        ["2026-12-31"], lambda e: (calls, None), 292.0, 176, 12.0, 9.0,
        date(2026, 11, 30), None, target=500.0, core_compounder=True, avg_cost=161.03,
    )
    assert cc["short_strike"] == 312.0 and cc["delta"] == 0.30
    assert cc["touch_cap_relaxed"] is True and "call-away cap" in cc["summary"]

    # Underwater basis with only high-touch strikes: take the lowest-touch, never the richer lower strike
    uw_calls = pd.DataFrame([{"strike": 68.0, "bid": 2.10, "ask": 2.30}, {"strike": 60.0, "bid": 5.00, "ask": 5.20}])
    uw = _covered_call(
        ["2026-12-18"], lambda e: (uw_calls, None), 59.36, 103, 12.0, 2.5,
        date(2026, 11, 30), None, target=500.0, avg_cost=75.21,
    )
    assert uw["short_strike"] == 68.0


def test_deep_research_screen_cc_query_stays_on_focused_ticker_with_alternatives(monkeypatch):
    from src.ui.services import copilot_context as cc_ctx
    from src.logic import options_menu as om

    # On /research/GOOGL/2026-11-30 (explicit_ticker='GOOGL'), 'Any covered call opportunities' stays on GOOGL (never GENERAL!)
    q = "Any covered call opportunities"
    assert not cc_ctx._EXPLICIT_WHOLE_BOOK_RE.search(q)
    assert cc_ctx._EXPLICIT_WHOLE_BOOK_RE.search("Any covered call opportunities across my portfolio")
    meta = cc_ctx._detect_ticker_metadata(q, explicit_ticker="GOOGL")
    assert meta["primary_ticker"] == "GOOGL" and "GOOGL" in meta["tickers"]
    meta_edu = cc_ctx._detect_ticker_metadata("What is a covered call and how do covered calls work?", explicit_ticker="GOOGL")
    assert meta_edu["primary_ticker"] == "GENERAL"

    fake_held = {
        "GOOGL": {
            "quantity": 194.81, "avg_price": 163.03, "cc_lot_avg_price": 161.03,
            "market_value": 57400.0, "portfolio_weight_pct": 33.0,
            "deliverable_cc_lots": 1, "open_short_calls": 0, "available_cc_lots": 1,
            "accounts": [{"account": "***6929", "account_type": "MARGIN", "quantity": 176.72, "average_price": 161.03, "cc_lots": 1}],
        },
        "AMZN": {
            "quantity": 123.0, "avg_price": 140.06, "cc_lot_avg_price": 140.06,
            "market_value": 31900.0, "portfolio_weight_pct": 19.8,
            "deliverable_cc_lots": 1, "open_short_calls": 0, "available_cc_lots": 1,
            "accounts": [{"account": "***6929", "account_type": "MARGIN", "quantity": 123.0, "average_price": 140.06, "cc_lots": 1}],
        },
    }
    calls_31d = pd.DataFrame([
        {"strike": 300.0, "bid": 10.20, "ask": 10.80, "delta": 0.46},
        {"strike": 315.0, "bid": 4.85, "ask": 5.35, "delta": 0.28},
        {"strike": 325.0, "bid": 2.65, "ask": 3.00, "delta": 0.18},
        {"strike": 340.0, "bid": 1.15, "ask": 1.30, "delta": 0.09},
    ])
    puts_31d = pd.DataFrame([
        {"strike": 260.0, "bid": 2.59, "ask": 2.73, "delta": -0.15},
        {"strike": 265.0, "bid": 3.30, "ask": 3.55, "delta": -0.18},
    ])
    exp_31d = (date.today() + pd.Timedelta(days=31)).isoformat()
    monkeypatch.setattr("src.tracking.schwab_portfolio_manager.get_held_equity_map", lambda: fake_held)
    monkeypatch.setattr("src.clients.options_client.get_realtime_quote", lambda s: ("", 294.50, "294.40", "294.60", "live"))
    monkeypatch.setattr("src.clients.tastytrade_client.TastytradeClient.get_market_metrics", lambda self, s: [])
    monkeypatch.setattr(om, "load_chain", lambda s: ([exp_31d], lambda e: (calls_31d, puts_31d), "Schwab"))

    txt = cc_ctx._build_covered_call_book_context(include_live_chains=True, focus_ticker="GOOGL", single_ticker_only=True)
    assert "FOR $GOOGL" in txt and "AMZN" not in txt
    assert "Sweet-Spot" in txt and "$325C" in txt
    assert "Protective Collar" in txt and ("$265P" in txt or "$260P" in txt)
    assert "1x2 Covered Ratio Call Spread" in txt

    # Sparse chain jumping from 0.34Δ to 0.05Δ must NOT label a 0.34Δ strike as ~0.15-0.20Δ Sweet-Spot
    sparse_calls = pd.DataFrame([
        {"strike": 315.0, "bid": 6.40, "ask": 6.60, "delta": 0.34},
        {"strike": 355.0, "bid": 0.25, "ask": 0.31, "delta": 0.05},
    ])
    monkeypatch.setattr(om, "load_chain", lambda s: ([exp_31d], lambda e: (sparse_calls, puts_31d), "Schwab"))
    txt_sparse = cc_ctx._build_covered_call_book_context(include_live_chains=True, focus_ticker="GOOGL", single_ticker_only=True)
    assert "Alt B · Sweet-Spot" not in txt_sparse

    # Underwater INTC ($75.21 basis vs $59 spot): Alt D ratio spread must require effective exit >= $75.21
    fake_held["INTC"] = {
        "quantity": 103.0, "avg_price": 75.21, "cc_lot_avg_price": 75.21,
        "market_value": 6080.0, "portfolio_weight_pct": 3.5,
        "deliverable_cc_lots": 1, "open_short_calls": 0, "available_cc_lots": 1,
        "accounts": [{"account": "***2422", "account_type": "MARGIN", "quantity": 103.0, "average_price": 75.21, "cc_lots": 1}],
    }
    intc_calls = pd.DataFrame([
        {"strike": 60.0, "bid": 2.90, "ask": 3.10, "delta": 0.48},
        {"strike": 65.0, "bid": 1.35, "ask": 1.45, "delta": 0.28},
        {"strike": 70.0, "bid": 0.55, "ask": 0.65, "delta": 0.14},
    ])
    monkeypatch.setattr("src.clients.options_client.get_realtime_quote", lambda s: ("", 59.06, "59.00", "59.10", "live"))
    monkeypatch.setattr(om, "load_chain", lambda s: ([exp_31d], lambda e: (intc_calls, pd.DataFrame()), "Schwab"))
    txt_intc = cc_ctx._build_covered_call_book_context(include_live_chains=True, focus_ticker="INTC", single_ticker_only=True)
    assert "65C" not in txt_intc or "Alt D" not in txt_intc.split("65C")[0].splitlines()[-1]
    assert "effective exit **$78.20/sh**" in txt_intc

    # Low IV Rank (e.g. UBER IVR 20.8%) must NOT stamp a 'PASS' refusal — only catastrophic risks get HARD VETO
    fake_held["UBER"] = {
        "quantity": 108.0, "avg_price": 36.04, "cc_lot_avg_price": 36.04,
        "market_value": 7118.0, "portfolio_weight_pct": 4.1,
        "deliverable_cc_lots": 1, "open_short_calls": 0, "available_cc_lots": 1,
        "accounts": [{"account": "***6929", "account_type": "MARGIN", "quantity": 108.0, "average_price": 36.04, "cc_lots": 1}],
    }
    uber_calls = pd.DataFrame([{"strike": 71.0, "bid": 0.74, "ask": 0.82, "delta": 0.20}])
    monkeypatch.setattr("src.clients.options_client.get_realtime_quote", lambda s: ("", 65.90, "65.85", "65.95", "live"))
    monkeypatch.setattr(
        "src.clients.tastytrade_client.TastytradeClient.get_market_metrics",
        lambda self, s: [{"symbol": "UBER", "implied-volatility-index-rank": 0.208, "implied-volatility-percentile": 0.18}],
    )
    monkeypatch.setattr(om, "load_chain", lambda s: ([exp_31d], lambda e: (uber_calls, pd.DataFrame()), "Schwab"))
    txt_uber = cc_ctx._build_covered_call_book_context(include_live_chains=True, focus_ticker="UBER", single_ticker_only=True)
    assert "PASS / WAIT" not in txt_uber and "LOW-IV TACTIC" in txt_uber and "71" in txt_uber


def test_implied_delta_gate_underwater_90dte_and_pmcc_lots():
    from src.logic.options_menu import _covered_call, build_options_menu
    from src.tracking.position_targets import deliverable_cc_lots_for_position
    from src.logic.trade_ideas_generator import generate_trade_ideas_for_target

    # 1. GOOGL 0.20Δ $320C @ $2.90 uses implied vol (~37%), NOT trailing ATR ($12.15), and passes <=0.22Δ core cap
    googl_calls = pd.DataFrame([{"strike": 320.0, "bid": 2.80, "ask": 3.00, "delta": 0.20, "impliedVolatility": 37.0}])
    cc_g = _covered_call(
        ["2026-12-24"], lambda e: (googl_calls, None), 294.53, 176.72, 0.0, 12.15,
        date(2026, 11, 30), None, core_compounder=True, min_strike=295.43, avg_cost=161.03,
    )
    assert cc_g["short_strike"] == 320.0 and cc_g["touch_cap_relaxed"] is False and cc_g["touch_pct"] < 40.0

    # 2. Underwater INTC ($75.21 basis vs $59.17 spot): even when 30d has a high-delta (0.39Δ) above-basis row,
    # _within_cap sequencing still scans 61-90d and picks the clean 0.16Δ 75d $75C (while ignoring 75d below-basis strikes)
    c_30d = pd.DataFrame([
        {"strike": 65.0, "bid": 2.10, "ask": 2.30, "delta": 0.24},
        {"strike": 75.0, "bid": 0.85, "ask": 0.95, "delta": 0.39},
    ])
    c_75d = pd.DataFrame([
        {"strike": 66.0, "bid": 3.90, "ask": 4.10, "delta": 0.24},
        {"strike": 75.0, "bid": 1.26, "ask": 1.36, "delta": 0.16},
    ])
    frames_uw = {"2026-12-24": (c_30d, pd.DataFrame()), "2027-02-12": (c_75d, pd.DataFrame())}
    cc_uw = _covered_call(
        sorted(frames_uw), lambda e: frames_uw[e], 59.17, 103.0, 12.0, 2.5,
        date(2026, 11, 30), None, avg_cost=75.21,
    )
    assert cc_uw["short_strike"] == 75.0 and cc_uw["expiration"] == "2027-02-12" and cc_uw["below_cost_basis"] is False

    # 3. Stale past earnings date ignored across spread/LEAPS/CSP tiers too
    puts_30d = pd.DataFrame([{"strike": 50.0, "bid": 1.10, "ask": 1.20}])
    calls_sp = pd.DataFrame([{"strike": 60.0, "bid": 3.00, "ask": 3.20}, {"strike": 65.0, "bid": 1.20, "ask": 1.30}])
    m_past = build_options_menu(
        "INTC", 59.17, {"tactical_stop": 52.0, "target_1": 66.0}, em_pct=10.0,
        earnings="2026-10-29", today=date(2026, 11, 30),
        chain=(["2026-12-31"], lambda e: (calls_sp, puts_30d), "Schwab"),
    )
    assert "spans earnings" not in m_past["tactical_spread"]["summary"]
    assert "spans earnings" not in m_past["income_or_csp"]["summary"]

    # 4. Unencumbered 180+ DTE LEAPS call exposes pmcc_lots and generates PMCC card when <100 shares are held
    leaps_exp = (date.today() + pd.Timedelta(days=240)).isoformat()
    pos_leaps = {
        "has_position": True, "quantity": 10.0, "average_price": 122.99,
        "accounts": [{"account": "***6929", "quantity": 10.0, "average_price": 122.99}],
        "options": [{"symbol": f"NVDA  270820C00110000", "quantity": 1, "option_type": "CALL",
                     "option_strike": 110.0, "option_expiration": leaps_exp, "average_price": 42.50, "account": "***6929"}],
    }
    li = deliverable_cc_lots_for_position("NVDA", {**pos_leaps, "current_price": 145.0})
    assert li["available_lots"] == 0 and li["pmcc_lots"] == 1 and abs(li["pmcc_legs"][0]["breakeven"] - 152.50) < 0.01
    # Far-OTM lotto LEAPS ($300C on $145 spot) must NOT count as PMCC collateral
    pos_lotto = {**pos_leaps, "current_price": 145.0, "options": [{**pos_leaps["options"][0], "option_strike": 300.0}]}
    assert deliverable_cc_lots_for_position("NVDA", pos_lotto)["pmcc_lots"] == 0
    ideas_pmcc = generate_trade_ideas_for_target({"ticker": "NVDA", "last_price": 145.0, "target_1": 158.0, "tactical_stop": 132.0}, position=pos_leaps)
    assert ideas_pmcc[0]["badge"] == "PMCC (1x)" and "$158.00" in ideas_pmcc[0]["action"]

    # Options-only LEAPS position (0 shares held, avg_price 0.0) still emits PMCC (1x) and NO bogus 1-share stop/trim cards
    pos_leaps_only = {
        "has_position": True, "quantity": 0.0, "average_price": 0.0,
        "deliverable_cc_lots": 0, "available_cc_lots": 0, "pmcc_lots": 1,
        "pmcc_legs": [{"exp": leaps_exp, "strike": 110.0, "average_price": 42.50, "breakeven": 152.50, "account": "***6929", "dte": 240}],
    }
    ideas_lo = generate_trade_ideas_for_target({"ticker": "NVDA", "last_price": 145.0, "target_1": 158.0, "tactical_stop": 132.0}, position=pos_leaps_only)
    assert ideas_lo and ideas_lo[0]["badge"] == "PMCC (1x)"
    assert all(i["id"] not in ("scale_out", "capital_defense") for i in ideas_lo)








