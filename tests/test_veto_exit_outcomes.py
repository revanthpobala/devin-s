"""veto_exit_outcomes: held-R scoring of vetoed exits against the final close, open positions excluded."""
import sqlite3

from src.tracking.veto_exit_outcomes import report


def _db(tmp_path, vetoes, positions):
    p = tmp_path / "a.db"
    c = sqlite3.connect(str(p))
    c.execute("CREATE TABLE veto_exit_log (id INTEGER PRIMARY KEY, symbol TEXT, ts TEXT, price REAL, stop REAL, reason TEXT, trade_id TEXT, created_at TEXT)")
    c.execute("CREATE TABLE positions (trade_id TEXT, side TEXT, status TEXT, exit_price REAL)")
    c.executemany("INSERT INTO veto_exit_log (symbol, ts, price, stop, trade_id) VALUES (?,?,?,?,?)", vetoes)
    c.executemany("INSERT INTO positions VALUES (?,?,?,?)", positions)
    c.commit()
    c.close()
    return p


def test_held_r_signs_and_exclusions(tmp_path):
    p = _db(tmp_path,
            [("A", "2026-12-01T10:00", 100.0, 98.0, "t1"),    # long: closed 104 -> +2R, veto right
             ("B", "2026-12-01T11:00", 50.0, 49.0, "t2"),     # long: closed 48.5 -> -1.5R, veto cost
             ("C", "2026-12-02T10:00", 20.0, 21.0, "t3"),     # short: closed 18 -> +2R
             ("D", "2026-12-02T10:30", 10.0, 9.0, "t4"),      # still open -> unresolved
             ("E", "2026-12-02T10:45", 10.0, 9.0, "")],       # no trade id -> unresolved
            [("t1", "LONG", "CLOSED", 104.0), ("t2", "LONG", "CLOSED", 48.5),
             ("t3", "SHORT", "CLOSED", 18.0), ("t4", "LONG", "OPEN", None)])
    r = report(p)
    assert r["vetoes"] == 5 and r["unresolved_or_open"] == 2
    assert r["held_r"]["n"] == 3 and r["held_r"]["mean"] == round((2 - 1.5 + 2) / 3, 4)
    assert r["held_r"]["read"] is False  # 3 rows over 2 dates: no verdict


def test_missing_table_is_reported_not_raised(tmp_path):
    p = tmp_path / "b.db"
    sqlite3.connect(str(p)).execute("CREATE TABLE positions (trade_id TEXT)").connection.commit()
    assert report(p)["vetoes"] == 0
