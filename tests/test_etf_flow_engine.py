"""tests/test_etf_flow_engine.py — Unit tests for the Big 4 ETF flow and dealer gamma engine."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.data import etf_flow_engine


@pytest.fixture(autouse=True)
def _no_live_index_network(monkeypatch):
    monkeypatch.setattr("src.logic.index_trade_engine.prefetch_ivr_batch", lambda *a, **k: None)
    monkeypatch.setattr("src.logic.index_trade_engine.get_index_setup", lambda *a, **k: None)
    monkeypatch.setattr("src.data.gex.fetch_gex", lambda *a, **k: {"status": "error"})
    # Engine globals persist across tests within a module: reset last-good stores and
    # poll stamps so a prior test's retained GEX/flow can't leak into the next poll.
    for attr, val in (("_CACHED_MATRIX", None), ("_LAST_FLOW_POLL", 0.0), ("_LAST_GEX_POLL", 0.0),
                      ("_LAST_OPTIONS_POLL", 0.0), ("_LAST_GEX_ATTEMPT", 0.0),
                      ("_LAST_OPTIONS_ATTEMPT", 0.0), ("_GEX_STORE", {}), ("_OPTIONS_FLOW_STORE", {})):
        monkeypatch.setattr(etf_flow_engine, attr, val)


def test_etf_symbols_restricted_to_big4():
    """Verify universe is strictly restricted to the Big 4 ETFs to prevent network I/O bloat."""
    assert etf_flow_engine.ETF_SYMBOLS == ("SPY", "QQQ", "IWM", "SMH")
    assert len(etf_flow_engine.ETF_SYMBOLS) == 4


def test_calculate_flow_metrics():
    """Verify quote location and buy/sell pressure calculations."""
    # Last printed near ask -> Buy pressure
    loc, pressure = etf_flow_engine._calculate_flow_metrics(bid=100.0, ask=100.10, last=100.08)
    assert loc >= 0.70
    assert pressure == "BUY_PRESSURE"

    # Last printed near bid -> Sell pressure
    loc, pressure = etf_flow_engine._calculate_flow_metrics(bid=100.0, ask=100.10, last=100.01)
    assert loc <= 0.30
    assert pressure == "SELL_PRESSURE"

    # Last printed mid-market -> Neutral
    loc, pressure = etf_flow_engine._calculate_flow_metrics(bid=100.0, ask=100.10, last=100.05)
    assert 0.40 <= loc <= 0.60
    assert pressure == "NEUTRAL"

    # Invalid / crossed spread -> Safe fallback
    loc, pressure = etf_flow_engine._calculate_flow_metrics(bid=100.0, ask=99.0, last=100.0)
    assert loc == 0.5
    assert pressure == "NEUTRAL"


def test_classify_master_regime():
    """Verify market regime classification from GEX profiles and intermarket spreads."""
    # 1. Bullish expansion: SPY & QQQ above flip in +GEX, SMH leading
    spy_gex = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 580.0}}
    qqq_gex = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 500.0}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex,
        qqq_gex=qqq_gex,
        semi_lead=+0.50,
        breadth_lead=+0.20,
        spy_spot=590.0,
        qqq_spot=510.0,
    )
    assert regime == "EXPANSION_BULLISH"
    assert "Bullish trend support" in summary

    # 2. Bearish acceleration: SPY below flip in -GEX with an actively red tape
    spy_gex_short = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 595.0}}
    qqq_gex_short = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 515.0}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_short,
        qqq_gex=qqq_gex_short,
        semi_lead=-0.10,
        breadth_lead=-0.30,
        spy_spot=585.0,
        qqq_spot=505.0,
        spy_chg=-1.20,
        qqq_chg=-0.90,
    )
    assert regime == "EXPANSION_BEARISH"
    assert "Downside volatility risk" in summary

    # 2a. Missing tape (chg=None on a quote timeout) is NOT a selloff: no EXPANSION_BEARISH
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_short,
        qqq_gex=qqq_gex_short,
        semi_lead=-0.10,
        breadth_lead=-0.30,
        spy_spot=585.0,
        qqq_spot=505.0,
        spy_chg=None,
        qqq_chg=None,
    )
    assert regime == "DEFENSIVE_PULLBACK"

    # 2b. Bearish acceleration when gamma_flip is None in SHORT_GAMMA (100% negative dealer gamma)
    spy_gex_none_flip = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": None}}
    qqq_gex_none_flip = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": None}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_none_flip,
        qqq_gex=qqq_gex_none_flip,
        semi_lead=+0.10,
        breadth_lead=+0.10,
        spy_spot=745.0,
        qqq_spot=665.0,
        spy_chg=-1.20,
        qqq_chg=-0.90,
    )
    assert regime == "EXPANSION_BEARISH"

    # 2c. Fallback to intraday gamma_flip when swing gamma_flip is None
    spy_gex_fallback = {
        "swing": {"regime": "SHORT_GAMMA", "gamma_flip": None},
        "intraday": {"regime": "SHORT_GAMMA", "gamma_flip": 751.0},
    }
    qqq_gex_fallback = {
        "swing": {"regime": "SHORT_GAMMA", "gamma_flip": None},
        "intraday": {"regime": "SHORT_GAMMA", "gamma_flip": 680.0},
    }
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_fallback,
        qqq_gex=qqq_gex_fallback,
        semi_lead=-0.10,
        breadth_lead=-0.10,
        spy_spot=745.0,
        qqq_spot=665.0,
        spy_chg=-1.20,
        qqq_chg=-0.90,
    )
    assert regime == "EXPANSION_BEARISH"

    # 3. Breadth divergence: Tech flat but SMH lagging hard
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex,
        qqq_gex=qqq_gex,
        semi_lead=-0.85,
        breadth_lead=-0.40,
        spy_spot=580.0,
        qqq_spot=500.0,
    )
    assert regime == "BREADTH_DIVERGENCE"
    assert "breakout failure risk" in summary

    # 4. Missing GEX returns UNKNOWN instead of faking DEFENSIVE_PULLBACK
    regime, _ = etf_flow_engine._classify_master_regime(
        spy_gex=None,
        qqq_gex=None,
        semi_lead=0.0,
        breadth_lead=0.0,
        spy_spot=590.0,
        qqq_spot=510.0,
    )
    assert regime == "UNKNOWN"

    # 5. Put-skewed -GEX with flat/green tape -> DEFENSIVE_PULLBACK (not false EXPANSION_BEARISH)
    regime, _ = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_none_flip,
        qqq_gex=qqq_gex_short,
        semi_lead=+0.82,
        breadth_lead=-0.58,
        spy_spot=729.04,
        qqq_spot=505.0,
        spy_chg=-0.16,
        qqq_chg=+0.35,
    )
    assert regime == "DEFENSIVE_PULLBACK"

    # 6. Put-skewed -GEX with real red tape -> EXPANSION_BEARISH
    regime, _ = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_none_flip,
        qqq_gex=qqq_gex_short,
        semi_lead=-0.40,
        breadth_lead=-0.58,
        spy_spot=729.04,
        qqq_spot=505.0,
        spy_chg=-0.65,
        qqq_chg=-0.80,
    )
    assert regime == "EXPANSION_BEARISH"

    # 7. PINNED_RANGE is reachable when +GEX indices sit inside walls on muted tape
    spy_boxed = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 580.0, "put_wall": 585.0, "call_wall": 595.0}}
    regime, _ = etf_flow_engine._classify_master_regime(
        spy_gex=spy_boxed,
        qqq_gex=qqq_gex,
        semi_lead=+0.10,
        breadth_lead=+0.05,
        spy_spot=590.0,
        qqq_spot=510.0,
        spy_chg=+0.12,
        qqq_chg=+0.18,
    )
    assert regime == "PINNED_RANGE"


def test_split_index_gamma_is_not_market_wide_downside_expansion():
    """Regression for SPX/SPY short-gamma vs NDX/QQQ long-gamma divergence: a split book is mixed, not broad downside expansion."""
    spy_short = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 736.31}}
    qqq_long = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 665.72}}
    reg, txt = etf_flow_engine._classify_master_regime(
        spy_gex=spy_short,
        qqq_gex=qqq_long,
        semi_lead=1.45,
        breadth_lead=-0.20,
        spy_spot=735.66,
        qqq_spot=669.08,
        spy_chg=-0.40,
        qqq_chg=+0.80,
    )
    assert reg == "MIXED_GAMMA" and "SPY SHORT_GAMMA vs QQQ LONG_GAMMA" in txt

    etf_records = {
        "SPY": {
            "spot": 735.66,
            "intraday_gex": {"regime": "SHORT_GAMMA", "gamma_flip": 736.31},
            "index_setup": {"intraday_plan": {"state": "ARMED"}},
        },
        "QQQ": {
            "spot": 669.08,
            "intraday_gex": {"regime": "LONG_GAMMA", "gamma_flip": 665.72},
            "index_setup": {"intraday_plan": {"state": "ARMED"}},
        },
    }
    code, txt = etf_flow_engine._classify_intraday_regime(etf_records, spy_chg=-0.40, qqq_chg=+0.80)
    assert code == "MIXED_GAMMA" and "SPY SHORT_GAMMA vs QQQ LONG_GAMMA" in txt


def test_intraday_or_event_confirms_or_vetoes_downside_expansion():
    base = {
        "SPY": {"spot": 720.0, "intraday_gex": {"regime": "SHORT_GAMMA", "gamma_flip": 730.0},
                "index_setup": {"or_event": {"state": "FAILED_BREAKDOWN"}, "intraday_plan": {"state": "WAIT"}}},
        "QQQ": {"spot": 645.0, "intraday_gex": {"regime": "SHORT_GAMMA", "gamma_flip": 660.0},
                "index_setup": {"or_event": {"state": "NO_BREAK"}, "intraday_plan": {"state": "ARMED"}}},
    }
    code, txt = etf_flow_engine._classify_intraday_regime(base, spy_chg=-1.0, qqq_chg=-1.0)
    assert code == "DEFENSIVE_PULLBACK" and "not confirmed" in txt

    # Even a close-based breakdown is not volatility expansion when the break bar is weak.
    base["SPY"]["index_setup"]["or_event"] = {"state": "BREAKDOWN_OPEN", "break_vol_rvol": 0.52}
    code, txt = etf_flow_engine._classify_intraday_regime(base, spy_chg=-1.0, qqq_chg=-1.0)
    assert code == "DEFENSIVE_PULLBACK" and "not confirmed" in txt

    base["SPY"]["index_setup"]["or_event"]["break_vol_rvol"] = 1.8
    code, txt = etf_flow_engine._classify_intraday_regime(base, spy_chg=-1.0, qqq_chg=-1.0)
    assert code == "EXPANSION_BEARISH" and "bearish momentum" in txt


def test_two_speed_cache_invalidation():
    """Verify flow updates every 60s while GEX reuses cached data up to 180s."""
    mock_quotes_1 = {
        s: {"spot": 100.0, "bid": 99.9, "ask": 100.1, "spread": 0.2, "change_pct_1d": 1.0, "volume": 1000,
            "flow_pressure": "NEUTRAL", "quote_location": 0.5, "source": "TEST"}
        for s in etf_flow_engine.ETF_SYMBOLS
    }
    mock_gex_1 = {
        s: {"status": "ok", "swing": {"regime": "LONG_GAMMA", "net_gex_usd_per_1pct": 1000, "gamma_flip": 95.0, "call_wall": 105.0, "put_wall": 95.0}}
        for s in etf_flow_engine.ETF_SYMBOLS
    }

    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=mock_quotes_1) as mock_q, \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value=mock_gex_1) as mock_g, \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_market_open_now", return_value=True), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None):

        # First poll -> Both called
        mat1 = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
        assert mock_q.call_count == 1
        assert mock_g.call_count == 1
        assert mat1["master_regime"] == "EXPANSION_BULLISH"

        # Advance clock by 70s (flow expired, GEX fresh)
        with patch("time.time", return_value=etf_flow_engine._LAST_FLOW_POLL + 70):
            mat2 = etf_flow_engine.get_etf_matrix()
            # Quote fetcher called again, GEX NOT called again
            assert mock_q.call_count == 2
            assert mock_g.call_count == 1

        # Advance clock past 200s (both expired)
        with patch("time.time", return_value=etf_flow_engine._LAST_FLOW_POLL + 200):
            mat3 = etf_flow_engine.get_etf_matrix()
            assert mock_q.call_count == 3
            assert mock_g.call_count == 2


def test_regime_summary_formatting():
    """Verify executive summary formatting produces clean markdown for LLMs."""
    mock_matrix = {
        "master_regime": "EXPANSION_BULLISH",
        "master_summary": "Bullish trend support.",
        "semi_lead_spread": +0.35,
        "breadth_lead_spread": -0.10,
        "etfs": {
            "SPY": {"spot": 595.0, "change_pct_1d": +0.80, "flow_pressure": "BUY_PRESSURE",
                    "gex": {"regime": "LONG_GAMMA", "gamma_flip": 585.0, "call_wall": 600.0, "put_wall": 580.0}},
            "QQQ": {"spot": 515.0, "change_pct_1d": +1.10, "flow_pressure": "BUY_PRESSURE",
                    "gex": {"regime": "LONG_GAMMA", "gamma_flip": 505.0, "call_wall": 520.0, "put_wall": 500.0}},
            "IWM": {"spot": 222.0, "change_pct_1d": +0.70, "flow_pressure": "NEUTRAL",
                    "gex": {"regime": "LONG_GAMMA", "gamma_flip": 218.0, "call_wall": 225.0, "put_wall": 215.0}},
            "SMH": {"spot": 252.0, "change_pct_1d": +1.45, "flow_pressure": "BUY_PRESSURE",
                    "gex": {"regime": "LONG_GAMMA", "gamma_flip": 245.0, "call_wall": 260.0, "put_wall": 240.0}},
        },
    }

    summary = etf_flow_engine.get_etf_regime_summary(mock_matrix)
    assert "MACRO ETF REGIME & DEALER GAMMA FLOW" in summary
    assert "Master Regime: EXPANSION_BULLISH" in summary
    assert "Unmeasured" in summary
    assert "Prohibited:" not in summary
    assert "SPY: $595.00 (+0.80%) [BUY_PRESSURE]" in summary
    assert "SMH: $252.00 (+1.45%) [BUY_PRESSURE]" in summary
    assert "Call Wall: $600.0" in summary


def test_regime_summary_includes_index_structure():
    """Index trade structure (VWAP/OR/PD/gate/plans + verdicts) renders into the LLM summary."""
    mock_matrix = {
        "master_regime": "EXPANSION_BULLISH", "master_summary": "t",
        "semi_lead_spread": 0.0, "breadth_lead_spread": 0.0,
        "etfs": {
            "SPY": {"spot": 100.0, "change_pct_1d": 1.0,
                    "gex": {"regime": "LONG_GAMMA", "gamma_flip": 95.0},
                    "index_setup": {
                        "vwap": 99.5, "or_low": 98.0, "or_high": 100.2,
                        "pdl": 97.5, "pdh": 100.8, "rvol": 1.4,
                        "em": {"priced": True, "dollar": 1.2},
                        "timing_gate": {"label": "Morning window", "allowed": True},
                        "intraday_plan": {"state": "TRIGGERED", "side": "LONG", "entry": 100.4,
                                          "stop": 99.4, "target_1": 102.0, "rr": 1.6,
                                          "verdict": "UNMEASURED", "why": "OR LONG break"},
                        "swing_plan": {"state": "FLAT", "verdict": "UNMEASURED",
                                       "why": "No index swing signal"}}},
            "QQQ": {}, "IWM": {}, "SMH": {},
        },
    }
    summary = etf_flow_engine.get_etf_regime_summary(mock_matrix)
    assert "Index Struct: VWAP $99.50 | OR $98.00-$100.20 | PD $97.50/$100.80" in summary
    assert "EM ±$1.20" in summary
    assert "Intraday (0-2DTE): TRIGGERED LONG E $100.40 S $99.40 T1 $102.00 R:R 1.6 [UNMEASURED]" in summary
    assert "Swing (14-45DTE): FLAT [UNMEASURED] No index swing signal" in summary


def test_poll_cycle_serves_last_good_when_providers_down(monkeypatch):
    """A provider outage must not blank the desk: keep the last good matrix and retry."""
    live = {s: {"spot": 715.0, "bid": 714.9, "ask": 715.1, "spread": 0.2, "change_pct_1d": -2.0,
                "volume": 1000, "flow_pressure": "NEUTRAL", "quote_location": 0.5, "source": "SCHWAB"}
            for s in etf_flow_engine.ETF_SYMBOLS}
    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=live), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value={}), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):
        etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
        good = etf_flow_engine._CACHED_MATRIX
        assert good["etfs"]["SPY"]["spot"] == 715.0

        dead = {s: {"spot": 0.0, "source": "UNAVAILABLE"} for s in etf_flow_engine.ETF_SYMBOLS}
        with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=dead):
            mat = etf_flow_engine.poll_cycle(force_flow=True)
        assert mat is good and mat["etfs"]["SPY"]["spot"] == 715.0


def test_force_refresh_preserves_gex_and_options_on_provider_timeout():
    """?force=true bypasses freshness TTL but must never wipe last-good GEX/options
    snapshots to UNKNOWN/null on a transient Schwab timeout."""
    live = {s: {"spot": 700.0, "bid": 699.9, "ask": 700.1, "spread": 0.2, "change_pct_1d": 1.0,
                "volume": 1000, "flow_pressure": "NEUTRAL", "quote_location": 0.5, "source": "SCHWAB"}
            for s in etf_flow_engine.ETF_SYMBOLS}
    gex = {s: {"status": "ok", "swing": {"regime": "LONG_GAMMA", "gamma_flip": 690.0,
                                        "call_wall": 720.0, "put_wall": 680.0}}
           for s in etf_flow_engine.ETF_SYMBOLS}
    opt = {s: {"sentiment": "Bearish", "put_to_call": 1.2, "call_pct": 45, "put_pct": 55,
               "call_premium": 1.0e6, "put_premium": 1.2e6}
           for s in etf_flow_engine.ETF_SYMBOLS}
    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=live), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value=gex), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value=opt), \
         patch.object(etf_flow_engine, "_market_open_now", return_value=True), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):
        etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
        assert etf_flow_engine._CACHED_MATRIX["etfs"]["SPY"]["options_flow"]["sentiment"] == "Bearish"

        with patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value={}), \
             patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}):
            mat = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)

        e = mat["etfs"]["SPY"]
        assert e["gex"]["regime"] == "LONG_GAMMA" and e["gex"]["call_wall"] == 720.0
        assert e["options_flow"]["sentiment"] == "Bearish" and e["options_flow"]["stale"] is True


def test_matrix_falls_back_to_stale_disk_cache(monkeypatch):
    """Cold start during a provider outage must serve the last good matrix, flagged stale."""
    dead = {"etfs": {s: {"spot": 0.0} for s in etf_flow_engine.ETF_SYMBOLS}}
    stale = {"etfs": {s: {"spot": 700.0} for s in etf_flow_engine.ETF_SYMBOLS}}
    monkeypatch.setattr(etf_flow_engine, "get_etf_matrix", lambda force_refresh=False: dead)
    monkeypatch.setattr(etf_flow_engine, "_load_disk_cache", lambda max_age=None: dict(stale))
    out = etf_flow_engine.get_etf_matrix_with_fallback()
    assert out["stale"] is True and out["etfs"]["SPY"]["spot"] == 700.0


def test_ai_summary_none_resilience():
    """Verify AI summary generator handles None values, missing keys, and 0-division safely."""
    flow_with_nones = {
        "underlying_price": 750.0,
        "put_to_call": None,
        "total_call_premium": None,
        "total_put_premium": None,
        "total_call_volume": None,
        "total_put_volume": None,
        "anomalies": [
            {"strike": None, "premium": None, "vol_to_oi": None, "side": None},
            {"strike": 750.0, "premium": 25000000.0, "c_p": "Put", "vol_to_oi": 12.0, "side": "Ask"},
        ]
    }
    summary = etf_flow_engine.generate_options_flow_ai_summary("SPY", flow_with_nones)
    assert summary["status"] == "ok"
    assert len(summary["bullets"]) == 4
    assert any("Largest Session-Notional Contracts" == b["title"] for b in summary["bullets"])
    assert all(b["tag"] != "ACTIONABLE PLAYBOOK" for b in summary["bullets"])
    assert any("cumulative session notional" in b["text"] for b in summary["bullets"])
    assert summary["zero_dte_setup"]["conviction"] <= 4
    assert summary["zero_dte_setup"]["measured"] is False


def test_flow_0dte_logs_actionable_card(monkeypatch):
    """An actionable 0DTE card must be forward-logged for later 5m scoring."""
    import src.data.gex as gex_mod
    import src.tracking.forward_log as fl

    monkeypatch.setattr(gex_mod, "fetch_gex", lambda *a, **k: {
        "status": "ok",
        "intraday": {"regime": "LONG_GAMMA", "gamma_flip": 730.23,
                     "call_wall": 737.0, "put_wall": 728.0},
        "swing": {},
    })
    calls = []
    monkeypatch.setattr(fl, "record_forward_observation", lambda rule, ticker, data: calls.append((rule, ticker, data)))

    summary = etf_flow_engine.generate_options_flow_ai_summary("SPY", {
        "underlying_price": 734.89,
        "put_to_call": 0.72,
        "total_call_premium": 90_000_000,
        "total_put_premium": 30_000_000,
        "total_call_volume": 500_000,
        "total_put_volume": 360_000,
        "anomalies": [{
            "c_p": "Call", "strike": 733.0, "price": 4.20, "premium": 98_900_000,
            "dte": 0, "vol_to_oi": 104.9, "open_interest": 2240,
            "side": "Ask", "bid": 4.15, "ask": 4.25,
        }],
    })

    assert summary["zero_dte_setup"]["verdict"] == "TAKE_CALLS"
    assert calls and calls[0][0] == "OPTIONS_FLOW_0DTE" and calls[0][1] == "SPY"
    data = calls[0][2]
    assert data["side"] == "CALL"
    assert data["entry_px"] > 0 and data["stop_px"] > 0 and data["target_px"] > 0
    assert data["date"] and data["time_et"]


def test_flow_0dte_does_not_log_stand_aside(monkeypatch):
    import src.data.gex as gex_mod
    import src.tracking.forward_log as fl

    monkeypatch.setattr(gex_mod, "fetch_gex", lambda *a, **k: {"status": "error"})
    calls = []
    monkeypatch.setattr(fl, "record_forward_observation", lambda rule, ticker, data: calls.append((rule, ticker, data)))

    summary = etf_flow_engine.generate_options_flow_ai_summary("SPY", {
        "underlying_price": 734.89,
        "put_to_call": 0.84,
        "total_call_premium": 56_000_000,
        "total_put_premium": 44_000_000,
        "total_call_volume": 500_000,
        "total_put_volume": 360_000,
        "anomalies": [],
    })

    assert summary["zero_dte_setup"]["verdict"] == "STAND_ASIDE"
    assert calls == []


def test_options_flow_copy_is_descriptive_not_a_trade(monkeypatch):
    """The flow page must never present an unmeasured flow read as a trade ticket."""
    import src.data.gex as gex_mod

    monkeypatch.setattr(gex_mod, "fetch_gex", lambda *a, **k: {
        "status": "ok",
        "intraday": {"regime": "LONG_GAMMA", "gamma_flip": 730.23,
                     "call_wall": 737.0, "put_wall": 728.0},
        "swing": {},
    })

    summary = etf_flow_engine.generate_options_flow_ai_summary("SPY", {
        "underlying_price": 734.89,
        "put_to_call": 0.72,
        "total_call_premium": 90_000_000,
        "total_put_premium": 30_000_000,
        "total_call_volume": 500_000,
        "total_put_volume": 360_000,
        "anomalies": [{
            "c_p": "Call", "strike": 733.0, "price": 4.20, "premium": 98_900_000,
            "dte": 0, "vol_to_oi": 104.9, "open_interest": 2240,
            "side": "Ask", "bid": 4.15, "ask": 4.25,
        }],
    })

    z = summary["zero_dte_setup"]
    assert z["measured"] is False
    assert "cumulative session notional" in z["why"]
    assert "printed on" not in z["why"]
    assert "not a trade signal" in z["why"]
    assert "Call Wall reference" in z["target1"]
    assert "not a trade stop" in z["kill_it_if"]
    assert all(b["tag"] != "ACTIONABLE PLAYBOOK" for b in summary["bullets"])
    assert all("smart money heavily concentrated" not in b["text"].lower() for b in summary["bullets"])
    assert all("institutional" not in b["title"].lower() for b in summary["bullets"])


def test_classify_master_regime_no_cross_contamination():
    """Verify Index A above flip in -GEX + Index B below flip in +GEX does NOT falsely trigger EXPANSION_BEARISH."""
    spy_short_above = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 740.0}}
    qqq_long_below = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 680.0}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_short_above,
        qqq_gex=qqq_long_below,
        semi_lead=0.0,
        breadth_lead=0.0,
        spy_spot=750.0,   # SPY above flip (750 >= 740)
        qqq_spot=670.0,   # QQQ below flip (670 < 680) in +GEX
    )
    # Must NOT evaluate to EXPANSION_BEARISH (since SPY is above its -GEX flip and QQQ is in +GEX)
    assert regime != "EXPANSION_BEARISH"
    assert regime == "MIXED_GAMMA"


def test_poll_cycle_with_none_change_pct():
    """Verify poll_cycle gracefully handles None in change_pct_1d without raising TypeError."""
    mock_quotes = {
        "SPY": {"spot": 745.0, "change_pct_1d": None, "bid": 744.9, "ask": 745.1, "spread": 0.2, "volume": 1000},
        "QQQ": {"spot": 670.0, "change_pct_1d": None, "bid": 669.9, "ask": 670.1, "spread": 0.2, "volume": 1000},
        "IWM": {"spot": 275.0, "change_pct_1d": -0.5, "bid": 274.9, "ask": 275.1, "spread": 0.2, "volume": 1000},
        "SMH": {"spot": 480.0, "change_pct_1d": -2.0, "bid": 479.9, "ask": 480.1, "spread": 0.2, "volume": 1000},
    }
    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=mock_quotes), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value={}), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}):
        mat = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
        assert mat is not None
        assert mat["master_regime"] == "UNKNOWN"
        # Missing QQQ change_pct_1d must NOT fabricate a -2.0% semi_lead_spread against 0.0%
        assert mat["semi_lead_spread"] == 0.0


def test_breadth_divergence_when_breadth_lead_lags():
    """Verify breadth_lead < -0.80 correctly triggers BREADTH_DIVERGENCE even when semi_lead is neutral."""
    spy_gex = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 580.0}}
    qqq_gex = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 500.0}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex,
        qqq_gex=qqq_gex,
        semi_lead=0.0,
        breadth_lead=-1.20,  # Small caps crashing -1.2% vs SPY
        spy_spot=590.0,
        qqq_spot=510.0,
    )
    assert regime == "BREADTH_DIVERGENCE"
    assert "breakout failure risk" in summary


def test_disk_cache_cross_process_synchronization(tmp_path, monkeypatch):
    """Verify get_etf_matrix loads fresh cache from disk and preserves file mtime for TTL."""
    import os
    import time as _time

    cache_file = tmp_path / "etf_flow_matrix.json"
    monkeypatch.setattr(etf_flow_engine, "DISK_CACHE_PATH", cache_file)

    sample_matrix = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "master_regime": "ACCELERATION_BULLISH",
        "master_summary": "High momentum",
        "semi_lead_spread": 0.5,
        "breadth_lead_spread": 0.2,
        "etfs": {"SPY": {"spot": 750.0}},
    }
    etf_flow_engine._save_disk_cache(sample_matrix)
    past_mtime = _time.time() - 8.0
    os.utime(cache_file, (past_mtime, past_mtime))

    etf_flow_engine._CACHED_MATRIX = None
    etf_flow_engine._LAST_FLOW_POLL = 0.0

    with patch.object(etf_flow_engine, "poll_cycle") as mock_poll:
        mat = etf_flow_engine.get_etf_matrix()
        assert mat["master_regime"] == "ACCELERATION_BULLISH"
        assert mat["etfs"]["SPY"]["spot"] == 750.0
        assert abs(etf_flow_engine._LAST_FLOW_POLL - past_mtime) < 1.0
        assert mock_poll.call_count == 0


def test_master_regime_descriptive_guidance():
    """Verify Master Regime config is explicitly descriptive/unmeasured and omits Mean-Reversion Longs prohibition."""
    cfg_bear = etf_flow_engine.get_regime_config("EXPANSION_BEARISH")
    assert cfg_bear["display_name"] == "Downside Volatility Expansion"
    assert cfg_bear["descriptive_only"] is True
    assert cfg_bear["condor_verdict"] == "UNFAVORABLE"
    assert "UNMEASURED" in cfg_bear["condor_badge"]
    assert "Mean-Reversion Longs" not in cfg_bear["prohibited_strategies"]
    assert cfg_bear["volatility_score"] >= 80

    cfg_pinned = etf_flow_engine.get_regime_config("PINNED_RANGE")
    assert cfg_pinned["display_name"] == "Range-Bound / Mean-Reverting"
    assert cfg_pinned["condor_verdict"] == "FAVORED"
    assert any("Iron Condor" in s for s in cfg_pinned["favored_strategies"])
    assert cfg_pinned["volatility_score"] <= 25

    cfg_unk = etf_flow_engine.get_regime_config("SOME_NEW_REGIME")
    assert cfg_unk["condor_verdict"] == "NEUTRAL"
    assert cfg_unk["display_name"] == "Some New Regime"


def test_sequencing_no_scope_chimera_or_tape_cross_contamination():
    """Verify swing SHORT_GAMMA (flip=None) never splices intraday LONG_GAMMA flip, and tape selling binds per-index."""
    # 1. Chimera guard: swing SHORT_GAMMA (flip=None) + intraday LONG_GAMMA (flip=725 < spot=729)
    # must NOT splice flip=725 onto SHORT_GAMMA and invent ACCELERATION_BULLISH.
    chimera_spy = {
        "swing": {"regime": "SHORT_GAMMA", "gamma_flip": None},
        "intraday": {"regime": "LONG_GAMMA", "gamma_flip": 725.0},
    }
    regime, flip, _, _, _ = etf_flow_engine._resolve_gex_profile(chimera_spy)
    assert regime == "SHORT_GAMMA" and flip is None

    # 2. Per-index tape binding: SPY in +GEX above flip dipping -0.35% while QQQ in -GEX below flip rallies +0.80%
    # must NOT cross-contaminate into EXPANSION_BEARISH.
    spy_pos = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 700.0}}
    qqq_neg = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 680.0}}
    reg, _ = etf_flow_engine._classify_master_regime(
        spy_gex=spy_pos, qqq_gex=qqq_neg,
        semi_lead=+0.40, breadth_lead=+0.10,
        spy_spot=729.0, qqq_spot=665.0,
        spy_chg=-0.35, qqq_chg=+0.80,
    )
    assert reg == "MIXED_GAMMA"

    # 3. Missing change_pct_1d (None) must NOT masquerade as 0.0% muted tape and trigger PINNED_RANGE
    reg_none_chg, _ = etf_flow_engine._classify_master_regime(
        spy_gex=spy_pos, qqq_gex=spy_pos,
        semi_lead=+0.10, breadth_lead=+0.10,
        spy_spot=729.0, qqq_spot=729.0,
        spy_chg=None, qqq_chg=None,
    )
    assert reg_none_chg == "EXPANSION_BULLISH"


def test_force_refresh_forwards_force_gex_and_preserves_transient_blip():
    """Verify get_etf_matrix(force_refresh=True) forces GEX refresh, while background blips preserve recent GEX."""
    good_quotes = {
        s: {"spot": 100.0, "bid": 99.9, "ask": 100.1, "spread": 0.2, "change_pct_1d": 1.0, "volume": 1000,
            "flow_pressure": "NEUTRAL", "quote_location": 0.5, "source": "TEST"}
        for s in etf_flow_engine.ETF_SYMBOLS
    }
    good_gex = {
        s: {"status": "ok", "swing": {"regime": "LONG_GAMMA", "net_gex_usd_per_1pct": 1000, "gamma_flip": 95.0, "call_wall": 105.0, "put_wall": 90.0}}
        for s in etf_flow_engine.ETF_SYMBOLS
    }
    partial_blip_gex = {"SPY": None, "QQQ": good_gex["QQQ"], "IWM": good_gex["IWM"], "SMH": good_gex["SMH"]}

    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=good_quotes), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", side_effect=[good_gex, partial_blip_gex, good_gex]) as mock_g, \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):

        etf_flow_engine.get_etf_matrix(force_refresh=True)
        assert mock_g.call_args_list[-1] == ((True,),)

        # Background refresh after GEX TTL: SPY transiently returns None, retains recent SPY GEX
        with patch("time.time", return_value=etf_flow_engine._LAST_GEX_POLL + 185):
            mat = etf_flow_engine.get_etf_matrix(force_refresh=False)
            assert mat["etfs"]["SPY"]["gex"]["regime"] == "LONG_GAMMA"


def test_intraday_0dte_regime_and_balanced_flow_condor_ticket(monkeypatch):
    """0DTE +GEX pinned box surfaces PINNED_RANGE + TAKE_CONDOR even when 45DTE swing OI is put-skewed -GEX."""
    etf_records = {
        "SPY": {
            "spot": 721.9,
            "gex": {"regime": "SHORT_GAMMA", "gamma_flip": 737.95, "put_wall": 700.0, "call_wall": 750.0},
            "intraday_gex": {"regime": "LONG_GAMMA", "gamma_flip": 703.35, "put_wall": 716.0, "call_wall": 725.0},
            "index_setup": {
                "intraday_plan": {"state": "ARMED", "gex_bias": "PINNED", "em_used_pct": 21.0},
                "condor_plan": {
                    "state": "TRIGGERED", "horizon": "0DTE", "verdict": "UNMEASURED",
                    "why": "0DTE +GEX inside OR",
                    "option": {
                        "priced": True, "structure": "IRON_CONDOR", "legs_label": "708/713P · 725/730C",
                        "mid_credit": 1.35, "take_profit_debit": 0.68,
                        "put_short_strike": 713.0, "call_short_strike": 725.0,
                        "lower_breakeven": 711.65, "upper_breakeven": 726.35,
                        "max_profit": 135.0, "max_loss": 365.0,
                    },
                },
                "active_trades": [{"symbol": "SPY", "state": "TRIGGERED", "side": "CONDOR", "structure": "IRON_CONDOR"}],
            },
        },
        "QQQ": {"spot": 650.15, "intraday_gex": {"regime": "LONG_GAMMA", "put_wall": 648.0, "call_wall": 660.0}},
    }
    code, txt = etf_flow_engine._classify_intraday_regime(etf_records, spy_chg=+4.96, qqq_chg=+7.20)
    assert code == "PINNED_RANGE" and "0DTE Iron Condors aligned" in txt

    trades = etf_flow_engine._aggregate_active_trades(etf_records)
    assert len(trades) == 1 and trades[0]["structure"] == "IRON_CONDOR"

    monkeypatch.setattr(etf_flow_engine, "_CACHED_MATRIX", {"etfs": etf_records})
    z = etf_flow_engine.extract_0dte_action_setup(
        sym="SPY", spot=721.9, anomalies=[], regime="LONG_GAMMA",
        flip=703.35, cw=725.0, pw=716.0, pc=1.0, put_pct=50,
    )
    assert z["verdict"] == "TAKE_CONDOR"
    assert "708/713P · 725/730C" in z["play"] and "$1.35 net credit" in z["entry"]


def test_strict_intraday_gex_and_unavailable_quote_change():
    """Weekly-only ETFs without 0-1DTE options must not clone 45DTE swing GEX into intraday_gex,
    and UNAVAILABLE quotes must emit change_pct_1d=None rather than +0.00%."""
    swing_only = {"intraday": None, "swing": {"regime": "LONG_GAMMA", "gamma_flip": 460.0,
                                              "call_gex_wall": 490.0, "put_gex_wall": 400.0}}
    assert etf_flow_engine._resolve_gex_profile(swing_only, prefer_intraday=True, strict_scope=True) == (
        "UNKNOWN", None, None, None, 0
    )
    dead_quotes = {
        "SPY": {"spot": 0.0, "change_pct_1d": 0.0, "source": "UNAVAILABLE"},
        "QQQ": {"spot": 650.0, "change_pct_1d": 1.2, "source": "SCHWAB"},
        "IWM": {"spot": 265.0, "change_pct_1d": 0.5, "source": "SCHWAB"},
        "SMH": {"spot": 460.0, "change_pct_1d": 2.1, "source": "SCHWAB"},
    }
    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=dead_quotes), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value={"SMH": swing_only, "SPY": swing_only}), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):
        mat = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
    assert mat["etfs"]["SPY"]["change_pct_1d"] is None
    assert mat["etfs"]["SMH"]["gex"]["regime"] == "LONG_GAMMA"
    assert mat["etfs"]["SMH"]["intraday_gex"]["regime"] == "UNKNOWN"






def _flow_anoms():
    return [
        {"c_p": "Put", "strike": 709.0, "price": 9.48, "premium": 124_600_000.0,
         "dte": 0, "vol_to_oi": 23.0, "side": "Ask"},
        {"c_p": "Put", "strike": 700.0, "price": 2.54, "premium": 146_500_000.0,
         "dte": 0, "vol_to_oi": 8.8, "side": "Ask", "bid": 2.52, "ask": 2.56},
    ]


def test_zero_dte_deep_itm_is_not_a_trade():
    from src.data.etf_flow_engine import extract_0dte_action_setup

    out = extract_0dte_action_setup("SPY", 699.0, [_flow_anoms()[0]], "SHORT_GAMMA", 741.4, 760.0, 700.0, 2.25, 69)
    assert out["verdict"] == "STAND_ASIDE"
    assert out["reason_code"] == "NO_ATM_CONTRACT"
    assert out["strike"] != 709.0


def test_zero_dte_stale_mid_is_rejected():
    from src.data.etf_flow_engine import extract_0dte_action_setup

    bad = [{"c_p": "Put", "strike": 700.0, "price": 0.50, "premium": 100_000_000.0,
            "dte": 0, "vol_to_oi": 5.0, "side": "Ask"}]
    out = extract_0dte_action_setup("SPY", 699.0, bad, "SHORT_GAMMA", 741.4, 760.0, 680.0, 2.25, 69)
    assert out["verdict"] == "STAND_ASIDE" and "STALE_MID" in out["reason_code"]


def test_zero_dte_reports_actual_premium_not_fake_rr():
    from src.data.etf_flow_engine import extract_0dte_action_setup

    out = extract_0dte_action_setup("SPY", 699.0, _flow_anoms(), "SHORT_GAMMA", 741.4, 760.0, 680.0, 2.25, 69)
    assert out["verdict"] == "TAKE_PUTS" and out["measured"] is False
    assert out["strike"] == 700.0 and out["contract_price"] == 2.54
    assert out["premium_at_risk_usd"] == 254.0
    assert out["intrinsic_at_target"] == 20.0
    assert "not an intraday R:R" in out["payoff_note"]


def test_zero_dte_unpriced_contract_is_not_a_ticket():
    from src.data.etf_flow_engine import extract_0dte_action_setup

    bad = [{"c_p": "Put", "strike": 700.0, "price": 0.0, "premium": 100_000_000.0,
            "dte": 0, "vol_to_oi": 5.0, "side": "Ask"}]
    out = extract_0dte_action_setup("SPY", 699.0, bad, "SHORT_GAMMA", 741.4, 760.0, 680.0, 2.25, 69)
    assert out["verdict"] == "STAND_ASIDE" and out["reason_code"] == "NO_PRICE"


def test_options_flow_no_internal_contradictions():
    """Regression for /options-flow/SPY screenshot: P/C 0.84 (56% Calls / 44% Puts) must not be simultaneously
    labeled BEARISH, Balanced, and CALL FLOW BIAS, and KILL IT IF on a CALL must never sit above spot."""
    # 1. P/C 0.84, 56% Calls / 44% Puts -> Balanced everywhere
    assert etf_flow_engine._classify_flow_bias(0.84, 44) == (False, False)
    z_bal = etf_flow_engine.extract_0dte_action_setup(
        "SPY", 722.41, [{"c_p": "Call", "strike": 723.0, "price": 4.20, "premium": 26_900_000.0,
                         "dte": 0, "vol_to_oi": 57.5, "side": "Ask", "bid": 4.15, "ask": 4.25}],
        "SHORT_GAMMA", 737.3, 750.0, 700.0, 0.84, 44,
    )
    assert z_bal["verdict"] != "TAKE_CALLS"  # balanced 0.84 / 56% calls must not flip to directional call bias

    # 2. Genuine bullish flow (P/C 0.72, 64% Calls) when flip (737.3) > spot (722.41):
    # KILL IT IF must match stop_px ($719.52 < spot), NEVER "closes back below 737.3" above spot!
    z_call = etf_flow_engine.extract_0dte_action_setup(
        "SPY", 722.41, [{"c_p": "Call", "strike": 723.0, "price": 4.20, "premium": 26_900_000.0,
                         "dte": 0, "vol_to_oi": 57.5, "side": "Ask", "bid": 4.15, "ask": 4.25}],
        "SHORT_GAMMA", 737.3, 750.0, 700.0, 0.72, 36,
    )
    assert z_call["verdict"] == "TAKE_CALLS"
    assert "737.3" not in z_call["kill_it_if"]
    assert "719.52" in z_call["kill_it_if"]

    # 3. Null walls must NOT fake PINNED_RANGE, and QQQ -GEX crash must preempt SPY +GEX box
    no_walls = {"SPY": {"spot": 722.0, "intraday_gex": {"regime": "LONG_GAMMA", "put_wall": None, "call_wall": None}},
                "QQQ": {"spot": 650.0, "intraday_gex": {"regime": "LONG_GAMMA", "put_wall": None, "call_wall": None}}}
    assert etf_flow_engine._classify_intraday_regime(no_walls)[0] == "EXPANSION_BULLISH"

    crash_qqq = {
        "SPY": {"spot": 722.0, "intraday_gex": {"regime": "LONG_GAMMA", "put_wall": 716.0, "call_wall": 725.0}},
        "QQQ": {"spot": 640.0, "intraday_gex": {"regime": "SHORT_GAMMA", "gamma_flip": 650.0},
                "index_setup": {"intraday_plan": {"state": "TRIGGERED", "side": "SHORT"}}},
    }
    assert etf_flow_engine._classify_intraday_regime(crash_qqq, spy_chg=-0.1, qqq_chg=-1.2)[0] == "EXPANSION_BEARISH"

    # 4. Balanced flow after 15:00 ET cutoff must return BLOCKED, not STAND ASIDE (BALANCED)
    etf_flow_engine._CACHED_MATRIX = {
        "etfs": {"SPY": {"index_setup": {"timing_gate": {"allowed": False, "code": "CUTOFF", "label": ">= 15:00 ET entry cutoff"}}}}
    }
    z_closed = etf_flow_engine.extract_0dte_action_setup("SPY", 722.41, [], "LONG_GAMMA", 703.0, 725.0, 716.0, 0.84, 44)
    assert "BLOCKED" in z_closed["verdict_label"]


def test_cash_index_gex_sidecar_in_matrix():
    """SPX/NDX ride the GEX poll as a sidecar: index_gex records in the matrix (both scopes),
    never ETF membership, and stale retention when a later poll fails to refresh them."""
    live = {s: {"spot": 700.0, "bid": 699.9, "ask": 700.1, "spread": 0.2, "change_pct_1d": 1.0,
                "volume": 1000, "flow_pressure": "NEUTRAL", "quote_location": 0.5, "source": "SCHWAB"}
            for s in etf_flow_engine.ETF_SYMBOLS}
    live["SPX"] = {"spot": 6865.5, "change_pct_1d": 0.82, "source": "SCHWAB"}
    live["NDX"] = {"spot": 25280.0, "change_pct_1d": 1.15, "source": "TASTYTRADE"}
    gex = {s: {"status": "ok", "spot": 700.0,
               "swing": {"regime": "LONG_GAMMA", "gamma_flip": 690.0, "call_wall": 720.0, "put_wall": 680.0}}
           for s in etf_flow_engine.ETF_SYMBOLS}
    gex["SPX"] = {"status": "ok", "spot": 6850.0,
                  "swing": {"regime": "LONG_GAMMA", "gamma_flip": 6800.0, "call_wall": 6900.0, "put_wall": 6700.0},
                  "intraday": {"regime": "SHORT_GAMMA", "gamma_flip": 6840.0, "call_wall": 6875.0, "put_wall": 6825.0}}
    gex["NDX"] = {"status": "ok", "spot": 25200.0,
                  "swing": {"regime": "SHORT_GAMMA", "gamma_flip": 25000.0, "call_wall": 25500.0, "put_wall": 24800.0}}
    with patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=live), \
         patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value=gex), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_market_open_now", return_value=True), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):
        mat = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)

    assert "SPX" not in mat["etfs"] and "NDX" not in mat["etfs"]
    spx = mat["index_gex"]["SPX"]
    # Live 15s quote spot/change overrides the 120s option-chain spot
    assert spx["spot"] == 6865.5 and spx["change_pct_1d"] == 0.82 and spx["source"] == "SCHWAB"
    assert spx["gex"]["regime"] == "LONG_GAMMA" and spx["gex"]["gamma_flip"] == 6800.0
    assert spx["gex"]["call_wall"] == 6900.0 and spx["gex"]["put_wall"] == 6700.0
    assert spx["intraday_gex"]["regime"] == "SHORT_GAMMA" and spx["intraday_gex"]["gamma_flip"] == 6840.0
    assert mat["index_gex"]["NDX"]["gex"]["regime"] == "SHORT_GAMMA" and mat["index_gex"]["NDX"]["source"] == "TASTYTRADE"

    summary = etf_flow_engine.get_etf_regime_summary(mat)
    assert "SPX (cash index)" in summary and "6840.00" in summary

    # Later poll drops SPX/NDX entirely (chain timeout): last-good carries them, flagged stale.
    with patch.object(etf_flow_engine, "fetch_etf_gex_batch", return_value={}), \
         patch.object(etf_flow_engine, "fetch_etf_quotes", return_value=live), \
         patch.object(etf_flow_engine, "fetch_etf_options_flow", return_value={}), \
         patch.object(etf_flow_engine, "_market_open_now", return_value=True), \
         patch.object(etf_flow_engine, "_load_disk_cache", return_value=None), \
         patch.object(etf_flow_engine, "_save_disk_cache"):
        mat2 = etf_flow_engine.poll_cycle(force_flow=True, force_gex=True)
    assert mat2["index_gex"]["SPX"]["gex"]["gamma_flip"] == 6800.0
    assert mat2["index_gex"]["SPX"]["gex_stale"] is True

    # Triggered SPX trade appears on the top active_trades board via _aggregate_active_trades
    agg = etf_flow_engine._aggregate_active_trades(
        {"SPY": {"index_setup": {"active_trades": [{"symbol": "SPY", "state": "ARMED", "side": "LONG"}]}}},
        index_gex={"SPX": {"index_setup": {"active_trades": [{"symbol": "SPX", "state": "TRIGGERED", "side": "CONDOR"}]}}},
    )
    assert [t["symbol"] for t in agg] == ["SPX", "SPY"]


def test_low_confidence_gamma_sign_never_drives_regime():
    low = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 740.0, "confidence": "LOW", "confidence_reasons": ["residual"]}}
    ok = {"swing": {"regime": "LONG_GAMMA", "gamma_flip": 660.0, "confidence": "OK"}}
    assert etf_flow_engine._resolve_gex_profile(low)[0] == "LOW_CONFIDENCE"
    reg, _ = etf_flow_engine._classify_master_regime(low, ok, 0.0, 0.0, 735.0, 670.0, spy_chg=-0.5, qqq_chg=-0.5)
    assert reg not in ("EXPANSION_BEARISH", "MIXED_GAMMA")
    recs = {"SPY": {"spot": 735.0, "intraday_gex": {"regime": "LOW_CONFIDENCE"}},
            "QQQ": {"spot": 670.0, "intraday_gex": {"regime": "LOW_CONFIDENCE"}}}
    assert etf_flow_engine._classify_intraday_regime(recs, -0.5, -0.5)[0] == "UNKNOWN"


def test_em_used_pct_text_dropped_from_summary_and_desk():
    from pathlib import Path

    mat = {
        "master_regime": "UNKNOWN",
        "regime_summary": "test",
        "etfs": {
            "SPY": {
                "spot": 700.0,
                "index_setup": {
                    "em": {"priced": True, "dollar": 8.50},
                    "intraday_plan": {"em_used_pct": 222.0, "state": "WAIT"},
                    "swing_plan": {"state": "FLAT"},
                    "timing_gate": {"label": "MIDDAY"},
                },
            }
        },
        "index_gex": {
            "SPX": {
                "spot": 7400.0,
                "gex": {"regime": "LONG_GAMMA", "gamma_flip": 7350.0, "call_wall": 7450.0, "put_wall": 7300.0},
                "index_setup": {
                    "em": {"priced": True, "dollar": 20.0},
                    "intraday_plan": {"em_used_pct": 222.0, "state": "WAIT"},
                    "timing_gate": {"label": "MIDDAY"},
                },
            }
        },
    }
    txt = etf_flow_engine.get_etf_regime_summary(mat)
    assert "EM ±$8.50" in txt and "EM ±$20.00" in txt
    assert "% used)" not in txt

    desk_js = Path("web/static/js/desk.js").read_text(encoding="utf-8")
    assert "(used ${Math.round(Number(ip.em_used_pct))}%" not in desk_js
    assert "(used ${emUsed})" not in desk_js
    assert "structBits.push(`EM ±$${Number(idx.em.dollar).toFixed(2)}`);" in desk_js
