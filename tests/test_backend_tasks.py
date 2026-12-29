import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.tracking import backend_tasks as bt

ET = ZoneInfo("America/New_York")


def _chain():
    def c(dte, delta, iv, bid=1.0, ask=1.2):
        return [{"daysToExpiration": dte, "delta": delta, "volatility": iv, "bid": bid, "ask": ask, "openInterest": 10, "totalVolume": 5}]

    return {
        "underlyingPrice": 100.0,
        "callExpDateMap": {"2026-11-20:35": {"100.0": c(35, 0.5, 30.1), "125.0": c(35, 0.05, 40.0)},
                           "2026-10-16:3": {"100.0": c(3, 0.5, 31.0)}},
        "putExpDateMap": {"2026-11-20:35": {"95.0": c(35, -0.3, "NaN")}},
    }


def test_parse_keeps_only_near_money_and_window():
    rows = bt.parse_chain(_chain(), "2026-10-13", "AAA")
    assert sorted((r["cp"], r["strike"]) for r in rows) == [("C", 100.0), ("P", 95.0)]
    put = [r for r in rows if r["cp"] == "P"][0]
    assert put["iv"] is None and put["delta"] == -0.3 and put["dte"] == 35


def test_store_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "chain_db_path", lambda: tmp_path / "c.db")
    rows = bt.parse_chain(_chain(), "2026-10-13", "AAA")
    assert bt.store_rows(rows) == 2
    assert bt.store_rows(rows) == 0
    with sqlite3.connect(tmp_path / "c.db") as conn:
        assert conn.execute("select count(*) from chain").fetchone()[0] == 2


def test_last_session_rolls_back_to_last_completed_day():
    assert bt.last_session(datetime(2026, 10, 12, 16, 30, tzinfo=ET)) == "2026-10-12"
    assert bt.last_session(datetime(2026, 10, 12, 15, 0, tzinfo=ET)) == "2026-10-09"
    assert bt.last_session(datetime(2026, 10, 17, 17, 0, tzinfo=ET)) == "2026-10-16"
    assert bt.last_session(datetime(2026, 10, 19, 9, 0, tzinfo=ET)) == "2026-10-16"
    assert bt.last_session(datetime(2026, 10, 13, 10, 0, tzinfo=ET), ["2026-10-09", "2026-10-12"]) == "2026-10-12"
    assert bt.last_session(datetime(2026, 11, 27, 18, 0, tzinfo=ET), ["2026-11-25", "2026-11-26"]) == "2026-11-26"


def test_due_jobs_schedule(monkeypatch):
    from src.tracking import thesis_ledger
    monkeypatch.setattr(thesis_ledger, "has_active", lambda: False)
    mon_after = datetime(2026, 10, 12, 16, 30, tzinfo=ET)
    mon_before = datetime(2026, 10, 12, 9, 0, tzinfo=ET)
    sat = datetime(2026, 10, 17, 17, 0, tzinfo=ET)
    tue_mid = datetime(2026, 10, 13, 11, 0, tzinfo=ET)
    done = {"last_backup_date": "2026-10-12", "last_chain_date": "2026-10-12", "last_log_prune_date": "2026-10-12"}
    assert bt.due_jobs(mon_after, {}) == ["backup", "prune_logs", "chain", "sweep"]
    assert bt.due_jobs(mon_after, done) == ["sweep"]
    swept = {**done, "last_sweep_date": "2026-10-12"}
    assert bt.due_jobs(mon_after, swept) == ["score"]
    scored = {**swept, "last_score_date": "2026-10-12"}
    assert bt.due_jobs(mon_after, scored) == ["counterfactual"]
    cf_done = {**scored, "last_counterfactual_date": "2026-10-12"}
    assert bt.due_jobs(mon_after, cf_done) == ["scorecard"]
    # Multi-vehicle audit runs last of all, once scoring + scorecard are done.
    assert bt.due_jobs(mon_after, {**cf_done, "last_scorecard_date": "2026-10-12"}) == ["audit"]
    assert bt.due_jobs(mon_after, {**cf_done, "last_scorecard_date": "2026-10-12",
                                   "last_audit_date": "2026-10-12"}) == []
    assert bt.due_jobs(mon_after, {**swept, "last_score_attempt_ts": mon_after.timestamp() - 60}) == ["counterfactual"]
    # Missed close: Saturday and Tuesday morning catch up on the last completed session.
    assert bt.due_jobs(sat, {"last_backup_date": "2026-10-17", "last_log_prune_date": "2026-10-17"}) == ["chain", "sweep"]
    assert bt.due_jobs(sat, {"last_backup_date": "2026-10-17", "last_log_prune_date": "2026-10-17", "last_chain_date": "2026-10-16", "last_sweep_date": "2026-10-16"}) == ["score"]
    assert bt.due_jobs(mon_before, {"last_backup_date": "2026-10-12", "last_log_prune_date": "2026-10-12"}) == ["chain", "sweep"]
    # Mid-session chain quotes belong to the live day, so the chain waits; sweep and score still catch up.
    assert bt.due_jobs(tue_mid, {"last_backup_date": "2026-10-13", "last_log_prune_date": "2026-10-13", "last_chain_date": "2026-10-09"}, session="2026-10-12") == ["sweep"]


def test_backup_copies_and_prunes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    data = tmp_path / "data"
    (data / "backups" / "2026-01-01").mkdir(parents=True)
    (data / "backups" / "2026-01-02").mkdir(parents=True)
    with sqlite3.connect(data / "a.db") as c:
        c.execute("create table t (x)")
        c.execute("insert into t values (1)")
    (data / "positions.json").write_text("{}")
    res = bt.backup_databases("2026-10-13", keep=2)
    assert res["databases"] == 1 and not res["failed"]
    assert sqlite3.connect(data / "backups" / "2026-10-13" / "a.db").execute("select x from t").fetchone()[0] == 1
    assert (data / "backups" / "2026-10-13" / "positions.json").exists()
    assert sorted(p.name for p in (data / "backups").iterdir()) == ["2026-01-02", "2026-10-13"]


def test_condor_0dte_live_exits_and_dispatch_dedupe(tmp_path, monkeypatch):
    from src.logic import index_trade_engine as ite
    from src.tracking import alert_db, watch_manager as wm

    watch_db = tmp_path / "watch.db"
    alerts_db = tmp_path / "alerts.db"
    monkeypatch.setattr(wm, "DB_PATH", watch_db)
    monkeypatch.setenv("STOCK_DB_PATH", str(watch_db))
    monkeypatch.setattr(config, "research_watch_db_path", lambda: watch_db)
    monkeypatch.setattr(alert_db, "DB_PATH", alerts_db)
    wm.init_watch_db()
    alert_db.init_alert_db()

    # Seed 4 open 0DTE condors on half-day 2026-12-24 (closes 13:00 ET -> TIME_EXIT at 12:30 ET)
    day = "2026-12-24"
    with sqlite3.connect(str(watch_db)) as conn:
        for tk, sp, sc, cr, ml in (
            ("SPY", 733.0, 738.0, 0.68, 232.0),  # wing 3.0 -> 730/741; no-bid legs -> cost 0 -> TARGET_HIT
            ("QQQ", 640.0, 650.0, 1.00, 400.0),  # wing 5.0 -> 635/655; 5m close 651 > 650 -> STOP_BREACHED
            ("IWM", 266.0, 270.0, 0.50, 150.0),  # wing 2.0 -> 264/272; cost 0.40 > 0.25, 12:30 ET -> TIME_EXIT
            ("DIA", 500.0, 505.0, 1.00, 400.0),  # wing 5.0 -> 495/510; no-bid short + 5m close 506 > 505 -> STOP_BREACHED
        ):
            conn.execute(
                "INSERT INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, trade_label, "
                "options_expiration, long_strike, short_strike, target_debit, max_loss, max_profit, status, created_at) "
                "VALUES (?, ?, 'NEUTRAL', 'INCOME', 'IRON_CONDOR__INDEX_0DTE_CONDOR', 'lbl', ?, ?, ?, ?, ?, ?, 'IN_TRADE', ?)",
                (tk, day, day, sp, sc, cr, ml, round(cr * 100, 2), f"{day}T09:50:00"),
            )
        conn.commit()

    chains = {
        "SPY": {"legs": {("P", 730.0): {"bid": 0.0, "mid": 0.01}, ("P", 733.0): {"bid": 0.0, "mid": 0.01},
                         ("C", 738.0): {"bid": 0.0, "mid": 0.02}, ("C", 741.0): {"bid": 0.0, "mid": 0.01}}},
        "QQQ": {"legs": {("P", 635.0): {"bid": 0.0, "mid": 0.01}, ("P", 640.0): {"bid": 0.0, "mid": 0.01},
                         ("C", 650.0): {"bid": 1.60, "mid": 1.60}, ("C", 655.0): {"bid": 0.20, "mid": 0.20}}},
        "IWM": {"legs": {("P", 264.0): {"bid": 0.05, "mid": 0.05}, ("P", 266.0): {"bid": 0.25, "mid": 0.25},
                         ("C", 270.0): {"bid": 0.25, "mid": 0.25}, ("C", 272.0): {"bid": 0.05, "mid": 0.05}}},
        "DIA": {"legs": {("P", 495.0): {"bid": 0.0, "mid": 0.0}, ("P", 500.0): {"bid": 0.0, "mid": 0.0},
                         ("C", 505.0): {"bid": 0.0, "mid": 0.0}, ("C", 510.0): {"bid": 0.0, "mid": 0.0}}},
    }
    closes = {"SPY": 735.5, "QQQ": 651.0, "IWM": 268.0, "DIA": 506.0}
    monkeypatch.setattr("src.clients.options_client.get_option_legs", lambda tk, exp, ttl=15: chains[tk])
    monkeypatch.setattr(bt, "_last_completed_5m_close", lambda tk, now: closes[tk])

    now_half = datetime(2026, 12, 24, 12, 30, tzinfo=ET)
    assert bt._condor_bar_key(now_half) == "2026-12-24 12:30"
    assert bt._condor_bar_key(datetime(2026, 12, 24, 13, 5, tzinfo=ET)) is None
    assert bt.check_open_condors_0dte(now_half) == 4

    with sqlite3.connect(str(watch_db)) as conn:
        got = {r[0]: r[1:] for r in conn.execute(
            "SELECT ticker, status, r_multiple, dollar_pnl, exit_option_mid, mark_provider FROM suggested_trades_audit"
        )}
    assert got["SPY"] == ("TARGET_HIT", 0.29, 68.0, 0.0, "condor_live")
    assert got["QQQ"] == ("STOP_BREACHED", -0.1, -40.0, 1.4, "condor_live")
    assert got["IWM"] == ("TIME_EXIT", 0.07, 10.0, 0.4, "condor_live")
    assert got["DIA"] == ("STOP_BREACHED", 0.25, 100.0, 0.0, "condor_live")

    with sqlite3.connect(str(alerts_db)) as conn:
        exits = {r[0]: r[1] for r in conn.execute("SELECT message_id, llm_decision FROM alerts")}
    assert len(exits) == 4 and all(k.endswith("-EXIT") and v.startswith("CONDOR EXIT:") for k, v in exits.items())

    # _dispatch_one must not overwrite alert text when record_alert returns False.
    upd_calls = []
    monkeypatch.setattr(alert_db, "record_alert", lambda *a, **k: False)
    monkeypatch.setattr(alert_db, "update_alert_llm", lambda *a, **k: upd_calls.append(a))
    monkeypatch.setattr(ite, "_playbook_text", lambda *a, **k: "later")
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.index_trade_already_audited", lambda *a, **k: True)
    monkeypatch.setattr("src.tracking.suggested_trades_auditor.record_index_trade_to_audit", lambda *a, **k: False)
    ite._dispatch_one("SPY", day, {"spot": 735.0}, {"rule": "INDEX_0DTE_CONDOR", "side": "CONDOR", "state": "TRIGGERED", "horizon": "0DTE"})
    assert upd_calls == []
