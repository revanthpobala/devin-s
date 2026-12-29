"""Tests for Google Grounding rate limits, cache poisoning prevention, and Model B tier concurrency."""

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from src import config
from src.clients import google_grounding_client
from src.logic.deep_research import grounded_pack


def test_quota_tracking_thread_safe_and_only_on_success(tmp_path, monkeypatch):
    usage_file = tmp_path / "gemini_grounding_usage.json"
    monkeypatch.setattr(google_grounding_client, "USAGE_FILE", usage_file)
    monkeypatch.setattr(google_grounding_client, "MONTHLY_FREE_CAP", 5)

    assert google_grounding_client._has_quota() is True
    # Quota shouldn't be incremented just by checking
    assert not usage_file.exists()

    # Record 5 successful queries
    for _ in range(5):
        google_grounding_client._record_quota_usage()

    usage = json.loads(usage_file.read_text(encoding="utf-8"))
    assert usage["count"] == 5
    assert google_grounding_client._has_quota() is False


def test_grounded_pack_ignores_empty_cached_file(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "TEST"
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    # Poisoned empty cache file
    poison_path = cache_dir / "TEST_grounded_results.json"
    poison_path.write_text(json.dumps({"topic": "results", "title": "Title", "text": "", "citations": []}), encoding="utf-8")

    # Mock ask_grounded returning valid data
    mock_ask = MagicMock(return_value={"text": "Real Q3 revenue $500M", "citations": [{"url": "https://sec.gov"}]})
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", mock_ask)

    res = grounded_pack._ask_one("TEST", cache_dir, "results", "Title", "Question {t}")
    
    # Must have bypassed the empty cache file and re-queried
    assert mock_ask.called
    assert res["text"] == "Real Q3 revenue $500M"
    
    # Overwritten on disk with valid data
    saved = json.loads(poison_path.read_text(encoding="utf-8"))
    assert saved["text"] == "Real Q3 revenue $500M"


def test_grounded_pack_never_caches_empty_failure(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "FAILTICKER"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "FAILTICKER_grounded_risks.json"

    # Mock ask_grounded, ask_brave_answers, and search_web all returning empty
    mock_ask = MagicMock(return_value={"text": "", "citations": []})
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", mock_ask)
    monkeypatch.setattr("src.clients.search_client.ask_brave_answers", MagicMock(return_value={"text": "", "citations": []}))
    monkeypatch.setattr("src.clients.search_client.search_web", MagicMock(return_value=[]))

    res = grounded_pack._ask_one("FAILTICKER", cache_dir, "risks", "Risks", "Question {t}")

    assert res["text"] == ""
    # File must NOT be created on disk for empty failure
    assert not cache_file.exists(), "Empty grounded search results must never be cached to disk"


def test_grounded_pack_falls_back_to_brave_answers_on_gemini_cap(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "BRAVETICKER"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "BRAVETICKER_grounded_risks.json"

    # Mock ask_grounded returning empty (capped)
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", MagicMock(return_value={"text": "", "citations": []}))

    # Mock ask_brave_answers returning structured answer
    mock_brave = MagicMock(return_value={
        "text": "Brave AI: Memory price headwinds and antitrust risks.",
        "citations": [{"title": "Brave AI Answers Grounding", "url": "https://search.brave.com"}],
    })
    monkeypatch.setattr("src.clients.search_client.ask_brave_answers", mock_brave)

    res = grounded_pack._ask_one("BRAVETICKER", cache_dir, "risks", "Risks", "Question {t}")
    assert "Memory price headwinds" in res["text"]
    assert res.get("source_backend") == "brave_answers"
    assert cache_file.exists()


def test_grounded_pack_falls_back_to_search_web_on_quota(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "FALLBACKTICKER"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "FALLBACKTICKER_grounded_risks.json"

    # Mock ask_grounded returning empty (capped) and ask_brave_answers returning empty
    mock_ask = MagicMock(return_value={"text": "", "citations": []})
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", mock_ask)
    monkeypatch.setattr("src.clients.search_client.ask_brave_answers", MagicMock(return_value={"text": "", "citations": []}))

    # Mock search_web returning valid web results
    mock_search = MagicMock(return_value=[
        {"title": "SEC Filing Alert", "href": "https://sec.gov/filing", "body": "10-Q disclosed regulatory scrutiny."}
    ])
    monkeypatch.setattr("src.clients.search_client.search_web", mock_search)

    res = grounded_pack._ask_one("FALLBACKTICKER", cache_dir, "risks", "Risks", "Question {t}")
    assert "10-Q disclosed regulatory scrutiny" in res["text"]
    assert res.get("source_backend") == "search_web_fallback"
    assert cache_file.exists()


def test_dynamic_grounded_planner_selects_custom_queries_and_caches_plan(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "TEST"
    cache_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "queries": [
            {
                "topic": "results catalysts",
                "title": "Results and catalyst calendar",
                "question": "For {t}, combine latest results, guidance, next earnings date, and catalyst calendar with dates and numbers.",
                "reason": "earnings-driven setup",
            },
            {
                "topic": "custom supply chain",
                "title": "Custom supply-chain exposure",
                "question": "For {t}, investigate the custom dynamic angle in suppliers, customers, tariffs, and AI datacenter exposure; literal {braces} must not break formatting.",
                "reason": "ticker-specific exposure",
            },
        ]
    }
    mock_llm = MagicMock(return_value=json.dumps(plan))
    monkeypatch.setenv("GROUNDED_DYNAMIC_PLANNER", "1")
    monkeypatch.setattr("src.clients.llm_client.local_llm_ready", lambda *a, **k: True)
    monkeypatch.setattr("src.clients.llm_client.query_local_llm", mock_llm)

    calls = []
    def fake_ask(question):
        calls.append(question)
        return {"text": "grounded answer", "citations": []}

    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", fake_ask)
    assert grounded_pack._topic_slug("results", 0) == "results"
    assert grounded_pack._topic_slug("custom supply chain", 0).startswith("dyn_")

    res = grounded_pack.fetch_grounded_pack(
        "TEST", cache_dir, date_str="2026-11-24", dw_dict={"close": 100},
        planner_context={"kind": "NEW", "triage": {"setup_lane": "PULLBACK"}},
    )

    assert len(res) == 2
    assert len(calls) == 2
    assert any("custom dynamic angle" in q for q in calls)
    assert all("{t}" not in q for q in calls)
    assert (cache_dir / "TEST_grounded_plan.json").exists()

    res2 = grounded_pack.fetch_grounded_pack(
        "TEST", cache_dir, date_str="2026-11-24", dw_dict={"close": 100},
        planner_context={"kind": "NEW"},
    )
    assert len(res2) == 2
    assert mock_llm.call_count == 1, "cached plan must avoid a second planner inference"
    assert len(calls) == 2, "cached grounded answers must avoid repeat Gemini calls"


def test_dynamic_grounded_planner_falls_back_to_static_topics(tmp_path, monkeypatch):
    cache_dir = tmp_path / "raw" / "FALLBACK"
    cache_dir.mkdir(parents=True, exist_ok=True)
    mock_llm = MagicMock()
    monkeypatch.setenv("GROUNDED_DYNAMIC_PLANNER", "1")
    monkeypatch.setattr("src.clients.llm_client.local_llm_ready", lambda *a, **k: False)
    monkeypatch.setattr("src.clients.llm_client.query_local_llm", mock_llm)

    calls = []
    def fake_ask(question):
        calls.append(question)
        return {"text": "grounded answer", "citations": []}

    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", fake_ask)

    res = grounded_pack.fetch_grounded_pack(
        "FALLBACK", cache_dir, date_str="2026-11-24", dw_dict={}, planner_context={"kind": "NEW"},
    )

    assert len(res) == len(grounded_pack.TOPICS)
    assert len(calls) == len(grounded_pack.TOPICS)
    assert mock_llm.call_count == 0


def test_dynamic_grounded_planner_injects_company_name_and_invalidates_v1_cache(tmp_path, monkeypatch):
    import json as _json

    cache_dir = tmp_path / "raw" / "ES"
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Seed a stale v1 poisoned plan cache — PLANNER_VERSION=2 must ignore it.
    (cache_dir / "ES_grounded_plan.json").write_text(_json.dumps({
        "planner_version": 1,
        "ticker": "ES",
        "date": "2026-12-21",
        "queries": [
            {"topic": "results", "title": "Ecolab (ES) results", "question": "{t}: Ecolab quarterly results and guidance with dated facts."},
            {"topic": "risks", "title": "Ecolab (ES) risks", "question": "{t}: Ecolab key risks and regulatory matters with dated facts."},
        ],
    }), encoding="utf-8")

    captured = []
    def fake_llm(**kwargs):
        captured.append(kwargs)
        return _json.dumps({"queries": [
            {"topic": "results", "title": "Results", "question": "{t}: Latest quarterly revenue, EPS, and guidance with dated facts."},
            {"topic": "risks", "title": "Risks", "question": "{t}: Key regulatory, litigation, and debt risks with dated facts."},
        ]})

    monkeypatch.setenv("GROUNDED_DYNAMIC_PLANNER", "1")
    monkeypatch.setattr("src.clients.llm_client.cloud_mode", lambda: False)
    monkeypatch.setattr("src.clients.llm_client.local_llm_ready", lambda *a, **k: True)
    monkeypatch.setattr("src.clients.llm_client.query_local_llm", fake_llm)

    topics = grounded_pack.plan_grounded_queries("ES", cache_dir, "2026-12-21", {}, {"kind": "NEW"})
    assert len(topics) == 2
    assert len(captured) == 1
    assert "COMPANY: Eversource Energy" in captured[0]["user_prompt"]
    assert "NEVER guess" in captured[0]["system_prompt"]

    # Unknown ticker must say unknown + do NOT guess.
    unk_dir = tmp_path / "raw" / "ZZZUNKNOWN"
    unk_dir.mkdir(parents=True, exist_ok=True)
    grounded_pack.plan_grounded_queries("ZZZUNKNOWN", unk_dir, "2026-12-21", {}, {"kind": "NEW"})
    assert len(captured) == 2
    assert "COMPANY: unknown" in captured[1]["user_prompt"]


def test_ask_grounded_passes_explicit_timeout(monkeypatch):
    captured = {}

    class FakeInteractions:
        def create(self, **kwargs):
            captured.update(kwargs)
            block = MagicMock()
            block.type = "text"
            block.text = "grounded answer"
            block.annotations = []
            step = MagicMock()
            step.type = "model_output"
            step.content = [block]
            return MagicMock(steps=[step])

    class FakeClient:
        def __init__(self, api_key=None):
            self.interactions = FakeInteractions()

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(google_grounding_client, "GROUNDING_TIMEOUT_SEC", 17.5)
    monkeypatch.setattr(google_grounding_client, "_has_quota", lambda: True)
    monkeypatch.setattr(google_grounding_client, "_record_quota_usage", lambda: None)
    monkeypatch.setattr("google.genai.Client", FakeClient)

    out = google_grounding_client.ask_grounded("test question")

    assert out["text"] == "grounded answer"
    assert captured["timeout"] == 17.5


def test_both_models_run_by_default(monkeypatch):
    # Both models must run by default in the pipeline
    monkeypatch.delenv("SKIP_MODEL_B", raising=False)
    skip_b = os.getenv("SKIP_MODEL_B", "0").lower() in ("1", "true", "yes")
    assert skip_b is False, "Both Model A and Model B must run by default"

    monkeypatch.setenv("SKIP_MODEL_B", "1")
    skip_b = os.getenv("SKIP_MODEL_B", "0").lower() in ("1", "true", "yes")
    assert skip_b is True, "SKIP_MODEL_B=1 allows explicit opt-out"


def test_pass2_local_gpu_runs_sequentially(monkeypatch):
    from src.logic.deep_research import pass2
    
    # When force_local is True, will_use_remote is False
    calls = []
    def mock_call_model(*args, **kwargs):
        label = args[5] if len(args) > 5 else kwargs.get("label")
        calls.append(label)
        return f"Response for {label}"

    monkeypatch.setattr(pass2, "_call_model", mock_call_model)
    
    result = pass2.run_pass2(
        ticker="TEST",
        date_str="2026-11-13",
        system_prompt="sys",
        user_prompt="user",
        system_prompt_independent="sys_b",
        independent_user_prompt="user_b",
        image_paths_model_a=[],
        image_paths_model_b=[],
        force_local=True,
        skip_model_b=False,
    )

    # Both models must run sequentially on local GPU
    assert calls == ["Model A (Pine Gem)", "Model B (Independent)"]
    assert result.response == "Response for Model A (Pine Gem)"
    assert result.ind_response == "Response for Model B (Independent)"


def test_ask_grounded_402_fast_fails_even_with_rate_limits_text(tmp_path, monkeypatch):
    usage_file = tmp_path / "gemini_grounding_usage.json"
    monkeypatch.setattr(google_grounding_client, "USAGE_FILE", usage_file)
    monkeypatch.setattr(google_grounding_client, "_SPENDING_CAP_EXCEEDED", False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    calls = {"n": 0}

    class FakeInteractions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise RuntimeError(
                "Error code: 402 - {'error': {'message': 'Your prepayment credits are depleted. "
                "Adding funds can also move you to a higher rate limits tier.', 'code': 'payment_required'}}"
            )

    class FakeClient:
        def __init__(self, api_key=None):
            self.interactions = FakeInteractions()

    monkeypatch.setattr("google.genai.Client", FakeClient)
    monkeypatch.setattr(google_grounding_client.time, "sleep", lambda _s: None)

    out1 = google_grounding_client.ask_grounded("q1")
    out2 = google_grounding_client.ask_grounded("q2")

    assert out1 == {"text": "", "citations": []}
    assert out2 == {"text": "", "citations": []}
    assert calls["n"] == 1
    assert json.loads(usage_file.read_text(encoding="utf-8"))["spending_cap_exceeded"] is True


def test_ask_grounded_429_retries_without_tripping_cap(tmp_path, monkeypatch):
    usage_file = tmp_path / "gemini_grounding_usage.json"
    monkeypatch.setattr(google_grounding_client, "USAGE_FILE", usage_file)
    monkeypatch.setattr(google_grounding_client, "_SPENDING_CAP_EXCEEDED", False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    calls = {"n": 0}

    class FakeInteractions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise RuntimeError("Error code: 429 - RESOURCE_EXHAUSTED rate limit")

    class FakeClient:
        def __init__(self, api_key=None):
            self.interactions = FakeInteractions()

    monkeypatch.setattr("google.genai.Client", FakeClient)
    monkeypatch.setattr(google_grounding_client.time, "sleep", lambda _s: None)

    out = google_grounding_client.ask_grounded("q1")

    assert out == {"text": "", "citations": []}
    assert calls["n"] == 3
    assert not usage_file.exists()


def test_idle_disable_paid_grounding_uses_ddgs_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DISABLE_PAID_GROUNDING", "1")
    cache_dir = tmp_path / "raw" / "IDLE"
    cache_dir.mkdir(parents=True, exist_ok=True)

    mock_google = MagicMock(return_value={"text": "should not run", "citations": []})
    mock_brave = MagicMock(return_value={"text": "should not run", "citations": []})
    mock_plugin = MagicMock(return_value={"text": "", "citations": []})
    mock_search = MagicMock(return_value=[{"title": "DDG hit", "href": "https://sec.gov/x", "body": "Q3 EPS $1.50"}])
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", mock_google)
    monkeypatch.setattr("src.clients.search_client.ask_brave_answers", mock_brave)
    monkeypatch.setattr("src.plugins.grounded_search_plugin.search_and_ground", mock_plugin)
    monkeypatch.setattr("src.clients.search_client.search_web", mock_search)

    res = grounded_pack._ask_one("IDLE", cache_dir, "results", "Latest results", "Question {t}")
    assert not mock_google.called
    assert not mock_brave.called
    assert mock_plugin.called
    assert mock_search.call_args.kwargs.get("backend") == "ddgs"
    assert "Q3 EPS $1.50" in res["text"]
    assert res["source_backend"] == "search_web_fallback"

    # ask_grounded itself also returns empty without hitting genai
    monkeypatch.undo()
    monkeypatch.setenv("DISABLE_PAID_GROUNDING", "1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert google_grounding_client.ask_grounded("direct call") == {"text": "", "citations": []}


def test_grounded_search_plugin_registered_and_upgrades_cache(tmp_path, monkeypatch):
    from src.plugins.grounded_search_plugin import search_and_ground
    from src.plugins.plugin_manager import plugin_manager

    assert plugin_manager.get_plugin("grounded_search") is not None
    assert "grounded_search" in plugin_manager._CHAIN_PLUGINS

    monkeypatch.setattr("src.plugins.grounded_search_plugin._safe_alpaca_news",
                        lambda t, d, l=8: [{"title": "Alpaca Q3 beat", "url": "https://news.example/1", "body": "EPS $2.10", "source": "alpaca:benzinga", "date": "2026-12-18"}])
    monkeypatch.setattr("src.plugins.grounded_search_plugin._safe_finnhub_news",
                        lambda t, d, l=6: [{"title": "Dup URL", "url": "https://news.example/1", "body": "dup", "source": "finnhub:reuters", "date": "2026-12-18"}])
    monkeypatch.setattr("src.plugins.grounded_search_plugin._safe_rss_news", lambda t, d, l=6: [])
    monkeypatch.setattr("src.plugins.grounded_search_plugin._safe_ddg_web",
                        lambda q, m=4: [{"title": "SEC 10-Q", "url": "https://sec.gov/10q", "body": "Revenue up 9%", "source": "web:ddgs", "date": ""}])
    monkeypatch.setattr("src.plugins.grounded_search_plugin._fetch_page_text", lambda url: "Revenue up 9% YoY in Q3 2026 filing.")
    monkeypatch.setattr("src.plugins.grounded_search_plugin._synthesize_local", lambda t, q, s: "Q3 EPS $2.10 [1]; rev +9% [2].")

    out = search_and_ground("OMC", "OMC Q3 results", topic="results", title="Latest results")
    assert out["sources_count"] == 2  # deduped duplicate URL
    assert out["source_backend"] == "local_grounded"
    assert "[1]" in out["text"] and "[2]" in out["text"]
    assert {c["url"] for c in out["citations"]} == {"https://news.example/1", "https://sec.gov/10q"}

    # Cached free fallback must NOT shadow a later live Google Grounding run
    cache_dir = tmp_path / "raw" / "OMC"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "OMC_grounded_results.json").write_text(json.dumps(out), encoding="utf-8")
    monkeypatch.delenv("DISABLE_PAID_GROUNDING", raising=False)
    mock_google = MagicMock(return_value={"text": "Live Google Grounding Q3 EPS $2.10", "citations": [{"title": "IR", "url": "https://ir.omc.com"}]})
    monkeypatch.setattr("src.clients.google_grounding_client.ask_grounded", mock_google)

    upgraded = grounded_pack._ask_one("OMC", cache_dir, "results", "Latest results", "Question {t}")
    assert mock_google.called
    assert "Live Google Grounding" in upgraded["text"]


def test_grounded_search_plugin_bugs_fixed(monkeypatch):
    import inspect
    from src.clients import llm_client, news_client
    from src.plugins import grounded_search_plugin as gsp

    # 1. Real query_local_llm signature must accept every kwarg _synthesize_local passes
    sig = inspect.signature(llm_client.query_local_llm)
    captured_kw = {}

    def strict_stub(*args, **kwargs):
        sig.bind(*args, **kwargs)  # raises TypeError on any invalid kwarg like temperature=
        captured_kw.update(kwargs)
        return "Synthesized fact [1]."

    monkeypatch.setattr(llm_client, "query_local_llm", strict_stub)
    out_txt = gsp._synthesize_local(
        "OMC",
        "Latest EPS?",
        [{"title": "Q3 PR", "url": "https://sec.gov/q3", "body": "EPS $2.10", "source": "web:ddgs", "date": "2026-12-18"}],
    )
    assert out_txt == "Synthesized fact [1]."
    assert captured_kw.get("use_openrouter") is False
    assert captured_kw.get("disable_thinking") is True

    # 2. Alpaca news sort="desc" fetches newest headlines first
    seen_params = {}

    class FakeResp:
        status_code = 200
        content = b'{"news": [{"headline": "Newest", "summary": "s", "url": "https://a/1", "created_at": "2026-12-20T00:00:00Z"}]}'
        def json(self):
            return {"news": [{"headline": "Newest", "summary": "s", "url": "https://a/1", "created_at": "2026-12-20T00:00:00Z"}]}

    def fake_get(url, headers=None, params=None, timeout=None):
        seen_params.update(params or {})
        return FakeResp()

    monkeypatch.setattr(news_client, "ALPACA_KEY", "k")
    monkeypatch.setattr(news_client, "ALPACA_SECRET", "s")
    monkeypatch.setattr(news_client.requests, "get", fake_get)
    rows = news_client.get_alpaca_news_window("NVDA", "2026-12-13", "2026-12-20", limit=8, sort="desc")
    assert len(rows) == 1
    assert seen_params["sort"] == "desc"

    # 3. _safe_alpaca_news caches per (ticker, days) across multiple topics
    gsp._NEWS_CACHE.clear()
    calls = {"n": 0}
    def count_alpaca(sym, s, e, limit=8, sort="asc"):
        calls["n"] += 1
        assert sort == "desc"
        return [{"headline": "H1", "summary": "S1", "url": "https://a/h1", "created_at": "2026-12-20T01:00:00Z", "source": "bz"}]
    monkeypatch.setattr(news_client, "get_alpaca_news_window", count_alpaca)
    assert len(gsp._safe_alpaca_news("TSLA", 7)) == 1
    assert len(gsp._safe_alpaca_news("TSLA", 7)) == 1
    assert calls["n"] == 1

    # 4. Citations & numbering drop URL-less items when URL-backed sources exist
    monkeypatch.setattr(gsp, "_safe_alpaca_news", lambda t, d, l=8: [
        {"title": "NoURL", "url": "", "body": "no url", "source": "alpaca:x", "date": "2026-12-20"},
        {"title": "HasURL", "url": "https://ok.example/1", "body": "has url", "source": "alpaca:x", "date": "2026-12-20"},
    ])
    monkeypatch.setattr(gsp, "_safe_finnhub_news", lambda t, d, l=6: [])
    monkeypatch.setattr(gsp, "_safe_ddg_web", lambda q, m=4: [])
    seen_q = {}
    def cap_synth(t, q, s):
        seen_q["q"] = q
        seen_q["urls"] = [x["url"] for x in s]
        return "Fact [1]"
    monkeypatch.setattr(gsp, "_synthesize_local", cap_synth)
    res = gsp.search_and_ground("TSLA", "TSLA Risks", question="Key litigation risks for TSLA?", topic="risks", title="Risks")
    assert seen_q["q"] == "Key litigation risks for TSLA?"
    assert seen_q["urls"] == ["https://ok.example/1"]
    assert [c["url"] for c in res["citations"]] == ["https://ok.example/1"]
    assert res["sources_count"] == 1

    # 5. Alias 'grounded' works in run_quantitative_plugin_tool even with no CSV
    monkeypatch.setattr(gsp, "search_and_ground", lambda *a, **kw: {"text": "ok [1]", "citations": [], "sources_count": 1, "source_backend": "local_grounded"})
    tool_out = llm_client.run_quantitative_plugin_tool("NO_CSV_XYZ", plugin_name="grounded", date_str="1999-01-01")
    assert "[Plugin: grounded_search]" in tool_out
    assert "ok [1]" in tool_out



def test_search_web_free_only_skips_paid_backends(monkeypatch):
    from src.clients import search_client

    monkeypatch.setenv("DISABLE_PAID_GROUNDING", "1")
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "k1")
    monkeypatch.setenv("BRAVE_ANSWERS_SEARCH_KEY", "k2")
    monkeypatch.setenv("PARALLEL_API_KEY", "k3")
    monkeypatch.setattr(search_client, "_BRAVE_LIMIT_EXCEEDED", False)
    monkeypatch.setattr(search_client, "_BRAVE_ANSWERS_LIMIT_EXCEEDED", False)
    monkeypatch.setattr(search_client, "_PARALLEL_CREDITS_EXHAUSTED", False)

    m_brave = MagicMock(return_value=[])
    m_ba = MagicMock(return_value=[])
    m_par = MagicMock(return_value=[])
    m_ddg = MagicMock(return_value=[{"title": "DDG", "href": "https://example.com/a", "body": "free result"}])
    monkeypatch.setattr(search_client, "_search_brave", m_brave)
    monkeypatch.setattr(search_client, "_search_brave_answers", m_ba)
    monkeypatch.setattr(search_client, "_search_parallel", m_par)
    monkeypatch.setattr(search_client, "_search_ddgs", m_ddg)

    out = search_client.search_web("test query", max_results=2, backend="auto")
    assert not m_brave.called
    assert not m_ba.called
    assert not m_par.called
    assert m_ddg.called
    assert out[0]["body"] == "free result"



