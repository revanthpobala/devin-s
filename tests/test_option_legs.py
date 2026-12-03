from src.logic import option_legs as ol
from src.logic.strike_validator import validate_spread_geometry


def _legs(spec):
    return [{"side": s, "strike": k, "qty": q, "price": p} for s, k, q, p in spec]


def test_put_bwb_payoff_and_breakeven():
    # +1 670P @ 8.00, -2 665P @ 6.50, +1 655P @ 3.50 -> net debit -1.50 (a credit of 1.50)
    legs = _legs([("P", 670, 1, 8.0), ("P", 665, -2, 6.5), ("P", 655, 1, 3.5)])
    a = ol.analyze(legs)
    assert a["kind"] == "CREDIT" and a["net_debit"] == -1.5
    assert a["max_profit"] == 6.5       # at the 665 body: 5 + 1.5 credit
    assert a["max_loss"] == 3.5         # below 655: far gap 10 - near gap 5 - 1.5 credit
    assert a["breakevens"] == [658.5]   # above 670 the credit is kept: only one downside breakeven
    assert not a["unbounded_loss"]


def test_vertical_and_condor_match_textbook():
    v = ol.analyze(_legs([("C", 100, 1, 3.0), ("C", 105, -1, 1.0)]))
    assert (v["max_profit"], v["max_loss"], v["breakevens"]) == (3.0, 2.0, [102.0])
    ic = ol.analyze(_legs([("P", 90, 1, 0.5), ("P", 95, -1, 1.5), ("C", 105, -1, 1.5), ("C", 110, 1, 0.5)]))
    assert (ic["max_profit"], ic["max_loss"]) == (2.0, 3.0)


def test_naked_short_call_is_rejected():
    ok, d = ol.validate_legs(_legs([("C", 105, -1, 1.0)]), 100.0)
    assert not ok and any("Unbounded" in x for x in d)


def test_stale_and_riskless_quotes_rejected():
    assert not ol.validate_legs(_legs([("C", 140, 1, 1.0), ("C", 145, -1, 0.5)]), 100.0)[0]
    assert not ol.validate_legs(_legs([("C", 100, 1, 1.0), ("C", 105, -1, 1.0)]), 100.0)[0]  # free vertical


def test_validator_delegates_legs_instead_of_refusing_butterflies():
    legs = _legs([("P", 670, 1, 8.0), ("P", 665, -2, 6.5), ("P", 655, 1, 3.5)])
    assert validate_spread_geometry("PUT_BROKEN_WING_BUTTERFLY", 668.0, None, None, None, legs=legs)[0]
    assert not validate_spread_geometry("PUT_BROKEN_WING_BUTTERFLY", 668.0, 670, 665, 1.0)[0]


def _q(b, a):
    return {"bid": b, "ask": a}


def test_candidates_bear_includes_put_bwb():
    puts = {k: _q(p - 0.1, p + 0.1) for k, p in
            {670: 8.0, 665: 6.5, 660: 5.2, 655: 3.5, 650: 3.0, 645: 2.4, 640: 1.9}.items()}
    c = ol.generate_candidates({"P": puts, "C": {}}, 668.0, "BEAR", 5.0)
    names = {x["structure"] for x in c}
    assert "BEAR_PUT_SPREAD" in names and all(x["descriptive_only"] for x in c)
    bwb = [x for x in c if x["structure"] == "PUT_BROKEN_WING_BUTTERFLY"]
    assert not bwb or bwb[0]["legs"][1]["qty"] == -2


def test_candidates_drop_unquoted_or_wide_legs():
    puts = {670: _q(7.9, 8.1), 665: _q(0.0, 6.5)}
    assert ol.generate_candidates({"P": puts, "C": {}}, 668.0, "BEAR", 5.0) == []


def test_structure_ledger_track_settle_score_gate(tmp_path, monkeypatch):
    from src import config
    from src.tracking import structure_ledger as sl

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(sl, "_SEEN_DAY", None)
    monkeypatch.setattr(sl, "MEASURED_N", 3)
    legs = _legs([("P", 100, 1, 3.0), ("P", 95, -1, 1.0)])          # bear put spread, risk 2, reward 3
    cand = {"structure": "BEAR_PUT_SPREAD", "legs": legs, **ol.analyze(legs)}
    assert sl.record("SPY", "BEAR", 100.0, 2.0, "2020-01-03", [cand, cand]) == 1  # second is a dupe
    assert sl.settle({("SPY", "2020-01-03"): 90.0}) == 1                       # full win: +3/2 = +1.5R
    assert sl.settle({("SPY", "2020-01-03"): 90.0}) == 0                       # idempotent
    card = sl.scorecard()
    assert card["by_structure_bias"]["BEAR_PUT_SPREAD|BEAR"]["mean_r"] == 1.5
    assert not sl.is_blocked("BEAR_PUT_SPREAD", "BEAR")
    losers = [{**cand, "legs": legs}]
    for day in ("2020-01-06", "2020-01-07", "2020-01-08"):
        monkeypatch.setattr(sl, "_SEEN_DAY", None)
        sl._SEEN.clear()
        sl.record("QQQ", "BEAR", 100.0, 2.0, day, losers)
        sl.settle({("QQQ", day): 105.0})                                       # expires worthless: -1R
    assert sl.scorecard()["by_structure_bias"]["BEAR_PUT_SPREAD|BEAR"]["status"] == "MEASURED_NEGATIVE"
    assert sl.is_blocked("BEAR_PUT_SPREAD", "BEAR")


def test_report_extractor_attaches_deterministic_structure_candidates(monkeypatch):
    from src.logic import report_level_extractor as rle
    from src.tracking import structure_ledger as sl

    calls = []
    monkeypatch.setattr(sl, "suggest_and_record",
                        lambda sym, bias, spot, em, ctx=None, min_dte=5: calls.append((sym, bias, round(em, 3), min_dte)) or [{"structure": "BEAR_PUT_SPREAD"}])
    dw = {"Exp Move % (21b)": 9.17}
    d = {"side": "SHORT", "spot_price": 100.0, "options_plan": {"structure": "NONE"}}
    rle._attach_structure_candidates(d, dw, 100.0, "AAA")
    assert d["options_plan"]["structure_candidates"] == [{"structure": "BEAR_PUT_SPREAD"}]
    assert calls == [("AAA", "BEAR", 2.001, 14)]            # 9.17% / sqrt(21) of $100 = $2.001 per day

    gated = {"side": "LONG", "spot_price": 100.0, "level_gate_rejected": True}
    rle._attach_structure_candidates(gated, dw, 100.0, "AAA")
    assert "options_plan" not in gated and len(calls) == 1  # a rejected plan gets no structures
    none = {"side": "LONG", "spot_price": 100.0}
    rle._attach_structure_candidates(none, {}, 100.0, "AAA")  # no expected move -> nothing
    assert "options_plan" not in none and len(calls) == 1


def test_zero_bid_long_wing_is_fillable_but_zero_bid_short_is_not():
    puts = {740: _q(3.8, 3.9), 734: _q(1.9, 2.0), 722: _q(0.0, 0.05), 728: _q(0.0, 0.04)}
    c = ol.generate_candidates({"P": puts, "C": {}}, 739.8, "BEAR", 5.8)
    assert "PUT_BROKEN_WING_BUTTERFLY" in {x["structure"] for x in c}   # far long wing at 0.00 x 0.05 is buyable
    dead_short = {**puts, 734: _q(0.0, 2.0)}                              # short body with no bid cannot be sold
    assert ol.generate_candidates({"P": dead_short, "C": {}}, 739.8, "BEAR", 5.8) == []


def test_suggest_caches_failures_so_polls_do_not_hammer_the_chain(monkeypatch):
    import src.clients.schwab_client as sc
    from src.tracking import structure_ledger as sl

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    sl._SUGGEST_CACHE.clear()
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("429")

    monkeypatch.setattr(sc, "fetch_schwab_option_chain_raw", boom)
    for _ in range(5):
        assert sl.suggest_and_record("ZZZ", "BEAR", 100.0, 2.0) == []
    assert len(calls) == 1
    sl._SUGGEST_CACHE.clear()


def test_options_plugin_never_exposes_a_low_confidence_gamma_sign(monkeypatch):
    from src.plugins.options_skew_gex_plugin import OptionsSkewGEXPlugin as P

    monkeypatch.setattr("src.data.gex.fetch_gex", lambda t: {"status": "ok", "swing": {
        "regime": "SHORT_GAMMA", "gamma_flip": 99.0, "net_gex_usd_per_1pct": -5, "confidence": "LOW"}})
    res = {}
    P._overlay_real_gex("AAA", res)
    assert res["options_net_gex_regime"] == "LOW_CONFIDENCE"


def _fake_chain(expiries):
    puts = {k: {"bid": p - 0.05, "ask": p + 0.05, "delta": -0.3} for k, p in
            {740.0: 8.0, 735.0: 6.5, 730.0: 5.2, 725.0: 3.5, 720.0: 3.0, 715.0: 2.4, 710.0: 1.9}.items()}
    pm = {f"{e}:{d}": {str(k): [{"bid": v["bid"], "ask": v["ask"]}] for k, v in puts.items()} for e, d in expiries}
    return {"underlyingPrice": 739.0, "putExpDateMap": pm, "callExpDateMap": {}}


def test_suggestions_only_use_expiries_before_the_next_earnings_print(monkeypatch):
    import src.clients.schwab_client as sc
    from src.tracking import structure_ledger as sl

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("STRUCTURE_NO_LEDGER", "1")
    monkeypatch.setattr(sc, "fetch_schwab_option_chain_raw", lambda *a, **k: _fake_chain([("2026-12-07", 7), ("2026-12-18", 18)]))

    sl._SUGGEST_CACHE.clear()
    monkeypatch.setattr(sl, "_next_earnings", lambda sym: "2026-12-10")   # between the two expiries
    got = sl.suggest_and_record("AAA", "BEAR", 739.0, 4.0, min_dte=5)
    assert got and {c["expiry"] for c in got} == {"2026-12-07"}

    sl._SUGGEST_CACHE.clear()
    monkeypatch.setattr(sl, "_next_earnings", lambda sym: "2026-12-07")   # print on the first expiry date -> spans it
    assert sl.suggest_and_record("AAA", "BEAR", 739.0, 4.0, min_dte=5) == []

    sl._SUGGEST_CACHE.clear()
    monkeypatch.setattr(sl, "_next_earnings", lambda sym: None)           # ETFs / unknown -> nearest qualifying expiry
    assert {c["expiry"] for c in sl.suggest_and_record("SPY", "BEAR", 739.0, 4.0, min_dte=5)} == {"2026-12-07"}
    sl._SUGGEST_CACHE.clear()


def test_ledger_dates_rows_by_the_et_trading_day(monkeypatch):
    from datetime import datetime
    from src.tracking import structure_ledger as sl

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, 23, 30, tzinfo=sl._ET)           # 21:30 MT, still 12-03 in ET

    monkeypatch.setattr(sl, "datetime", _FakeDT)
    assert sl._today_et() == "2026-12-03"
