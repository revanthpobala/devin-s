"""Watchlist action/decision intent parsing for the Copilot chat.

Pure functions only: no DB, no LLM, no network. The chat endpoint uses this to
decide when a question must be answered from the deterministic Watchlist rows
instead of model synthesis.
"""

from __future__ import annotations

import re
from typing import Dict, Optional

WATCHLIST_ACTION_PHRASES = (
    ("buy on pullback", "BUY ON PULLBACK"),
    ("buy now", "BUY NOW"),
    ("sell on rally", "SELL ON RALLY"),
    ("sell now", "SELL NOW"),
    ("wait for confirmation", "WAIT"),
    ("avoid", "AVOID"),
    ("trim", "TRIM"),
    ("hold", "HOLD"),
)
WATCHLIST_STATUSES = ("IN_ZONE", "STALKING", "IN_TRADE", "TARGET_HIT", "INVALIDATED", "LONG_TERM_WATCH", "SKIPPED_NO_PLAN")
WATCHLIST_LANES = ("RR_SETUP_STRONG", "RR_SETUP", "RR_NO_PB", "CODE20", "OVERSOLD", "COIL", "MOMENTUM_BREAKOUT", "LONG_TERM_COMPOUNDER", "WATCH_SHADOW")
WATCHLIST_VERDICTS = ("ENTER", "ARMED", "STALK", "WATCH", "HOLD", "TRIM", "SKIP")
_DIRECT_WATCHLIST_QUESTION_RE = re.compile(
    r"^what(?:'s|\s+is)\s+(?:on|in)\s+(?:my\s+|the\s+)?watch ?list\b"
)


# Terse list requests only: longer messages are paste-and-ask analysis questions, and the
# LLM can always call the get_watchlist_decisions tool itself when rows are actually needed.
_MAX_LIST_REQUEST_CHARS = 200


def watchlist_query(question: str) -> Optional[Dict[str, str]]:
    """Parse a Watchlist action/decision list request; None for general market questions."""
    q = " ".join(str(question or "").lower().replace("’", "'").split())
    if not q or len(q) > _MAX_LIST_REQUEST_CHARS:
        return None
    has_watchlist = ("watchlist" in q or "watch list" in q)
    action = next(
        (label for phrase, label in WATCHLIST_ACTION_PHRASES if re.search(rf"\b{re.escape(phrase)}\b", q)),
        None,
    )
    lane = next((l for l in WATCHLIST_LANES if l.lower() in q or l.lower().replace("_", " ") in q), None)
    status = next((s for s in WATCHLIST_STATUSES if s.lower() in q or s.lower().replace("_", " ") in q), None)
    verdict = None
    if action is None:
        verdict = next((v for v in WATCHLIST_VERDICTS if v.lower() in q.split()), None)
    list_words = ("stock", "stocks", "name", "names", "list", "show me")
    has_list_word = any(re.search(rf"\b{re.escape(w)}\b", q) for w in list_words)
    has_filter_question = bool(
        re.match(r"^(?:what(?:'s|\s+is)|which)\b", q)
        and has_watchlist
        and (action or status or verdict or lane)
    )
    has_watchlist_shorthand = q.rstrip("?") in ("watchlist", "watch list", "my watchlist", "the watchlist")
    has_direct_watchlist_question = bool(_DIRECT_WATCHLIST_QUESTION_RE.search(q)) or has_filter_question or has_watchlist_shorthand
    has_lane_intent = bool(lane) and any(w in q for w in ("armed", "stalking", "hold", "enter", "watch"))
    if not (has_watchlist or action or has_lane_intent):
        return None
    if not (has_list_word or has_lane_intent or has_direct_watchlist_question):
        return None
    return {
        "action": action or "ALL",
        "verdict": verdict or "ALL",
        "status": status or "ALL",
        "lane": lane or "ALL",
    }
