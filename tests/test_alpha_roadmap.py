"""
Alpha-roadmap verification tests:
  - 4-provider option leg router (Schwab -> Tastytrade -> Alpaca -> yfinance)
  - options_menu tiers + LAYERED tranche sync into suggested_trades_audit
  - level_engine L1/L2/L3 tranche arming
  - vehicle opportunity alert firing + dedupe
  - WATCH_SHADOW PASS-only migration preserving REJECTED_BY_GATE
  - SPY empty-bar protection in research_scorecard
"""

import json
from datetime import date, timedelta
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from src.tracking.watch_manager import init_watch_db, upsert_watch_target, _get_connection, _db_lock


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    db = tmp_path / "test_alpha.db"
    monkeypatch.setenv("RESEARCH_WATCH_DB", str(db))
    from src.tracking import watch_manager
    watch_manager.DB_PATH = db
    init_watch_db()
    yield


# ---------------------------------------------------------------------------
# 1. Four-provider option leg router
# ---------------------------------------------------------------------------

def _grid(expiry: str, rows) -> dict:
    grid = {}
    for strike, cbid, cask, pbid, pask in rows:
        grid[(expiry, float(strike))] = {
            "exp": expiry, "dte": 30, "strike": float(strike),
            "calls": {"bid": cbid, "ask": cask, "mid": round((cbid + cask) / 2, 2),
                      "iv": 30.0, "delta": 0.5, "oi": 100, "vol": 50},
            "puts": {"bid": pbid, "ask": pask, "mid": round((pbid + pask) / 2, 2),
                     "iv": 32.0, "delta": -0.5, "oi": 100, "vol": 50},
        }
    return grid


def _fake_chain(grid_rows: dict, source: str, spot: float = 100.0):
    def _fetch(ticker, intent):
        from src.clients import options_client as oc
        sink = oc._GRID_SINK.get()
        if sink is not None:
            sink.update(grid=grid_rows, spot=spot, source=source)
        return "rendered"
    return _fetch


def _fail(ticker, intent):
    return None


def test_option_legs_falls_through_to_yfinance(monkeypatch):
    from src.clients import options_client as oc
    oc._LEG_CACHE.clear()
    expiry = (date.today() + timedelta(days=30)).isoformat()
    monkeypatch.setattr(oc, "_fetch_schwab_chain", _fail)
    monkeypatch.setattr(oc, "_fetch_tastytrade_chain", _fail)
    monkeypatch.setattr(oc, "_fetch_alpaca_chain", _fail)
    yf_legs = {"provider": "yfinance", "spot": 100.0, "expiry": expiry, "dte": 30,
               "legs": {("C", 100.0): {"bid": 2.0, "ask": 2.2, "mid": 2.1}}}
    monkeypatch.setattr(oc, "_yf_legs", lambda t, e: dict(yf_legs))
    res = oc.get_option_legs("XYZ", expiry)
    assert res and res["provider"] == "yfinance"
    assert res["legs"][("C", 100.0)]["mid"] == 2.1


def test_option_legs_provider_order(monkeypatch):
    from src.clients import options_client as oc
    expiry = (date.today() + timedelta(days=30)).isoformat()
    grid = _grid(expiry, [(100, 2.0, 2.2, 1.9, 2.1)])

    # Schwab fails -> Tastytrade wins
    oc._LEG_CACHE.clear()
    monkeypatch.setattr(oc, "_fetch_schwab_chain", _fail)
    monkeypatch.setattr(oc, "_fetch_tastytrade_chain", _fake_chain(grid, "tastytrade"))
    monkeypatch.setattr(oc, "_fetch_alpaca_chain", _fail)
    res = oc.get_option_legs("XYZ", expiry)
    assert res["provider"] == "tastytrade"
    assert res["legs"][("C", 100.0)]["mid"] == 2.1

    # Schwab answers -> beats Tastytrade
    oc._LEG_CACHE.clear()
    monkeypatch.setattr(oc, "_fetch_schwab_chain", _fake_chain(grid, "schwab"))
    res = oc.get_option_legs("XYZ", expiry)
    assert res["provider"] == "schwab"


def test_quote_option_legs_priced_and_missing(monkeypatch):
    from src.clients import options_client as oc
    expiry = (date.today() + timedelta(days=30)).isoformat()
    grid = _grid(expiry, [(100, 2.0, 2.2, 1.9, 2.1), (105, 0.9, 1.1, 3.0, 3.2)])
    oc._LEG_CACHE.clear()
    monkeypatch.setattr(oc, "_fetch_schwab_chain", _fake_chain(grid, "schwab"))
    monkeypatch.setattr(oc, "_fetch_tastytrade_chain", _fail)
    monkeypatch.setattr(oc, "_fetch_alpaca_chain", _fail)

    priced = oc.quote_option_legs("XYZ", expiry, [("C", 100.0), ("C", 105.0)])
    assert priced["priced"] is True and priced["provider"] == "schwab"
    assert priced["quotes"][("C", 100.0)]["mid"] == 2.1
    assert priced["quotes"][("C", 105.0)]["mid"] == 1.0

    # A strike nobody quotes must not read as a real price
    oc._LEG_CACHE.clear()
    unpriced = oc.quote_option_legs("XYZ", expiry, [("C", 100.0), ("C", 999.0)])
    assert unpriced["priced"] is False
    assert unpriced["quotes"][("C", 999.0)] is None


# ---------------------------------------------------------------------------
# 2. options_menu + LAYERED tranche sync
# ---------------------------------------------------------------------------

def _menu_target(ticker: str) -> Dict[str, Any]:
    return {
        "ticker": ticker,
        "date": "2026-11-10",
        "side": "LONG",
        "entry_type": "LIMIT",
        "verdict": "ENTER",
        "shares_plan": {
            "entry_type": "LIMIT",
            "entry_zone_low": 245.0,
            "entry_zone_high": 248.0,
            "tactical_stop": 240.0,
            "target_1": 260.87,
            "layers": {"tranches": [
                {"n": 1, "type": "LIMIT", "price": 247.5, "shares": 10, "rr_at_fill": 2.0},
                {"n": 2, "type": "LIMIT", "price": 246.0, "shares": 10, "rr_at_fill": 2.5},
                {"n": 3, "type": "MARKET", "price": 248.0, "shares": 10, "rr_at_fill": 1.8},
            ]},
        },
        "options_menu": {
            "tactical_spread": {"structure": "BULL_CALL_SPREAD", "long_strike": 245.0,
                                "short_strike": 255.0, "mid_debit": 4.0,
                                "max_profit": 600.0, "max_loss": 400.0,
                                "expiration": "2027-01-15", "r_at_t1": 2.0},
            "income_or_csp": {"structure": "CASH_SECURED_PUT", "short_strike": 230.0,
                              "mid_credit": 2.5, "expiration": "2027-01-15"},
            "leaps": {"structure": "NONE"},
            "covered_call": {"structure": "NONE"},
        },
    }


def _audit_rows(ticker: str):
    with _db_lock, _get_connection() as conn:
        conn.row_factory = __import__("sqlite3").Row
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM suggested_trades_audit WHERE ticker = ?", (ticker,)).fetchall()]
        except Exception:
            return []


def test_options_menu_tiers_sync():
    from src.tracking.suggested_trades_auditor import sync_suggested_trades_from_watch_targets

    upsert_watch_target(_menu_target("TST1"))
    n = sync_suggested_trades_from_watch_targets()
    rows = _audit_rows("TST1")
    structs = {(r["trade_type"], r["trade_structure"]) for r in rows}

    assert ("OPTIONS", "BULL_CALL_SPREAD") in structs
    assert ("INCOME", "CASH_SECURED_PUT") in structs
    assert ("EQUITY", "SHARES") in structs
    assert ("EQUITY", "LAYERED_L1") in structs
    assert ("EQUITY", "LAYERED_L2") in structs
    assert ("EQUITY", "LAYERED_L3") in structs  # market starter still ledgered
    assert n >= 6

    spread = next(r for r in rows if r["trade_structure"] == "BULL_CALL_SPREAD")
    assert spread["long_strike"] == 245.0 and spread["short_strike"] == 255.0
    assert spread["target_debit"] == 4.0
    csp = next(r for r in rows if r["trade_structure"] == "CASH_SECURED_PUT")
    assert csp["status"] == "INCOME"
    l1 = next(r for r in rows if r["trade_structure"] == "LAYERED_L1")
    assert l1["entry_price"] == 247.5 and l1["entry_type"] == "LIMIT"


def test_bad_vertical_quarantined_not_dropped():
    from src.tracking.suggested_trades_auditor import sync_suggested_trades_from_watch_targets

    t = _menu_target("TST2")
    # Impossible: intrinsic at entry (246.5-240)=6.5 > debit 5.0
    t["options_menu"]["tactical_spread"] = {
        "structure": "BULL_CALL_SPREAD", "long_strike": 240.0, "short_strike": 280.0,
        "mid_debit": 5.0, "expiration": "2027-01-15"}
    upsert_watch_target(t)
    sync_suggested_trades_from_watch_targets()
    rows = _audit_rows("TST2")
    spread = next((r for r in rows if r["trade_structure"] == "BULL_CALL_SPREAD"), None)
    assert spread is not None
    assert spread["status"] == "INVALID_GEOMETRY"
    assert "QUARANTINED" in (spread["outcome_notes"] or "")


def test_layered_tranches_armed_in_level_engine():
    from src.tracking.level_engine import build_armed_levels

    plan = {"entry_zone_low": 245.0, "entry_zone_high": 248.0, "tactical_stop": 240.0,
            "target_1": 260.0,
            "layers": {"tranches": [
                {"n": 1, "type": "LIMIT", "price": 247.5},
                {"n": 2, "type": "LIMIT", "price": 246.0},
                {"n": 3, "type": "MARKET", "price": 248.0}]}}
    kinds = {lv.kind for lv in build_armed_levels(plan)}
    assert "LAYER_1" in kinds and "LAYER_2" in kinds
    assert "LAYER_3" not in kinds  # MARKET starters are immediate, not armed


# ---------------------------------------------------------------------------
# 3. Vehicle opportunity alert firing + dedupe
# ---------------------------------------------------------------------------

def test_option_opportunity_alert_fires_once():
    import run_watch_alerts as rwa

    fired = []
    monkey_calls = {"fired": False}
    with patch.object(rwa, "has_level_alert_today", return_value=False), \
         patch.object(rwa, "log_trigger_alert",
                      lambda *a, **k: (fired.append(a), monkey_calls.__setitem__("fired", True))):
        priced = {"provider": "schwab", "spot": 246.0, "dte": 60, "priced": True,
                  "quotes": {("C", 245.0): {"mid": 5.0}, ("C", 255.0): {"mid": 1.5}}}
        with patch("src.clients.options_client.quote_option_legs", return_value=priced):
            t = {
                "ticker": "TST3",
                "entry_zone_low": 245.0, "entry_zone_high": 248.0,
                "tactical_stop": 240.0, "target_1": 260.0,
                "raw_json": json.dumps({"options_menu": {
                    "tactical_spread": {"structure": "BULL_CALL_SPREAD", "long_strike": 245.0,
                                        "short_strike": 255.0, "mid_debit": 4.0,
                                        "expiration": (date.today() + timedelta(days=60)).isoformat(),
                                        "r_at_t1": 2.0}}}),
            }
            rwa._evaluate_vehicle_opportunities(t, live_price=246.0, now_et=date.today())
            assert monkey_calls["fired"] is True
            assert any("ENTRY_OPPORTUNITY_OPT" in str(c[1]) for c in fired)

    # Dedupe: a second firing same (ticker, level, day) is suppressed
    fired.clear()
    with patch.object(rwa, "has_level_alert_today", return_value=True), \
         patch.object(rwa, "log_trigger_alert", lambda *a, **k: fired.append(a)):
        assert rwa._emit_level_alert("TST3", "ENTRY_OPPORTUNITY_OPT_tactical_spread", "dup", 246.0) is False
        assert not fired


# ---------------------------------------------------------------------------
# 4. WATCH_SHADOW migration preserves REJECTED_BY_GATE
# ---------------------------------------------------------------------------

def test_watch_shadow_migration_scope():
    import sqlite3
    from src.tracking import suggestions_ledger as sl

    with _db_lock, _get_connection() as conn:
        sl.ensure_suggestions_schema(conn)
        cur = conn.cursor()
        for i, (gate, lane, verdict) in enumerate([
                ("PASS", "WATCH_SHADOW", "STALK"),
                ("PASS", "RR_SETUP", "CASH_SKIP"),
                ("PASS", "RR_SETUP", "WATCH (EVENT RISK)"),
                ("REJECTED_BY_GATE", "WATCH_SHADOW", "STALK"),
                ("PASS", "RR_SETUP", "ENTER")]):
            cur.execute(
                "INSERT INTO suggestions (ticker, date, source, gate_status, setup_lane, verdict)"
                " VALUES (?, ?, 'contract', ?, ?, ?)",
                (f"MIG{i}", "2026-11-10", gate, lane, verdict))
        conn.execute("PRAGMA user_version = 2")
        conn.commit()

    sl._SCHEMA_READY.clear()  # force the migration check to re-run
    with _db_lock, _get_connection() as conn:
        sl.ensure_suggestions_schema(conn)
        rows = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT ticker, gate_status, setup_lane FROM suggestions WHERE ticker LIKE 'MIG%'")}

    assert rows["MIG0"] == ("WATCH_SHADOW", "WATCH_SHADOW")
    assert rows["MIG1"] == ("WATCH_SHADOW", "RR_SETUP")
    assert rows["MIG2"] == ("WATCH_SHADOW", "RR_SETUP")
    assert rows["MIG3"] == ("REJECTED_BY_GATE", "WATCH_SHADOW")  # counterfactual preserved
    assert rows["MIG4"] == ("PASS", "RR_SETUP")                  # real PASS untouched


# ---------------------------------------------------------------------------
# 5. SPY empty-bar protection
# ---------------------------------------------------------------------------

def test_spy_empty_bars_skips_run(monkeypatch):
    from src.tracking import research_scorecard as rs
    from src.tracking.suggestions_ledger import append_suggestion

    append_suggestion({
        "ticker": "SPYT", "date": "2026-11-10", "source": "contract", "kind": "NEW",
        "side": "LONG", "verdict": "ENTER", "gate_status": "PASS",
        "entry_low": 100.0, "entry_high": 102.0, "stop": 96.0, "target_1": 112.0,
        "spot_at_signal": 103.0, "atr_at_signal": 2.0,
    })

    monkeypatch.setattr(rs, "_bars", lambda ticker, start: [])
    out = rs.run()
    assert out.get("skipped") == "no SPY bars"
    assert out["scored"] == 0
