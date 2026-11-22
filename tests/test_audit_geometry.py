"""
tests/test_audit_geometry.py
============================
Shared geometry gate, watch_manager guard, and auditor behavior tests
for the auditor geometry fix plan.
"""

from typing import Any, Dict
from unittest.mock import patch

import pytest

from src.logic.level_validation import check_geometry
from src.tracking.suggested_trades_auditor import evaluate_all_suggested_trades, get_audit_summary
from src.tracking.watch_manager import upsert_watch_target, init_watch_db, _get_connection, _db_lock


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    db = tmp_path / "test_audit_geom.db"
    monkeypatch.setenv("RESEARCH_WATCH_DB", str(db))
    from src import config
    from src.tracking import watch_manager, suggested_trades_auditor
    watch_manager.DB_PATH = db
    init_watch_db()
    suggested_trades_auditor._AUDIT_CACHE.clear()
    yield


def _target_payload(ticker: str, **overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "ticker": ticker,
        "date": "2026-09-22",
        "side": "LONG",
        "entry_type": "LIMIT",
        "entry_zone_low": 245.0,
        "entry_zone_high": 248.0,
        "tactical_stop": 240.0,
        "target_1": 260.87,
        "options_plan": {"actionable": False, "structure": "NONE"},
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 1. Shared geometry gate
# ---------------------------------------------------------------------------

def test_check_geometry_rejects_invalid_underlying():
    reasons = check_geometry(
        side="LONG",
        entry_type="LIMIT",
        entry_low=246.0,
        entry_high=250.5,
        breakout_level=0.0,
        stop=248.5,
        t1=260.87,
    )
    assert any("stop" in r.lower() for r in reasons), f"expected stop>=entry_low failure, got {reasons}"


def test_check_geometry_rejects_breakout_target_at_or_below_breakout():
    reasons = check_geometry(
        side="LONG",
        entry_type="BREAKOUT",
        entry_low=0.0,
        entry_high=0.0,
        breakout_level=245.0,
        stop=240.0,
        t1=245.0,
    )
    assert any("entry_high" in r.lower() for r in reasons), f"expected target<=breakout failure, got {reasons}"


def test_check_geometry_accepts_valid():
    reasons = check_geometry(
        side="LONG",
        entry_type="LIMIT",
        entry_low=167.66,
        entry_high=169.84,
        breakout_level=0.0,
        stop=163.41,
        t1=176.10,
    )
    assert reasons == [], f"expected clean geometry, got {reasons}"


# ---------------------------------------------------------------------------
# 2. Watch manager guard
# ---------------------------------------------------------------------------

def test_upsert_watch_target_refuses_amzn_payload():
    payload = _target_payload("AMZN", entry_zone_low=246.0, tactical_stop=248.5)
    upsert_watch_target(payload)
    with _db_lock, _get_connection() as conn:
        row = conn.execute("SELECT * FROM watch_targets WHERE ticker = 'AMZN'").fetchone()
    assert row is None, "AMZN bad geometry should be rejected"


# ---------------------------------------------------------------------------
# 3. Auditor behavior
# ---------------------------------------------------------------------------

def _insert_suggestion(ticker: str, side: str, trade_type: str, struct: str, status: str, spot: float = 0.0, fill: float = 0.0, exit_px: float = 0.0, max_profit: float = 0.0, max_loss: float = 0.0, is_primary: int = 1, r_multiple: float = None):
    trade_label = f"{struct} (test)"
    with _db_lock, _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, trade_label, status, last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1, target_2, max_profit, max_loss, is_primary, r_multiple, evaluated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ticker, "2026-09-22", side, trade_type, struct, trade_label, status, spot, fill, 245.0, 250.0, 240.0, 260.0, 270.0, max_profit, max_loss, is_primary, r_multiple, "2026-09-22T00:00:00", "2026-09-22T00:00:00"),
        )
        conn.commit()


def test_options_target_hit_scores_underlying_r():
    _insert_suggestion("GLW", "LONG", "OPTIONS", "BULL_CALL_SPREAD", "STALKING", spot=150.0, fill=146.5, max_profit=500.0, max_loss=200.0, is_primary=1, r_multiple=None)
    _insert_suggestion("GLW", "LONG", "EQUITY", "SHARES", "STALKING", spot=150.0, fill=146.5, is_primary=0, r_multiple=None)
    with _db_lock, _get_connection() as conn:
        conn.execute("UPDATE suggested_trades_audit SET tactical_stop = 143.5, target_1 = 150.0 WHERE ticker = 'GLW' AND trade_type = 'OPTIONS'")
        conn.commit()
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle", return_value={
        "status": "TARGET_HIT", "was_filled": True, "fill_price": 146.5, "exit_price": 150.0
    }):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    res = get_audit_summary(tab="ALL", force_sync=False)
    glw_rows = [t for t in res["trades"] if t["ticker"] == "GLW" and t["trade_type"] == "OPTIONS"]
    assert glw_rows, f"expected GLW OPTIONS rows, got {res['trades']}"
    assert any(t["r_multiple"] is not None and abs(t["r_multiple"] - 1.17) < 0.01 for t in glw_rows), f"expected underlying R=1.17, got {glw_rows}"


def test_spot_zero_yields_no_quote():
    _insert_suggestion("PANW", "LONG", "EQUITY", "SHARES", "STALKING", spot=0.0, fill=250.0)
    evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    res = get_audit_summary(tab="ALL", force_sync=False)
    panw_rows = [t for t in res["trades"] if t["ticker"] == "PANW" and t["trade_type"] == "EQUITY"]
    assert any(t["status"] == "NO_QUOTE" for t in panw_rows), f"expected NO_QUOTE for PANW, got {panw_rows}"


def test_covered_call_excluded_from_summary():
    _insert_suggestion("GOOGL", "LONG", "INCOME", "COVERED_CALL", "INCOME", spot=175.0, max_profit=50.0, max_loss=0.0, is_primary=1)
    evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    res = get_audit_summary(tab="ALL", force_sync=False)
    assert res["summary"]["invalid_count"] == 0, "COVERED_CALL is INCOME, not invalid"
    assert res["summary"]["won_count"] == 0, "COVERED_CALL should not be R-scored"
    assert res["tab_counts"]["options"] == 0, "COVERED_CALL is INCOME, not OPTIONS"
    assert res["tab_counts"]["income"] == 1, f"expected 1 INCOME, got {res['tab_counts']}"


def test_rejected_and_shadow_excluded_from_headline_kpi():
    _insert_suggestion("PASS_TK", "LONG", "EQUITY", "SHARES", "TARGET_HIT", spot=260.0, fill=248.0, is_primary=1, r_multiple=2.0)
    _insert_suggestion("REJ_TK", "LONG", "EQUITY", "SHARES", "STOP_BREACHED", spot=239.0, fill=248.0, is_primary=1, r_multiple=-1.0)
    with _db_lock, _get_connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS suggestions (ticker TEXT, date TEXT, gate_status TEXT, setup_lane TEXT, atr_at_signal REAL)")
        conn.execute("INSERT INTO suggestions VALUES ('PASS_TK', '2026-09-22', 'PASS', 'RR_SETUP', 5.0)")
        conn.execute("INSERT INTO suggestions VALUES ('REJ_TK', '2026-09-22', 'REJECTED_BY_GATE', 'WATCH_SHADOW', 5.0)")
        conn.commit()
    res = get_audit_summary(tab="ALL", force_sync=False)
    s = res["summary"]
    assert s["won_count"] == 1 and s["lost_count"] == 0 and s["net_profit"] == 2.0
    assert s["shadow_rejected_count"] == 1 and s["shadow_net_r"] == -1.0


def test_audit_summary_computes_alpha_vs_spy_and_vertical_75pct_target():
    import pandas as pd
    _insert_suggestion("ALPHA_EQ", "LONG", "EQUITY", "SHARES", "STOP_BREACHED", spot=240.0, fill=248.0, is_primary=1, r_multiple=-1.0)
    with _db_lock, _get_connection() as conn:
        conn.execute("UPDATE suggested_trades_audit SET date='2026-11-10', exit_date='2026-11-20', entry_price=248.0, tactical_stop=240.0 WHERE ticker='ALPHA_EQ'")
        conn.commit()
    spy_df = pd.DataFrame({"Close": [750.0, 690.0]}, index=pd.to_datetime(["2026-11-10", "2026-11-20"]))
    with patch("src.tracking.execution_validator.get_bars_since_date", return_value=spy_df):
        from src.tracking import suggested_trades_auditor as sta
        sta._AUDIT_CACHE.clear()
        res = get_audit_summary(tab="ALL", force_sync=False)
    # Trade lost -1R * (8/248) = -3.23%, SPY fell -8.00% -> alpha = +4.77% (beat SPY!)
    assert res["summary"]["mean_alpha_vs_spy_pct"] == pytest.approx(4.77, abs=0.05)
    assert res["summary"]["beat_spy_pct"] == 100.0

    # Defined-risk vertical at +80% of max profit flips to TARGET_HIT and scores R = dollar_pnl / max_loss
    _insert_suggestion("VRT_SP", "LONG", "OPTIONS", "BULL_CALL_SPREAD", "IN_TRADE", spot=110.0, fill=100.0, max_profit=600.0, max_loss=400.0, is_primary=1)
    with _db_lock, _get_connection() as conn:
        conn.execute("UPDATE suggested_trades_audit SET long_strike=100.0, short_strike=110.0, target_debit=4.0, tactical_stop=95.0, target_1=115.0 WHERE ticker='VRT_SP'")
        conn.commit()
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle",
               return_value={"status": "IN_TRADE", "was_filled": True, "fill_price": 100.0, "exit_price": None}), \
         patch("src.tracking.suggested_trades_auditor._option_structure_net", return_value=(8.8, "schwab")), \
         patch("src.tracking.suggestion_scorer.evaluate_all_suggestions", return_value={}):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    with _db_lock, _get_connection() as conn:
        st_v, r_v = conn.execute("SELECT status, r_multiple FROM suggested_trades_audit WHERE ticker='VRT_SP'").fetchone()
    assert st_v == "TARGET_HIT" and r_v == pytest.approx(1.2, abs=0.02)  # ($480 / $400)


def test_veto_lift_scores_rejected_dossiers_and_measures_lift():
    from src.tracking.suggestion_scorer import _load_suggestions
    from src.tracking.suggestions_ledger import ensure_suggestions_schema
    from src.tracking import suggested_trades_auditor as sta

    _insert_suggestion("OK_DR", "LONG", "EQUITY", "SHARES", "TARGET_HIT", spot=110.0, fill=100.0, is_primary=1, r_multiple=1.5)
    with _db_lock, _get_connection() as conn:
        ensure_suggestions_schema(conn)
        conn.execute(
            "INSERT INTO suggestions (ticker, date, source, side, verdict, gate_status, setup_lane, kind, entry_low, entry_high, stop, target_1, r_net) "
            "VALUES ('OK_DR', '2026-11-10', 'contract', 'LONG', 'ENTER (Limit @ Floor)', 'PASS', 'RR_SETUP', 'NEW', 99.0, 100.0, 95.0, 112.0, 1.5), "
            "       ('VETO_DR', '2026-11-10', 'judge', 'LONG', 'CASH_SKIP', 'REJECTED_BY_GATE', 'RR_SETUP', 'NEW', 99.0, 100.0, 95.0, 112.0, -1.0), "
            "       ('PEAD_TK', '2026-11-10', 'earnings_drift', 'LONG', 'STALK', 'UNMEASURED', 'EARNINGS_DRIFT', 'NEW', 100.0, 100.0, 92.0, NULL, NULL)"
        )
        conn.commit()
    unscored = _load_suggestions(scored=False)
    assert {r["ticker"] for r in unscored} >= {"OK_DR", "VETO_DR", "PEAD_TK"}
    sta._AUDIT_CACHE.clear()
    vl = get_audit_summary(tab="ALL", force_sync=False)["summary"]["veto_lift"]
    assert vl["approved_n"] == 1 and vl["vetoed_n"] == 1
    assert vl["lift_r"] == pytest.approx(2.5, abs=0.01) and vl["ready"] is False
