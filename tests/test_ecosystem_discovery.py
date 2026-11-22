"""Ecosystem discovery: grounded citation requirement, lead-lag ranking, sub-industry clustering."""
import pytest

from src.logic import ecosystem_discovery as ed


def test_uncited_and_unknown_tickers_are_dropped(monkeypatch):
    """A ticker only survives if it is in the known universe AND cited by a grounded source."""
    known = {"GLW", "COHR", "VRT", "ZZZZZ"}
    monkeypatch.setattr(ed, "_universe", lambda: ({}, {}, known, {}))
    monkeypatch.setattr(ed, "_cache_get", lambda k: [])
    monkeypatch.setattr(ed, "_cache_put", lambda k, r: None)
    monkeypatch.setattr(ed, "_sec_efts", lambda q, months=18: [
        {"ticker": "GLW", "relation": "SEC_FILING_MENTION", "role_detail": "8-K", "source_type": "SEC_FILING", "source_ref": "u1"},
        {"ticker": "FAKE", "relation": "SEC_FILING_MENTION", "role_detail": "x", "source_type": "SEC_FILING", "source_ref": "u2"},
    ])
    monkeypatch.setattr(ed, "_finnhub_peers", lambda a: [
        {"ticker": "COHR", "relation": "PEER_GROUP", "role_detail": "peer", "source_type": "FINNHUB_PEER", "source_ref": "f"},
    ])
    monkeypatch.setattr(ed, "_brave", lambda q: ("We like GLW and VRT and TSLA and AI.", [{"title": "t", "url": "http://x"}]))
    monkeypatch.setattr(ed, "_google", lambda q: ("", []))

    rows = ed.discover_ecosystem("optical fiber", anchor_ticker="NVDA")
    got = {r["ticker"] for r in rows}
    assert "GLW" in got and "COHR" in got and "VRT" in got
    assert "FAKE" not in got and "TSLA" not in got and "AI" not in got


def test_sec_source_outranks_grounded_web(monkeypatch):
    monkeypatch.setattr(ed, "_universe", lambda: ({}, {}, {"GLW"}, {}))
    monkeypatch.setattr(ed, "_cache_get", lambda k: [])
    monkeypatch.setattr(ed, "_cache_put", lambda k, r: None)
    monkeypatch.setattr(ed, "_sec_efts", lambda q, months=18: [
        {"ticker": "GLW", "relation": "SEC_FILING_MENTION", "role_detail": "10-K", "source_type": "SEC_FILING", "source_ref": "sec"},
    ])
    monkeypatch.setattr(ed, "_finnhub_peers", lambda a: [])
    monkeypatch.setattr(ed, "_brave", lambda q: ("GLW", [{"url": "http://b"}]))
    monkeypatch.setattr(ed, "_google", lambda q: ("", []))
    rows = ed.discover_ecosystem("optical", anchor_ticker="NVDA")
    assert rows and rows[0]["source_type"] == "SEC_FILING"


def test_lead_lag_ranks_unmoved_stage2_coil_first(monkeypatch):
    n = 300
    bars = {
        "COIL": {"date": [f"d{i}" for i in range(n)], "close": [100.0 * (1.0008 ** i) for i in range(n)]},
        "EXTD": {"date": [f"d{i}" for i in range(n)], "close": [100.0 * (1.025 ** i) for i in range(n)]},
    }
    monkeypatch.setattr(ed, "_universe", lambda: (bars, {}, {"COIL", "EXTD"}, {}))
    monkeypatch.setattr(ed, "_gics_sub_industry_map", lambda force=False: {"COIL": "Comms", "EXTD": "Comms"})
    monkeypatch.setattr("src.screener.rs_core_engine._latest_dr_verdicts", lambda max_age_days=45: {})

    rows = ed.score_ecosystem_candidates(["COIL", "EXTD"])
    assert [r["ticker"] for r in rows][0] == "COIL"
    assert any(r["setup_tag"] == "EXTENDED" for r in rows)


def test_stealth_clusters_needs_three_in_same_bucket(monkeypatch):
    port = {
        "available": True,
        "leaders": [
            {"ticker": "TRV", "sector": "Financials", "ret_12_1m_pct": 40.0},
            {"ticker": "AIZ", "sector": "Financials", "ret_12_1m_pct": 28.0},
            {"ticker": "EG", "sector": "Financials", "ret_12_1m_pct": 33.0},
            {"ticker": "TGT", "sector": "Consumer Staples", "ret_12_1m_pct": 88.0},
        ],
        "drawdown_sale_leaders": [],
    }
    monkeypatch.setattr("src.screener.rs_core_engine.compute_rs_core_portfolio", lambda force=False: port)
    monkeypatch.setattr(ed, "_gics_sub_industry_map", lambda force=False: {
        "TRV": "Property & Casualty Insurance", "AIZ": "Property & Casualty Insurance",
        "EG": "Property & Casualty Insurance", "TGT": "Consumer Staples Merchandise Retail",
    })
    out = ed.stealth_clusters(min_count=3)
    assert len(out) == 1 and out[0]["sub_industry"] == "Property & Casualty Insurance"
    assert sorted(out[0]["tickers"]) == ["AIZ", "EG", "TRV"]
