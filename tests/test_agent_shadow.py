"""agent_shadow: TAKE outcomes clustered, error rate per day, shadow backlog honest about zero data."""
import sqlite3

from src.tracking.agent_shadow import report


def _db(tmp_path):
    p = tmp_path / "agent.db"
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE agent_order (id INTEGER PRIMARY KEY, plan_id INTEGER, state TEXT,"
              " r_net REAL, created_at TEXT, exit_at TEXT)")
    c.execute("CREATE TABLE agent_look (plan_id INTEGER, ticker TEXT, decision TEXT, reason TEXT,"
              " at REAL, detail TEXT, levels_json TEXT)")
    return p, c


def test_report_math(tmp_path):
    p, c = _db(tmp_path)
    c.executemany("INSERT INTO agent_order (plan_id, state, r_net, created_at, exit_at) VALUES (?,?,?,?,?)",
                  [(1, "CLOSED", 1.5, "2026-12-01", "2026-12-02T20:00"),
                   (2, "CLOSED", -0.5, "2026-12-02", "2026-12-03T20:00"),
                   (3, "OPEN", None, "2026-12-03", None),
                   (4, "CANCELLED", None, "2026-12-03", None)])
    c.executemany("INSERT INTO agent_look VALUES (?,?,?,?,?,?,?)",
                  [(1, "A", "TAKE", "r", 1764900000.0, "", '{"entry": 1}'),
                   (2, "B", "PASS", "r", 1764900000.0, "", '{"entry": 1}'),
                   (5, "C", "PASS", "r", 1764900000.0, "", None),
                   (6, "D", "ERROR", "no usable answer", 1764900100.0, "", None)])
    c.commit()
    c.close()
    r = report(p)
    assert r["take_outcomes"]["n"] == 2 and r["take_outcomes"]["mean"] == 0.5
    assert r["orders"] == {"unique_plans_taken": 4, "cancelled_limits": 1}
    assert r["error_rate"]["overall_pct"] == 25.0
    assert r["pass_shadow"]["plans_with_levels"] == 1
    assert r["take_outcomes"]["read"] is False


def test_empty_db(tmp_path):
    p, c = _db(tmp_path)
    c.commit()
    c.close()
    r = report(p)
    assert r["take_outcomes"]["n"] == 0 and r["error_rate"]["overall_pct"] == 0.0
