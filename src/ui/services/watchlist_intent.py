"""Watchlist action/decision intent parsing for the Copilot chat.

Pure functions only: no DB, no LLM, no network. The chat endpoint uses this to
decide when a question must be answered from the deterministic Watchlist rows
instead of model synthesis.
"""

from __future__ import annotations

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


def watchlist_query(question: str) -> Optional[Dict[str, str]]:
    """Parse a Watchlist action/decision list request; None for general market questions."""
    q = " ".join(str(question or "").lower().split())
    if not q:
        return None
    has_watchlist = ("watchlist" in q or "watch list" in q)
    action = next((label for phrase, label in WATCHLIST_ACTION_PHRASES if phrase in q), None)
    lane = next((l for l in WATCHLIST_LANES if l.lower() in q or l.lower().replace("_", " ") in q), None)
    status = next((s for s in WATCHLIST_STATUSES if s.lower() in q or s.lower().replace("_", " ") in q), None)
    verdict = None
    if action is None:
        verdict = next((v for v in WATCHLIST_VERDICTS if v.lower() in q.split()), None)
    list_words = ("stocks", "names", "list", "watchlist", "watch list", "which", "show me")
    has_list_word = any(w in q for w in list_words)
    has_lane_intent = bool(lane) and any(w in q for w in ("armed", "stalking", "hold", "enter", "watch"))
    if not (has_watchlist or action or has_lane_intent):
        return None
    if not (has_list_word or has_lane_intent):
        return None
    return {
        "action": action or "ALL",
        "verdict": verdict or "ALL",
        "status": status or "ALL",
        "lane": lane or "ALL",
    }
