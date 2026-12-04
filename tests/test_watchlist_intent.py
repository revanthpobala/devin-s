"""Intent parsing for deterministic Watchlist answers in the Copilot chat."""

from src.ui.services.watchlist_intent import watchlist_query


def test_buy_on_pullback_intent():
    q = watchlist_query("provide me the stocks to buy on pullback")
    assert q is not None
    assert q["action"] == "BUY ON PULLBACK"
    assert q["verdict"] == "ALL"


def test_avoid_and_trim_lists():
    assert watchlist_query("show me the AVOID list")["action"] == "AVOID"
    assert watchlist_query("show me the TRIM list")["action"] == "TRIM"


def test_lane_and_verdict_intent():
    q = watchlist_query("what's ARMED in RR_SETUP")
    assert q is not None
    assert q["verdict"] == "ARMED"
    assert q["lane"] == "RR_SETUP"


def test_hold_lane_intent():
    q = watchlist_query("which HOLD names are LONG_TERM_COMPOUNDER")
    assert q is not None
    assert q["action"] == "HOLD"
    assert q["lane"] == "LONG_TERM_COMPOUNDER"


def test_single_ticker_questions_are_not_routed():
    assert watchlist_query("is NVDA a buy on pullback?") is None
    assert watchlist_query("what's the chart of NVDA") is None
    assert watchlist_query("should I buy NVDA now?") is None


def test_watchlist_list_intent():
    q = watchlist_query("only the watchlist list")
    assert q is not None
    assert q["action"] == "ALL"


def test_direct_watchlist_question_intent():
    q = watchlist_query("what's on my watchlist?")
    assert q is not None
    assert q["action"] == "ALL"
    assert watchlist_query("what’s on my watchlist?") is not None

    shorthand = watchlist_query("watchlist?")
    assert shorthand is not None
    assert shorthand["action"] == "ALL"


def test_watchlist_status_question_intent():
    q = watchlist_query("what's STALKING in the watchlist?")
    assert q is not None
    assert q["status"] == "STALKING"


def test_casual_watchlist_mentions_are_not_routed():
    assert watchlist_query("Feeling stupid that I missed IREN, CBRS which were on my watchlist") is None
    assert watchlist_query("I missed CBRS on my watchlist") is None


def test_pasted_holdings_table_question_is_not_routed():
    """Regression: pasted ETF holdings ('holdings' contains 'hold', rows contain 'Common Stock')
    plus a real analysis question must reach the LLM, not the watchlist dump."""
    pasted = (
        "AVGO\nBroadcom Inc\n927,027.00\n10.78%\nCommon Stock\n11135F101\n$316,913,450.22\n"
        "NVDA\nNVIDIA Corp\n1,865,943.00\n9.94%\nCommon Stock\n67066G104\n$292,337,289.81\n"
        "MU\nMicron Technology Inc\n286,531.00\n7.13%\nCommon Stock\n595112103\n$209,620,348.98\n"
        "TXN\nTexas Instruments Inc\n526,386.00\n5.28%\nCommon Stock\n882508104\n$155,283,870\n"
        "AMD\nAdvanced Micro Devices Inc\n291,610.00\n4.60%\nCommon Stock\n007903107\n$135,219,557\n\n"
        "soxq holdings. with 0.19% expense ratio. Do you think nvda buy at 1455 is pure play over soxq?"
    )
    assert watchlist_query(pasted) is None


def test_inflected_action_words_are_not_routed():
    """'holdings', 'threshold', 'shareholder' must not substring-match the HOLD action."""
    assert watchlist_query("what stocks are the largest institutional holders of nvda?") is None
    assert watchlist_query("is nvda stock at a resistance threshold?") is None


def test_long_analysis_questions_are_not_routed():
    """Long paste-and-ask messages are synthesis questions; the LLM can call the
    watchlist tool itself when rows are actually needed."""
    long_q = (
        "looking at the semis space here, nvda avgo mu txn adi qcom amd tsm klac mpwr, "
        "and given how beaten down nvda is right now relative to the group, "
        "show me what you think about whether i should hold off or add here?"
    )
    assert watchlist_query(long_q) is None
