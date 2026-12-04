from src.tracking.measurement_stats import date_clustered, MIN_READ, MIN_DATES


def test_empty():
    assert date_clustered([]) == {"n": 0, "n_dates": 0, "read": False}


def test_clusters_by_date_not_rows():
    # 90 rows but only 3 dates: row count looks readable, clustered n does not.
    pairs = [(f"2026-11-{d:02d}", v + d * 0.003) for d in (1, 2, 3) for v in (0.01, -0.02, 0.005) for _ in range(10)]
    s = date_clustered(pairs)
    assert s["n"] == 90 and s["n_dates"] == 3 and not s["read"]
    assert s["mean_of_date_means"] is not None and s["t"] is not None


def test_read_requires_both_bars():
    pairs = [(f"2026-10-{d:02d}", 0.01) for d in range(1, 16)] * 3  # 45 rows, 15 dates
    s = date_clustered(pairs)
    assert s["n"] == 45 and s["n_dates"] == 15 and s["read"]
    # constant values -> zero spread -> t None (no information), mean correct
    assert s["mean"] == 0.01


def test_sign_and_t():
    pairs = [(f"2026-09-{d:02d}", 0.01 + d * 0.001) for d in range(1, 13)]
    s = date_clustered(pairs, min_read=1, min_dates=2)
    assert s["mean_of_date_means"] == 0.0165
    assert s["se"] and s["t"]


def test_nan_dropped():
    s = date_clustered([("2026-01-01", float("nan")), ("2026-01-01", 0.5)], min_read=1, min_dates=1)
    assert s["n"] == 1
