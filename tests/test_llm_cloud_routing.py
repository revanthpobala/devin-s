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


def test_openrouter_disable_thinking_and_length_reasoning_recovery(cloud_env):
    from types import SimpleNamespace

    cloud_env.setenv("OPENROUTER_API_KEY", "test-key")
    cloud_env.setenv("CHAT_MODEL", "z-ai/glm-5.3-flash:floor")

    seen_kwargs = []

    def fake_create(client, provider, **kw):
        seen_kwargs.append(dict(kw))
        if len(seen_kwargs) == 1:
            # First turn: model exhausts max_tokens inside reasoning, emitting empty content.
            msg = SimpleNamespace(content="", tool_calls=None, reasoning="Let me think... ```python\n# df preloaded\n```")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="length")])
        if len(seen_kwargs) == 2:
            # Second turn: recovers with part 1 of report but still truncates on length.
            msg = SimpleNamespace(content="# MRVL | FINAL REPORT\nPart 1.", tool_calls=None, reasoning=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="length")])
        msg = SimpleNamespace(content="Part 2.", tool_calls=None, reasoning=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    cloud_env.setattr(llm_client, "_create_completion", fake_create)
    out = llm_client.query_local_llm(
        system_prompt="sys",
        user_prompt="usr",
        use_openrouter=True,
        disable_thinking=True,
        max_tokens=8192,
    )

    assert out == "# MRVL | FINAL REPORT\nPart 1.\nPart 2."
    assert len(seen_kwargs) == 3
    assert seen_kwargs[0]["extra_body"]["reasoning"] == {"enabled": False}
    assert seen_kwargs[1]["max_tokens"] == 16384


def test_pass2_remote_sets_low_reasoning_and_provider_label_uses_chat_model(cloud_env):
    from src.logic.deep_research import pass2

    cloud_env.setenv("OPENROUTER_API_KEY", "test-key")
    cloud_env.setenv("CHAT_MODEL", "z-ai/glm-5.3-flash:floor")

    will_use_remote, label = _detect_provider(True)
    assert will_use_remote is True
    assert "z-ai/glm-5.3-flash:floor" in label

    captured = {}

    def fake_query(**kw):
        captured.update(kw)
        return "# MRVL | REPORT\n" + ("body " * 100)

    cloud_env.setattr(pass2, "query_local_llm", fake_query)
    res = pass2._call_model("sys", "usr", [], "2026-12-01", True, "Model A", "MRVL")
    assert res.startswith("# MRVL")
    assert captured["use_openrouter"] is True
    assert captured["reasoning_effort"] == "low"


def test_output_writer_rejects_code_comment_scratchpad(tmp_path):
    from src.logic.deep_research.output_writer import save_model_b_report

    scratchpad = (
        "Let me compute indicators first.\n```python\n# df preloaded\nc = df['close']\n```\n"
        + ("thinking out loud without any real heading. " * 20)
    )
    out = save_model_b_report("MRVL", "2026-12-01", scratchpad, tmp_path, tmp_path)
    assert out == ""
    assert not (tmp_path / "MRVL_independent.md").exists()


def test_report_api_never_mirrors_independent_thesis_into_summary(tmp_path, monkeypatch):
    from src import config
    from src.ui.routes import research as research_routes

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    research_routes._REPORT_BUNDLE_CACHE.pop("2026-12-01_MRVL", None)
    raw_dir = tmp_path / "data" / "raw" / "2026-12-01" / "MRVL"
    rep_dir = tmp_path / "reports" / "2026-12-01"
    raw_dir.mkdir(parents=True)
    rep_dir.mkdir(parents=True)
    (raw_dir / "MRVL_independent_thesis.md").write_text("# MRVL | INDEPENDENT\nBody text.", encoding="utf-8")
    (rep_dir / "MRVL_independent.md").write_text("# MRVL | INDEPENDENT\nBody text.", encoding="utf-8")

    body = research_routes.get_report_bundle("2026-12-01", "MRVL")
    assert body["summary_md"] is None
    assert body["independent_md"] and "INDEPENDENT" in body["independent_md"]
