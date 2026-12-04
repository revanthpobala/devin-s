"""Shared measurement statistics and maturity thresholds.

One home for the constants so no two surfaces disagree about when a cell may be read. Rows of trading
measurements cluster by date (same session, same market), so the row count overstates independence:
the date-mean is the honest unit. `date_clustered` reports both, and `read` requires both bars.
"""

from __future__ import annotations

import statistics as st
from typing import Any, Dict, Iterable, Tuple

MIN_READ = 30      # rows before a cell may be read at all
MIN_DATES = 10     # distinct dates before the cluster mean may be read
FORWARD_N = 200    # forward-logged live observations before any edge claim on a lane


def date_clustered(pairs: Iterable[Tuple[str, float]], min_read: int = MIN_READ,
                   min_dates: int = MIN_DATES) -> Dict[str, Any]:
    """(date, value) pairs -> clustered stats. mean_of_date_means is the unbiased-per-date estimate;
    SE/t are computed over the date means, never over rows."""
    rows = [(str(d)[:10], float(v)) for d, v in pairs if v is not None and v == v]
    if not rows:
        return {"n": 0, "n_dates": 0, "read": False}
    by_date: Dict[str, list] = {}
    for d, v in rows:
        by_date.setdefault(d, []).append(v)
    dm = {d: st.mean(vs) for d, vs in by_date.items()}
    means = list(dm.values())
    nd = len(means)
    mom = st.mean(means)
    se = st.stdev(means) / nd ** 0.5 if nd > 1 else None
    n = len(rows)
    return {"n": n, "n_dates": nd,
            "mean": round(st.mean(v for _, v in rows), 4),
            "mean_of_date_means": round(mom, 4),
            "se": round(se, 4) if se is not None else None,
            "t": round(mom / se, 2) if se else None,
            "dates": sorted(dm),
            "read": n >= min_read and nd >= min_dates}
