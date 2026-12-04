"""Is the execution agent's discrimination worth anything? Read-only analysis of agent_trades.db.

Three measures, all honest about maturity: TAKE outcomes from closed paper trades (the agent_order
r_net already includes fees), the "no usable answer" error rate over time, and the shadow backlog —
PASSed plans whose levels_json exists only since 2026-12-04, so their forward-return shadow scoring
has no data yet and is reported as pending. Run: python -m src.tracking.agent_shadow
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from src.tracking.measurement_stats import date_clustered


def report(db: Optional[Path] = None) -> Dict[str, Any]:
    if db is None:
        from src.tracking.agent_trader import db_path
        db = db_path()
    conn = sqlite3.connect(f"file:{db}?immutable=1", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        closed = conn.execute(
            "SELECT substr(COALESCE(exit_at, created_at), 1, 10) AS d, r_net FROM agent_order"
            " WHERE state='CLOSED' AND r_net IS NOT NULL").fetchall()
        takes = conn.execute("SELECT COUNT(DISTINCT plan_id) FROM agent_order").fetchone()[0]
        cancelled = conn.execute("SELECT COUNT(*) FROM agent_order WHERE state='CANCELLED'").fetchone()[0]
        looks = conn.execute(
            "SELECT decision, COUNT(*) c, COUNT(DISTINCT plan_id) plans, MIN(at) first_at, MAX(at) last_at"
            " FROM agent_look GROUP BY decision").fetchall()
        by_day = conn.execute(
            "SELECT date(at,'unixepoch') d, SUM(decision='ERROR') err, COUNT(*) tot FROM agent_look"
            " GROUP BY d ORDER BY d DESC LIMIT 10").fetchall()
        shadowable = conn.execute(
            "SELECT COUNT(DISTINCT plan_id) FROM agent_look WHERE decision='PASS' AND levels_json IS NOT NULL"
            ).fetchone()[0]
    finally:
        conn.close()
    look_totals = {r["decision"]: {"looks": r["c"], "unique_plans": r["plans"]} for r in looks}
    err_all = sum(v["looks"] for v in [look_totals.get("ERROR", {"looks": 0})])
    tot_all = sum(v["looks"] for v in look_totals.values())
    take_stats = date_clustered([(r["d"], r["r_net"]) for r in closed])
    take_stats.pop("dates", None)
    return {
        "take_outcomes": {**take_stats,
                          "note": "r_net after fees. positive mean with read=true would justify the agent existing at all"},
        "orders": {"unique_plans_taken": takes, "cancelled_limits": cancelled},
        "looks": look_totals,
        "error_rate": {
            "overall_pct": round(100 * err_all / tot_all, 1) if tot_all else 0.0,
            "recent_days": [{"date": r["d"], "errors": r["err"], "looks": r["tot"],
                             "pct": round(100 * r["err"] / r["tot"], 1) if r["tot"] else 0.0} for r in by_day],
            "note": "repeated looks per plan inflate counts; the error rows are LLM failures, the real cost"},
        "pass_shadow": {"plans_with_levels": shadowable,
                        "note": "levels_json collection started 2026-12-04; forward-return shadow scoring "
                                "of PASSed plans is pending accumulation — no verdict possible before that"},
    }


if __name__ == "__main__":
    print(json.dumps(report(), indent=1, default=str))
