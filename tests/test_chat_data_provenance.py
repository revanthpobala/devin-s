"""Chat data provenance: screener output must come from the screener manifest, never the research queue."""

import json
import sqlite3
from datetime import datetime

from src import config
from src.clients import llm_client
from src.ui.services import copilot_context


def test_screener_tool_never_reads_research_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    raw = tmp_path / "data" / "raw" / "2026-11-29"
    raw.mkdir(parents=True)
    (raw / "survivors.json").write_text(json.dumps([
        {"Ticker": "REGN", "source": "watch_runaway", "screener_setup": "", "queued_at": "2026-11-29T00:00:17-05:00"},
    ]), encoding="utf-8")

    out = llm_client.query_schwab_screener_tool(side="long", posture="all", top=10, date_str="2026-11-29")

    assert "NO SCHWAB SCREENER MANIFEST" in out
    assert "REGN" not in out
    assert "| **$REGN**" not in out
    assert "survivors.json is the research queue" in out


def test_screener_tool_reads_only_the_schwab_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    raw = tmp_path / "data" / "raw" / "2026-11-29"
    raw.mkdir(parents=True)
    (raw / "survivors.json").write_text(json.dumps([
        {"Ticker": "REGN", "source": "watch_runaway"},
    ]), encoding="utf-8")
    (raw / "schwab_survivors.json").write_text(json.dumps([
        {
            "Ticker": "NVDA", "Symbol": "NVDA", "side": "LONG", "source": "schwab_pre_move_scan",
            "screener_setup": "Pullback", "support_level": 147.62, "stop_level": 131.82,
            "target_level": 169.91, "priority_score": 82.0, "pb_funnel": True,
            "weinstein_stage": 2, "lane": "RR_SETUP", "price": 149.8,
        },
    ]), encoding="utf-8")

    out = llm_client.query_schwab_screener_tool(side="long", posture="all", top=10, date_str="2026-11-29")

    assert "NVDA" in out and "REGN" not in out
    assert "$147.62" in out and "$131.82" in out and "$169.91" in out
    assert "MONITOR" not in out
    assert "schwab_survivors.json (1 rows)" in out


def _signals_db(tmp_path):
    db = tmp_path / "watch.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE suggestions (ticker TEXT, date TEXT, source TEXT, verdict TEXT, entry_low REAL, entry_high REAL, "
        "stop REAL, target_1 REAL, live_spot REAL, rr_at_market_at_signal REAL, pb_funnel INTEGER, "
        "gate_status TEXT, setup_lane TEXT, notes TEXT, scored_at TEXT)"
    )
    conn.execute(
        "INSERT INTO suggestions VALUES (?,?,'rule','ENTER',147.62,150.84,131.82,169.91,149.8,3.0,1,'PASS','RR_SETUP','',NULL)",
        ("NVDA", datetime.now().strftime("%Y-%m-%d")),
    )
    conn.commit()
    conn.close()
    return db


def _catalyst_db(tmp_path):
    cat = tmp_path / "cat.db"
    c = sqlite3.connect(cat)
    c.execute("CREATE TABLE mover (ticker TEXT, date TEXT, dir TEXT, move_pct REAL, catalyst TEXT)")
    c.commit()
    c.close()
    return cat


def test_scanner_signals_marks_in_zone(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_DB_PATH", str(_signals_db(tmp_path)))
    import src.tracking.catalyst_ledger as cl
    monkeypatch.setattr(cl, "db_path", lambda: _catalyst_db(tmp_path))

    out = copilot_context._build_scanner_signals_context()

    assert "NVDA" in out
    assert "IN_ZONE" in out
    assert "spot 149.80" in out
    assert "R:R@mkt 3.00" in out


def test_get_open_signals_tool_in_zone_only(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_DB_PATH", str(_signals_db(tmp_path)))
    import src.tracking.catalyst_ledger as cl
    monkeypatch.setattr(cl, "db_path", lambda: _catalyst_db(tmp_path))

    out = llm_client.get_open_signals_tool(posture="pullback", in_zone_only=True)

    assert "NVDA" in out
    assert "IN_ZONE" in out


def test_get_open_signals_tool_oversold_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_DB_PATH", str(_signals_db(tmp_path)))
    import src.tracking.catalyst_ledger as cl
    monkeypatch.setattr(cl, "db_path", lambda: _catalyst_db(tmp_path))

    out = llm_client.get_open_signals_tool(posture="oversold")

    assert "No open deterministic scanner signals" in out
    assert "query_schwab_screener(posture='oversold')" in out


def test_tool_record_answer_lists_actual_tools():
    from src.ui.routes import copilot
    rec = {"tools": [{"name": "query_schwab_screener", "ms": 15, "chars": 796}], "total_ms": 15}
    ans = copilot._format_tool_record_answer("what tools did you run?", rec)
    assert "query_schwab_screener" in ans and "15ms" in ans


def test_tool_record_answer_no_tools():
    from src.ui.routes import copilot
    ans = copilot._format_tool_record_answer("what tools did you run?", None)
    assert "No tools were executed" in ans


def test_tool_record_answer_hallucinate():
    from src.ui.routes import copilot
    rec = {"tools": [{"name": "get_open_signals", "ms": 16, "chars": 249}]}
    ans = copilot._format_tool_record_answer("did u hallucinate?", rec)
    assert "authoritative" in ans and "get_open_signals" in ans


def test_tool_record_answer_non_meta():
    from src.ui.routes import copilot
    assert copilot._format_tool_record_answer("which stocks are good to enter", {"tools": []}) is None


def test_open_signal_rows_refresh_spot(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_DB_PATH", str(_signals_db(tmp_path)))
    import src.tracking.catalyst_ledger as cl
    monkeypatch.setattr(cl, "db_path", lambda: _catalyst_db(tmp_path))
    monkeypatch.setattr(copilot_context, "_refresh_quotes", lambda syms: {"NVDA": 149.8})

    rows = copilot_context._open_signal_rows(posture="pullback", refresh_spot=True)
    assert len(rows) == 1
    assert rows[0]["spot"] == 149.8
    assert rows[0]["zone_state"] == "IN_ZONE"
    assert rows[0]["spot_refreshed"] is True


def test_evaluate_entry_candidates_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCK_DB_PATH", str(_signals_db(tmp_path)))
    import src.tracking.catalyst_ledger as cl
    monkeypatch.setattr(cl, "db_path", lambda: _catalyst_db(tmp_path))
    monkeypatch.setattr(copilot_context, "_refresh_quotes", lambda syms: {"NVDA": 149.8})

    out = llm_client.evaluate_entry_candidates_tool(posture="pullback", days=5, cap=8)
    assert "NVDA" in out
    assert "ENTER (in-zone)" in out
    assert "R:R@signal 3.00" in out


def test_load_survivors_merges_queue_and_screener(tmp_path):
    from run_local_research import _load_survivors

    (tmp_path / "survivors.json").write_text(json.dumps([
        {"Ticker": "REGN", "source": "watch_runaway"},
    ]), encoding="utf-8")
    (tmp_path / "schwab_survivors.json").write_text(json.dumps([
        {"Ticker": "NVDA", "source": "schwab_pre_move_scan"},
    ]), encoding="utf-8")

    rows = _load_survivors(tmp_path)
    tickers = {r["Ticker"] for r in rows}
    assert tickers == {"REGN", "NVDA"}


def test_provenance_footer(tmp_path, monkeypatch):
    from src.ui.routes import copilot
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    footer = copilot._provenance_footer("2026-11-29", [{"name": "get_open_signals"}, {"name": "get_realtime_quote"}])
    assert "screener=NO_MANIFEST" in footer
    assert "get_open_signals" in footer and "get_realtime_quote" in footer


def test_previous_tool_record_skips_meta_turn(tmp_path, monkeypatch):
    from src.ui.routes import copilot

    db = tmp_path / "chat.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE copilot_chat_history (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, ticker TEXT, date TEXT, role TEXT, content TEXT, created_at TEXT)")
    conn.execute(
        "INSERT INTO copilot_chat_history (session_id, ticker, date, role, content, created_at) VALUES ('s','GENERAL','2026-11-29','assistant',?, '')",
        ('<!-- tools: {"tools":[{"name":"get_open_signals","ms":16,"chars":249}],"total_ms":16} -->\n\nAnswer',),
    )
    conn.execute(
        "INSERT INTO copilot_chat_history (session_id, ticker, date, role, content, created_at) VALUES ('s','GENERAL','2026-11-29','assistant',?, '')",
        ("No tools were executed in your previous turn.\n\nThat record is written by the server, not by the model.",),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(copilot, "_get_db", lambda: sqlite3.connect(db))
    monkeypatch.setattr(copilot, "_init_db", lambda: None)

    rec = copilot._previous_tool_record("s")
    assert rec["tools"][0]["name"] == "get_open_signals"


def test_screener_manifest_writes_only_schwab_file(tmp_path, monkeypatch):
    from src.screener.schwab_pre_move_scan import save_survivors_manifest

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    save_survivors_manifest([
        {"symbol": "NVDA", "support_level": 147.62, "price": 149.8, "atr_pct": 3.0,
         "relative_strength_20d": 1.0, "squeeze_on": False, "nr7": False},
    ], "2026-11-29")

    raw = tmp_path / "data" / "raw" / "2026-11-29"
    assert (raw / "schwab_survivors.json").exists()
    assert not (raw / "survivors.json").exists()


def test_queue_allows_same_ticker_from_two_sources(tmp_path, monkeypatch):
    from src.tracking import alert_db

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    alert_db._sync_to_survivors_file("NVDA", "2026-11-29", None, "watch_runaway")
    alert_db._sync_to_survivors_file("NVDA", "2026-11-29", None, "schwab_pre_move_scan")

    rows = json.loads((tmp_path / "data" / "raw" / "2026-11-29" / "survivors.json").read_text())
    sources = {(r["Ticker"], r["source"]) for r in rows}
    assert sources == {("NVDA", "watch_runaway"), ("NVDA", "schwab_pre_move_scan")}
