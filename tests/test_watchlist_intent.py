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
