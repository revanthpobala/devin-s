from datetime import datetime
from zoneinfo import ZoneInfo

from src.data import gex

import pytest

NOW = datetime(2026, 10, 26, 11, 0, tzinfo=ZoneInfo("America/New_York"))


def _c(side, strike, oi, dte=1, iv=0.30):
    return {"side": side, "strike": strike, "oi": oi, "iv": iv, "dte": dte}


def test_signs_calls_positive_puts_negative():
    calls = gex.compute_gex([_c("C", 100, 1000)], 100.0, 45, NOW)
    puts = gex.compute_gex([_c("P", 100, 1000)], 100.0, 45, NOW)
    assert calls["net_gex_usd_per_1pct"] > 0 and calls["regime"] == "LONG_GAMMA"
    assert puts["net_gex_usd_per_1pct"] < 0 and puts["regime"] == "SHORT_GAMMA"
    assert calls["net_gex_usd_per_1pct"] == -puts["net_gex_usd_per_1pct"]


def test_known_gamma_value():
    # ATM, iv 0.2, 30d: gamma = phi(d1)/(S*iv*sqrt(T))
    g = gex._bs_gamma(100.0, 100.0, 0.2, 30 / 365)
    assert abs(g - 0.0693) < 0.001


def test_walls_and_flip_between_put_and_call_clusters():
    cs = [_c("P", 95, 20000, 5), _c("C", 105, 20000, 5), _c("C", 100, 3000, 5), _c("P", 100, 3000, 5)]
    r = gex.compute_gex(cs, 100.0, 45, NOW)
    assert r["call_gex_wall"] == 105 and r["put_gex_wall"] == 95


def test_walls_do_not_collide_on_atm_straddle_or_put_skew():
    # Huge balanced ATM straddle at 730 must NOT hijack both call_wall and put_wall
    cs_straddle = [
        _c("P", 720, 15000, 5),
        _c("C", 730, 40000, 5),
        _c("P", 730, 40000, 5),
        _c("C", 740, 15000, 5),
    ]
    r1 = gex.compute_gex(cs_straddle, 729.0, 45, NOW)
    assert r1["put_gex_wall"] == 720
    assert r1["call_gex_wall"] == 740

    # 100% put-skewed ETF book (P > C on every strike): walls stay distinct and ordered
    cs_skew = [
        _c("P", 725, 30000, 5), _c("C", 725, 5000, 5),
        _c("P", 730, 35000, 5), _c("C", 730, 20000, 5),
        _c("P", 735, 25000, 5), _c("C", 735, 18000, 5),
    ]
    r2 = gex.compute_gex(cs_skew, 729.04, 45, NOW)
    assert r2["put_gex_wall"] == 725
    assert r2["call_gex_wall"] == 730
    assert r2["put_gex_wall"] < r2["call_gex_wall"]

    # Put-heavy strike above spot must NEVER become put_gex_wall > call_gex_wall (MCK/SPY regression)
    cs_inverted = [
        _c("C", 1050, 20000, 5), _c("P", 1050, 5000, 5),
        _c("P", 1080, 30000, 5), _c("C", 1080, 2000, 5),
        _c("C", 1100, 15000, 5),
    ]
    r3 = gex.compute_gex(cs_inverted, 1062.89, 45, NOW)
    assert r3["put_gex_wall"] == 1050 and r3["put_gex_wall"] <= 1062.89
    assert r3["call_gex_wall"] == 1100 and r3["call_gex_wall"] >= 1062.89


def test_flip_found_when_sign_changes():
    cs = [_c("P", 100, 30000, 5), _c("C", 110, 30000, 5)]
    r = gex.compute_gex(cs, 100.0, 45, NOW)
    assert r["gamma_flip"] is not None
    assert 90 <= r["gamma_flip"] <= 110


def test_dte_window_filters_and_empty():
    cs = [_c("C", 100, 1000, 10)]
    assert gex.compute_gex(cs, 100.0, 1, NOW) is None
    assert gex.compute_gex(cs, 100.0, 45, NOW) is not None
    assert gex.compute_gex([_c("C", 100, 0)], 100.0, 45, NOW) is None


def test_zero_dte_uses_time_left():
    assert gex._t_years(0, NOW) < gex._t_years(1, NOW)


def test_expired_zero_dte_excluded_after_1615_et():
    after_close = datetime(2026, 10, 26, 16, 30, tzinfo=ZoneInfo("America/New_York"))
    assert gex.compute_gex([_c("P", 100, 50000, 0)], 100.0, 45, after_close) is None
    r = gex.compute_gex([_c("P", 100, 50000, 0), _c("C", 100, 5000, 5)], 100.0, 45, after_close)
    assert r["regime"] == "LONG_GAMMA" and r["contracts"] == 1


def test_summary_and_block(monkeypatch):
    res = gex.build_gex([_c("C", 105, 5000, 0), _c("P", 95, 5000, 0)], 100.0, "test", NOW)
    assert res["descriptive_only"] and res["intraday"]
    assert "net" in gex.gex_summary_line(res)
    monkeypatch.setattr(gex, "fetch_gex", lambda t: res)
    block = gex.format_gex_block("XYZ")
    assert "descriptive only" in block and "Unmeasured" in block
    assert gex.gex_summary_line({"status": "error"}) == "unavailable"


def test_ledger_written_once_per_bucket(tmp_path, monkeypatch):
    monkeypatch.delenv("GEX_NO_LEDGER", raising=False)
    monkeypatch.setattr(gex, "_LEDGER_PATH", str(tmp_path / "l.jsonl"))
    monkeypatch.setattr(gex, "_LEDGER_SEEN", set())
    res = gex.build_gex([_c("C", 105, 5000, 0), _c("P", 95, 5000, 0)], 100.0, "test", NOW)
    gex._record_ledger("XYZ", res)
    gex._record_ledger("XYZ", res)
    assert len((tmp_path / "l.jsonl").read_text().splitlines()) == 1


def test_am_settled_0dte_excluded_after_0930_et():
    am_dead = {**_c("P", 7400, 50000, 0), "am_settled": True}
    pm_live = {**_c("C", 7400, 5000, 0), "am_settled": False}
    pre_open = datetime(2026, 10, 16, 9, 15, tzinfo=ZoneInfo("America/New_York"))
    rth = datetime(2026, 10, 16, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    assert gex.compute_gex([am_dead, pm_live], 7400.0, 1, pre_open)["contracts"] == 2
    r_rth = gex.compute_gex([am_dead, pm_live], 7400.0, 1, rth)
    assert r_rth["contracts"] == 1 and r_rth["regime"] == "LONG_GAMMA"


def test_fetch_gex_prefers_tastytrade_before_yfinance(monkeypatch):
    monkeypatch.setenv("GEX_NO_LEDGER", "1")
    monkeypatch.setattr(gex, "_CACHE", {})
    monkeypatch.setattr(gex, "_schwab_contracts", lambda *a, **k: None)
    monkeypatch.setattr(gex, "_tastytrade_contracts", lambda s: ([_c("C", 7400, 2000, 1)], 7400.0))
    monkeypatch.setattr(gex, "_yfinance_contracts", lambda s: (_ for _ in ()).throw(AssertionError("yfinance should not run")))
    res = gex.fetch_gex("SPX", force_refresh=True)
    assert res["status"] == "ok" and res["source"] == "tastytrade"


def test_flip_never_extrapolates_past_fetched_strikes():
    from src.data.gex import _find_flip
    cs = [{"side": "C", "strike": 100.0, "oi": 1000, "iv": 0.2, "dte": 5},
          {"side": "P", "strike": 99.0, "oi": 5000, "iv": 0.2, "dte": 5}]
    f = _find_flip(cs, 100.0, None)
    assert f is None or 99.0 <= f <= 100.0


def test_compute_gex_flags_low_confidence():
    from src.data.gex import compute_gex
    thin = [{"side": "C", "strike": 100.0, "oi": 50, "iv": 0.2, "dte": 5},
            {"side": "P", "strike": 95.0, "oi": 10, "iv": 0.2, "dte": 5}]
    g = compute_gex(thin, 100.0, 45)
    assert g["confidence"] == "LOW" and any("thin" in r for r in g["confidence_reasons"])
    offset = [{"side": s, "strike": 100.0, "oi": 50_000, "iv": 0.2, "dte": 5} for s in "CP"]
    g2 = compute_gex(offset, 100.0, 45)
    assert g2["confidence"] == "LOW" and any("residual" in r for r in g2["confidence_reasons"])
    solid = offset[:1] + [{"side": "P", "strike": 90.0, "oi": 5_000, "iv": 0.2, "dte": 5}]
    assert compute_gex(solid, 100.0, 45)["confidence"] == "OK"
