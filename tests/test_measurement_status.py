"""measurement_status: read-only registry of what may be read now, using immutable connections."""
from src.tracking.measurement_status import report


def test_report_structure_against_live_data():
    r = report()
    assert r["min_read"] == 30 and r["min_dates"] == 10
    names = {s["surface"] for s in r["surfaces"]}
    assert "research_scorecard" in names and "market_stress_ledger" in names
    for s in r["surfaces"]:
        assert set(s) >= {"surface", "rows", "dates", "mature", "read", "note"}
        assert isinstance(s["read"], bool)


def test_read_flag_math():
    # MATURE rows >= 30 AND their dates >= 10; raw row count decides nothing
    from src.tracking.measurement_status import _surface
    assert _surface("x", 30, 10, 30)["read"]
    assert not _surface("x", 489, 29, 12)["read"]  # outcome_attribution on 2026-12-04: many rows, few mature
    assert not _surface("x", 100, 9, 100)["read"]
    assert not _surface("x", 29, 100, 29)["read"]
    assert not _surface("x", None, None, None)["read"]
