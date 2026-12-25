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
        "status": "TARGET_HIT", "was_filled": True, "fill_price": 146.5, "fill_date": "2026-09-25", "exit_price": 150.0
    }):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    res = get_audit_summary(tab="ALL", force_sync=False)
    glw_rows = [t for t in res["trades"] if t["ticker"] == "GLW" and t["trade_type"] == "OPTIONS"]
    assert glw_rows, f"expected GLW OPTIONS rows, got {glw_rows}"
    assert any(t["r_multiple"] is not None and abs(t["r_multiple"] - 1.17) < 0.01 for t in glw_rows), f"expected underlying R=1.17, got {glw_rows}"
    assert glw_rows[0]["fill_date"] == "2026-09-25"


def test_auditor_uses_fill_date_and_fill_price_for_alpha_and_overwrites_equity_exit_date():
    """Verify: (1) SPY starts at fill_date, (2) alpha return uses fill_price (UBSI repro),
    (3) EQUITY exit_date is overwritten/cleared instead of kept via COALESCE,
    (4) live spot <= stop does not close a close-only equity trade early."""
    import pandas as pd

    with _db_lock, _get_connection() as conn:
        # UBSI repro: planned 45.83, actual fill 44.75, stop 44.40, r = -1.0
        # Using fill_price: risk_pct = 0.35 / 44.75 = 0.7821% -> trade_ret = -0.78% (NOT -3.12%)
        # SPY: report date 2026-12-02 close=100, fill_date 2026-12-03 close=105, exit_date 2026-12-04 close=105 -> spy_ret=0.0%
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (
                ticker, date, side, trade_type, trade_structure, trade_label, status,
                last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                fill_date, fill_price, exit_date, r_multiple, is_primary, evaluated_at, created_at
            ) VALUES (
                'UBSI', '2026-12-02', 'LONG', 'EQUITY', 'SHARES', 'SHARES (test)', 'STOP_BREACHED',
                44.0, 45.83, 45.48, 46.17, 44.40, 49.71,
                '2026-12-03', 44.75, '2026-12-04', -1.0, 1, '2026-12-04T00:00:00', '2026-12-02T00:00:00'
            )
            """
        )
        # Close-only equity trade with stale exit_date whose live spot dipped below stop
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (
                ticker, date, side, trade_type, trade_structure, trade_label, status,
                last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                fill_date, fill_price, exit_date, r_multiple, is_primary, evaluated_at, created_at
            ) VALUES (
                'WICK', '2026-12-02', 'LONG', 'EQUITY', 'SHARES', 'SHARES (test)', 'IN_TRADE',
                94.0, 100.0, 99.0, 100.5, 95.0, 115.0,
                '2026-12-03', 100.0, '2026-12-10', NULL, 1, '2026-12-04T00:00:00', '2026-12-02T00:00:00'
            )
            """
        )
        conn.commit()

    def _fake_eval(ticker, **kw):
        if ticker == "UBSI":
            return {
                "status": "STOP_BREACHED", "was_filled": True,
                "fill_date": "2026-12-03", "fill_price": 44.75,
                "exit_date": "2026-12-04", "exit_price": 44.40,
            }
        return {
            "status": "IN_TRADE", "was_filled": True,
            "fill_date": "2026-12-03", "fill_price": 100.0,
            "exit_date": None, "exit_price": None,
        }

    spy_df = pd.DataFrame(
        {"Close": [100.0, 105.0, 105.0]},
        index=pd.to_datetime(["2026-12-02", "2026-12-03", "2026-12-04"]),
    )
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle", side_effect=_fake_eval), \
         patch("src.tracking.execution_validator.get_bars_since_date", return_value=spy_df):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
        res = get_audit_summary(tab="ALL", force_sync=False)

    by_tk = {t["ticker"]: t for t in res["trades"]}
    assert by_tk["UBSI"]["fill_price"] == 44.75
    assert by_tk["UBSI"]["fill_date"] == "2026-12-03"
    assert by_tk["UBSI"]["exit_date"] == "2026-12-04"
    # spy_ret(12-03 -> 12-04) = 0.0%, trade_ret = -1.0 * (0.35 / 44.75) * 100 = -0.78%
    assert by_tk["UBSI"]["alpha_vs_spy_pct"] == -0.78
    # Close-only equity trade stays IN_TRADE even though spot 94 <= stop 95, and stale exit_date is cleared
    assert by_tk["WICK"]["status"] == "IN_TRADE"
    assert by_tk["WICK"]["exit_date"] is None


def test_auditor_spy_open_for_open_fills_and_clears_in_trade_option_exit_date():
    """NEXT_OPEN/RSI2 trades compare SPY from fill-day open; IN_TRADE OPTIONS clear stale exit_date."""
    import pandas as pd

    with _db_lock, _get_connection() as conn:
        # NEXT_OPEN long: fill=100, stop=95, r=+1.0 -> trade_ret=+5.0%
        # SPY on fill day 2026-12-03: Open=100, Close=102; exit day 2026-12-04: Close=104
        # From open: spy_ret = +4.0% -> alpha = +1.0% (from close would be +3.04%)
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (
                ticker, date, side, trade_type, trade_structure, trade_label, entry_type, status,
                last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                fill_date, fill_price, exit_date, r_multiple, is_primary, evaluated_at, created_at
            ) VALUES (
                'OPENX', '2026-12-02', 'LONG', 'EQUITY', 'SHARES', 'SHARES (test)', 'NEXT_OPEN', 'TARGET_HIT',
                105.0, 100.0, 99.0, 101.0, 95.0, 105.0,
                '2026-12-03', 100.0, '2026-12-04', 1.0, 1, '2026-12-04T00:00:00', '2026-12-02T00:00:00'
            )
            """
        )
        # Open OPTIONS row with stale exit_date -> must be cleared when status == IN_TRADE
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (
                ticker, date, side, trade_type, trade_structure, trade_label, entry_type, status,
                last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                options_expiration, long_strike, short_strike, target_debit, max_profit, max_loss,
                fill_date, fill_price, exit_date, is_primary, evaluated_at, created_at
            ) VALUES (
                'INTC', '2026-12-19', 'SHORT', 'OPTIONS', 'BEAR_PUT_SPREAD', 'BPS (test)', 'OPTIONS_ENTRY', 'IN_TRADE',
                20.0, 20.0, 19.5, 20.5, 22.0, 17.0,
                '2027-01-22', 20.0, 17.0, 1.0, 200.0, 100.0,
                '2026-12-21', 20.0, '2026-12-22', 0, '2026-12-22T00:00:00', '2026-12-19T00:00:00'
            )
            """
        )
        conn.commit()

    def _fake_eval(ticker, **kw):
        if ticker == "OPENX":
            return {
                "status": "TARGET_HIT", "was_filled": True,
                "fill_date": "2026-12-03", "fill_price": 100.0,
                "exit_date": "2026-12-04", "exit_price": 105.0,
            }
        return {
            "status": "IN_TRADE", "was_filled": True,
            "fill_date": "2026-12-21", "fill_price": 20.0,
            "exit_date": None, "exit_price": None,
        }

    spy_df = pd.DataFrame(
        {"Open": [99.0, 100.0, 103.0], "Close": [100.0, 102.0, 104.0]},
        index=pd.to_datetime(["2026-12-02", "2026-12-03", "2026-12-04"]),
    )
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle", side_effect=_fake_eval), \
         patch("src.tracking.execution_validator.get_bars_since_date", return_value=spy_df), \
         patch("src.tracking.suggested_trades_auditor._option_structure_net", return_value=(None, "none")):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
        res = get_audit_summary(tab="ALL", force_sync=False)

    by_tk = {t["ticker"]: t for t in res["trades"]}
    assert by_tk["OPENX"]["alpha_vs_spy_pct"] == 1.0
    assert by_tk["INTC"]["status"] == "IN_TRADE"
    assert by_tk["INTC"]["exit_date"] is None


def test_auditor_preserves_not_taken_stop_distance_reason():
    """When execution_validator returns 'Not taken: stop distance ...', keep that exact reason in outcome_notes."""
    reason = "Not taken: stop distance 0.08% (fill $100.00, stop $99.92) below minimum 0.5%"
    with _db_lock, _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO suggested_trades_audit (
                ticker, date, side, trade_type, trade_structure, trade_label, status,
                last_price, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                is_primary, evaluated_at, created_at
            ) VALUES (
                'TIGHT', '2026-12-28', 'LONG', 'EQUITY', 'SHARES', 'SHARES (test)', 'STALKING',
                100.0, 100.0, 99.95, 100.0, 99.92, 102.0,
                1, '2026-12-28T00:00:00', '2026-12-28T00:00:00'
            )
            """
        )
        conn.commit()
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle", return_value={
        "status": "NOT_FILLED", "was_filled": False, "fill_price": 0.0, "notes": reason,
    }):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
        res = get_audit_summary(tab="ALL", force_sync=False)
    row = next(t for t in res["trades"] if t["ticker"] == "TIGHT")
    assert row["status"] == "NOT_FILLED"
    assert row["outcome_notes"] == reason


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


def test_window_slices_theses_per_pool_and_separates_paper_from_broker(tmp_path, monkeypatch):
    from src.tracking import agent_trader as ag, schwab_portfolio_manager as spm, suggested_trades_auditor as sta, watch_manager as wm
    from src.ui.routes import trades as tr_mod, watchlist as wl_mod
    from src.ui import state as ui_state

    # 1. Multi-leg + shadow dilution must never starve `window=2` of resolved DR setups
    with _db_lock, _get_connection() as conn:
        for i in range(6):
            conn.execute(
                "INSERT INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, trade_label, "
                "entry_price, tactical_stop, target_1, last_price, status, r_multiple, is_primary, created_at) "
                "VALUES (?, '2026-11-26', 'LONG', 'EQUITY', 'SHARES', 'SHARES', 100, 95, 110, 100, 'STALKING', NULL, 1, '2026-11-26')",
                (f"SHAD_{i}",),
            )
            conn.execute("INSERT INTO watch_targets (ticker, date, verdict, status, updated_at) VALUES (?, '2026-11-26', 'CASH_SKIP', 'STALKING', '2026-11-26')", (f"SHAD_{i}",))
        # Two DR theses, first one has 4 vehicle legs + second one is a resolved TARGET_HIT (+2.0R)
        for st_name, prim in (("BULL_CALL_SPREAD", 1), ("SHARES", 0), ("LAYERED_L1", 0), ("LAYERED_L2", 0)):
            conn.execute(
                "INSERT INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, trade_label, "
                "entry_price, tactical_stop, target_1, last_price, status, r_multiple, dollar_pnl, is_primary, created_at) "
                "VALUES ('DR_OPEN', '2026-11-25', 'LONG', 'EQUITY', ?, ?, 50, 47, 56, 52, 'IN_TRADE', 0.67, 200.0, ?, '2026-11-25')",
                (st_name, st_name, prim),
            )
        conn.execute(
            "INSERT INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, trade_label, "
            "entry_price, tactical_stop, target_1, last_price, status, r_multiple, dollar_pnl, is_primary, created_at) "
            "VALUES ('DR_WIN', '2026-11-20', 'LONG', 'EQUITY', 'SHARES', 'SHARES', 80, 75, 90, 90, 'TARGET_HIT', 2.0, 1000.0, 1, '2026-11-20')"
        )
        conn.execute("INSERT INTO watch_targets (ticker, date, verdict, side, entry_zone_low, entry_zone_high, tactical_stop, target_1, last_price, status, is_active, updated_at) "
                     "VALUES ('DR_OPEN', '2026-11-25', 'ENTER', 'LONG', 49.5, 50.5, 47.0, 56.0, 52.0, 'LONG_TERM_WATCH', 1, '2026-11-25')")
        conn.execute("INSERT INTO watch_targets (ticker, date, verdict, side, entry_zone_low, entry_zone_high, tactical_stop, target_1, last_price, status, is_active, updated_at) "
                     "VALUES ('AMZN', '2026-11-27', 'HOLD', 'LONG', 0.0, 0.0, 185.0, 240.0, 210.0, 'IN_TRADE', 1, '2026-11-27')")
        conn.commit()

    sta._AUDIT_CACHE.clear()
    monkeypatch.setattr(sta, "_get_dr_verdict_index", lambda: {("DR_OPEN", "2026-11-25"): ("ENTER", "LONG"), ("DR_WIN", "2026-11-20"): ("ARMED", "LONG")})
    s2 = get_audit_summary(tab="ALL", window=2, force_sync=False)["summary"]
    assert s2["won_count"] == 1 and s2["active_count"] == 1 and s2["resolved_win_rate"] == 100.0

    # 2. Separate Broker Held ('AMZN') vs Auto Paper ('DR_OPEN') + surface Agent stance + protect auto IN_TRADE from untake
    port_db = tmp_path / "schwab_test.db"
    monkeypatch.setattr(spm, "DB_PATH", port_db)
    spm._HELD_EQUITY_CACHE = (0.0, "", {})
    spm.init_portfolio_db()
    with spm.get_db_connection() as pconn:
        pconn.execute(
            "INSERT INTO schwab_positions (account_id, account_number_masked, account_type, symbol, underlying_symbol, "
            "asset_type, quantity, current_price, average_price, market_value, cost_basis, unrealized_profit_loss, last_synced) "
            "VALUES ('1', 'X1', 'MARGIN', 'AMZN', 'AMZN', 'EQUITY', 100, 210.0, 170.0, 21000.0, 17000.0, 4000.0, '2026-11-27')"
        )
        pconn.commit()

    ag_db = tmp_path / "agent_test.db"
    monkeypatch.setattr(ag, "db_path", lambda: ag_db)
    with ag._conn() as aconn:
        aconn.execute("INSERT INTO agent_order (plan_id, ticker, plan_date, state, kind, limit_px, stop, t1, qty, fill_px, created_at) "
                      "VALUES (9999, 'DR_OPEN', '2026-11-25', 'OPEN', 'LIMIT', 50.0, 47.0, 56.0, 100, 50.0, '2026-11-25')")
        aconn.commit()

    monkeypatch.setattr(ui_state, "db_path", lambda: wm.DB_PATH)
    wl_mod._WATCH_TARGETS_CACHE.clear()
    tr_mod._SUGGESTED_CACHE.clear()
    wt_res = wl_mod.get_watch_targets(refresh=True)["targets"]
    by_tk = {x["ticker"]: x for x in wt_res}
    assert by_tk["AMZN"]["is_taken"] is True and by_tk["AMZN"]["is_paper_trade"] is False and by_tk["AMZN"]["fill_price"] == 170.0
    assert by_tk["DR_OPEN"]["is_paper_trade"] is True and by_tk["DR_OPEN"]["is_paper_open"] is True and by_tk["DR_OPEN"]["is_taken"] is False
    assert by_tk["DR_OPEN"]["r_multiple"] == pytest.approx(0.67) and by_tk["DR_OPEN"]["agent"]["stance"] == "OPEN"
    assert by_tk["SHAD_0"]["is_paper_trade"] is False

    # Calling untake on an auto-paper row (user_taken=0) must NOT wipe status to 'WATCH'
    dr_rowid = by_tk["DR_OPEN"]["id"]
    with _db_lock, _get_connection() as conn:
        conn.execute("UPDATE watch_targets SET status='IN_TRADE', fill_price=50.0 WHERE rowid=?", (dr_rowid,))
        conn.commit()
    tr_mod.untake_trade_endpoint({"ticker": "DR_OPEN", "id": dr_rowid})
    with _db_lock, _get_connection() as conn:
        st_after, fp_after = conn.execute("SELECT status, fill_price FROM watch_targets WHERE rowid=?", (dr_rowid,)).fetchone()
    assert st_after == "IN_TRADE" and fp_after == 50.0


def test_six_workstreams_bottom_fish_tight_stop_agent_constant_r_intraday_and_cc(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.logic.data_window_filter import run_data_window_filter, triage_ticker
    from src.logic.trade_ideas_generator import generate_trade_ideas_for_target
    from src.tracking import agent_trader as ag, alert_evaluator as ae, position_monitor as pm, position_state as ps

    # W1a: 1-cent MA20 stop ($64.88 vs $64.89) must widen to >= max(0.75*ATR, 1.5% of spot)
    dw_penny = {
        "price": 64.89, "ma20": 64.88, "ma50": 62.0, "ma200": 58.0, "weinstein": 60.0,
        "atr": 1.20, "buy": 70.0, "sell": 30.0, "stage": 2, "regime": 1,
        "long_zbot": 62.5, "long_ztop": 63.5, "long_stop_loss": 61.0, "long_target": 72.0,
        "exhaustion": 0.0, "ext_pct": 4.0, "ext_z_self": 0.5,
    }
    res_penny = triage_ticker("BALL", dw_penny, fetch_news=False)
    assert res_penny["tight_stop"] <= round(64.89 - 64.89 * 0.015, 2)

    # W1b: Quality Oversold (Stage 2 / >=0.9*MA200 in flush) -> PASS (QUALITY_BOTTOM_FISH); Broken Stage-4 knife -> WATCH
    dw_qual_bf = {
        "price": 180.0, "open": 178.5, "ma20": 192.0, "ma50": 195.0, "ma200": 185.0, "weinstein": 188.0,
        "buy": 65.0, "sell": 35.0, "stage": 2, "dir_prob": 55.0, "regime": 0,
        "ext_pct": -6.0, "exhaustion": 0.0, "rev_l": 4.0, "rev_s": 0.0,
        "long_zbot": 178.0, "long_ztop": 182.0, "long_stop_loss": 172.0, "long_target": 205.0,
        "atr": 5.0, "ext_z_self": -2.3,
    }
    res_bf = triage_ticker("WAB", dw_qual_bf, fetch_news=False)
    assert res_bf["triage"] == "PASS" and res_bf["setup_lane"] == "QUALITY_BOTTOM_FISH"

    dw_knife = {**dw_qual_bf, "ma200": 240.0, "stage": 4}
    res_knife = triage_ticker("MRVL", dw_knife, fetch_news=False)
    assert res_knife["triage"] == "WATCH"

    # W3: agent_trader.thesis_text resolves _report.json / prior dates and parse() handles <think> + fences
    rep_dir = tmp_path / "2026-11-20"
    rep_dir.mkdir()
    (rep_dir / "CAT_report.json").write_text('{"verdict":"ENTER","thesis":["Strong backlog"]}', encoding="utf-8")
    monkeypatch.setattr("src.config.BASE_DIR", tmp_path.parent)
    assert "Strong backlog" in ag.thesis_text("CAT", "2026-11-20", root=tmp_path)
    parsed = ag.parse('<think>pondering</think>\n```json\n{"decision":"TAKE","technical":"ok","fundamental":"ok","reason":"edge"}\n```')
    assert parsed and parsed["decision"] == "TAKE"

    # W4: Constant-$500/1R equity share sizing in suggested_trades_auditor ($700 stock w/ $25 risk -> 20 sh = +$500 at +1R, not +$2500)
    _insert_suggestion("GS_EQ", "LONG", "EQUITY", "SHARES", "IN_TRADE", spot=725.0, fill=700.0, is_primary=1)
    with _db_lock, _get_connection() as conn:
        conn.execute("UPDATE suggested_trades_audit SET entry_price=700.0, tactical_stop=675.0, target_1=750.0, trade_label='EQUITY SHARES (LIMIT)' WHERE ticker='GS_EQ'")
        conn.commit()
    with patch("src.tracking.execution_validator.evaluate_setup_lifecycle",
               return_value={"status": "TARGET_HIT", "was_filled": True, "fill_price": 700.0, "exit_price": 725.0}), \
         patch("src.tracking.suggestion_scorer.evaluate_all_suggestions", return_value={}):
        evaluate_all_suggested_trades(refresh_quotes=False, window=10)
    with _db_lock, _get_connection() as conn:
        r_gs, pnl_gs = conn.execute("SELECT r_multiple, dollar_pnl FROM suggested_trades_audit WHERE ticker='GS_EQ'").fetchone()
    assert r_gs == pytest.approx(1.0, abs=0.05) and pnl_gs == pytest.approx(500.0, abs=25.0)

    # W5: Single-stock micro-stop (<0.45%) veto + underwater "profit lock" VETO_HOLD
    dt_et = datetime(2026, 11, 27, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    v_micro = ae.evaluate_risk_vetoes("COST", "BUY", 90, "10:15 ET", dt_et, grade="A", entry_price=1095.30, stop_price=1092.50)
    assert v_micro is not None and "MICRO-STOP" in v_micro[0]
    monkeypatch.setattr(pm, "list_open", lambda: {"AMZN": {"side": "LONG", "entry_price": 259.60, "stop": 257.00, "target": 263.00}})
    monkeypatch.setattr(pm, "get_current_price", lambda *a, **k: 259.40)
    ex_dec = pm.review_tv_exit("AMZN", {"action": "EXIT", "exit_why": "profit lock"})
    assert ex_dec["action"] == "VETO_HOLD"

    # W6: 100+ share core compounder surfaces Covered Call ticket with <=0.15 delta guard
    ideas = generate_trade_ideas_for_target(
        {"ticker": "AMZN", "last_price": 255.0, "tactical_stop": 220.0, "target_1": 275.0, "is_open_position": True},
        position={"has_position": True, "quantity": 133, "average_price": 144.60, "side": "LONG"},
    )
    cc_idea = next((x for x in ideas if x["id"] == "options_yield"), None)
    assert cc_idea is not None and "COVERED CALL (1x)" in cc_idea["badge"] and "0.15Δ" in cc_idea["action"]


