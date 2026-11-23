"""Ecosystem discovery: grounded citation requirement, lead-lag ranking, sub-industry clustering."""
import pytest

from src.logic import ecosystem_discovery as ed


def test_uncited_and_unknown_tickers_are_dropped(monkeypatch):
    """A ticker only survives if it is in the known universe AND cited by a grounded source."""
    known = {"GLW", "COHR", "VRT", "ZZZZZ"}
    monkeypatch.setattr(ed, "_universe", lambda: ({}, {}, known, {}))
    monkeypatch.setattr(ed, "_cache_get", lambda k: [])
    monkeypatch.setattr(ed, "_cache_put", lambda k, r: None)
    monkeypatch.setattr(ed, "_sec_efts", lambda q, months=18, limit=25, anchor_name="": [
        {"ticker": "GLW", "relation": "SEC_FILING_MENTION", "role_detail": "8-K", "source_type": "SEC_FILING", "source_ref": "u1"},
        {"ticker": "FAKE", "relation": "SEC_FILING_MENTION", "role_detail": "x", "source_type": "SEC_FILING", "source_ref": "u2"},
    ])
    monkeypatch.setattr(ed, "_finnhub_peers", lambda a: [
        {"ticker": "COHR", "relation": "PEER_GROUP", "role_detail": "peer", "source_type": "FINNHUB_PEER", "source_ref": "f"},
    ])
    monkeypatch.setattr(ed, "_web_answer", lambda q: ("We like GLW and VRT and TSLA and AI.", [{"title": "t", "url": "http://x"}], "GOOGLE_GROUNDED"))

    rows = ed.discover_ecosystem("optical fiber", anchor_ticker="NVDA")
    got = {r["ticker"] for r in rows}
    assert "GLW" in got and "COHR" in got and "VRT" in got
    assert "FAKE" not in got and "TSLA" not in got and "AI" not in got


def test_sec_source_outranks_grounded_web(monkeypatch):
    monkeypatch.setattr(ed, "_universe", lambda: ({}, {}, {"GLW"}, {}))
    monkeypatch.setattr(ed, "_cache_get", lambda k: [])
    monkeypatch.setattr(ed, "_cache_put", lambda k, r: None)
    monkeypatch.setattr(ed, "_sec_efts", lambda q, months=18, limit=25, anchor_name="": [
        {"ticker": "GLW", "relation": "SEC_FILING_MENTION", "role_detail": "10-K", "source_type": "SEC_FILING", "source_ref": "sec"},
    ])
    monkeypatch.setattr(ed, "_finnhub_peers", lambda a: [])
    monkeypatch.setattr(ed, "_web_answer", lambda q: ("GLW", [{"url": "http://b"}], "BRAVE_GROUNDED"))
    rows = ed.discover_ecosystem("optical", anchor_ticker="NVDA")
    assert rows and rows[0]["source_type"] == "SEC_FILING"


def test_web_answer_precedence_google_then_parallel_then_ddg_then_brave(monkeypatch):
    """Google Grounded > Parallel > DuckDuckGo > Brave (tertiary)."""
    calls = []
    monkeypatch.setattr(ed, "_google", lambda q: (calls.append("google"), ("", []))[1])
    monkeypatch.setattr(ed, "_parallel", lambda q: (calls.append("parallel"), ("", []))[1])
    monkeypatch.setattr(ed, "_ddg", lambda q: (calls.append("ddg"), ("", []))[1])
    monkeypatch.setattr(ed, "_brave", lambda q: (calls.append("brave"), ("Brave text", [{"url": "u"}]))[1])

    text, cites, src = ed._web_answer("anything")
    assert calls == ["google", "parallel", "ddg", "brave"]
    assert src == "BRAVE_GROUNDED" and text == "Brave text"


def test_web_answer_stops_at_first_non_empty(monkeypatch):
    monkeypatch.setattr(ed, "_google", lambda q: ("", []))
    monkeypatch.setattr(ed, "_parallel", lambda q: ("Parallel hit GLW", [{"url": "p"}]))
    called = []
    monkeypatch.setattr(ed, "_ddg", lambda q: (called.append("ddg"), ("", []))[1])
    monkeypatch.setattr(ed, "_brave", lambda q: (called.append("brave"), ("", []))[1])

    text, cites, src = ed._web_answer("anything")
    assert src == "PARALLEL_GROUNDED" and text == "Parallel hit GLW"
    assert called == []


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


def test_stealth_clusters_falls_back_to_sector_when_sub_industry_is_thin(monkeypatch):
    """TRV=P&C, AIZ=Multi-line, EG=Reinsurance are 3 different sub-industries but one Sector."""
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
        "TRV": "Property & Casualty Insurance", "AIZ": "Multi-line Insurance",
        "EG": "Reinsurance", "TGT": "Consumer Staples Merchandise Retail",
    })
    out = ed.stealth_clusters(min_count=3)
    assert len(out) == 1
    assert out[0]["level"] == "SECTOR" and out[0]["sub_industry"] == "Financials"
    assert sorted(out[0]["tickers"]) == ["AIZ", "EG", "TRV"]


def test_sec_query_uses_company_name_and_short_keywords():
    """SEC phrase search must never receive the raw sentence; it gets "<Company>" "kw1" "kw2"."""
    q = ed._sec_query("optical fiber and liquid cooling suppliers", anchor_name="NVIDIA CORP")
    assert q == '"NVIDIA CORP" "optical" "fiber"'


def test_efts_payload_parses_filing_tickers():
    payload = {"hits": {"hits": [
        {"_source": {"form": "8-K", "file_date": "2026-05-06",
                     "display_names": ["CORNING INC /NY  (GLW)  (CIK 0000024741)"]}},
        {"_source": {"form": "10-K", "file_date": "2026-02-12",
                     "display_names": ["COHERENT CORP.  (COHR)  (CIK 0000820318)"]}},
    ]}}
    rows = ed._parse_efts(payload, role_hint="optical")
    assert [r["ticker"] for r in rows] == ["GLW", "COHR"]
    assert rows[0]["source_type"] == "SEC_FILING" and "8-K" in rows[0]["role_detail"]


def test_query_keywords_drops_filler_words():
    kws = ed._query_keywords("which publicly traded companies supply optical fiber and liquid cooling suppliers", max_kw=2)
    assert kws == ["optical", "fiber"]


def test_prose_acronyms_and_self_node_and_uncited_web_dropped(monkeypatch):
    """Acronyms like IP ('intellectual property') & IT, anchor self-nodes from SEC, and uncited web answers must be dropped."""
    known = {"CRDO", "MRVL", "IP", "IT", "GLW"}
    assert ed._extract_tickers("Credo licenses SerDes IP to IT teams and competes with MRVL.", known, anchor="CRDO") == ["MRVL"]
    assert "IP" in ed._extract_tickers("International Paper (IP) supplies boxes.", known, anchor="CRDO")

    monkeypatch.setattr(ed, "_universe", lambda: ({}, {}, known, {}))
    monkeypatch.setattr(ed, "_cache_get", lambda k: [])
    monkeypatch.setattr(ed, "_cache_put", lambda k, r: None)
    monkeypatch.setattr(ed, "_sec_efts", lambda q, months=18, limit=25, anchor_name="": [
        {"ticker": "CRDO", "relation": "SEC_FILING_MENTION", "role_detail": "self", "source_type": "SEC_FILING", "source_ref": "s"},
    ])
    monkeypatch.setattr(ed, "_finnhub_peers", lambda a: [])
    monkeypatch.setattr(ed, "_web_answer", lambda q: ("Uncited mention of GLW", [], "GOOGLE_GROUNDED"))
    assert ed.discover_ecosystem("serdes", anchor_ticker="CRDO") == []


def test_direction_and_disclosed_dependency_pct_extraction():
    txt = (
        "### Upstream Suppliers\n"
        "* **TSM** is the sole-source wafer foundry supplying 100% of dies.\n"
        "### Downstream Customers\n"
        "* **MSFT** is the largest customer accounting for 42% of FY25 revenue.\n"
        "### Competitors\n"
        "* **MRVL** competes directly in optical DSPs.\n"
    )
    m_sup = ed._infer_direction_and_dep(txt, "TSM", "VALUE_CHAIN_BENEFICIARY")
    m_cust = ed._infer_direction_and_dep(txt, "MSFT", "VALUE_CHAIN_BENEFICIARY")
    m_comp = ed._infer_direction_and_dep(txt, "MRVL", "VALUE_CHAIN_BENEFICIARY")
    assert m_sup["direction"] == "SUPPLIER" and m_sup["dependency_pct"] == 100.0 and m_sup["switching_cost"] == "HIGH"
    assert m_cust["direction"] == "CUSTOMER" and m_cust["dependency_pct"] == 42.0 and m_cust["dependency_tier"] == "CRITICAL"
    assert m_comp["direction"] == "COMPETITOR" and m_comp["dependency_pct"] is None and not m_comp["dependency_disclosed"]


def test_ahp_includes_anti_sycophancy_and_hedge_integrity():
    from src.logic.anti_hallucination import ANTI_HALLUCINATION_DIRECTIVE, ensure_anti_hallucination_directive

    out = ensure_anti_hallucination_directive("Base prompt")
    assert "ANTI-SYCOPHANCY & VETO PERSISTENCE" in out
    assert "MULTI-LEG HEDGE INTEGRITY" in out
    assert ANTI_HALLUCINATION_DIRECTIVE in out


def test_true_market_block_decodes_dw_and_omits_pead_for_portfolio():
    from src.logic.deep_research.context_builder import build_true_market_and_pead_block

    dw = {
        "SPY Above 20 EMA (Swing Gate)": 0,
        "SPY 52w Drawdown Pct": -11.5,
        "SPY Drawdown Tranche (0-3)": 2,
        "SPY RV20 Ann Pct": 26.3,
        "SPY Vol Scale (Core)": 0.50,
        "PEAD Drift Active": 1,
        "PEAD Bars Since Gap": 4,
        "PEAD Reaction Low": 142.50,
    }
    blk_tk = build_true_market_and_pead_block("CRDO", dw, cache_only=True)
    assert "PAUSED" in blk_tk and "Tranche: 2/3" in blk_tk and "ACTIVE (Day 4/21" in blk_tk and "$142.50" in blk_tk

    blk_pf = build_true_market_and_pead_block("", dw, cache_only=True)
    assert "Tranche: 2/3" in blk_pf and "PEAD Earnings-Drift" not in blk_pf


def test_ecosystem_per_ticker_locks_isolate_distinct_tickers():
    from src.ui.routes import research as rr

    with rr._ECO_LOCKS_GUARD:
        l1 = rr._ECO_LOCKS.setdefault("CRDO", __import__("threading").Lock())
        l2 = rr._ECO_LOCKS.setdefault("AMZN", __import__("threading").Lock())
        l1_again = rr._ECO_LOCKS.setdefault("CRDO", __import__("threading").Lock())
    assert l1 is l1_again and l1 is not l2
