import json
import sqlite3

import numpy as np
import pandas as pd
import pytest

from src.tracking import alert_setups as a

N = 121
DATES = list(pd.bdate_range("2026-01-02", periods=N).strftime("%Y-%m-%d"))


def _bars(high, low_after, high_after):
    h = np.full(N, high)
    h[81:] = high_after
    lo = np.full(N, 99.0)
    lo[81:] = low_after
    return pd.DataFrame({"open": 100.0, "high": h, "low": lo, "close": 100.0, "date": DATES})


@pytest.fixture
def replay():
    try:
        return a._replay()
    except RuntimeError:
        pytest.skip("honest_entry_replay not available")


def test_scores_first_occurrence_only_and_separates_pending(replay):
    win = _bars(101.0, 99.5, 101.0)
    win.loc[60, "high"] = 110.0
    win.loc[82, "high"] = 110.0
    flat = _bars(100.5, 99.5, 100.4)
    alerts = {"events": {
        ("A+ Trend Long", "AAA"): [DATES[80], DATES[81]],
        ("A+ Trend Long", "BBB"): [DATES[80], DATES[100]],
    }}
    rows = a.score(alerts, {"AAA": win, "BBB": flat, "CCC": flat})
    assert [(r["tk"], r["status"]) for r in rows] == [("AAA", "SCORED"), ("BBB", "SCORED"), ("BBB", "PENDING")]
    aaa, bbb = rows[0], rows[1]
    assert aaa["R"] == pytest.approx(9.895)
    assert bbb["R"] == pytest.approx(-0.1)
    tape = (9.895 - 0.1 - 0.1) / 3
    assert aaa["R_rel"] == pytest.approx(9.895 - tape)

    s = a.summarize(rows)["A+ Trend Long"]
    assert (s["n"], s["pending"], s["signals"], s["win_pct"], s["stop_too_close"]) == (2, 1, 3, 50.0, 0)
    assert s["status"] == "NOT ENOUGH DATA" and s["breadth_pct"] == 50.0
    assert a.summarize(rows)["Coiled VCP"] == {
        "n": 0, "pending": 0, "skipped": 0, "stop_too_close": 0, "signals": 0,
        "graded_by": "R_rel", "status": "NOT ENOUGH DATA",
    }


def test_status_not_enough_data_no_edge_positive():
    # n < 200 -> NOT ENOUGH DATA
    rows_small = [
        {"setup": "Coiled VCP", "tk": f"T{i}", "date": f"2026-08-{(i % 20) + 1:02d}", "R": 0.5, "R_rel": 0.5, "status": "SCORED"}
        for i in range(a.MIN_N - 1)
    ]
    assert a.summarize(rows_small)["Coiled VCP"]["status"] == "NOT ENOUGH DATA"

    # n >= 200, CI > 0, ex-top-5 > 0, >50% tickers positive -> POSITIVE
    rows_pos = [
        {"setup": "Coiled VCP", "tk": f"T{i}", "date": f"2026-08-{(i % 20) + 1:02d}", "R": 0.5, "R_rel": 0.25 + (i % 3) * 0.05, "status": "SCORED"}
        for i in range(a.MIN_N)
    ]
    sp = a.summarize(rows_pos)["Coiled VCP"]
    assert sp["status"] == "POSITIVE" and sp["ci95_low"] > 0 and sp["graded_ex_top5"] > 0 and sp["breadth_pct"] > 50.0

    # 5 huge outliers carry the mean, rest negative -> ex-top-5 <= 0 -> NO EDGE
    rows_outlier = [
        {"setup": "Coiled VCP", "tk": f"T{i}", "date": f"2026-08-{(i % 20) + 1:02d}", "R": 50.0 if i < 5 else -0.1,
         "R_rel": 50.0 if i < 5 else -0.1, "status": "SCORED"}
        for i in range(a.MIN_N)
    ]
    so = a.summarize(rows_outlier)["Coiled VCP"]
    assert so["status"] == "NO EDGE" and so["graded_ex_top5"] < 0


def test_kmb_2026_11_03_stop_too_close_skipped_in_setup_and_benchmark():
    # Real KMB 2026-11-03 geometry: close=104.46, 10-bar low=104.42 -> (c-s)/c=0.000383 < 0.005
    n = 121
    dts = list(pd.bdate_range("2026-07-10", periods=n).strftime("%Y-%m-%d"))
    sig_dt = "2026-11-03"
    idx = dts.index(sig_dt)
    kmb = pd.DataFrame({"open": 105.0, "high": 106.0, "low": 104.42, "close": 104.46, "date": dts})
    kmb.loc[idx - 30, "high"] = 112.82
    kmb.loc[idx + 1, "open"] = 105.86
    kmb.loc[idx + 1:, "high"] = 113.0
    kmb.loc[idx + 1:, "low"] = 105.0
    kmb.loc[idx + 1:, "close"] = 108.0
    # Valid comparison stock with wide stop (100 -> 95 = 5%)
    good = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 95.0, "close": 100.0, "date": dts})
    good.loc[idx - 30, "high"] = 120.0
    good.loc[idx + 1:, "close"] = 105.0
    spy = pd.DataFrame({"open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "date": dts})
    spy.loc[idx + 1:, "close"] = 505.0

    alerts = {"events": {
        ("A+ Trend Long", "KMB"): [sig_dt],
        ("Measured Lane Check", "KMB"): [sig_dt],
        ("Measured Lane Check", "GOOD"): [sig_dt],
        ("A+ Trend Long", "GOOD"): [sig_dt],
    }}
    rows = a.score(alerts, {"KMB": kmb, "GOOD": good, "SPY": spy}, benchmark_symbols=["KMB", "GOOD"])
    by_key = {(r["setup"], r["tk"]): r for r in rows}
    assert by_key[("A+ Trend Long", "KMB")]["status"] == "STOP_TOO_CLOSE"
    assert by_key[("A+ Trend Long", "KMB")]["R"] is None
    assert by_key[("Measured Lane Check", "KMB")]["status"] == "STOP_TOO_CLOSE"
    # KMB must also be excluded from the comparison tape (GOOD vs tape containing only GOOD -> R_rel == 0.0)
    assert by_key[("A+ Trend Long", "GOOD")]["R_rel"] == pytest.approx(0.0)
    # Measured Lane Check is graded strictly by returns vs SPY, never by R
    mlc_good = by_key[("Measured Lane Check", "GOOD")]
    assert mlc_good["status"] == "SCORED" and mlc_good["R"] is None and mlc_good["R_rel"] is None
    assert mlc_good["ret_21d_vs_spy_pct"] is not None

    s = a.summarize(rows)
    assert s["A+ Trend Long"]["stop_too_close"] == 1
    assert s["Measured Lane Check"]["stop_too_close"] == 1
    assert "mean_r" not in s["Measured Lane Check"]
    assert s["Measured Lane Check"]["graded_by"] == "ret_21d_vs_spy_pct"


def test_wrong_scorer_version_triggers_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "_tracking_dir", lambda: tmp_path)
    started = []
    monkeypatch.setattr(a.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(target)})())
    monkeypatch.setattr(a, "_running", False)
    monkeypatch.setattr(a, "_last_try", 0.0)
    (tmp_path / "alert_setups.json").write_text(json.dumps({"setups": {}, "as_of": "2026-12-25", "scorer_version": 1}))
    a.summary()
    assert len(started) == 1


def test_load_alerts_long_real_daily_only(tmp_path):
    db = tmp_path / "a.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE alerts (message_id TEXT, symbol TEXT, date TEXT, strategy TEXT, setup TEXT, raw_payload TEXT)")
    long_p, short_p = json.dumps({"side": "LONG"}), json.dumps({"side": "SHORT"})
    c.executemany("INSERT INTO alerts VALUES (?,?,?,?,?,?)", [
        ("m1", "aaa", "2026-10-01", "Daily", "A+ Trend Long", long_p),
        ("synth-1", "BBB", "2026-10-01", "Daily", "A+ Trend Long", long_p),
        ("m2", "CCC", "2026-10-01", "Daily", "A+ Trend Short", short_p),
        ("m3", "DDD", "2026-10-01", "Daily", "Stagnation (Research)", json.dumps({"side": "NEUTRAL"})),
        ("m4", "EEE", "2026-10-01", "Intraday", "A+ Trend Long", long_p),
        ("m5", "FFF", "2026-10-01", "Daily", "Coiled VCP", "bad"),
    ])
    c.commit()
    c.close()
    got = a.load_alerts(db)
    assert got["events"] == {("A+ Trend Long", "AAA"): ["2026-10-01"]}
    assert "BBB" in got["universe"] and "EEE" in got["universe"]


def test_summary_never_blocks_and_serves_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "_tracking_dir", lambda: tmp_path)
    started = []
    monkeypatch.setattr(a.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(target)})())
    monkeypatch.setattr(a, "_running", False)
    monkeypatch.setattr(a, "_last_try", 0.0)
    assert a.summary() == {"computing": True, "error": None} and len(started) == 1
    assert a.summary() == {"computing": True, "error": None} and len(started) == 1
    (tmp_path / "alert_setups.json").write_text(json.dumps({"setups": {}, "scorer_version": a.SCORER_VERSION}))
    assert a.summary() == {"setups": {}, "scorer_version": a.SCORER_VERSION}


def test_refresh_never_clobbers_populated_cache_with_empty_db(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "_tracking_dir", lambda: tmp_path)
    good = {"setups": {"Coiled VCP": {"n": 125}}, "as_of": "2026-11-20", "note": "real"}
    (tmp_path / "alert_setups.json").write_text(json.dumps(good))
    monkeypatch.setattr(a, "build_scoreboard", lambda: {"setups": {}, "as_of": None, "note": "no long email alerts"})
    a._refresh()
    assert json.loads((tmp_path / "alert_setups.json").read_text()) == good


def test_fetch_bars_negative_cache_skips_delisted_symbols(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "_tracking_dir", lambda: tmp_path)
    monkeypatch.setattr("src.tracking.execution_validator._get_last_closed_session_date", lambda: "2026-11-20")
    calls = []
    df = pd.DataFrame({"open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "date": ["2026-11-20"]})
    monkeypatch.setattr(a, "_fetch_bars_http", lambda syms, s, lc: (calls.append(list(syms)) or {"AAA": df}))
    monkeypatch.setitem(__import__("sys").modules, "yfinance", None)
    got1 = a.fetch_bars(["AAA", "DELISTED"], "2026-10-01")
    got2 = a.fetch_bars(["AAA", "DELISTED"], "2026-10-01")
    assert list(got1) == ["AAA"] and list(got2) == ["AAA"]
    assert calls == [["AAA", "DELISTED"]], "second call must not re-fetch delisted symbols"


def test_shadow_only_setup_refused_by_research_queue_and_bearish_csp_blocked():
    from src.tracking.alert_db import queue_for_research
    from src.logic.options_menu import promote_primary_option
    assert queue_for_research("AAPL", setup="Research Reversal (Any Stage)") is False
    csp_menu = {"income_or_csp": {"structure": "CASH_SECURED_PUT", "short_strike": 95.0, "max_loss": 9500.0}}
    assert promote_primary_option(csp_menu, side="LONG", spy_above_ema20=False) == {}
    assert promote_primary_option(csp_menu, side="LONG", spy_above_ema20=True)["structure"] == "CASH_SECURED_PUT"


def test_trust_payload_exposes_alert_setups(monkeypatch):
    from src.ui.routes import notifications

    monkeypatch.setattr(notifications, "build_trust_report", lambda rows: {})
    monkeypatch.setattr(notifications, "load_rows", lambda: [])
    monkeypatch.setattr(a, "summary", lambda: {"setups": {"Coiled VCP": {"n": 0}}})
    assert notifications.trust()["alert_setups"] == {"setups": {"Coiled VCP": {"n": 0}}}
