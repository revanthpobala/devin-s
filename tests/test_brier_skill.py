"""Brier skill vs base rate in superforecasting stats, and paired-only cross-model comparison."""
import sqlite3

from src.tracking import watch_manager


def _seed(db, rows):
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS superforecasting_audits ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, report_date TEXT, model_type TEXT,"
        " horizon_days INTEGER, target_date TEXT, event_description TEXT, predicted_probability REAL,"
        " actual_outcome REAL, brier_score REAL, evaluation_price REAL, evaluated_at TEXT, created_at TEXT)")
    for r in rows:
        conn.execute(
            "INSERT INTO superforecasting_audits (ticker, report_date, model_type, horizon_days, target_date,"
            " event_description, predicted_probability, actual_outcome, brier_score) VALUES (?,?,?,?,?,?,?,?,?)", r)
    conn.commit()
    conn.close()


def test_brier_skill_and_paired(tmp_path, monkeypatch):
    db = tmp_path / "rw.db"
    monkeypatch.setattr(watch_manager, "DB_PATH", db)
    rows = []
    # model A: 4 resolved items, base rate 0.5, perfect calibration -> brier 0 -> skill 1
    for i, out in enumerate([1, 0, 1, 0]):
        rows.append((f"T{i}", "2026-11-01", "MODEL_A_PINE", 5, "2026-11-06", f"ev{i}", 1.0 if out else 0.0, out, (out - out) ** 2))
    # model B: same 4 items but wrong-side confident -> brier 1.0 -> negative skill
    for i, out in enumerate([1, 0, 1, 0]):
        rows.append((f"T{i}", "2026-11-01", "MODEL_B_INDEPENDENT", 5, "2026-11-06", f"ev{i}", 0.0 if out else 1.0, out, 1.0))
    _seed(db, rows)
    st = watch_manager.get_superforecasting_stats()
    assert st["model_a"]["brier_score"] == 0.0 and st["model_a"]["brier_skill"] == 1.0
    assert st["model_a"]["base_rate"] == 0.5
    assert st["model_b"]["brier_score"] == 1.0 and st["model_b"]["brier_skill"] < 0
    # paired: both models share all four events -> paired stats present, A better than B
    assert st["paired"]["n"] == 4
    assert st["paired"]["a_mean_brier"] == 0.0 and st["paired"]["b_mean_brier"] == 1.0


def test_paired_empty_when_disjoint(tmp_path, monkeypatch):
    db = tmp_path / "rw.db"
    monkeypatch.setattr(watch_manager, "DB_PATH", db)
    rows = [("A1", "2026-11-01", "MODEL_A_PINE", 5, "2026-11-06", "evA", 0.7, 1, 0.09),
            ("B1", "2026-11-01", "MODEL_B_INDEPENDENT", 5, "2026-11-07", "evB", 0.7, 1, 0.09)]
    _seed(db, rows)
    st = watch_manager.get_superforecasting_stats()
    assert st["paired"]["n"] == 0 and "invalid" in st["paired"]["note"]
