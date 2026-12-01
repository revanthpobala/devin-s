"""CLOUD deep-research tier: every LLM call must resolve to the external provider."""

import pytest

from src.clients import llm_client
from src.logic.deep_research.pass2 import _detect_provider

_REMOTE_KEY_ENVS = (
    "META_AI_API_KEY",
    "OPENROUTER_KEY",
    "OPENROUTER_API_KEY",
    "CHAT_OPEN_ROUTER_API_KEY",
    "CHAT_OPENROUTER_API_KEY",
)


@pytest.fixture
def cloud_env(monkeypatch):
    monkeypatch.setenv("DEEP_RESEARCH_CLOUD", "1")
    for key in _REMOTE_KEY_ENVS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_cloud_mode_off_by_default(monkeypatch):
    monkeypatch.delenv("DEEP_RESEARCH_CLOUD", raising=False)
    assert llm_client.cloud_mode() is False


def test_cloud_mode_forces_remote_client(cloud_env):
    cloud_env.setenv("OPENROUTER_API_KEY", "test-key")

    assert llm_client.cloud_mode() is True
    _, _, provider = llm_client._build_client_and_model(False)
    assert provider == "openrouter"

    will_use_remote, label = _detect_provider(True)
    assert will_use_remote is True
    assert label.startswith("cloud tier")


def test_cloud_tier_without_key_does_not_fall_back_to_local(cloud_env):
    will_use_remote, label = _detect_provider(True)
    assert will_use_remote is False
    assert "no remote key" in label


def test_debate_cloud_forces_external(monkeypatch, tmp_path):
    from src.logic.deep_research import debate

    calls = []

    def fake_query(**kwargs):
        calls.append(kwargs)
        return "agent case"

    monkeypatch.setattr(debate, "query_local_llm", fake_query)
    monkeypatch.setattr(debate, "_local_server_up", lambda: True)
    monkeypatch.setattr("src.utils.research_wrap_up.is_wrap_up_requested", lambda **kwargs: False)

    result = debate.run_debate("TEST", "2026-01-01", "payload", tmp_path, force_remote=True)

    assert result.bull_case == "agent case"
    assert result.bear_case == "agent case"
    assert calls
    assert all(call["use_openrouter"] is True for call in calls)
