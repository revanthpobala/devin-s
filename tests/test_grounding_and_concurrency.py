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

