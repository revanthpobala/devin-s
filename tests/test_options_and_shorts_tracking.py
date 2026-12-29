"""Defined-risk Calls & Puts, options visibility, and shadow-short tracking regressions.

Covers the audited flaws:
  - options_menu strike-grid misses ($5/$10 grid straddling T1) and the bear menu
  - evaluate_option_actionability / promote_primary_option (the R floor, liquidity, 1R budget)
  - strike_validator credit verticals and the target-aware short-leg drift band
  - pine_short_plan + choose_side shadow shorts
  - scorecard short R math (market / limit) and the mirror alpha
  - pattern_miner date-equal weighting
  - suggested_trades_auditor: all vehicles visible, by_vehicle KPIs, report-menu backfill
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

import pandas as pd
import pytest


# --- options menu: strike grid + bear tiers -------------------------------------------------

def _df(strikes, spot, put=False):
    rows = []
    for k in strikes:
        intrinsic = max(0.0, (k - spot) if put else (spot - k))
        mid = intrinsic + max(0.5, 4.0 - abs(k - spot) * 0.15)
        rows.append({"strike": k, "bid": mid - 0.2, "ask": mid + 0.2, "impliedVolatility": 0.4})
    return pd.DataFrame(rows)


def _grid_chain(spot, strikes):
    exps = [str(date.today() + timedelta(days=35)), str(date.today() + timedelta(days=270))]
    return exps, (lambda e: (_df(strikes, spot), _df(strikes, spot, put=True)))


def test_tier1_prices_grid_straddling_t1():
    """COO case: spot 60.50, T1 63.36, $5 grid -> 60/65 is the only spread, valued at T1."""
    from src.logic.options_menu import build_options_menu

    strikes = [float(k) for k in range(40, 90, 5)]
    m = build_options_menu("X", 60.50, {"tactical_stop": 58.73, "target_1": 63.36},
                           today=date.today(), chain=_grid_chain(60.50, strikes))
    ts = m["tactical_spread"]
    assert ts["structure"] == "BULL_CALL_SPREAD"
    assert (ts["long_strike"], ts["short_strike"]) == (60.0, 65.0)
    assert ts["r_at_t1"] is not None


def test_bear_menu_builds_put_spread_and_long_put():
    from src.logic.options_menu import build_options_menu

    strikes = [float(k) for k in range(80, 130, 5)]
    m = build_options_menu("X", 100.0, {"tactical_stop": 110.0, "target_1": 88.0},
                           today=date.today(), chain=_grid_chain(100.0, strikes), side="SHORT")
    assert m["tactical_spread"]["structure"] == "BEAR_PUT_SPREAD"
    assert m["tactical_spread"]["long_strike"] >= 100.0 > m["tactical_spread"]["short_strike"]
    assert m["leaps"]["structure"] == "LONG_PUT"
    assert m["levels_used"] == {"stop": 110.0, "t1": 88.0}


def test_bear_income_tier_is_defined_risk_only():
    from src.logic.options_menu import build_options_menu

    strikes = [float(k) for k in range(80, 130, 5)]
    m = build_options_menu("X", 100.0, {"tactical_stop": 106.0, "target_1": 88.0},
                           today=date.today(), chain=_grid_chain(100.0, strikes), side="SHORT")
    inc = m["income_or_csp"]
    if inc["structure"] != "NONE":
        assert inc["structure"] == "BEAR_CALL_SPREAD"
        assert inc["long_strike"] > inc["short_strike"], "a naked short call must never be emitted"
        assert inc["max_loss"] and inc["max_loss"] > 0


# --- actionability gate ---------------------------------------------------------------------

def _menu(r=2.0, max_loss=300.0, ba=10.0):
    return {"tactical_spread": {"structure": "BULL_CALL_SPREAD", "r_at_t1": r, "max_loss": max_loss,
                                "bid_ask_pct": ba, "mid_debit": 3.0}}


def test_actionability_requires_r_floor_and_budget():
    from src.logic.options_menu import evaluate_option_actionability

    ok = evaluate_option_actionability(_menu(r=2.0), side="LONG", horizons={"1W": {"stance": "FAVORABLE"}},
                                       risk_budget_usd=500.0)
    assert ok["actionable"] is True and ok["tier"] == "tactical_spread" and ok["contracts"] == 1

    thin = evaluate_option_actionability(_menu(r=1.2), side="LONG", risk_budget_usd=500.0)
    assert thin["actionable"] is False and "below floor" in thin["reason"]

    rich = evaluate_option_actionability(_menu(r=2.0, max_loss=2000.0), side="LONG", risk_budget_usd=500.0)
    assert rich["actionable"] is False and "risk budget" in rich["reason"]

    wide = evaluate_option_actionability(_menu(r=2.0, ba=40.0), side="LONG", risk_budget_usd=500.0)
    assert wide["actionable"] is False and "bid-ask" in wide["reason"]


def test_actionability_event_floor_is_higher():
    from src.logic.options_menu import evaluate_option_actionability

    r16 = evaluate_option_actionability(_menu(r=1.6), side="LONG", veto="NONE", risk_budget_usd=500.0)
    assert r16["actionable"] is True
    r16_event = evaluate_option_actionability(_menu(r=1.6), side="LONG", veto="EVENT_RISK", risk_budget_usd=500.0)
    assert r16_event["actionable"] is False, "post-earnings IV crush needs the higher floor"
    r20_event = evaluate_option_actionability(_menu(r=2.0), side="LONG", veto="EVENT_RISK", risk_budget_usd=500.0)
    assert r20_event["actionable"] is True


def test_actionability_short_needs_unfavorable_horizon():
    from src.logic.options_menu import evaluate_option_actionability

    menu = {"tactical_spread": {"structure": "BEAR_PUT_SPREAD", "r_at_t1": 2.0, "max_loss": 300.0}}
    bad = evaluate_option_actionability(menu, side="SHORT", horizons={"1W": {"stance": "FAVORABLE"}})
    assert bad["actionable"] is False and "UNFAVORABLE" in bad["reason"]
    good = evaluate_option_actionability(menu, side="SHORT", horizons={"1W": {"stance": "UNFAVORABLE"}})
    assert good["actionable"] is True


def test_promote_primary_option_prefers_the_given_tier():
    from src.logic.options_menu import promote_primary_option

    menu = {"tactical_spread": {"structure": "BULL_CALL_SPREAD", "summary": "s1", "mid_debit": 3.0},
            "leaps": {"structure": "LONG_CALL", "summary": "s2", "mid_debit": 40.0}}
    p = promote_primary_option(menu)
    assert p["structure"] == "BULL_CALL_SPREAD" and p["target_debit"] == 3.0
    p2 = promote_primary_option(menu, tier="leaps")
    assert p2["structure"] == "LONG_CALL" and p2["tier"] == "leaps"


# --- strike validator: credit verticals + drift band ---------------------------------------

def test_credit_verticals_are_accepted_with_credit_semantics():
    from src.logic.strike_validator import validate_spread_geometry

    # Bull put spread: short the higher put, long the lower one, credit 1.50 of a 5 wide.
    ok, defects = validate_spread_geometry("BULL_PUT_SPREAD", 100.0, 95.0, 100.0, 1.5)
    assert ok is True, defects
    # Bear call spread: short the lower call, long the higher one.
    ok2, d2 = validate_spread_geometry("BEAR_CALL_SPREAD", 100.0, 105.0, 100.0, 1.5)
    assert ok2 is True, d2
    # Credit >= width is impossible.
    ok3, d3 = validate_spread_geometry("BULL_PUT_SPREAD", 100.0, 95.0, 100.0, 6.0)
    assert ok3 is False and any("Credit" in d for d in d3)


def test_short_leg_drift_is_target_aware_but_long_leg_stays_tight():
    from src.logic.strike_validator import validate_spread_geometry

    # Long leg 16% away is still stale.
    ok, defects = validate_spread_geometry("BULL_CALL_SPREAD", 100.0, 84.0, 105.0, 3.0)
    assert ok is False and any("long strike" in d for d in defects)
    # Short leg 30% away passes when the plan's own target sits there.
    assert validate_spread_geometry("BULL_CALL_SPREAD", 100.0, 98.0, 130.0, 3.0, target=140.0)[0] is True


# --- short contract pieces ------------------------------------------------------------------

def test_pine_short_plan_geometry():
    from src.logic.pine_levels import pine_short_plan

    dw = {"close": 100.0, "Short Entry Zone Bot": 102.0, "Short Entry Zone Top": 104.0,
          "Short Stop Loss": 110.0, "Short Target": 88.0}
    p = pine_short_plan(dw)
    assert p and p["stop"] == 110.0 and p["target"] == 88.0 and p["zone_high"] == 104.0
    # A long-shaped window has no short plan.
    assert pine_short_plan({"close": 100.0, "Short Stop Loss": 90.0, "Short Target": 120.0}) is None


def test_choose_side_shadow_short():
    from src.logic.deep_research.deterministic import choose_side

    dw = {"close": 100.0, "Short Stop Loss": 110.0, "Short Target": 88.0,
          "Short Entry Zone Bot": 102.0, "Short Entry Zone Top": 104.0}
    assert choose_side(dw, "RR_SETUP") is None
    assert choose_side(dw, "RR_SETUP", allow_shadow_short=True) == "SHORT"
    assert choose_side({"close": 100.0}, "SHADOW_SHORT", allow_shadow_short=True) == "SHORT"
    # A held name is always long/manage.
    assert choose_side(dw, "RR_SETUP", held=True, allow_shadow_short=True) == "LONG"


def test_short_scorecard_math_mirrors_the_long():
    from src.tracking.research_scorecard import score_limit, score_market

    after = [{"date": "d1", "open": 99.0, "high": 103.0, "low": 98.0, "close": 100.0},
             {"date": "d2", "open": 95.0, "high": 96.0, "low": 87.0, "close": 90.0}]
    # Short from the next open (99), stop 110, target 88 -> target printed on d2.
    r = score_market(after, 110.0, 88.0, short=True)
    assert r == pytest.approx((99.0 - 88.0) / (110.0 - 99.0), rel=1e-6)
    # Limit at the zone top 102 fills on d1's high, then hits the target.
    rl = score_limit(after, 102.0, 110.0, 88.0, short=True)
    assert rl == pytest.approx((102.0 - 88.0) / (110.0 - 102.0), rel=1e-6)


# --- pattern miner --------------------------------------------------------------------------

def test_pattern_miner_date_equal_weighting():
    from src.tracking.pattern_miner import _agg

    # One cluster day with three bad prints must not dominate two single-day prints.
    vals = [("2026-11-02", -0.10), ("2026-11-02", -0.10), ("2026-11-02", -0.10),
            ("2026-11-03", 0.02), ("2026-11-04", 0.02)]
    a = _agg(vals)
    assert a["n"] == 5 and a["n_dates"] == 3
    assert a["raw"] == pytest.approx(-0.052, abs=1e-3)
    assert a["dew"] == pytest.approx((-0.10 + 0.02 + 0.02) / 3, abs=1e-3)


# --- auditor: all vehicles visible + backfill ----------------------------------------------

@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    import src.tracking.watch_manager as wm

    db = tmp_path / "audit.db"
    monkeypatch.setattr(wm, "DB_PATH", db)
    wm.init_watch_db()
    yield db


def _seed(db, **row):
    base = {"ticker": "AAA", "date": "2026-11-10", "side": "LONG", "trade_type": "OPTIONS",
            "trade_structure": "BULL_CALL_SPREAD", "trade_label": "BULL CALL SPREAD (98/105)",
            "entry_type": "OPTIONS_ENTRY", "entry_price": 100.0, "entry_zone_low": 99.0,
            "entry_zone_high": 101.0, "tactical_stop": 95.0, "target_1": 110.0,
            "long_strike": 98.0, "short_strike": 105.0, "target_debit": 3.0,
            "max_profit": 700.0, "max_loss": 300.0, "last_price": 100.0,
            "distance_to_entry_pct": 0.0, "status": "IN_TRADE", "is_primary": 1,
            "created_at": "2026-11-10T09:00:00"}
    base.update(row)
    conn = sqlite3.connect(str(db))
    cols = ",".join(base.keys())
    ph = ",".join("?" * len(base))
    conn.execute(f"INSERT INTO suggested_trades_audit ({cols}) VALUES ({ph})", list(base.values()))
    conn.commit()
    conn.close()


def test_audit_summary_shows_all_vehicles_and_by_vehicle(audit_db):
    from src.tracking.suggested_trades_auditor import get_audit_summary

    _seed(audit_db)
    _seed(audit_db, ticker="AAA", trade_type="EQUITY", trade_structure="SHARES",
          trade_label="SHARES", is_primary=0, long_strike=None, short_strike=None, target_debit=None)
    _seed(audit_db, ticker="AAA", trade_type="EQUITY", trade_structure="LAYERED_L1",
          trade_label="LAYER 1 LIMIT", is_primary=0, long_strike=None, short_strike=None, target_debit=None)
    _seed(audit_db, ticker="BBB", side="SHORT", trade_type="OPTIONS", trade_structure="BEAR_PUT_SPREAD",
          trade_label="BEAR PUT SPREAD (105/95)", long_strike=105.0, short_strike=95.0, is_primary=0)

    res = get_audit_summary(tab="ALL", window=100, _from_evaluate=True)
    assert res["tab_counts"]["options"] == 2
    assert res["tab_counts"]["layered"] == 1
    assert res["tab_counts"]["short"] == 1
    assert res["summary"]["total_vehicles"] == 4
    assert res["summary"]["total_trades"] == 1, "headline counts one primary row per thesis"
    assert set(res["by_vehicle"]) == {"DIRECTIONAL_OPTIONS", "SHARES", "LAYERED", "SHORT"}
    assert res["by_vehicle"]["SHORT"]["count"] == 1

    opts = get_audit_summary(tab="OPTIONS", window=100, _from_evaluate=True)
    assert opts["pagination"]["total_items"] == 2


def test_backfill_recovers_menu_from_report_json(audit_db, tmp_path, monkeypatch):
    import src.tracking.watch_manager as wm
    from src.tracking.suggested_trades_auditor import backfill_missing_report_menus

    rep = tmp_path / "reports" / "2026-11-16"
    rep.mkdir(parents=True)
    (rep / "FIVE_watch_levels.json").write_text(json.dumps({
        "ticker": "FIVE", "date": "2026-11-16", "side": "LONG", "verdict": "STALK",
        "shares_plan": {"tactical_stop": 233.78, "target_1": 251.6, "entry_zone_low": 240.0, "entry_zone_high": 241.0},
        "options_menu": {"levels_used": {"stop": 233.78, "t1": 251.6},
                         "tactical_spread": {"structure": "BULL_CALL_SPREAD", "summary": "240/250 call spread",
                                             "long_strike": 240.0, "short_strike": 250.0, "mid_debit": 4.2,
                                             "expiration": "2026-12-18"}},
    }), encoding="utf-8")
    conn = sqlite3.connect(str(audit_db))
    conn.execute("INSERT INTO watch_targets (ticker, date, verdict, status, is_active, updated_at) "
                 "VALUES ('FIVE','2026-11-16','STALK','STALKING',1,'2026-11-16T12:00:00')")
    conn.commit()
    conn.close()

    class _Cfg:
        BASE_DIR = tmp_path

    monkeypatch.setattr("src.config.BASE_DIR", tmp_path)
    assert backfill_missing_report_menus() == 1
    conn = sqlite3.connect(str(audit_db))
    row = conn.execute("SELECT raw_json, options_structure, options_summary FROM watch_targets WHERE ticker='FIVE'").fetchone()
    conn.close()
    assert row[1] == "BULL_CALL_SPREAD"
    assert "call spread" in row[2]
    assert json.loads(row[0])["options_menu"]["tactical_spread"]["long_strike"] == 240.0


def test_untracked_report_dossier_is_ingested_not_dropped(audit_db, tmp_path, monkeypatch):
    """A swing-gate CASH_SKIP dropped the whole dossier: 42/126 researched names had zero vehicles."""
    from src.tracking.suggested_trades_auditor import backfill_missing_report_menus

    rep = tmp_path / "reports" / "2026-11-19"
    rep.mkdir(parents=True)
    for sym, stance, stop in (("LH", "FAVORABLE", 363.42), ("NOPLAN", "NEUTRAL", 0)):
        (rep / f"{sym}_report.json").write_text(json.dumps({
            "ticker": sym, "date": "2026-11-19", "side": "LONG", "verdict": "CASH_SKIP",
            "horizons": {"1Y": {"stance": stance}, "MULTI_YEAR": {"stance": stance}},
            "plan": {"entry_zone_low": 369.41, "entry_zone_high": 371.55,
                     "tactical_stop": stop, "target_1": 389.63},
            "options_menu": {"leaps": {"structure": "LONG_CALL", "summary": "LEAPS", "long_strike": 300.0}},
        }), encoding="utf-8")

    monkeypatch.setattr("src.config.BASE_DIR", tmp_path)
    assert backfill_missing_report_menus() >= 2
    conn = sqlite3.connect(str(audit_db))
    got = dict(conn.execute("SELECT ticker, status FROM watch_targets WHERE ticker IN ('LH','NOPLAN')").fetchall())
    conn.close()
    assert got["LH"] == "LONG_TERM_WATCH", "a FAVORABLE 1Y/MY dossier stays tracked with levels"
    assert got["NOPLAN"] == "SKIPPED_NO_PLAN", "no levels -> still accounted for, never PASS"


def test_long_horizon_scorecard_columns_and_stance_cut(audit_db, monkeypatch):
    import src.tracking.research_scorecard as rs

    conn = sqlite3.connect(str(audit_db))
    rs._init(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(research_scorecard)")}
    conn.close()
    assert {"h63", "h126", "h252", "s63", "s126", "s252", "stance_1y", "stance_my"} <= cols

    bars = [{"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "open": 100, "high": 101, "low": 99,
             "close": 100 + i} for i in range(80)]
    row = {"date": bars[0]["date"], "ticker": "AAA", "spot_at_signal": 100.0, "entry_low": 99,
           "entry_high": 101, "stop": 95, "target_1": 130, "atr_at_signal": 2.0, "side": "LONG"}
    out = rs.score_row(row, bars, {b["date"]: 500.0 for b in bars}, [b["date"] for b in bars])
    assert out["h21"] is not None and out["h63"] is not None
    assert out["h126"] is None, "126 bars have not elapsed yet"


def test_scorecard_run_writes_long_horizon_columns(audit_db, monkeypatch):
    """The 8 new placeholders must match the columns on a real INSERT, not just at _init time."""
    import src.tracking.research_scorecard as rs

    conn = sqlite3.connect(str(audit_db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS suggestions (id INTEGER PRIMARY KEY, ticker TEXT, date TEXT, source TEXT,"
        " side TEXT, verdict TEXT, gate_status TEXT, kind TEXT, entry_low REAL, entry_high REAL, stop REAL,"
        " target_1 REAL, target_2 REAL, atr_at_signal REAL, spot_at_signal REAL, setup_lane TEXT,"
        " rr_at_market_at_signal REAL, notes TEXT, created_at TEXT)")
    conn.execute(
        "INSERT INTO suggestions (ticker, date, source, side, verdict, gate_status, kind, entry_low,"
        " entry_high, stop, target_1, atr_at_signal, spot_at_signal, created_at) VALUES"
        " ('AAA','2026-09-01','contract','LONG','STALK','PASS','NEW',99,101,95,130,2.0,100.0,'2026-09-01T09:00:00')")
    conn.commit()
    conn.close()

    import datetime as _dt
    days = [(_dt.date(2026, 9, 1) + _dt.timedelta(days=i)).isoformat() for i in range(150)]
    monkeypatch.setattr(rs, "_bars", lambda tk, start: [
        {"date": d, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0 + i * 0.2}
        for i, d in enumerate(days)])
    out = rs.run()
    assert out["scored"] >= 1
    conn = sqlite3.connect(str(audit_db))
    row = conn.execute("SELECT h5, h21, h63, stance_1y FROM research_scorecard WHERE ticker='AAA'").fetchone()
    conn.close()
    assert row is not None and row[0] is not None and row[1] is not None and row[2] is not None


def test_executive_brief_buckets_never_mix_stage4_into_compounders(audit_db, tmp_path, monkeypatch):
    from datetime import date
    from src.tracking import income_digest

    today_str = date.today().isoformat()
    rep = tmp_path / "reports" / today_str
    rep.mkdir(parents=True)
    rows = {
        "STAGE2": ({"1W": "NEUTRAL", "1M": "FAVORABLE", "3M": "FAVORABLE", "6M": "FAVORABLE",
                    "1Y": "FAVORABLE", "MULTI_YEAR": "FAVORABLE"}, 150.0),
        "STAGE4": ({"1W": "UNFAVORABLE", "1M": "UNFAVORABLE", "3M": "FAVORABLE", "6M": "FAVORABLE",
                    "1Y": "FAVORABLE", "MULTI_YEAR": "FAVORABLE"}, 270.0),
    }
    for sym, (hz, stop) in rows.items():
        (rep / f"{sym}_report.json").write_text(json.dumps({
            "ticker": sym, "date": today_str, "side": "LONG", "verdict": "STALK",
            "as_of": {"live_price": stop + 6},
            "horizons": {k: {"stance": v} for k, v in hz.items()},
            "plan": {"entry_zone_low": stop + 5, "entry_zone_high": stop + 7,
                     "tactical_stop": stop, "target_1": stop + 25},
        }), encoding="utf-8")

    monkeypatch.setattr("src.config.BASE_DIR", tmp_path)
    income_digest._BRIEF_CACHE[1] = None
    brief = income_digest.build_executive_brief(5)
    comp = {r["ticker"] for r in brief["compounders"]}
    shop = {r["ticker"] for r in brief["shopping_list"]}
    assert "STAGE2" in comp and "STAGE2" not in shop
    assert "STAGE4" in shop and "STAGE4" not in comp
    assert "Act today" in income_digest.format_executive_brief_md(brief) or brief["act_now"] == []


def test_executive_brief_reprices_from_live_batch_and_drops_old_reports(audit_db, tmp_path, monkeypatch):
    """The brief must not serve a signal-day price as today's: the live batch re-prices every row,
    and a dossier older than the lookback window is not a today plan."""
    from datetime import date, timedelta
    from src.tracking import income_digest
    import src.clients.price_client as price_client

    today_str = date.today().isoformat()
    old_str = (date.today() - timedelta(days=90)).isoformat()
    hz = {"1W": "NEUTRAL", "1M": "FAVORABLE", "3M": "FAVORABLE", "6M": "FAVORABLE",
          "1Y": "FAVORABLE", "MULTI_YEAR": "FAVORABLE"}
    for date_dir, sym, live_px in ((today_str, "LIVE", 100.0), (old_str, "OLD", 100.0)):
        rep = tmp_path / "reports" / date_dir
        rep.mkdir(parents=True)
        (rep / f"{sym}_report.json").write_text(json.dumps({
            "ticker": sym, "date": date_dir, "side": "LONG", "verdict": "STALK",
            "as_of": {"live_price": live_px},
            "horizons": {k: {"stance": v} for k, v in hz.items()},
            "plan": {"entry_zone_low": 95.0, "entry_zone_high": 96.0,
                     "tactical_stop": 90.0, "target_1": 130.0},
        }), encoding="utf-8")

    monkeypatch.setattr("src.config.BASE_DIR", tmp_path)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(price_client, "get_current_prices_batch",
                        lambda syms, context="surveillance": {"LIVE": 95.5})
    income_digest._BRIEF_CACHE[1] = None
    brief = income_digest.build_executive_brief(5)

    row = next(r for r in brief["compounders"] if r["ticker"] == "LIVE")
    assert row["spot"] == 95.5, "signal-day price must be replaced by the live batch quote"
    assert row["in_zone"] is True, "zone membership is re-derived from the live price"
    assert not any(r["ticker"] == "OLD" for r in brief["compounders"]), "stale dossier leaked into today"


def test_tastytrade_none_mid_does_not_crash(monkeypatch):
    """A Tastytrade row with no bid/ask/mid must not raise TypeError on round(None, 2)."""
    from src.clients import options_client as oc
    from src.clients import tastytrade_client as tt

    class _FakeTT:
        def get_option_chain_quotes(self, *a, **k):
            return {"spot": 100.0, "rows": [
                {"exp": "2026-12-18", "strike": 100.0, "dte": 30,
                 "calls": {"bid": None, "ask": None, "mid": None},
                 "puts": {"bid": 1.0, "ask": 1.2, "mid": None}},
            ]}

    monkeypatch.setattr(tt, "get_tastytrade_client", lambda: _FakeTT())
    oc._PROVIDER_COOLDOWN_UNTIL.pop("tastytrade", None)
    out = oc._fetch_tastytrade_chain("XYZ", {"direction": "BOTH", "min_dte": 1, "max_dte": 60})
    assert out is not None and "100" in str(out)


def test_option_provider_timeout_sets_cooldown_and_expired_skips(monkeypatch):
    import time as _t

    from src.clients import options_client as oc

    class _BoomTT:
        def get_option_chain_quotes(self, *a, **k):
            raise ConnectionError("Connection to api.tastytrade.com timed out.")

    from src.clients import tastytrade_client as tt

    monkeypatch.setattr(tt, "get_tastytrade_client", lambda: _BoomTT())
    oc._PROVIDER_COOLDOWN_UNTIL.pop("tastytrade", None)
    oc._fetch_tastytrade_chain("XYZ", {"direction": "BOTH", "min_dte": 1, "max_dte": 60})
    assert oc._PROVIDER_COOLDOWN_UNTIL.get("tastytrade", 0) > _t.time()

    # A cooling-down provider is skipped immediately (no second HTTP attempt).
    called = {"n": 0}

    def _should_not_run(*a, **k):
        called["n"] += 1
        raise AssertionError("tastytrade called while cooling down")

    monkeypatch.setattr(tt, "get_tastytrade_client", _should_not_run)
    assert oc._fetch_tastytrade_chain("XYZ", {"direction": "BOTH", "min_dte": 1, "max_dte": 60}) is None
    assert called["n"] == 0

    # An already-expired contract never touches any provider.
    for name in ("_fetch_schwab_chain", "_fetch_tastytrade_chain", "_fetch_alpaca_chain"):
        monkeypatch.setattr(oc, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError(f"{name} called")))
    assert oc.get_option_legs("AAPL", "2020-01-01") is None
    oc._PROVIDER_COOLDOWN_UNTIL.pop("tastytrade", None)


def test_sync_suggested_trades_scoped_to_single_ticker(audit_db):
    import src.tracking.watch_manager as wm
    from src.tracking.suggested_trades_auditor import sync_suggested_trades_from_watch_targets

    conn = sqlite3.connect(str(audit_db))
    for sym in ("AAA", "BBB"):
        conn.execute(
            "INSERT INTO watch_targets (ticker, date, verdict, status, side, entry_type, "
            "entry_zone_low, entry_zone_high, tactical_stop, target_1, updated_at, is_active) "
            "VALUES (?, '2026-11-10', 'STALK', 'STALKING', 'LONG', 'LIMIT', 99, 101, 95, 110, "
            "'2026-11-10T12:00:00', 1)", (sym,))
    conn.commit()
    conn.close()

    assert sync_suggested_trades_from_watch_targets(ticker="AAA") >= 1
    conn = sqlite3.connect(str(audit_db))
    tickers = {r[0] for r in conn.execute("SELECT DISTINCT ticker FROM suggested_trades_audit")}
    conn.close()
    assert tickers == {"AAA"}, "scoped sync must not touch other tickers"


def test_audit_gap_fixes_decision_label_cash_skip_and_shifted_zone():
    from src.logic.deep_research.deterministic import decision_label
    from src.logic.options_menu import build_options_menu, evaluate_option_actionability
    from src.tracking.pattern_miner import _defined_risk_r
    from src.tracking.suggested_trades_auditor import _CREDIT_STRUCTS

    assert "BEAR_CALL_SPREAD" in _CREDIT_STRUCTS
    # CASH_SKIP never auto-upgrades unless HARD_FUNDAMENTAL bear pivot; income tier never upgrades.
    inc_only = {"income_or_csp": {"structure": "BEAR_CALL_SPREAD", "r_at_t1": 2.5, "max_loss": 200.0}}
    assert evaluate_option_actionability(inc_only, side="SHORT")["actionable"] is False
    assert evaluate_option_actionability(_menu(r=2.2), side="LONG", verdict="CASH_SKIP")["actionable"] is False
    assert evaluate_option_actionability(
        {"tactical_spread": {"structure": "BEAR_PUT_SPREAD", "r_at_t1": 2.2, "max_loss": 250.0}},
        side="SHORT", verdict="CASH_SKIP", veto="HARD_FUNDAMENTAL",
        horizons={"1W": {"stance": "UNFAVORABLE"}},
    )["actionable"] is True

    # decision_label surfaces BUY_OPTIONS_NOW when options upgraded a passive/event verdict.
    dec = decision_label(
        {"side": "LONG", "verdict": "ENTER (Event Call Spread — Defined Risk)",
         "verdict_upgraded_from": "WATCH (EVENT RISK)", "options_actionable": 1,
         "option_gate": "BULL_CALL_SPREAD: R 2.1", "veto": "EVENT_RISK"},
        {"verdict": "WATCH (EVENT RISK)", "veto": "EVENT_RISK", "entry_kind": "LIMIT", "levels": {}},
        {"close": 100.0, "live": 100.0, "fade": 1.0},
    )
    assert dec["code"] == "BUY_OPTIONS_NOW" and "CALL SPREAD" in dec["label"]

    # shifted_chain attaches entry_zone_quote on STALK pullback plans.
    strikes = [float(k) for k in range(80, 130, 5)]
    m = build_options_menu("X", 105.0, {"tactical_stop": 94.0, "target_1": 115.0,
                                        "entry_zone_low": 98.0, "entry_zone_high": 100.0},
                           today=date.today(), chain=_grid_chain(105.0, strikes))
    assert m["tactical_spread"]["entry_zone_quote"]["at_price"] == 100.0

    # Immature (<10 bars) rows return None; hitting T1 along the path books full width.
    assert _defined_risk_r([{"high": 102.0, "low": 99.0, "close": 100.0}] * 3, 100.0, 110.0, False) is None
    bars_hit = [{"high": 111.0 if i == 4 else 102.0, "low": 99.0, "close": 101.0} for i in range(12)]
    assert _defined_risk_r(bars_hit, 100.0, 110.0, False) == pytest.approx((10.0 - 3.5) / 3.5, rel=1e-3)


def test_expired_itm_income_settles_at_intrinsic_not_free_win(audit_db, monkeypatch):
    from unittest.mock import patch

    from src.tracking.suggested_trades_auditor import _AUDIT_CACHE, evaluate_all_suggested_trades

    _AUDIT_CACHE.clear()
    _seed(audit_db, ticker="ITM_CSP", trade_type="INCOME", trade_structure="CASH_SECURED_PUT",
          trade_label="CSP 100", entry_type="INCOME_ENTRY", options_expiration="2020-01-17",
          long_strike=None, short_strike=100.0, target_debit=2.0, max_profit=200.0, max_loss=9800.0,
          last_price=85.0, status="IN_TRADE")
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle",
               return_value={"status": "STOP_BREACHED", "was_filled": True, "fill_price": 100.0, "exit_price": 85.0}), \
         patch("src.tracking.execution_validator.get_bars_since_date", return_value=None), \
         patch("src.tracking.suggestion_scorer.evaluate_all_suggestions", return_value={}):
        evaluate_all_suggested_trades(refresh_quotes=False, window=100)
    conn = sqlite3.connect(str(audit_db))
    st_row, pnl, mid = conn.execute(
        "SELECT status, dollar_pnl, exit_option_mid FROM suggested_trades_audit WHERE ticker='ITM_CSP'").fetchone()
    conn.close()
    assert st_row == "STOP_BREACHED" and mid == 15.0 and pnl == pytest.approx(-1300.0)


def test_benchmark_curve_normalizes_at_zero_with_index_series(audit_db, monkeypatch):
    import pandas as pd
    from src.ui.routes import trades as tr_mod

    conn = sqlite3.connect(str(audit_db))
    conn.execute("CREATE TABLE IF NOT EXISTS suggestions (id INTEGER PRIMARY KEY, ticker TEXT, date TEXT, source TEXT,"
                 " side TEXT, gate_status TEXT, scorer_version INTEGER, exit_date TEXT, r_net REAL)")
    conn.execute("INSERT INTO suggestions (ticker, date, source, side, gate_status, scorer_version, r_net) VALUES"
                 " ('AAA','2026-11-01','contract','LONG','PASS',2,1.5)")
    conn.commit()
    conn.close()
    monkeypatch.setattr("src.config.research_watch_db_path", lambda: audit_db)
    idx = pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-03"])
    monkeypatch.setattr("src.tracking.execution_validator.get_bars_since_date",
                        lambda sym, s: pd.DataFrame({"close": [100.0, 102.0, 105.0] if sym == "AAA" else [500.0, 500.0, 505.0]}, index=idx))
    tr_mod._SUGGESTED_CACHE.pop("benchmark_curve", None)
    res = tr_mod.get_benchmark_curve_endpoint()
    assert res["success"] is True and res["indexes"]["SPY"][0] == 0.0
    assert res["books"]["picks_hold"]["values"] == [0.0, 2.0, 5.0]
    assert "regime_switched" in res["books"] and len(res["regime_bull"]) == 3
    assert res["daily_contributors"]["2026-11-02"][0]["ticker"] == "AAA"


def test_monte_carlo_short_plugin_and_option_ev_gate():
    import numpy as np
    import pandas as pd
    from src.logic.options_menu import evaluate_option_actionability
    from src.plugins.monte_carlo_plugin import MonteCarloPlugin

    # 1. MonteCarloPlugin simulates symmetric SHORT barriers (Short Target < S0 < Short Stop).
    closes = 100.0 * np.exp(np.cumsum(np.random.default_rng(7).normal(0, 0.015, 60)))
    df = pd.DataFrame({"close": closes, "high": closes * 1.01, "low": closes * 0.99})
    spot = float(closes[-1])
    mc = MonteCarloPlugin().run("XYZ", df, {"close": spot, "side": "SHORT",
                                            "Short Target": round(spot * 0.93, 2),
                                            "Short Stop Loss": round(spot * 1.04, 2)})
    h21 = mc["monte_carlo_horizons"][21]
    assert h21["p_target_first_pct"] is not None and h21["p_stop_first_pct"] is not None

    # 2. evaluate_option_actionability rejects negative GBM EV, enforces strict <=1R budget, and flags P(Stop)>=75%.
    over_1r = evaluate_option_actionability(_menu(r=2.0, max_loss=600.0), side="LONG", risk_budget_usd=500.0)
    assert over_1r["actionable"] is False and "1R" in over_1r["reason"]

    bad_ev = evaluate_option_actionability(
        _menu(r=1.6), side="LONG", horizons={"1W": {"stance": "FAVORABLE"}},
        model_touch={"PINE_TARGET": {"p_touch_21b": 20.0}, "PINE_STOP": {"p_touch_21b": 80.0}},
    )
    assert bad_ev["actionable"] is False and "GBM touch EV" in bad_ev["reason"]

    good_ev = evaluate_option_actionability(
        _menu(r=2.0), side="LONG", horizons={"1W": {"stance": "FAVORABLE"}},
        model_touch={"PINE_TARGET": {"p_touch_21b": 55.0}, "PINE_STOP": {"p_touch_21b": 82.0}},
    )
    assert good_ev["actionable"] is True and good_ev["mc_stop_shield"] is True and good_ev["mc_ev_r"] == 0.65






def test_catalyst_lanes_macro_surprise_day0_and_0dte_confluence(audit_db, tmp_path, monkeypatch):
    import src.tracking.forward_log as fl
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: tmp_path / "fwd.json")
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from src.tracking.earnings_drift_scan import day0_catalyst_candidate
    from src.tracking.macro_calendar import macro_surprise

    ET = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 20, 9, 0, tzinfo=ET)
    ev = [{"title": "CPI m/m", "at": "2026-11-20T08:30:00-05:00", "forecast": "0.3", "actual": "0.5"},
          {"title": "PPI m/m", "at": "2026-11-20T08:30:00-05:00", "forecast": "0.2", "actual": "0.2"}]
    ms = macro_surprise(now, ev)
    assert ms["active"] is True and ms["bias"] == "BEARISH_NDX" and len(ms["releases"]) == 1

    # Symmetric Day-0 catalyst: +5% gap held at the highs -> LONG; -5% gap held at the lows -> SHORT.
    def _bars(gap, close_at_high=True):
        out = [{"date": f"d{i}", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0}
               for i in range(60)]
        o = 100.0 * (1 + gap)
        hi, lo = (o * 1.02, o * 0.98)
        c = hi * 0.99 if close_at_high else lo * 1.01
        out[-1].update(open=o, high=hi, low=lo, close=c, volume=4000.0)
        return out

    up = day0_catalyst_candidate(_bars(0.05))
    dn = day0_catalyst_candidate(_bars(-0.05, close_at_high=False))
    assert up["side"] == "LONG" and up["target_1"] > up["close"] > up["stop"] and up["rr"] >= 1.5
    assert dn["side"] == "SHORT" and dn["target_1"] < dn["close"] < dn["stop"] and dn["rr"] >= 1.5
    assert day0_catalyst_candidate(_bars(0.02)) is None, "below the 4% catalyst floor is not this lane"

    # 0DTE confluence: agreement is required, a conflict is never reported as triggered.
    import src.logic.index_trade_engine as eng
    from src.tracking import catalyst_ledger as cl

    monkeypatch.setattr(eng, "_structure", lambda s, n, p, **k: {"trend_15m": "UP", "vol_expanding": True})
    monkeypatch.setattr(eng, "_ivr", lambda s: 40.0)
    monkeypatch.setattr(cl, "_spot", lambda s: 100.0)
    monkeypatch.setattr(cl, "_one_week_bias", lambda t: "LONG")
    monkeypatch.setattr(cl, "day0_reactions", lambda d: [])
    monkeypatch.setattr(
        eng,
        "_intraday_plan",
        lambda *a, **k: {"state": "TRIGGERED", "side": "LONG", "entry": 100.0, "stop": 99.0, "target_1": 102.0, "rr": 2.0},
    )
    rows = cl.evaluate_catalyst_0dte(now)
    assert rows and all(r["status"] == "CONFLUENCE_TRIGGERED" for r in rows if r["ticker"] == "SPY" or True)
    monkeypatch.setattr(
        eng,
        "_intraday_plan",
        lambda *a, **k: {"state": "TRIGGERED", "side": "SHORT", "entry": 100.0, "stop": 101.0, "target_1": 98.0, "rr": 2.0},
    )
    cl._0DTE_CACHE.clear()  # 30s cache is intentional; clear to re-evaluate the flipped tape
    rows2 = cl.evaluate_catalyst_0dte(now)
    assert all(r["status"] == "CONFLICT" for r in rows2 if r["research_side"] == "LONG")


def test_analyze_exhaustion_playbook_opex_and_analogs_offline(monkeypatch):
    import numpy as np
    import pandas as pd
    import yfinance as yf
    from src.tracking import catalyst_ledger as cl

    cl._EXHAUSTION_CACHE.clear()
    idx = pd.date_range("2025-01-01", periods=260, freq="B")
    px = np.full(260, 100.0)
    px[220], px[221] = 95.0, 91.0  # historical -9% 2d drop followed by recovery to 100
    px[-2], px[-1] = 96.0, 91.5    # live -8.5% 2d drop closing at dead low
    df = pd.DataFrame({"Close": px, "High": px + 2.0, "Low": px, "Volume": np.full(260, 1000.0)}, index=idx)

    class _FakeT:
        def history(self, *a, **k):
            return df

    monkeypatch.setattr(yf, "Ticker", lambda s: _FakeT())
    monkeypatch.setattr(cl, "_spot", lambda s: 91.5)
    monkeypatch.setattr("src.clients.options_client.get_option_expiries", lambda *a, **k: [])
    res = cl.analyze_exhaustion_playbook("QQQ", 500.0)
    assert res["success"] is True and res["exhaustion"]["verdict"].startswith("WAIT_")
    assert res["analogs_20y"]["n_events"] >= 1


def test_take_and_untake_by_ticker_updates_both_suggestions_and_watch_targets(tmp_path, monkeypatch):
    import src.tracking.position_state as ps
    import src.ui.routes.trades as tr_mod

    db_file = tmp_path / "take.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE suggestions (id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, stop REAL, target_1 REAL,"
                 " target_2 REAL, entry_high REAL, entry_low REAL, taken INTEGER DEFAULT 0, your_fill REAL, notes TEXT)")
    conn.execute("CREATE TABLE watch_targets (ticker TEXT PRIMARY KEY, date TEXT, verdict TEXT, side TEXT,"
                 " tactical_stop REAL, target_1 REAL, target_2 REAL, entry_zone_low REAL, entry_zone_high REAL,"
                 " status TEXT, user_taken INTEGER DEFAULT 0, fill_price REAL, quantity REAL, updated_at TEXT, options_summary TEXT)")
    conn.execute("INSERT INTO suggestions (ticker, side, stop, target_1, entry_low, entry_high) VALUES ('XOM','LONG',150,170,158,160)")
    conn.execute("INSERT INTO watch_targets (ticker, date, verdict, side, tactical_stop, target_1, entry_zone_low, entry_zone_high, status)"
                 " VALUES ('XOM','2026-11-20','ENTER','LONG',150,170,158,160,'STALKING')")
    conn.commit()
    conn.close()

    from contextlib import contextmanager
    @contextmanager
    def _fake_db():
        c = sqlite3.connect(str(db_file))
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    iso_pos = tmp_path / "pos.json"
    iso_pos.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ps, "POSITIONS_FILE", iso_pos)
    monkeypatch.setattr(tr_mod, "get_db", _fake_db)

    r1 = tr_mod.take_trade_endpoint({"ticker": "XOM", "fill_price": 159.0, "quantity": 25})
    assert r1["success"] is True
    c = sqlite3.connect(str(db_file))
    assert c.execute("SELECT taken, your_fill FROM suggestions WHERE ticker='XOM'").fetchone() == (1, 159.0)
    assert c.execute("SELECT user_taken, status, fill_price FROM watch_targets WHERE ticker='XOM'").fetchone() == (1, "IN_TRADE", 159.0)
    c.close()

    r2 = tr_mod.untake_trade_endpoint({"ticker": "XOM"})
    assert r2["success"] is True
    c = sqlite3.connect(str(db_file))
    assert c.execute("SELECT taken FROM suggestions WHERE ticker='XOM'").fetchone() == (0,)
    assert c.execute("SELECT user_taken, status FROM watch_targets WHERE ticker='XOM'").fetchone() == (0, "WATCH")
    c.close()


def test_choose_side_picks_short_on_stage4_two_sided_card_and_keeps_held_long():
    from src.logic.deep_research.deterministic import choose_side

    # Exact SPX Stage-4 card: close 6910.39, Short Zone 6929-6962 (19 pts away), Long Zone 6751-6785 (125 pts away)
    spx_dw = {
        "close": 6910.39, "Context Stage Age Pack": 8 * 12 + 4,  # Stage 4 (declining), age 12
        "Long Entry Zone Bot": 6751.37, "Long Entry Zone Top": 6784.92,
        "Long Stop Loss": 6684.27, "Long Target": 7250.09,
        "Short Entry Zone Bot": 6929.00, "Short Entry Zone Top": 6962.54,
        "Short Stop Loss": 7029.64, "Short Target": 6768.14,
    }
    assert choose_side(spx_dw, "WATCH_SHADOW", held=False, allow_shadow_short=True) == "SHORT"
    assert choose_side(spx_dw, "WATCH_SHADOW", held=True, allow_shadow_short=True) == "LONG"
    # Stage 2 card with identical levels keeps LONG
    stage2_dw = {**spx_dw, "Context Stage Age Pack": 8 * 12 + 2}
    assert choose_side(stage2_dw, "RR_SETUP", held=False, allow_shadow_short=True) == "LONG"


def test_stage4_bear_put_coil_call_spread_and_no_stage4_layers(audit_db):
    from src.logic.deep_research.deterministic import choose_side
    from src.logic.layered_entry import build_layers
    from src.logic.options_menu import evaluate_option_actionability
    from src.tracking.suggested_trades_auditor import get_audit_summary, sync_suggested_trades_from_watch_targets

    # 1. SPY <= 20 EMA blocks bullish CSP/bull-put premium selling ONLY — defined-risk debit BULL_CALL_SPREAD stays actionable!
    call_ok = evaluate_option_actionability(
        _menu(r=2.1), side="LONG", horizons={"3M": {"stance": "FAVORABLE"}, "1W": {"stance": "NEUTRAL"}},
        risk_budget_usd=500.0, spy_above_ema20=False,
    )
    assert call_ok["actionable"] is True and call_ok["tier"] == "tactical_spread"

    put_sell_blocked = evaluate_option_actionability(
        {"tactical_spread": {"structure": "BULL_PUT_SPREAD", "r_at_t1": 2.1, "max_loss": 250.0}},
        side="LONG", horizons={"1W": {"stance": "FAVORABLE"}}, risk_budget_usd=500.0, spy_above_ema20=False,
    )
    assert put_sell_blocked["actionable"] is False and "SPY below 20 EMA" in put_sell_blocked["reason"]

    # 2. Stage-4 card in SPY <= 20 EMA routes automatically to SHORT (BEAR_PUT_SPREAD) even with allow_shadow_short=False
    st4_dw = {
        "close": 100.0, "Context Stage Age Pack": 8 * 10 + 4, "spy_above_ema20": False,
        "Short Entry Zone Bot": 101.0, "Short Entry Zone Top": 103.0,
        "Short Stop Loss": 108.0, "Short Target": 88.0,
    }
    assert choose_side(st4_dw, "STAGE4_BEAR_PUT", held=False, allow_shadow_short=False) == "SHORT"
    assert choose_side(st4_dw, "WATCH_SHADOW", held=False, allow_shadow_short=False) == "SHORT"

    # 3. Trader-style Pyramid Layering: Stage 4 keeps LIMITS_ONLY (no market starter), enforces real ATR spacing
    # (never $0.36 penny-bunching!), and inverse-pyramids shares (25%/35%/40%) within the 1R $500 risk budget!
    lay_st4 = build_layers(53.82, 52.40, 53.37, 51.04, 63.12, atr=2.5, risk_budget_usd=500, stage=4, pyramid=True)
    assert lay_st4 is not None and lay_st4["mode"] == "LIMITS_ONLY"
    assert all(t["type"] == "LIMIT" for t in lay_st4["tranches"])
    assert lay_st4["risk_usd_if_all_fill"] <= 500.0

    lay_pyr = build_layers(105.0, 97.68, 98.40, 93.00, 115.0, atr=3.0, risk_budget_usd=500, stage=2, pyramid=True)
    assert len(lay_pyr["tranches"]) == 3
    shs = [t["shares"] for t in lay_pyr["tranches"]]
    pxs = [t["price"] for t in lay_pyr["tranches"]]
    assert shs[0] <= shs[1] <= shs[2], f"inverse pyramid must add bigger size lower: {shs}"
    assert pxs[0] - pxs[1] >= 0.30 * 3.0 and pxs[1] - pxs[2] >= 0.25 * 3.0, f"rungs must not penny-bunch: {pxs}"
    assert lay_pyr["risk_usd_if_all_fill"] <= 500.0

    # 4. Syncing an EXPIRED watch_target never clobbers TARGET_HIT, and 3 stopped LAYERED rungs count as 1 (-1.0R) loss, NOT -3.0R!
    for i in (1, 2, 3):
        _seed(audit_db, ticker="FCX_TEST", date="2099-01-01", trade_type="EQUITY", trade_structure=f"LAYERED_L{i}",
              status="STOP_BREACHED", r_multiple=-1.0, dollar_pnl=-66.0, is_primary=0, outcome_notes="STOP_BREACHED: -1.00R")
    _seed(audit_db, ticker="WIN", date="2026-11-10", trade_type="EQUITY", trade_structure="SHARES",
          status="TARGET_HIT", r_multiple=1.8, dollar_pnl=900.0, outcome_notes="TARGET_HIT: +1.80R")
    conn = sqlite3.connect(str(audit_db))
    conn.execute(
        "INSERT INTO watch_targets (ticker, date, verdict, status, side, entry_type, "
        "entry_zone_low, entry_zone_high, tactical_stop, target_1, updated_at, is_active) "
        "VALUES ('WIN', '2026-11-10', 'ENTER', 'EXPIRED', 'LONG', 'LIMIT', 99, 101, 95, 110, '2026-11-20T12:00:00', 1)"
    )
    conn.commit()
    conn.close()
    sync_suggested_trades_from_watch_targets(ticker="WIN")
    rep = get_audit_summary(tab="ALL", window=100, _from_evaluate=True)
    assert rep["summary"]["won_count"] >= 1
    assert rep["by_vehicle"]["LAYERED"]["lost"] == 1 and rep["by_vehicle"]["LAYERED"]["net_r"] == -1.0



def test_app_lifecycle_never_kills_live_daemons_under_pytest(monkeypatch):
    from fastapi.testclient import TestClient
    import src.ui.services.daemon_manager as dm
    from src.ui.app import create_app

    killed = []
    monkeypatch.setattr(dm, "stop_etf_flow_processes", lambda: killed.append("etf"))
    monkeypatch.setattr(dm, "stop_notifier_processes", lambda: killed.append("notif"))
    with TestClient(create_app()):
        pass
    assert killed == [], "TestClient shutdown must never kill live production daemons"


def test_expired_0dte_condor_settles_on_expiry_close_not_current_spot(audit_db, monkeypatch):
    """Regression: expired index condors were settled on today's spot and left IN_TRADE forever with a
    garbage frozen mark. QQQ 11-30 closed INSIDE its 650/659 shorts, so it keeps the full credit."""
    from unittest.mock import patch

    import src.tracking.suggested_trades_auditor as sta

    sta._AUDIT_CACHE.clear()
    monkeypatch.setattr(sta, "_expiry_close", lambda tk, exp: {"INSIDE": 658.15, "BREACH": 670.0}[tk])
    for tk in ("INSIDE", "BREACH"):
        _seed(audit_db, ticker=tk, side="NEUTRAL", trade_type="INCOME", trade_structure="IRON_CONDOR__INDEX_0DTE_CONDOR",
              trade_label="INDEX_0DTE_CONDOR (645/650P · 659/664C)", entry_type="MARKET", options_expiration="2020-01-17",
              long_strike=650.0, short_strike=659.0, target_debit=1.25, max_profit=125.0, max_loss=375.0,
              last_price=700.0, status="IN_TRADE", vehicle_tier="index_0dte",
              exit_option_mid=None if tk == "BREACH" else 5.0, exit_date=None if tk == "BREACH" else "2020-01-20")
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle",
               return_value={"status": "IN_TRADE", "was_filled": True, "fill_price": 656.0}), \
         patch("src.tracking.execution_validator.get_bars_since_date", return_value=None), \
         patch("src.tracking.suggestion_scorer.evaluate_all_suggestions", return_value={}):
        sta.evaluate_all_suggested_trades(refresh_quotes=False, window=100)
    conn = sqlite3.connect(str(audit_db))
    got = {r[0]: r[1:] for r in conn.execute("SELECT ticker, status, r_multiple FROM suggested_trades_audit")}
    conn.close()
    assert got["INSIDE"][0] == "TARGET_HIT" and got["INSIDE"][1] == pytest.approx(0.33, abs=0.01)
    assert got["BREACH"][0] == "STOP_BREACHED" and got["BREACH"][1] == pytest.approx(-1.0, abs=0.01)

    # evaluate_all_suggested_trades must skip rows owned by mark_provider='condor_live'.
    _seed(audit_db, ticker="LIVEIC", date="2026-12-28", side="NEUTRAL", trade_type="INCOME",
          trade_structure="IRON_CONDOR__INDEX_0DTE_CONDOR", options_expiration="2026-12-28",
          long_strike=733.0, short_strike=738.0, target_debit=0.68, max_profit=68.0, max_loss=232.0,
          status="TARGET_HIT", r_multiple=0.29, dollar_pnl=68.0, mark_provider="condor_live",
          exit_date="2026-12-28", exit_option_mid=0.0)
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle",
               return_value={"status": "IN_TRADE", "was_filled": True, "fill_price": 735.0}), \
         patch("src.tracking.execution_validator.get_bars_since_date", return_value=None), \
         patch("src.tracking.suggestion_scorer.evaluate_all_suggestions", return_value={}):
        sta.evaluate_all_suggested_trades(refresh_quotes=False, window=100)
    conn = sqlite3.connect(str(audit_db))
    live_row = conn.execute("SELECT status, r_multiple, mark_provider FROM suggested_trades_audit WHERE ticker='LIVEIC'").fetchone()
    conn.close()
    assert live_row == ("TARGET_HIT", 0.29, "condor_live")


def test_condor_lane_scores_from_settled_audit_rows_not_diverging_ledger(audit_db, tmp_path, monkeypatch):
    """For INDEX_0DTE_CONDOR only mark_provider='condor_live' rows count (old 'expired' rows stay ignored)."""
    from src.tracking import forward_log as fl

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for tk, r, st, mp in (
        ("SPY", 0.5, "TARGET_HIT", "condor_live"),
        ("QQQ", -1.0, "STOP_BREACHED", "condor_live"),
        ("SMH", 0.4, "TARGET_HIT", "expired"),
        ("IWM", None, "IN_TRADE", None),
    ):
        _seed(audit_db, ticker=tk, date="2026-11-30", trade_type="INCOME", side="NEUTRAL",
              trade_structure="IRON_CONDOR__INDEX_0DTE_CONDOR", status=st, r_multiple=r, mark_provider=mp)
    res = fl._audit_condor_results()
    assert res["INDEX_0DTE_CONDOR"] == {("SPY", "2026-11-30"): 0.5, ("QQQ", "2026-11-30"): -1.0}
    assert res["INDEX_SWING_CONDOR"] == {}

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    f_path = tmp_path / "fwd_audit.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(fl, "_audit_condor_results", lambda: res)
    f_path.write_text('{"INDEX_0DTE_CONDOR": [{"ticker": "SPY", "timestamp": "2026-11-30T09:00:00", "rule": "INDEX_0DTE_CONDOR",'
                      ' "data": {"option": {"put_short_strike": 1, "call_short_strike": 2}}}]}', encoding="utf-8")
    lane = fl.score_forward_lanes(write_output=False)["lanes"]["INDEX_0DTE_CONDOR"]
    assert lane["scored_n"] == 2 and lane["audit_settled_n"] == 2 and lane["avg_r"] == -0.25


def test_spx_forward_lane_separated_from_spy(audit_db, tmp_path, monkeypatch):
    """SPX rows bucket per rule as '<RULE>_SPX' so SPX+SPY never double-count and rules never blend,
    and attach_measurement adds 'ETF proxy' for SPX regardless of source."""
    from src.logic import index_trade_engine as eng
    from src.tracking import forward_log as fl

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for tk, struct, r, mp in (
        ("SPY", "IRON_CONDOR__INDEX_0DTE_CONDOR", 0.5, "condor_live"),
        ("QQQ", "IRON_CONDOR__INDEX_0DTE_CONDOR", -1.0, "condor_live"),
        ("SPX", "IRON_CONDOR__INDEX_0DTE_CONDOR", 0.8, "condor_live"),
        ("SPX", "IRON_CONDOR__INDEX_SWING_CONDOR", 0.4, "expired"),
    ):
        _seed(audit_db, ticker=tk, date="2026-11-30", trade_type="INCOME", side="NEUTRAL",
              trade_structure=struct, status="TARGET_HIT", r_multiple=r, mark_provider=mp)
    res_spx = fl._audit_condor_results()
    assert res_spx["INDEX_0DTE_CONDOR"] == {("SPY", "2026-11-30"): 0.5, ("QQQ", "2026-11-30"): -1.0}
    assert res_spx["INDEX_0DTE_CONDOR_SPX"] == {("SPX", "2026-11-30"): 0.8}
    assert res_spx["INDEX_SWING_CONDOR_SPX"] == {("SPX", "2026-11-30"): 0.4}

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    f_path = tmp_path / "fwd_spx.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(fl, "_audit_condor_results", lambda: res_spx)
    f_path.write_text('{"INDEX_0DTE_CONDOR": ['
                      '{"ticker": "SPY", "timestamp": "2026-11-30T09:00:00", "rule": "INDEX_0DTE_CONDOR", "data": {}},'
                      '{"ticker": "SPX", "timestamp": "2026-11-30T09:00:00", "data": {}}]}',
                      encoding="utf-8")
    assert fl.get_rule_forward_stats("INDEX_0DTE_CONDOR")["observations"] == 1
    assert fl.get_rule_forward_stats("INDEX_0DTE_CONDOR_SPX")["observations"] == 1
    assert fl.get_rule_forward_stats("INDEX_SWING_CONDOR_SPX")["observations"] == 0
    lanes = fl.score_forward_lanes(write_output=False)["lanes"]
    assert lanes["INDEX_0DTE_CONDOR"]["scored_n"] == 2 and lanes["INDEX_0DTE_CONDOR"]["observations"] == 1
    assert lanes["INDEX_0DTE_CONDOR_SPX"]["scored_n"] == 1 and lanes["INDEX_0DTE_CONDOR_SPX"]["avg_r"] == 0.8
    assert lanes["INDEX_SWING_CONDOR_SPX"]["scored_n"] == 1 and lanes["INDEX_SWING_CONDOR_SPX"]["avg_r"] == 0.4

    # attach_measurement must append 'ETF proxy' for SPX even when source is forward_lane_scorecard.
    monkeypatch.setattr(fl, "get_lane_measurement", lambda rule: {
        "status": "FORWARD_LOG", "badge": "FWD LOG · n=12/200", "source": "forward_lane_scorecard", "n": 12,
    })
    p = eng.attach_measurement({"rule": "INDEX_0DTE_CONDOR", "state": "ARMED"}, sym="SPX")
    assert "ETF proxy" in p["measurement"]["badge"]
    assert "Big-4 ETF proxy" in p["measurement"]["source"]
    assert p["measurement"]["proxy_for"] == "SPX"
