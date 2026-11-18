"""
tests/test_copilot_reasoning_guard.py

Verifies that reasoning tokens and draft tool lists never leak into the assistant
message body when a model spends turn 1 reasoning, and that reasoning scratchpads
are never dumped into the chat thread.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch
import pytest

from src.ui.routes import copilot as cop
from src.ui.routes.copilot import CopilotChatRequest


def _fake_request():
    class _Req:
        async def is_disconnected(self):
            return False
    return _Req()


@pytest.fixture(autouse=True)
def _small_busy_budgets(monkeypatch):
    monkeypatch.setattr(cop, "CHAT_FIRST_TOKEN_BUSY_S", 0.2, raising=False)
    monkeypatch.setattr(cop, "CHAT_STALL_BUSY_S", 0.2, raising=False)
    monkeypatch.setattr(cop, "CHAT_WAIT_TICK_S", 0.05, raising=False)
    monkeypatch.setattr(
        cop,
        "_build_copilot_context_and_tools",
        lambda *a, **k: ("Sys prompt", [{"role": "user", "content": "What are my covered calls?"}], "User prompt", "GENERAL", "2026-11-08"),
    )


class _Chunk:
    def __init__(self, content=None, reasoning=None, tool_calls=None):
        class _Delta:
            pass
        delta = _Delta()
        delta.content = content
        delta.reasoning = reasoning
        delta.tool_calls = tool_calls
        class _Choice:
            pass
        ch = _Choice()
        ch.delta = delta
        ch.finish_reason = None
        self.choices = [ch]


class _MultiTurnStream:
    """Turn 1 emits reasoning only with a draft plan of tools. Turn 2 emits actual content."""
    def __init__(self, turns_chunks):
        self.turns_chunks = turns_chunks
        self.call_count = 0

    def get_stream(self):
        chunks = self.turns_chunks[min(self.call_count, len(self.turns_chunks) - 1)]
        self.call_count += 1
        class _Gen:
            def __aiter__(self):
                return self._iter()
            async def _iter(self):
                for c in chunks:
                    yield c
        return _Gen()


def test_reasoning_only_turn_forces_synthesis_and_never_leaks_tool_plan(monkeypatch):
    """When turn 1 produces reasoning only, copilot forces turn 2 to produce the answer directly."""
    turn1 = [
        _Chunk(reasoning="The user wants covered calls.\nPlan of tool calls:\n1. fetch_options_chain GOOGL\n2. fetch_options_chain AMZN")
    ]
    turn2 = [
        _Chunk(content="Here are your top covered call candidates: GOOGL Nov 27 $300C ($3.67) and AMZN Nov 27 $275C ($2.95).")
    ]
    multi = _MultiTurnStream([turn1, turn2])

    saved_turns = []
    monkeypatch.setattr(cop, "_save_chat_turn", lambda sid, t, d, role, content: saved_turns.append((role, content)))

    async def _mock_open(*args, **kwargs):
        return multi.get_stream()

    monkeypatch.setattr(cop, "_open_stream_with_retries", _mock_open)
    monkeypatch.setattr(cop, "get_chat_llm_config", lambda: {
        "provider": "openrouter",
        "api_key": "test-key",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "z-ai/glm-5.3-flash"
    })

    req = CopilotChatRequest(prompt="What are my covered calls?", session_id="test_reasoning_guard")

    async def _drive():
        tokens = []
        resp = await cop.copilot_chat_stream_endpoint(req, _fake_request())
        async for item in resp.body_iterator:
            if item.startswith("data: "):
                payload = item[6:].strip()
                if payload not in ("[DONE]", ""):
                    try:
                        d = json.loads(payload)
                        if "token" in d:
                            tokens.append(d["token"])
                    except Exception:
                        pass
        return "".join(tokens)

    output = asyncio.run(_drive())

    # Verify no scratchpad tool plans leaked into user output
    assert "Plan of tool calls" not in output
    assert "fetch_options_chain" not in output
    assert "Here are your top covered call candidates" in output

    # Verify saved turn is the clean synthesis
    assert len(saved_turns) >= 2  # user + assistant
    asst_turn = [s for s in saved_turns if s[0] == "assistant"][-1]
    assert "Plan of tool calls" not in asst_turn[1]
    assert "fetch_options_chain" not in asst_turn[1]
    assert "GOOGL Nov 27 $300C" in asst_turn[1]


def test_clean_llm_response_sanitizes_all_tool_and_reasoning_artifacts():
    from src.clients.llm_client import _clean_llm_response

    raw_input = (
        "<think>Let me think about this prompt.\n"
        "Plan of tool calls:\n"
        "1. fetch_options_chain GOOGL\n"
        "2. fetch_gex GOOGL\n"
        "</think>\n"
        "<tool_call><function=fetch_options_chain><parameter=ticker>GOOGL</parameter></function></tool_call>\n"
        "<!-- tools: {\"tools\": [{\"name\": \"fetch_options_chain\", \"ms\": 120}]} -->\n"
        "⚙️ *Executing live tool(s): fetch_options_chain*\n"
        "### Final Analysis\n"
        "GOOGL Nov 27 $300C is the optimal covered call.\n"
        "call:fetch_quote('GOOGL')\n"
    )

    cleaned = _clean_llm_response(raw_input)
    assert "<think>" not in cleaned
    assert "</think>" not in cleaned
    assert "<tool_call>" not in cleaned
    assert "<function=" not in cleaned
    assert "<!-- tools:" not in cleaned
    assert "⚙️ *Executing live tool" not in cleaned
    assert "Plan of tool calls" not in cleaned
    assert "fetch_options_chain" not in cleaned
    assert "call:fetch_quote" not in cleaned
    assert "### Final Analysis" in cleaned
    assert "GOOGL Nov 27 $300C is the optimal covered call." in cleaned


def test_clean_llm_response_handles_unclosed_tags_cut_off_at_limit():
    from src.clients.llm_client import _clean_llm_response

    # Unclosed <think> cut off mid-thought
    cut_off_think = "<think>The user wants to know about NVDA options and I need to check...\n"
    assert _clean_llm_response(cut_off_think) == ""

    # Unclosed <tool_call> cut off mid-call
    cut_off_tool = "Here is the start:\n<tool_call><function=fetch_options"
    cleaned = _clean_llm_response(cut_off_tool)
    assert "Here is the start:" in cleaned
    assert "<tool_call>" not in cleaned
    assert "fetch_options" not in cleaned


def test_copilot_context_strips_tool_metadata_from_history():
    from src.ui.services.copilot_context import _build_copilot_context_and_tools

    history = [
        {"role": "user", "content": "What are my options?"},
        {
            "role": "assistant",
            "content": (
                "<!-- tools: {\"tools\": [{\"name\": \"get_candles\", \"ms\": 100}]} -->\n\n"
                "Plan of tool calls:\n"
                "1. fetch_options_chain GOOGL\n\n"
                "Here is your answer: GOOGL is in a strong uptrend."
            ),
        },
    ]

    _, messages, _, _, _ = _build_copilot_context_and_tools(
        question="Follow up question",
        explicit_ticker="GOOGL",
        date_str="2026-11-08",
        history=history,
    )

    asst_msg = [m for m in messages if m["role"] == "assistant"]
    assert len(asst_msg) == 1
    content = asst_msg[0]["content"]
    assert "<!-- tools:" not in content
    assert "Plan of tool calls" not in content
    assert "fetch_options_chain" not in content
    assert "GOOGL is in a strong uptrend." in content
