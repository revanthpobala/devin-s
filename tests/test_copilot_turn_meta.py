"""copilot_turn_meta: telemetry writes one row per turn and never raises."""
import sqlite3

from src.ui.routes.copilot import _save_turn_meta
from src.ui.state import db_path


def test_save_turn_meta_writes_row():
    _save_turn_meta("sess-x", "NVDA", "openrouter", "minimax/minimax-m3", 1234.5,
                    [{"name": "get_options_chain"}, "get_quote"])
    conn = sqlite3.connect(str(db_path()))
    rows = conn.execute(
        "SELECT session_id, ticker, provider, model, latency_ms, tools, path FROM copilot_turn_meta"
        " WHERE session_id='sess-x'").fetchall()
    conn.close()
    assert rows, "no row written"
    assert rows[-1][0] == "sess-x" and rows[-1][3] == "minimax/minimax-m3"
    assert "get_options_chain" in rows[-1][5] and rows[-1][6] == "stream"


def test_save_turn_meta_never_raises(monkeypatch):
    import src.ui.state as state
    monkeypatch.setattr(state, "db_path", lambda: "/nonexistent/dir/x.db")
    _save_turn_meta("sess-y", "AAPL", "local", None, 1.0, [])  # must swallow
