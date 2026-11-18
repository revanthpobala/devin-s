"""tests/test_etf_flow_engine.py — Unit tests for the Big 4 ETF flow and dealer gamma engine."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.data import etf_flow_engine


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

    # 2. Bearish acceleration: SPY below flip in -GEX
    spy_gex_short = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 595.0}}
    qqq_gex_short = {"swing": {"regime": "SHORT_GAMMA", "gamma_flip": 515.0}}
    regime, summary = etf_flow_engine._classify_master_regime(
        spy_gex=spy_gex_short,
        qqq_gex=qqq_gex_short,
        semi_lead=-0.10,
        breadth_lead=-0.30,
        spy_spot=585.0,
        qqq_spot=505.0,
    )
    assert regime == "EXPANSION_BEARISH"
    assert "Downside volatility danger" in summary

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


def test_check_etf_alignment():
    """Verify trade setup alignment checks."""
    mock_matrix = {
        "master_regime": "EXPANSION_BULLISH",
        "semi_lead_spread": +0.40,
        "etfs": {
            "SPY": {"spot": 590.0, "gex": {"call_wall": 605.0}},
            "QQQ": {"spot": 510.0, "gex": {}},
            "IWM": {"spot": 220.0, "gex": {}},
            "SMH": {"spot": 250.0, "gex": {}},
        },
    }

    # Standard long under bullish expansion -> ALIGNED
    res = etf_flow_engine.check_etf_alignment("long", sector="Industrial", matrix=mock_matrix)
    assert res["aligned"] is True
    assert res["verdict"] == "ALIGNED"

    # Tech setup with massive semi drag -> HEADWIND_WARNING
    mock_matrix["semi_lead_spread"] = -0.75
    res = etf_flow_engine.check_etf_alignment("long", sector="Technology", matrix=mock_matrix)
    assert res["aligned"] is False
    assert res["verdict"] == "HEADWIND_WARNING"

    # SPY pinned directly at Call Wall -> TRAP_RISK
    mock_matrix["etfs"]["SPY"]["spot"] = 604.80
    mock_matrix["etfs"]["SPY"]["gex"]["call_wall"] = 605.0
    res = etf_flow_engine.check_etf_alignment("long", sector="Health Care", matrix=mock_matrix)
    assert res["aligned"] is False
    assert res["verdict"] == "TRAP_RISK"
    assert "pinned at major Call Wall" in res["reason"]

    # Short setup under bearish expansion -> ALIGNED
    mock_matrix_bear = {
        "master_regime": "EXPANSION_BEARISH",
        "semi_lead_spread": -0.50,
        "etfs": {"SPY": {"spot": 570.0, "gex": {}}},
    }
    res = etf_flow_engine.check_etf_alignment("short", matrix=mock_matrix_bear)
    assert res["aligned"] is True
    assert res["verdict"] == "ALIGNED"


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
    assert "SPY: $595.00 (+0.80%) [BUY_PRESSURE]" in summary
    assert "SMH: $252.00 (+1.45%) [BUY_PRESSURE]" in summary
    assert "Call Wall: $600.0" in summary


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
    assert any("Dominant Whale Clusters" == b["title"] for b in summary["bullets"])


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
    assert regime == "DEFENSIVE_PULLBACK"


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
        assert "master_regime" in mat
        assert mat["semi_lead_spread"] == -2.0  # -2.0 - 0.0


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


def test_check_etf_alignment_breadth_divergence():
    """Verify check_etf_alignment issues HEADWIND_WARNING for longs under BREADTH_DIVERGENCE."""
    mock_matrix = {
        "master_regime": "BREADTH_DIVERGENCE",
        "semi_lead_spread": -0.70,
        "breadth_lead_spread": -0.90,
        "etfs": {
            "SPY": {"spot": 590.0, "gex": {"call_wall": 610.0}},
            "QQQ": {"spot": 510.0, "gex": {}},
            "IWM": {"spot": 220.0, "gex": {}},
            "SMH": {"spot": 250.0, "gex": {}},
        },
    }
    res = etf_flow_engine.check_etf_alignment("long", sector="Financials", matrix=mock_matrix)
    assert res["aligned"] is False
    assert res["verdict"] == "HEADWIND_WARNING"
    assert "Divergent market breadth" in res["reason"]


def test_disk_cache_cross_process_synchronization(tmp_path, monkeypatch):
    """Verify get_etf_matrix loads fresh cache from disk without triggering network calls."""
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
    assert cache_file.exists()

    # Reset in-memory cache to simulate a different OS process
    etf_flow_engine._CACHED_MATRIX = None
    etf_flow_engine._LAST_FLOW_POLL = 0.0

    with patch.object(etf_flow_engine, "poll_cycle") as mock_poll:
        mat = etf_flow_engine.get_etf_matrix()
        assert mat["master_regime"] == "ACCELERATION_BULLISH"
        assert mat["etfs"]["SPY"]["spot"] == 750.0
        # poll_cycle must NOT have been called because fresh disk cache was loaded
        assert mock_poll.call_count == 0


def test_master_regime_options_strategy_guidance():
    """Verify Master Regime config provides explicit strategy warnings for Iron Condors."""
    # 1. Bearish Expansion must flag Iron Condors as LETHAL / Prohibited
    cfg_bear = etf_flow_engine.get_regime_config("EXPANSION_BEARISH")
    assert cfg_bear["display_name"] == "Downside Volatility Expansion"
    assert cfg_bear["condor_verdict"] == "LETHAL"
    assert "PROHIBITED" in cfg_bear["condor_badge"]
    assert "Iron Condors" in cfg_bear["prohibited_strategies"]
    assert "Short Strangles" in cfg_bear["prohibited_strategies"]
    assert "Debit Put Spreads" in cfg_bear["favored_strategies"]
    assert cfg_bear["volatility_score"] >= 80

    # 2. Pinned Range must flag Iron Condors as FAVORED
    cfg_pinned = etf_flow_engine.get_regime_config("PINNED_RANGE")
    assert cfg_pinned["display_name"] == "Range-Bound / Mean-Reverting"
    assert cfg_pinned["condor_verdict"] == "FAVORED"
    assert "PRIME FOR IRON CONDORS" in cfg_pinned["condor_badge"]
    assert any("Iron Condor" in s for s in cfg_pinned["favored_strategies"])
    assert cfg_pinned["volatility_score"] <= 25

    # 3. Fallback for unknown regime must be safe
    cfg_unk = etf_flow_engine.get_regime_config("SOME_NEW_REGIME")
    assert cfg_unk["condor_verdict"] == "NEUTRAL"
    assert cfg_unk["display_name"] == "Some New Regime"



