"""Read-only miner for copilot_chat_history, watch_alerts, and suggestions stopout streaks."""
from __future__ import annotations

import re
import sqlite3
import sys
from collections import Counter
from itertools import groupby
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import config  # noqa: E402

CHAT_PATTERNS = {
    "target_1_reached_claim": ("assistant", r"TARGET 1 REACHED|Target 1.*reached|already reached.*T1"),
    "hallucinated_or_sorry": ("assistant", r"I was wrong|my mistake|I apologize|incorrect|contradiction|stale[- ]plan|data[- ]integrity"),
    "trim_vs_hold_core": ("assistant", r"hold core|trim.*tax|capital[- ]gains"),
    "leaps_or_dte_mismatch": ("assistant", r"mislabeled|not a leap|DTE.*<.*180|0\.8.*delta"),
    "missing_tool_data": ("assistant", r"no live quote|unavailable|could not fetch|tools: none"),
    "user_pushback": ("user", r"\b(wrong|bug|useless|broken|why trim|lost|missed|didn.?t take|stuck|fail)\b"),
}


def main() -> int:
    db_path = config.research_watch_db_path()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        tot, sessions, tickers = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT session_id), COUNT(DISTINCT ticker) FROM copilot_chat_history"
        ).fetchone()
        print(f"=== COPILOT CHATS: {tot} msgs | {sessions} sessions | {tickers} tickers ===")
        rows = conn.execute("SELECT ticker, role, content FROM copilot_chat_history").fetchall()
        for name, (want_role, pat) in CHAT_PATTERNS.items():
            matched = [tk for tk, role, txt in rows if role == want_role and re.search(pat, txt or "", re.I)]
            print(f"  {name:24s}: {len(matched):4d}  top={Counter(matched).most_common(5)}")

        meta = conn.execute(
            "SELECT model, COUNT(*), ROUND(AVG(latency_ms)/1000.0,1), "
            "SUM(CASE WHEN tools='[]' THEN 1 ELSE 0 END) FROM copilot_turn_meta GROUP BY model"
        ).fetchall()
        print("\n=== TURN META (model, turns, avg_s, zero_tool_turns) ===")
        for row in meta:
            print(" ", row)

        bad_movers = conn.execute(
            "SELECT COUNT(*) FROM watch_alerts "
            "WHERE message LIKE '%BUY 100 at market%' AND message LIKE '%R:R at live price -%'"
        ).fetchone()[0]
        print(f"\n=== NEGATIVE-R:R 'BUY 100 at market' ALERTS (historical): {bad_movers} ===")

        srows = conn.execute(
            "SELECT ticker, side, date, exit_reason FROM suggestions "
            "WHERE exit_reason IS NOT NULL AND exit_reason NOT IN ('NOT_FILLED','MISSED_RUNAWAY','EXPIRED_CEILING') "
            "ORDER BY ticker, side, date DESC, id DESC"
        ).fetchall()
        streaks = []
        for (tk, sd), grp in groupby(srows, key=lambda x: (x[0], x[1])):
            g = list(grp)
            cnt = 0
            for _, _, _dt, ex in g:
                if ex == "STOP_BREACHED":
                    cnt += 1
                else:
                    break
            if cnt >= 2:
                streaks.append((cnt, tk, sd, g[0][2]))
        streaks.sort(reverse=True)
        print(f"\n=== ACTIVE >=2 CONSECUTIVE STOP_BREACHED STREAKS: {len(streaks)} ===")
        for s in streaks[:15]:
            print(" ", s)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
