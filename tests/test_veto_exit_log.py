"""veto_exit_log: the veto branch of handle_exit_alert records one row per vetoed exit."""
import sqlite3
from unittest.mock import patch

from src.tracking import alert_db
from src.tracking.position_monitor import PositionManager


def test_record_veto_exit_writes_row(tmp_path):
    alert_db.record_veto_exit("AAPL", price=351.2, stop=348.0, reason="wick tap, close intact", trade_id="t1")
    con = sqlite3.connect(str(alert_db.DB_PATH))
    rows = con.execute("SELECT symbol, price, stop, reason, trade_id FROM veto_exit_log").fetchall()
    con.close()
    assert rows == [("AAPL", 351.2, 348.0, "wick tap, close intact", "t1")]


def test_record_veto_exit_never_raises():
    with patch.object(alert_db, "_get_connection", side_effect=sqlite3.OperationalError("locked")):
        alert_db.record_veto_exit("MSFT", price=1.0)  # must swallow


def test_handle_exit_alert_veto_branch_logs(tmp_path):
    mgr = PositionManager()
    decision = {"action": "VETO_HOLD", "reason": "wick tap", "current_price": 350.5}
    with patch("src.tracking.position_monitor.review_tv_exit", return_value=decision), \
         patch("src.tracking.position_monitor.update_position"), \
         patch("src.tracking.position_monitor.list_open", return_value={"AAPL": {"stop": 348.0, "trade_id": "t9"}}):
        out = mgr.handle_exit_alert({"symbol": "AAPL"})
    assert out["action"] == "VETO_HOLD"
    con = sqlite3.connect(str(alert_db.DB_PATH))
    rows = con.execute("SELECT symbol, price, stop, trade_id FROM veto_exit_log").fetchall()
    con.close()
    assert rows and rows[-1] == ("AAPL", 350.5, 348.0, "t9")
