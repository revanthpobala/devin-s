"""gate_matched: date-blocked excess-return comparison, duplicates collapsed, clustered stats."""
from src.tracking.research_scorecard import _gate_matched


def _rows():
    rows = []
    # 12 dates; PASS beats REJECTED by +1% on every date -> matched diff +1, significant spread
    for d in range(1, 13):
        date = f"2026-10-{d:02d}"
        rows.append({"ticker": "P1", "date": date, "gate": "PASS", "h10": 3.0 + d * 0.1, "s10": 1.0})
        rows.append({"ticker": "P2", "date": date, "gate": "PASS", "h10": 3.4 + d * 0.1, "s10": 1.0})
        rows.append({"ticker": "R1", "date": date, "gate": "REJECTED_BY_GATE", "h10": 2.0, "s10": 1.0})
        # duplicate (ticker,date) cell for P1 — must collapse, not double-count
        rows.append({"ticker": "P1", "date": date, "gate": "PASS", "h10": 3.2 + d * 0.1, "s10": 1.0})
    return rows


def test_matched_diff_positive_and_clustered():
    out = _gate_matched(_rows())
    md = out["matched_diff"]
    # PASS excess ~2.2-2.3, REJECTED excess 1.0 -> diff ~ +1.2-1.3 on every date
    assert md["n_dates"] == 12 and md["mean_of_date_means"] > 1.0
    assert md["t"] is not None
    assert out["duplicate_cells_collapsed"] == 12
    # raw pass/rejected clustered stats present
    assert out["pass"]["n"] == 24 and out["rejected"]["n"] == 12  # P1 duplicates collapse to one value per cell


def test_unmatched_dates_dropped():
    rows = [{"ticker": "P1", "date": "2026-10-01", "gate": "PASS", "h10": 3.0, "s10": 1.0},
            {"ticker": "R1", "date": "2026-10-02", "gate": "REJECTED_BY_GATE", "h10": 1.0, "s10": 2.0}]
    out = _gate_matched(rows)
    assert out["matched_diff"]["n"] == 0  # no date has both sides -> no matched evidence


def test_missing_horizons_skipped():
    rows = [{"ticker": "P1", "date": "2026-10-01", "gate": "PASS", "h10": None, "s10": 1.0}]
    assert _gate_matched(rows)["pass"]["n"] == 0


def test_matched_diff_read_uses_the_shared_bars():
    out = _gate_matched(_rows())  # 12 matched dates: below MIN_READ=30, so not readable however clean the diff
    assert out["matched_diff"]["n_dates"] == 12 and out["matched_diff"]["read"] is False


def test_gate_matched_mirrors_short_alpha():
    rows = [
        {"ticker": "SH1", "date": "2026-10-01", "gate": "PASS", "side": "SHORT", "h10": -0.05, "s10": 0.01},
        {"ticker": "LG1", "date": "2026-10-01", "gate": "REJECTED_BY_GATE", "side": "LONG", "h10": -0.01, "s10": 0.01},
    ]
    out = _gate_matched(rows)
    # SHORT alpha = s10 - h10 = +0.06; LONG alpha = h10 - s10 = -0.02; diff = +0.08
    assert round(out["pass"]["mean"], 4) == 0.06
    assert round(out["rejected"]["mean"], 4) == -0.02
    assert round(out["matched_diff"]["mean"], 4) == 0.08
