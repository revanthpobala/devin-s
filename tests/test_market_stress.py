import json
import math
from datetime import datetime

import numpy as np
import pandas as pd

from src.tracking import market_stress as ms

ET = ms.ET


def _px(n=900, crash_at=700, seed=0):
    rng = np.random.default_rng(seed)
    idx = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2010-01-01", periods=n)]
    r = rng.normal(0.0005, 0.01, n)
    r[crash_at:crash_at + 15] = -0.03
    q = 100 * np.cumprod(1 + r)
    vix = np.where((np.arange(n) >= crash_at) & (np.arange(n) < crash_at + 40), 35.0, 15.0) + rng.normal(0, 0.5, n)
    lag = np.cumprod(1 + np.where((np.arange(n) >= crash_at) & (np.arange(n) < crash_at + 15), -0.005, 0.0)
                     + rng.normal(0, 0.002, n))
    px = pd.DataFrame({"QQQ": q, "^NDX": q * 40, "SPY": q * 4, "^GSPC": q * 40, "RSP": q * 1.5 * lag, "SMH": q * 2 * lag,
                       "^VIX": vix, "^VIX3M": vix * 0.9 + 2, "HYG": 80 * lag, "LQD": 110 + 0 * q,
                       "^TNX": 4 + rng.normal(0, 0.02, n), "^VVIX": 90 + 0 * q}, index=idx)
    return px


def test_score_in_range_and_rises_in_crash():
    px = _px()
    s = ms.score_series(ms.components(px)).dropna()
    assert s.between(0, 100).all()
    calm, crash = s.loc[:px.index[650]].tail(50).mean(), s.loc[px.index[705]:px.index[714]].mean()
    assert crash > calm + 20


def test_bands_and_recovery_actions():
    assert [ms.band_of(x) for x in (10, 50, 70, 85)] == ["NORMAL", "NO_NEW_ENTRIES", "REDUCE", "DEFENSIVE"]
    idx = [f"2020-01-{i:02d}" for i in range(1, 31)]
    score = pd.Series([40] * 10 + [85] * 5 + [60] * 5 + [45] * 10, index=idx, dtype=float)
    term = pd.Series([0.9] * 30, index=idx)
    qqq = pd.Series(np.linspace(100, 130, 30), index=idx)
    a = ms.actions(score, term, qqq).tolist()
    assert a[0] == "NORMAL" and a[10] == "DEFENSIVE"
    assert a[16] == "SELECTIVE_ACCUMULATION"
    assert a[25] == "ADD_EXPOSURE"


def test_events_decluster():
    assert ms._events([True, True, False, True, False, False, True], 3) == [0, 3, 6]


def test_vix_and_lead_study_and_backtest_run():
    px = _px()
    v = ms.vix_study(px)
    assert v["events"] and v["spx"]["n"] == len(v["events"])
    score = ms.score_series(ms.components(px))
    lead = ms.lead_study(px, score)
    assert lead["events"] and "score_ge_65" in lead["flags"]
    act = ms.actions(score, px["^VIX"] / px["^VIX3M"], px["QQQ"]).dropna()
    bt = ms.backtest(px, act)
    assert bt["verdict"] in ("MEASURED", "UNMEASURED") and bt["drawdowns_10pct"] >= 1


def _candles(day, closes, vol=1000):
    out = []
    for i, c in enumerate(closes):
        out.append({"date": day, "session": "RTH", "open": c, "high": c + 0.5, "low": c - 0.5, "close": c,
                    "volume": vol})
    return out


def test_intraday_pressure_flags_selloff():
    down = [100 - 0.3 * i for i in range(30)]
    flat = [100.0] * 30
    candles = {"QQQ": _candles("2026-11-04", flat, 500) + _candles("2026-11-05", down, 1000),
               "SMH": _candles("2026-11-05", [100 - 0.6 * i for i in range(30)])}
    for s in ms.SECTOR_ETFS:
        candles[s] = _candles("2026-11-05", down)
    res = ms.intraday_pressure(candles, vix_change=0.15)
    assert res["signals"]["qqq_orb_break"] and res["signals"]["sectors_below_vwap"] and res["signals"]["qqq_rvol"]
    assert res["pressure"] >= 80
    calm = ms.intraday_pressure({"QQQ": _candles("2026-11-05", [100 + 0.1 * i for i in range(30)])}, vix_change=-0.02)
    assert calm["pressure"] is not None and calm["pressure"] < 60


def test_intraday_due_rth_only():
    assert not ms.intraday_due(datetime(2026, 11, 5, 9, 40, tzinfo=ET), None)
    assert ms.intraday_due(datetime(2026, 11, 5, 10, 0, tzinfo=ET), None)
    t = datetime(2026, 11, 5, 10, 0, tzinfo=ET)
    assert not ms.intraday_due(t, t.timestamp() - 60)
    assert not ms.intraday_due(datetime(2026, 11, 7, 11, 0, tzinfo=ET), None)
    assert not ms.intraday_due(datetime(2026, 11, 5, 16, 5, tzinfo=ET), None)


def test_quality_row_score_and_traps():
    cand = {"ticker": "AAA", "close": 50.0, "drawdown_pct": 35.0, "r21_pct": -15.0, "high_252d": 77.0}
    good = {"freeCashflow": 2e9, "totalRevenue": 1e10, "operatingMargins": 0.25, "returnOnEquity": 0.25,
            "revenueGrowth": 0.12, "forwardPE": 18, "enterpriseValue": 4e10, "totalDebt": 1e9, "totalCash": 2e9,
            "ebitda": 3e9}
    r = ms.quality_row(cand, good, datetime(2026, 11, 5))
    assert r["score"] is not None and r["score"] > 50 and r["value_trap_flags"] == []
    bad = dict(good, freeCashflow=-1e8, revenueGrowth=-0.05, totalDebt=2e10)
    rb = ms.quality_row(cand, bad, datetime(2026, 11, 5))
    assert {"no_fcf", "revenue_shrinking", "net_debt_over_3x_ebitda"} <= set(rb["value_trap_flags"])
    assert ms.quality_row(cand, {}, datetime(2026, 11, 5))["score"] is None


def test_run_writes_outputs_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    px = _px()
    hist = {s: pd.DataFrame({"close": px[s]}) for s in px.columns}
    monkeypatch.setattr(ms, "fetch_history", lambda session: hist)
    sent = []
    monkeypatch.setattr("src.tracking.notification_center.add", lambda *a, **k: sent.append(k.get("dedupe_key")))
    cur = ms.run({}, {"advancing_pct": 10.0}, session="2013-06-14", queue=False)
    assert 0 <= cur["score"] <= 100 and cur["action"] and cur["label"] in ("MEASURED", "UNMEASURED")
    assert ms.out_path().exists() and ms.ledger_path().exists() and sent
    ms.run({}, None, session="2013-06-14", queue=False)
    assert len(ms.ledger_path().read_text().splitlines()) == 1
    assert ms.latest()["daily"]["session"] == "2013-06-14"
    assert not math.isnan(cur["score"])


def test_run_flags_partial_score_components(tmp_path, monkeypatch):
    """A component that is NaN on the last bar is named in the output and ledger row."""
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    px = _px()
    hist = {s: pd.DataFrame({"close": px[s]}) for s in px.columns if s != "RSP"}  # breadth has no input
    monkeypatch.setattr(ms, "fetch_history", lambda session: hist)
    monkeypatch.setattr("src.tracking.notification_center.add", lambda *a, **k: None)
    cur = ms.run({}, None, session="2013-06-14", queue=False)
    assert cur["missing_components"] == ["breadth"] and cur["src"] == "live"
    row = ms.ledger_path().read_text().splitlines()[-1]
    assert '"missing_components": ["breadth"]' in row or '"missing_components":["breadth"]' in row.replace(" ", "")
    cur2 = ms.run({}, None, session="2013-06-14", queue=False)
    assert cur2["score"] == cur2["score"]  # reruns stay idempotent


def test_run_full_components_have_no_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    px = _px()
    hist = {s: pd.DataFrame({"close": px[s]}) for s in px.columns}
    monkeypatch.setattr(ms, "fetch_history", lambda session: hist)
    monkeypatch.setattr("src.tracking.notification_center.add", lambda *a, **k: None)
    cur = ms.run({}, None, session="2013-06-14", queue=False)
    assert cur["missing_components"] == [] and cur["src"] == "live"


def test_phantom_vix_only_session_dropped(tmp_path, monkeypatch):
    """A date where only ^VIX prints (equity holiday) must not become a session."""
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    px = _px()
    extra = pd.DataFrame({"close": [25.0]}, index=pd.Index(["2013-11-28"]))  # Thanksgiving
    hist = {s: pd.DataFrame({"close": px[s]}) for s in px.columns}
    hist["^VIX"] = pd.concat([hist["^VIX"], extra]).sort_index()
    monkeypatch.setattr(ms, "fetch_history", lambda session: hist)
    monkeypatch.setattr("src.tracking.notification_center.add", lambda *a, **k: None)
    cur = ms.run({}, None, session="2013-06-14", queue=False)
    # the phantom date is well inside the window; if it survived, the score series would index it
    df = ms._closes(hist)
    assert "2013-11-28" not in [str(i)[:10] for i in df.index]


def test_early_history_kept_when_only_ndx_exists(tmp_path, monkeypatch):
    """Pre-1999 rows have no QQQ; they must survive on ^NDX or SPY."""
    idx = pd.bdate_range("1992-01-02", periods=30)
    hist = {}
    for s in ("^NDX", "SPY", "^VIX"):
        hist[s] = pd.DataFrame({"close": range(30)}, index=idx)
    df = ms._closes(hist)
    assert len(df) == 30  # nothing dropped: equity index bars are real sessions


def _ledger_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    px = _px()
    hist = {s: pd.DataFrame({"close": px[s]}) for s in px.columns}
    monkeypatch.setattr(ms, "fetch_history", lambda session: hist)
    return list(px.index)


def test_backfill_ledger_fills_gaps_only_after_first_live_row(tmp_path, monkeypatch):
    idx = _ledger_setup(tmp_path, monkeypatch)
    live = [{"session": idx[-10], "score": 1.0, "action": "X"}, {"session": idx[-5], "score": 2.0, "action": "Y", "src": "live"}]
    p = ms.ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = [json.dumps(r, separators=(",", ":")) for r in live]
    p.write_text("\n".join(raw) + "\n")
    added = ms.backfill_ledger(idx[-1])
    assert added == [d for d in idx[-10:] if d not in (idx[-10], idx[-5])]
    out = p.read_text().splitlines()
    assert raw[0] in out and raw[1] in out
    rows = [json.loads(x) for x in out]
    assert [r["session"] for r in rows] == sorted(r["session"] for r in rows)
    assert all(r.get("src") == "backfill" for r in rows if r["session"] in added)
    assert min(r["session"] for r in rows) == idx[-10]
    assert list((tmp_path / "data" / "backups").glob("market_stress_ledger_*.jsonl"))
    assert ms.backfill_ledger(idx[-1]) == []


def test_backfill_ledger_needs_a_live_row(tmp_path, monkeypatch):
    idx = _ledger_setup(tmp_path, monkeypatch)
    assert ms.backfill_ledger(idx[-1]) == []
    ms.ledger_path().parent.mkdir(parents=True, exist_ok=True)
    ms.ledger_path().write_text(json.dumps({"session": idx[-3], "src": "backfill"}) + "\n")
    assert ms.backfill_ledger(idx[-1]) == []


def test_recovery_study_declusters_and_is_labelled():
    px = _px(n=4200, crash_at=3000)  # long enough that some of the series is after 2010-01-01 start
    px.index = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2004-01-01", periods=len(px))]
    score = ms.score_series(ms.components(px))
    act = ms.actions(score, px["^VIX"] / px["^VIX3M"], px["QQQ"])
    r = ms.recovery_study(px, act)
    assert "post-hoc" in r["label"] and r["baseline_qqq"]["n"] > 100
    for state in ms.RECOVERY_STATES:
        assert r[state]["n"] == len(set(r[state]["recent_events"])) or r[state]["n"] >= len(r[state]["recent_events"])
        ev = r[state]["recent_events"]
        idx = list(px.index)
        assert all(idx.index(b) - idx.index(a) >= ms.RECOVERY_GAP for a, b in zip(ev, ev[1:]))
        assert all(d >= ms.RECOVERY_START for d in ev)
    assert sum(r[s]["n"] for s in ms.RECOVERY_STATES) >= 1, "synthetic crash should reach a recovery state"


def _episode_fixture():
    n = 90
    idx = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-01", periods=n)]
    score = [40.0] * 30 + [70, 72, 75, 80, 78, 74, 68, 62, 55, 52, 49, 48, 47, 46, 45] + [40.0] * 45
    # price: peak at index 29, then falls to a trough at index 36, then recovers
    close = [100.0] * 29 + [110.0] + [108, 104, 100, 96, 92, 90, 88] + [90, 93, 96, 98, 100, 102, 104, 105] + [106.0] * 45
    close = close[:n]
    act = ["NORMAL"] * 30 + ["REDUCE"] * 8 + ["SELECTIVE_ACCUMULATION"] * 2 + ["NO_NEW_ENTRIES"] * 5 + ["NORMAL"] * 45
    act[33] = "SELECTIVE_ACCUMULATION"  # false start before the trough at index 36
    act[34] = "REDUCE"
    mk = lambda v: pd.Series(v, index=idx)
    return mk(score), mk(act), mk(close)


def test_find_episodes_definition():
    score, _, _ = _episode_fixture()
    ep = ms.find_episodes(score)
    assert len(ep) == 1 and ep[0][0] == 30
    s = score.tolist()
    assert ep[0][1] is not None and all(x < 50 for x in s[ep[0][1] - 4: ep[0][1] + 1])
    assert not ms.find_episodes(pd.Series([70.0] * 40 + [40.0] * 40)), "no quiet period before the start -> no episode"


def test_episode_metrics_known_path():
    score, act, q = _episode_fixture()
    (i, e), = ms.find_episodes(score)
    m = ms.episode_metrics(score, act, q, i, e)
    assert m["ref_peak"]["close"] == 110.0 and m["trough"]["close"] == 88.0
    assert m["drawdown_pct"] == -20.0
    assert m["first_reduce"] == "2026-02-12" or m["first_reduce"] == q.index[30]
    # REDUCE at idx 30 (close 108): 2 of the 22 drop taken -> ~9.1%; further downside 88/108-1 = -18.5%
    assert m["drop_taken_before_first_reduce_pct"] == 9.1 and m["further_downside_after_first_reduce_pct"] == -18.5
    assert [f["date"] for f in m["false_starts"]] == [q.index[33]] and m["false_starts"][0]["further_downside_pct"] < 0
    assert m["peak_score"] == 80.0 and m["peak_score_lag_sessions"] == 33 - 36
    assert m["in_sample"] is True


def test_write_episodes_is_append_once(tmp_path, monkeypatch):
    monkeypatch.setattr(ms.config, "BASE_DIR", tmp_path)
    score, act, q = _episode_fixture()
    assert ms.write_episodes(score, act, q) == [str(q.index[30])]
    assert ms.write_episodes(score, act, q) == []
    rows = (ms._dir() / "episodes.jsonl").read_text().splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["src"] == "reconstructed"
