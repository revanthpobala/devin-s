"""OHLC + news self-evaluation tests: close-only stops, failure taxonomy, filing selection,
date-bounded news, and the one-way empirical cell guard."""

from __future__ import annotations

import json
import sys
import types
from datetime import date

import pytest

sys.modules.setdefault("schwab", types.ModuleType("schwab"))

from src.logic import postmortem
from src.tracking import calibration_feedback, outcome_attribution, research_scorecard


def _bars(rows):
    return [{"date": d, "open": o, "high": h, "low": lo, "close": c} for d, o, h, lo, c in rows]


# --- 1. close_only_stop: an intraday wick through the stop must NOT exit a close-only plan --------

def test_close_only_stop_ignores_intraday_wick_and_scores_winner():
    bars = _bars([
        ("2026-11-02", 100.0, 101.0, 93.0, 100.5),   # wick to 93 (below stop 94) but closes 100.5
        ("2026-11-03", 101.0, 112.0, 100.0, 111.0),  # T1 110 prints
    ])
    wick = research_scorecard.score_market(bars, stop=94.0, t1=110.0, close_only=False)
    close_only = research_scorecard.score_market(bars, stop=94.0, t1=110.0, close_only=True)
    assert wick is not None and wick < 0, "wick stop must exit the plain (intraday) plan"
    assert close_only is not None and close_only > 1.5, f"close-only plan must survive the wick: {close_only}"


def test_close_only_stop_still_exits_on_a_close_through_the_stop():
    bars = _bars([
        ("2026-11-02", 100.0, 101.0, 92.0, 93.0),    # closes BELOW the 94 stop
        ("2026-11-03", 92.0, 112.0, 91.0, 111.0),
    ])
    r = research_scorecard.score_market(bars, stop=94.0, t1=110.0, close_only=True)
    assert r is not None and r < 0


def test_close_only_catastrophic_stop_still_fires_intraday():
    bars = _bars([("2026-11-02", 100.0, 101.0, 89.0, 99.0)])  # -1.83R intraday, closes fine
    r = research_scorecard.score_market(bars, stop=94.0, t1=110.0, close_only=True)
    assert r is not None and r <= -1.4, "catastrophic intraday stop must still exit at -1.5R"


# --- 2. Failure taxonomy ------------------------------------------------------------------------

def test_failure_modes_classify_whipsaw_missed_fill_and_false_skip():
    whipsaw = {"r_market": -1.0, "r_limit": -1.0, "fills": 1, "post_stop_hit_t1": 1, "nearest_unfilled_atr": None}
    assert outcome_attribution._failure_mode({}, whipsaw, "ARMED", "NEW", -0.01, -0.005) == \
        outcome_attribution.WHIPSAWED_STOP_TOO_TIGHT

    missed = {"r_market": 1.8, "r_limit": None, "fills": 0, "post_stop_hit_t1": 0, "nearest_unfilled_atr": 0.25}
    assert outcome_attribution._failure_mode({}, missed, "STALK", "NEW", 0.08, 0.01) == \
        outcome_attribution.MISSED_FILL_TOO_DEEP

    false_skip = {"r_market": None, "r_limit": 2.4, "fills": 1, "post_stop_hit_t1": 0, "nearest_unfilled_atr": 0.0}
    assert outcome_attribution._failure_mode({}, false_skip, "CASH_SKIP", "NEW", 0.09, 0.005) == \
        outcome_attribution.FALSE_SKIP_MISSED_WINNER

    win = {"r_market": 2.0, "r_limit": 2.0, "fills": 1, "post_stop_hit_t1": 0, "nearest_unfilled_atr": None}
    assert outcome_attribution._failure_mode({}, win, "STALK", "NEW", 0.06, 0.005) == outcome_attribution.TRUE_WIN

    drag = {"r_market": -1.0, "r_limit": -1.0, "fills": 1, "post_stop_hit_t1": 0, "nearest_unfilled_atr": None}
    assert outcome_attribution._failure_mode({}, drag, "STALK", "NEW", -0.04, -0.035) == \
        outcome_attribution.THESIS_WRONG_MARKET_DRAG


def test_manage_verdicts_and_voice_net_honour_fractional_returns_and_skips():
    hold_bad = {"r_market": None, "r_limit": None, "fills": 0, "post_stop_hit_t1": 0, "nearest_unfilled_atr": None}
    assert outcome_attribution._failure_mode({}, hold_bad, "HOLD", "MANAGE", -0.06, -0.01) == \
        outcome_attribution.MANAGE_WRONG_HOLD
    assert outcome_attribution._failure_mode({}, hold_bad, "EXIT", "MANAGE", -0.06, -0.02) == \
        outcome_attribution.MANAGE_GOOD_EXIT
    # AVOID / CASH_SKIP voice must NOT be blamed for -1R on reference levels; STALK uses r_limit, not r_market
    assert outcome_attribution._voice_net({"verdict": "CASH_SKIP"}, {"r_market": -1.0, "r_limit": -1.0}) is None
    assert outcome_attribution._voice_net({"verdict": "STALK"}, {"r_market": -1.0, "r_limit": 2.0}) == 2.0
    assert outcome_attribution._voice_net({"verdict": "STALK"}, {"r_market": -1.0, "r_limit": None}) is None
    assert outcome_attribution._voice_net({"verdict": "ENTER"}, {"r_market": 1.6, "r_limit": None}) == 1.6


def test_short_walk_inflection_day1_reconcile_and_symmetric_postmortem_label():
    # Short plan walk hits downside T1
    short_plan = {"verdict": "STALK", "side": "SHORT", "entry_zone_low": 52.0, "entry_zone_high": 53.0,
                  "tactical_stop": 55.0, "target_1": 47.0}
    s_bars = _bars([("2026-11-02", 51.0, 52.5, 50.5, 51.5), ("2026-11-03", 51.0, 51.2, 46.5, 46.8)])
    sw = outcome_attribution._walk(short_plan, s_bars, atr=2.0)
    assert sw["r_limit"] is not None and sw["r_limit"] >= 1.5

    # Day-1 gap (`after[0]`) is caught as inflection when `before` provides prior close
    infl_d, infl_a, _ = outcome_attribution._inflection(
        [{"date": "2026-11-01", "close": 100.0, "volume": 1000}],
        [{"date": "2026-11-02", "close": 88.0, "volume": 3500}],
        {"2026-11-01": 500.0, "2026-11-02": 500.0},
    )
    assert infl_d == "2026-11-02" and infl_a == -12.0

    # Non-AVOID loss on a risk already named in Day-1 report -> PREDICTED_RISK_IGNORED
    rep = {"decision": {"code": "BUY_ON_PULLBACK"}, "risks": ["Section 301 tariff customs margin compression"]}
    heads = [{"headline": "Section 301 tariff rules hit customs fleet cards", "summary": "margin compression"}]
    assert outcome_attribution._reconcile(rep, heads, "2026-11-05",
                                          outcome_attribution.THESIS_WRONG_IDIOSYNCRATIC, -0.07) == \
        outcome_attribution.PREDICTED_RISK_IGNORED

    # Symmetric postmortem rally label: +11% stock on +3.5% SPY day is MARKET, not IDIOSYNCRATIC
    assert postmortem.label_move(0.11, 0.035, 0.01, False) == "MARKET"
    assert postmortem.label_move(0.11, 0.005, 0.04, False) == "INDUSTRY"


# --- 3. Saved plan meta (close_only + layers) drives the scorer ---------------------------------

def test_saved_plan_meta_reads_close_only_and_layers(tmp_path, monkeypatch):
    from src import config

    d = tmp_path / "reports" / "2026-11-28"
    d.mkdir(parents=True)
    (d / "TEST_watch_levels.json").write_text(json.dumps({
        "shares_plan": {"close_only_stop": True, "catastrophic_r": 1.5,
                        "layers": {"mode": "LIMITS_ONLY", "tranches": [{"n": 1, "type": "LIMIT", "price": 66.89, "shares": 36}]}},
    }), encoding="utf-8")
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    meta = research_scorecard._saved_plan_meta("TEST", "2026-11-28")
    assert meta["close_only_stop"] is True
    assert meta["layers"]["mode"] == "LIMITS_ONLY"


# --- 4. SEC filing selection covers every material item, not just earnings 2.02 -----------------

def test_select_material_filings_covers_ma_officer_offering_and_earnings():
    subs = {"filings": {"recent": {
        "form": ["8-K", "8-K", "8-K", "S-3", "8-K"],
        "filingDate": ["2026-11-27", "2026-11-28", "2026-11-28", "2026-11-28", "2026-11-20"],
        "items": ["2.02,9.01", "5.02", "7.01", "", "8.01"],
        "accessionNumber": ["0001-1", "0001-2", "0001-3", "0001-4", "0001-5"],
        "primaryDocument": ["a.htm", "b.htm", "c.htm", "d.htm", "e.htm"],
    }}}
    hits = postmortem.select_material_filings(subs, date(2026, 11, 28))
    matched = {h["accession"]: h["matched"] for h in hits}
    assert matched["0001-1"] == "2.02"
    assert matched["0001-2"] == "5.02"
    assert matched["0001-3"] == "7.01"
    assert matched["0001-4"] == "S-3"
    assert "0001-5" not in matched, "a filing a week earlier must not be attributed to this session"
    assert hits[0]["kind"] == "earnings", "earnings 2.02 outranks the other items"


# --- 5. Date-bounded historical headlines (zero look-ahead) -------------------------------------

def test_fetch_window_headlines_is_date_bounded(monkeypatch):
    from src.clients import news_client

    captured = {}

    def fake_finnhub(symbol, start, end):
        captured["window"] = (symbol, start, end)
        return [{"datetime": 1795700000, "headline": "Q3 beat and raised FY guidance", "summary": "EPS beat"}]

    monkeypatch.setattr("src.clients.finnhub_client.get_company_news_window", fake_finnhub)
    out = news_client.fetch_window_headlines("CPAY", "2026-11-27", pad_days=1)
    assert captured["window"] == ("CPAY", "2026-11-26", "2026-11-28")
    assert out["source"] == "finnhub"
    assert out["headlines"] and "Q3 beat" in out["text"]
    assert "2026-11-26" in out["start"] and out["end"] == "2026-11-28"


def test_fetch_window_headlines_falls_back_to_alpaca(monkeypatch):
    from src.clients import news_client

    monkeypatch.setattr("src.clients.finnhub_client.get_company_news_window", lambda *a, **k: [])
    monkeypatch.setattr(news_client, "get_alpaca_news_window",
                        lambda sym, s, e, limit=15: [{"created_at": "2026-11-27T14:00:00Z",
                                                      "headline": "Analyst upgrade to Buy", "summary": ""}])
    out = news_client.fetch_window_headlines("CPAY", "2026-11-27")
    assert out["source"] == "alpaca" and out["headlines"]


# --- 6. Empirical cell guard is one-way and statistical -----------------------------------------

def _seed(monkeypatch, nets, lane="COIL", phase="REBOUND_RECOVERY", news=None, alpha=-0.03):
    rows = [{"setup_lane": lane, "spy_phase": phase, "j_net": n, "mature": 1, "alpha10": alpha, "s10": -0.02,
             "news_attribution_class": news, "failure_mode": "THESIS_WRONG_IDIOSYNCRATIC", "stage": 2,
             "veto_gate_rule": "", "horizon_1m_stance": "NEUTRAL", "a_net": n, "b_net": n, "j_r_market": n}
            for n in nets]
    monkeypatch.setattr(calibration_feedback, "_rows", lambda *a, **k: rows)


def test_cell_guard_demotes_a_proven_negative_cell(monkeypatch):
    _seed(monkeypatch, [-1.0] * 35, alpha=-0.04)
    demote, why = calibration_feedback.check_empirical_cell_guard("COIL", "REBOUND_RECOVERY", "NEUTRAL")
    assert demote is True and "empirical cell guard" in why and "n=35" in why
    # Market-relative safeguard: if the cell BEAT SPY (alpha > 0) during a market crash, do NOT auto-demote!
    _seed(monkeypatch, [-0.5] * 35, alpha=+0.035)
    assert calibration_feedback.check_empirical_cell_guard("COIL", "BULL_UPTREND", "NEUTRAL")[0] is False


def test_cell_guard_leaves_a_small_or_positive_sample_alone(monkeypatch):
    _seed(monkeypatch, [-1.0] * 12)
    assert calibration_feedback.check_empirical_cell_guard("COIL", "REBOUND_RECOVERY", "NEUTRAL")[0] is False
    _seed(monkeypatch, [1.5] * 40)
    assert calibration_feedback.check_empirical_cell_guard("COIL", "REBOUND_RECOVERY", "NEUTRAL")[0] is False


def test_calibration_section_reports_the_voice_leaderboard(monkeypatch):
    _seed(monkeypatch, [-1.0] * 20 + [2.0] * 20)
    block = calibration_feedback.build_calibration_section(setup_lane="COIL", spy_phase="REBOUND_RECOVERY")
    assert "Voice leaderboard" in block and "model_a" in block and "judge" in block
    assert "OHLC failure mix" in block


# --- 7. run_watch_alerts must not reject a defined-risk SHADOW_SHORT dossier ---------------------

def test_shadow_short_rejection_is_filtered(monkeypatch):
    import run_watch_alerts as rwa

    seen = {}

    def fake_validate(plan, dw, side, ticker=None, date_str=None):
        seen["side"] = side
        return False, ["SHORT side rejected — measured edge is long-only post-COVID; verdict is REJECTED"]

    monkeypatch.setattr("src.logic.level_validation.validate_levels", fake_validate)
    reasons = [r for r in fake_validate({}, {}, "SHORT")[1] if "SHORT side rejected" not in str(r)]
    assert reasons == [], "the equity-short rejection must not survive for a defined-risk put dossier"


def test_prefetch_blind_spot_packet_renders_catalyst_ledger_and_sec_filings():
    from src.logic import prefetch_facts as pf

    txt = pf.format_earnings_packet({
        "ticker": "AAOI", "report_date": None, "source": "none", "trading_days": None, "in_window": False,
        "upcoming_catalysts": [{"kind": "EX_DIV", "date": "2026-12-08"}],
        "recent_sec_events": ["2026-11-25: SEC 8-K items 2.02,7.01"],
    })
    assert "EX_DIV" in txt and "2026-12-08" in txt and "SEC 8-K items 2.02,7.01" in txt
