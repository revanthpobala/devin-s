"""Did vetoing a TradingView exit pay? Scores veto_exit_log rows against how the position finally closed.

held_r = side * (final exit price - price at the veto) / |price at the veto - stop|. Positive: holding after
the veto beat exiting at the veto (veto right); negative: the veto cost R. Open positions are unresolved and
excluded. Rows cluster by date, so the answer is only readable per measurement_stats (30 resolved rows over
10 dates); until then this reports counts, not a verdict. Run: python -m src.tracking.veto_exit_outcomes
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from src.tracking.measurement_stats import date_clustered


def report(db: Optional[Path] = None) -> Dict[str, Any]:
    from src.tracking.alert_db import DB_PATH

    path = Path(db or DB_PATH)
    conn = sqlite3.connect(f"file:{path}?immutable=1", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT v.symbol, v.ts, v.price, v.stop, p.side, p.status, p.exit_price FROM veto_exit_log v"
            " LEFT JOIN positions p ON p.trade_id = v.trade_id AND v.trade_id != ''").fetchall()
    except sqlite3.OperationalError:
        return {"vetoes": 0, "note": "veto_exit_log not created yet"}
    finally:
        conn.close()
    scored, unresolved = [], 0
    for r in rows:
        risk = abs((r["price"] or 0) - (r["stop"] or 0))
        if r["status"] != "CLOSED" or r["exit_price"] is None or not r["price"] or risk < 1e-9:
            unresolved += 1
            continue
        sign = -1.0 if str(r["side"]).upper() == "SHORT" else 1.0
        scored.append((str(r["ts"])[:10], sign * (r["exit_price"] - r["price"]) / risk))
    stats = date_clustered(scored)
    stats.pop("dates", None)
    return {"vetoes": len(rows), "unresolved_or_open": unresolved, "held_r": stats,
            "note": "positive held_r = the veto was right (holding beat exiting); read=false means no verdict yet"}


if __name__ == "__main__":
    print(json.dumps(report(), indent=1))
