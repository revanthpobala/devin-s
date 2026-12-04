"""One registry answering "what can be read now?" across every measurement surface.

Each surface reports rows, distinct dates (the honesty unit — rows cluster by date), how much is
mature at its horizon, and a read flag from the shared constants in measurement_stats. Reads use
immutable SQLite connections because the live files sit on shared storage behind a running backend.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from src.tracking.measurement_stats import MIN_DATES, MIN_READ

_H21_DAYS = 30  # h21 needs roughly a month of calendar time


def _ro_conn(path: Path) -> Optional[sqlite3.Connection]:
    try:
        if not path.exists():
            return None
        conn = sqlite3.connect(f"file:{path}?immutable=1", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def _scalar(conn: sqlite3.Connection, sql: str, args=()) -> Optional[float]:
    try:
        row = conn.execute(sql, args).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def _surface(name: str, rows: Optional[int], dates: Optional[int], mature: Optional[int],
             note: str = "") -> Dict[str, Any]:
    """dates = distinct dates among the MATURE rows. A surface is readable only when mature rows and their
    dates both clear the bar; raw row counts say nothing about outcomes that have not resolved yet."""
    rows = rows or 0
    dates = dates or 0
    mature = mature or 0
    return {"surface": name, "rows": rows, "dates": dates, "mature": mature,
            "read": mature >= MIN_READ and dates >= MIN_DATES,
            "note": note}


def report(base: Optional[Path] = None) -> Dict[str, Any]:
    base = base or Path(__file__).resolve().parents[2]
    out: Dict[str, Any] = {"min_read": MIN_READ, "min_dates": MIN_DATES, "surfaces": []}

    rw = _ro_conn(base / "data" / "research_watch.db")
    if rw:
        try:
            n = _scalar(rw, "SELECT COUNT(*) FROM research_scorecard") or 0
            d = _scalar(rw, "SELECT COUNT(DISTINCT date) FROM research_scorecard WHERE h21 IS NOT NULL") or 0
            m = _scalar(rw, "SELECT COUNT(*) FROM research_scorecard WHERE h21 IS NOT NULL") or 0
            out["surfaces"].append(_surface("research_scorecard", n, d, m,
                                            "mature = rows with h21 outcome; read needs clustered stats, not raw rows"))
            n = _scalar(rw, "SELECT COUNT(*) FROM outcome_attribution") or 0
            all3 = "mature=1 AND a_net IS NOT NULL AND b_net IS NOT NULL AND j_net IS NOT NULL"
            d = _scalar(rw, f"SELECT COUNT(DISTINCT date) FROM outcome_attribution WHERE {all3}") or 0
            m = _scalar(rw, f"SELECT COUNT(*) FROM outcome_attribution WHERE {all3}") or 0
            out["surfaces"].append(_surface("outcome_attribution", n, d, m,
                                            "mature = all three voices resolved; judge value-add readable only then"))
            n = _scalar(rw, "SELECT COUNT(*) FROM superforecasting_audits WHERE actual_outcome IS NOT NULL") or 0
            d = _scalar(rw, "SELECT COUNT(DISTINCT report_date) FROM superforecasting_audits WHERE actual_outcome IS NOT NULL") or 0
            out["surfaces"].append(_surface("superforecasting", n, d, n,
                                            "compare models only on shared resolved items; Brier skill vs base rate"))
            n = _scalar(rw, "SELECT COUNT(*) FROM copilot_turn_meta") or 0
            d = _scalar(rw, "SELECT COUNT(DISTINCT substr(created_at,1,10)) FROM copilot_turn_meta") or 0
            out["surfaces"].append(_surface("copilot_turn_meta", n, d, n,
                                            "forward-only collector added 2026-12-05; no history before that"))
        finally:
            rw.close()

    ta = _ro_conn(base / "data" / "trading_alerts.db")
    if ta:
        try:
            n = _scalar(ta, "SELECT COUNT(*) FROM veto_exit_log") or 0
            d = _scalar(ta, "SELECT COUNT(DISTINCT substr(ts,1,10)) FROM veto_exit_log") or 0
            out["surfaces"].append(_surface("veto_exit_log", n, d, n,
                                            "forward-only collector added 2026-12-05; each row also needs a post-veto price path"))
        finally:
            ta.close()

    at = _ro_conn(base / "data" / "agent_trades.db")
    if at:
        try:
            n = _scalar(at, "SELECT COUNT(*) FROM agent_look WHERE levels_json IS NOT NULL") or 0
            d = _scalar(at, "SELECT COUNT(DISTINCT date(at,'unixepoch')) FROM agent_look WHERE levels_json IS NOT NULL") or 0
            m = _scalar(at, "SELECT COUNT(*) FROM agent_order WHERE state='CLOSED'") or 0
            out["surfaces"].append(_surface("agent_shadow", n, d, m,
                                            "mature = closed paper trades; PASS rows shadowable only since levels capture 2026-12-05"))
        finally:
            at.close()

    ledger = base / "data" / "market_stress_ledger.jsonl"
    if ledger.exists():
        try:
            rows = [ln for ln in ledger.read_text().splitlines() if ln.strip()]
            out["surfaces"].append(_surface("market_stress_ledger", len(rows), len(rows), len(rows),
                                            "one row per session; episodes are the unit, not rows"))
        except Exception:
            pass

    out["readable_now"] = [s["surface"] for s in out["surfaces"] if s["read"]]
    out["not_readable"] = [s["surface"] for s in out["surfaces"] if not s["read"]]
    return out
