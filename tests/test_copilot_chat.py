import pytest
from datetime import datetime, timezone, timedelta
from run_ui import (
    _init_db,
    _save_chat_turn,
    get_copilot_chat_sessions_endpoint,
    get_copilot_chat_history_endpoint,
    delete_copilot_chat_session_endpoint,
    _detect_tickers_from_prompt,
    _detect_ticker_metadata,
    _get_company_name,
    _build_copilot_context_and_tools,
)


@pytest.fixture(autouse=True)
def isolated_copilot_db(tmp_path, monkeypatch):
    """Point copilot chat persistence at a throwaway database.

    get_db() resolves data/research_watch.db by default, so a test run used to write rows into the
    live database. Combined with a uuid4() session id, every run also left a different orphan
    session behind -- the suite accumulated debris in production data.
    """
    monkeypatch.setenv("STOCK_DB_PATH", str(tmp_path / "copilot_test.db"))
    _init_db()


@pytest.fixture(autouse=True)
def mock_copilot_network_services(monkeypatch):
    import src.clients.options_client as oc
    monkeypatch.setattr(oc, "get_realtime_quote", lambda sym: "Last: 366.50 Bid/Ask: 366.40 / 366.60")
    monkeypatch.setattr(oc, "fetch_targeted_chain", lambda *args, **kwargs: "| Expiry | Strike | Call Bid/Ask | Put Bid/Ask |\n| 2026-10-16 | 180 | 2.5/2.6 | 2.4/2.5 |")
    monkeypatch.setattr(oc, "_alpaca_underlying_last", lambda sym: 180.0)
    import src.clients.price_client as pc
    monkeypatch.setattr(pc, "get_current_price", lambda sym: 366.50)
    import src.clients.search_client as sc
    monkeypatch.setattr(sc, "search_web", lambda q, max_results=3: [])
    import src.clients.tastytrade_client as tt
    monkeypatch.setattr(tt.TastytradeClient, "get_quote_alerts", lambda self: [])
    monkeypatch.setattr(tt.TastytradeClient, "get_market_metrics", lambda self, sym: [{"implied-volatility-index-rank": "0.45", "historical-volatility-30-day": "35.2"}])
    import src.clients.schwab_client as sc_client
    monkeypatch.setattr(sc_client, "get_unusual_options_flow_data", lambda sym: {"status": "ok", "anomalies": []})
    import src.tracking.candle_service as cs
    monkeypatch.setattr(cs, "get_candles_tool", lambda *args, **kwargs: None)
    import src.data.gex as gex_mod
    monkeypatch.setattr(gex_mod, "format_gex_block", lambda *args, **kwargs: "")


def test_copilot_chat_persistence_and_sessions():
    _init_db()
    # Deterministic session id. A uuid4 here meant every run wrote a different session and, if the
    # cleanup at the end failed or the run was interrupted, left it behind forever in whatever DB
    # was open. Fixed id + explicit delete makes the test idempotent and re-runnable.
    sid = "test_session_persistence"
    ticker = "AVGO"
    date_str = "2026-09-01"

    # Save user question & assistant response
    _save_chat_turn(sid, ticker, date_str, "user", "What is AVGO support zone?")
    _save_chat_turn(sid, ticker, date_str, "assistant", "AVGO support zone is $365 - $368.")

    # Test 15-day session discovery
    sessions_res = get_copilot_chat_sessions_endpoint(days=15)
    assert "sessions" in sessions_res
    matching = [s for s in sessions_res["sessions"] if s["session_id"] == sid]
    assert len(matching) == 1
    assert matching[0]["ticker"] == "AVGO"
    assert matching[0]["message_count"] == 2
    assert "What is AVGO support zone?" in matching[0]["first_prompt"]

    # Test retrieving history by session_id
    history_res = get_copilot_chat_history_endpoint(session_id=sid)
    assert len(history_res["messages"]) == 2
    assert history_res["messages"][0]["role"] == "user"
    assert history_res["messages"][1]["role"] == "assistant"

    # Test retrieving history by ticker
    ticker_history = get_copilot_chat_history_endpoint(ticker="AVGO", date=date_str)
    assert len(ticker_history["messages"]) >= 2

    # Clean up test session
    del_res = delete_copilot_chat_session_endpoint(sid)
    assert del_res["status"] == "ok"

    # Verify deleted
    post_del = get_copilot_chat_history_endpoint(session_id=sid)
    assert len(post_del["messages"]) == 0


def test_multi_ticker_prompt_detection():
    # Test correlated peer detection inside active modal
    tickers_1 = _detect_tickers_from_prompt("check EIX stock as well.", explicit_ticker="PCG")
    assert "EIX" in tickers_1
    assert "PCG" in tickers_1
    assert tickers_1[0] == "EIX"  # Prompt-mentioned ticker gets top focus

    # Test single standalone query
    tickers_2 = _detect_tickers_from_prompt("What is the options structure for $FLY?")
    assert "FLY" in tickers_2

    # Test company alias mapping
    tickers_3 = _detect_tickers_from_prompt("compare Edison International with Pacific Gas", explicit_ticker=None)
    assert "EIX" in tickers_3
    assert "PCG" in tickers_3


def test_copilot_python_math_execution():
    from run_ui import _build_single_ticker_context, copilot_execute_python_endpoint, ExecutePythonRequest

    # Test that chat prompt does NOT auto-execute arbitrary user code without explicit approval
    prompt = "Execute python: print(f'Spread Width Math: {500 - 480}, Max Profit: {4.50}, Max Loss: {20 - 4.50}')"
    parts = _build_single_ticker_context("AVGO", "2026-08-22", prompt)
    joined = "\n".join(parts)
    assert "USER PYTHON CODE EXECUTION RESULTS" not in joined

    # Test direct python execution endpoint requires explicit approval
    unapproved_req = ExecutePythonRequest(
        code="print(f'Kelly Fraction: {(0.65 * 2.0 - (1 - 0.65)) / 2.0:.4f}')",
        ticker="AVGO",
        date="2026-08-22",
        approved=False
    )
    unapproved_res = copilot_execute_python_endpoint(unapproved_req)
    assert unapproved_res["success"] is False
    assert "explicit user approval required" in unapproved_res["error"]

    # Test direct python execution endpoint with explicit approval executes properly
    req = ExecutePythonRequest(
        code="print(f'Kelly Fraction: {(0.65 * 2.0 - (1 - 0.65)) / 2.0:.4f}')",
        ticker="AVGO",
        date="2026-08-22",
        approved=True
    )
    res = copilot_execute_python_endpoint(req)
    assert res["success"] is True
    assert "Kelly Fraction: 0.4750" in res["output"]
    assert res["duration_ms"] >= 0


def test_conversational_here_is_not_ticker():
    meta = _detect_ticker_metadata("Any good stocks to buy here?")
    assert meta["primary_ticker"] == "GENERAL"

    explicit = _detect_ticker_metadata("What about $HERE?")
    assert explicit["primary_ticker"] == "HERE"
    assert explicit["is_explicit"] is True


def test_missed_watchlist_names_keep_both_tickers():
    meta = _detect_ticker_metadata("Feeling stupid that I missed IREN, CBRS which were on my watchlist")
    assert meta["tickers"][:2] == ["IREN", "CBRS"]


def test_ticker_verification_and_confirmation():
    # 1. Inferred ticker from conversational text
    meta_inferred = _detect_ticker_metadata("ui path is na example. check the latest quote")
    assert meta_inferred["primary_ticker"] == "PATH"
    assert meta_inferred["is_inferred"] is True
    assert meta_inferred["is_explicit"] is False
    assert "UiPath" in meta_inferred["company_name"]

    # 2. Explicit $TICKER
    meta_explicit = _detect_ticker_metadata("What is the options chain for $PATH?")
    assert meta_explicit["primary_ticker"] == "PATH"
    assert meta_explicit["is_inferred"] is False
    assert meta_explicit["is_explicit"] is True

    # 3. Context builder injects verification directive when ticker is inferred
    sys_prompt, messages, user_prompt, ticker_u, date_str = _build_copilot_context_and_tools(
        question="ui path is na example. check the latest quote",
        explicit_ticker=None,
        date_str="2026-09-03"
    )
    assert ticker_u == "PATH"
    assert "MANDATORY TICKER VERIFICATION" in sys_prompt
    assert "action:ask?prompt=Yes,+analyze+$PATH" in sys_prompt
    assert "action:ask?prompt=No,+I+meant+$" in sys_prompt
    assert "Interactive Clarification & Ticker Verification" in sys_prompt


def test_board_context_injection():
    # Verify that board_context telemetry is injected at high priority in the copilot context
    mock_board = "**CURRENTLY VISIBLE OPTIONS FLOW TABLE FOR AMZN:**\nCALL $245.0 Exp 2026-09-09: Vol 6,365 vs OI 93 (68.4x OI)"
    sys_prompt, messages, user_prompt, ticker_u, date_str = _build_copilot_context_and_tools(
        question="What is the unusual flow on this table?",
        explicit_ticker="AMZN",
        date_str="2026-09-03",
        board_context=mock_board
    )
    assert "USER'S ACTIVE BOARD / SCREEN TELEMETRY" in sys_prompt
    assert "CALL $245.0 Exp 2026-09-09" in sys_prompt
    assert "68.4x OI" in sys_prompt


def test_targeted_schwab_strike_extractor():
    from run_ui import _extract_targeted_schwab_strikes

    # Test extracting targeted strikes from user prompt for AMZN
    res = _extract_targeted_schwab_strikes("AMZN", "245c and 250 puts oi right. check the schwab chain and see")
    if res:  # If Schwab credentials present in environment
        assert "TARGETED SCHWAB OPTIONS CHAIN LOOKUP" in res
        assert "245" in res
        assert "250" in res
        assert "Vol=" in res
        assert "OI=" in res
        assert "IN-THE-MONEY (ITM)" in res  # 245C is ITM for AMZN at ~$257!


def test_copilot_chat_request_multimodal_fields():
    from run_ui import CopilotChatRequest

    req = CopilotChatRequest(
        question="Inspect chart",
        ticker="AMZN",
        board_context="Active options table",
        image_data="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    assert req.board_context == "Active options table"
    assert req.image_data.startswith("data:image/png;base64,")


def test_unified_options_chain_and_memory_cache(monkeypatch):
    from src.clients import options_client
    from src.clients.options_client import fetch_options_chain_tool, _CHAIN_MEM_CACHE

    # Clear cache for clean test
    _CHAIN_MEM_CACHE.clear()

    # Mock raw fetcher to avoid slow network I/O
    fake_table = "| Expiry | Strike | Call Bid/Ask | Put Bid/Ask |\n| 2026-10-16 | 180 | 2.5/2.6 | 2.4/2.5 |"
    monkeypatch.setattr(options_client, "fetch_targeted_chain", lambda *args, **kwargs: fake_table)
    monkeypatch.setattr(options_client, "_alpaca_underlying_last", lambda sym: 180.0)

    # Call 1: fetches the unified chain.
    chain = fetch_options_chain_tool("GOOGL", direction="BOTH", min_dte=20, max_dte=50)
    assert chain is not None
    assert "Call Bid/Ask" in chain or "Call" in chain
    assert "Put Bid/Ask" in chain or "Put" in chain
    # Compact size: well under 5,000 chars (not 40k!)
    assert len(chain) < 5000

    # Call 2: served from the in-memory cache.
    #
    # This used to assert the cache hit took under 50ms of wall clock. That is a measurement of
    # the machine, not of the code: on a loaded CI box or under a debugger it fails with nothing
    # wrong with the cache. What matters is that the fetcher was NOT called a second time.
    calls = []
    monkeypatch.setattr(
        options_client, "fetch_targeted_chain",
        lambda *a, **k: (calls.append(1), fake_table)[1],
    )
    cached_chain = fetch_options_chain_tool("GOOGL", direction="BOTH", min_dte=20, max_dte=50)
    assert cached_chain == chain
    assert calls == [], "the second call must be served from memory, not re-fetched"


def test_copilot_context_compiles_safe_for_partial_levels_and_unknown_and_empty():
    """Verify copilot context compiles safely for edge-case tickers: partial levels, unknown, and empty."""
    # 1. Unknown ticker
    sys_prompt, messages, user_prompt, ticker_u, date_str = _build_copilot_context_and_tools(
        question="What is the setup for XYZUNKNOWN?",
        explicit_ticker="XYZUNKNOWN",
        date_str="2026-10-07"
    )
    assert sys_prompt is not None
    assert "XYZUNKNOWN" in sys_prompt

    # 2. Empty ticker
    sys_prompt_empty, _, _, ticker_empty, _ = _build_copilot_context_and_tools(
        question="Tell me about overall market sentiment",
        explicit_ticker="",
        date_str="2026-10-07"
    )
    assert sys_prompt_empty is not None

    # 3. Local-only with partial levels (e.g. VST with entry zone but no stop)
    from run_ui import _build_single_ticker_context
    parts = _build_single_ticker_context("VST", "2026-10-07", "Analyze VST support levels")
    assert isinstance(parts, list)
    full_text = "\n".join(parts)
    assert "VST" in full_text


def test_local_cut_verdict_carries_zero_conviction_and_inactive_options(tmp_path, monkeypatch):
    """A CUT verdict must never carry high conviction or actionable options."""
    import json
    from src.ui.routes.research import _build_local_research_dossier
    from src import config

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    date_str = "2026-10-07"
    ticker = "TESTCUT"
    triage_dir = tmp_path / "data" / "triage" / date_str / "cut" / ticker
    triage_dir.mkdir(parents=True, exist_ok=True)
    thesis_file = triage_dir / f"{ticker}_thesis.json"
    
    thesis_payload = {
        "ticker": ticker,
        "date": date_str,
        "triage": {
            "triage": "CUT",
            "decision": "CUT",
            "reason": "Not in buy zone",
            "action_code": 0,
            "action_label": "NO_ACTION",
            "spot_price": 100.0,
        },
        "llm_data": {
            "conviction": 7.5,  # Raw value that must be zeroed for CUT
            "decision": "CUT",
            "options_plan": {"actionable": True, "structure": "Call"}
        }
    }
    with open(thesis_file, "w", encoding="utf-8") as f:
        json.dump(thesis_payload, f)

    md, wl = _build_local_research_dossier(date_str, ticker)
    assert wl is not None
    assert wl.get("conviction") == 0.0
    options_plan = wl.get("options_plan") or {}
    assert options_plan.get("actionable") is False





