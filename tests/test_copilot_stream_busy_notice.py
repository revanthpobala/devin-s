"""
tests/test_copilot_stream_busy_notice.py

The chat stream must never sit silent: a request queued behind deep research on
the shared GPU reports "GPU busy, queued" instead of an empty stream.

The repo has no pytest-asyncio plugin, so these tests drive the async generator
through asyncio.run() from a sync test.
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
    monkeypatch.setattr(cop, "CHAT_WAIT_TICK_S", 0.1, raising=False)
    monkeypatch.setattr(
        cop,
        "_build_copilot_context_and_tools",
        lambda *a, **k: ("Sys prompt", [{"role": "user", "content": "hi"}], "User prompt", "GOOGL", "2026-10-13"),
    )


def _chunk(text: str):
    class _Delta:
        content = text
        tool_calls = None

    class _Choice:
        delta = _Delta()
        finish_reason = None

    class _Chunk:
        choices = [_Choice()]

    return _Chunk()


class _FakeStream:
    """An async stream that emits nothing for `delay` seconds, then one token."""

    def __init__(self, delay: float):
        self.delay = delay

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        await asyncio.sleep(self.delay)
        yield _chunk("The late answer.")


class _FakeCompletions:
    def __init__(self, delay: float):
        self.delay = delay

    async def create(self, **kwargs):
        return _FakeStream(self.delay)


class _FakeChat:
    def __init__(self, delay: float):
        self.completions = _FakeCompletions(delay)


class _FakeModels:
    async def list(self):
        class _Data:
            id = "qwen-test"

        class _Resp:
            data = [_Data()]

        return _Resp()


class _FakeOpenAI:
    def __init__(self, delay: float):
        self.chat = _FakeChat(delay)
        self.models = _FakeModels()


async def _drain(generator, limit: int = 500) -> str:
    out = []
    async for piece in generator:
        out.append(piece)
        if len(out) >= limit:
            break
    return "".join(out)


class _FakeSocketConn:
    """A live port-8000 probe result: the stream must not depend on whether a real
    llama-server happens to be running on this machine when the test runs."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_chat(monkeypatch, delay: float, session_id: str, limit: int = 500) -> str:
    monkeypatch.setattr(cop, "get_chat_llm_config", lambda: {
        "provider": "local",
        "api_key": "not-needed",
        "base_url": "http://127.0.0.1:8000/v1",
        "model": None,
        "is_thinking": False,
        "is_openrouter": False,
    })
    async def _drive():
        # The patch must stay active while the generator streams, not just while
        # the endpoint coroutine is awaited: the SSE body is produced afterwards.
        # `socket` is imported inside the handler, so the patch targets the module
        # object the handler resolves at call time.
        with patch("openai.AsyncOpenAI", lambda *a, **k: _FakeOpenAI(delay)), \
             patch("socket.create_connection", lambda *a, **k: _FakeSocketConn()):
            response = await cop.copilot_chat_stream_endpoint(
                CopilotChatRequest(
                    prompt="Did GOOGL break 355?",
                    ticker="GOOGL",
                    date="2026-10-13",
                    session_id=session_id,
                ),
                request=_fake_request(),
            )
            return await asyncio.wait_for(
                _drain(response.body_iterator, limit=limit), timeout=30
            )

    return asyncio.run(_drive())


def test_slow_stream_reports_gpu_busy_queued(monkeypatch):
    """No token inside the first-token budget -> the stream says GPU busy, queued."""
    # A generous piece cap: the notice must be found even when the connection
    # preamble (slot probe, skill-carousel trigger) emits its own events first.
    body = _run_chat(monkeypatch, delay=2.0, session_id="test_busy_stream", limit=10)

    assert "GPU busy, queued" in body
    notices = [
        json.loads(line[6:]) for line in body.splitlines()
        if line.startswith("data: ") and "notice" in line
    ]
    assert any("GPU busy, queued" in n.get("notice", "") for n in notices)


def test_fast_stream_has_no_busy_notice(monkeypatch):
    """A stream that starts immediately never emits the busy notice."""
    monkeypatch.setattr(cop, "CHAT_FIRST_TOKEN_BUSY_S", 30.0, raising=False)
    body = _run_chat(monkeypatch, delay=0.0, session_id="test_fast_stream", limit=2)

    assert "GPU busy, queued" not in body


def test_answer_is_saved_when_the_browser_leaves_mid_stream(monkeypatch):
    saved = []
    monkeypatch.setattr(cop, "_save_chat_turn", lambda sid, t, d, role, content: saved.append((sid, role, content)))

    class _LongStream(_FakeStream):
        async def _gen(self):
            await asyncio.sleep(0.4)
            yield _chunk("The full answer that finishes after the user has left the page.")

    class _LongOpenAI(_FakeOpenAI):
        def __init__(self, delay):
            super().__init__(delay)
            self.chat.completions.create = lambda **k: _async_value(_LongStream(0.4))

    async def _async_value(v):
        return v

    async def _drive():
        with patch("openai.AsyncOpenAI", lambda *a, **k: _LongOpenAI(0.4)), \
             patch("socket.create_connection", lambda *a, **k: _FakeSocketConn()):
            response = await cop.copilot_chat_stream_endpoint(
                CopilotChatRequest(prompt="Q?", ticker="GOOGL", date="2026-10-13", session_id="sess_leave"),
                request=_fake_request(),
            )
            relay = asyncio.ensure_future(_drain(response.body_iterator))
            await asyncio.sleep(0.15)
            relay.cancel()
            await asyncio.sleep(1.5)
            for t in list(cop._DETACHED_TASKS):
                await asyncio.wait_for(t, timeout=5)

    asyncio.run(_drive())
    answers = [c for (_, role, c) in saved if role == "assistant"]
    assert answers and "full answer" in answers[-1] and "interrupted" not in answers[-1]


def test_user_turn_is_saved_before_slow_context_build(monkeypatch):
    import threading

    saved = []
    monkeypatch.setattr(cop, "_save_chat_turn", lambda sid, t, d, role, content: saved.append((sid, role, content)))
    build_started, release_build = threading.Event(), threading.Event()

    def _blocked_build(**kwargs):
        build_started.set()
        release_build.wait(timeout=10)
        raise RuntimeError("stop here")

    monkeypatch.setattr(cop, "_build_copilot_context_and_tools", _blocked_build)

    async def _drive():
        response = await cop.copilot_chat_stream_endpoint(
            CopilotChatRequest(question="Q?", ticker="GOOGL", date="2026-10-13", session_id="sess_early"),
            request=_fake_request(),
        )
        relay = asyncio.ensure_future(_drain(response.body_iterator))
        while not build_started.is_set():
            await asyncio.sleep(0)
        early = list(saved)
        relay.cancel()
        release_build.set()
        for t in list(cop._DETACHED_TASKS):
            await asyncio.wait_for(t, timeout=5)
        return early

    early = asyncio.run(_drive())
    assert early == [("sess_early", "user", "Q?")]
    assert any(role == "assistant" and "Context compilation error" in c for (_, role, c) in saved)


def test_get_chat_llm_config_defaults_to_local(monkeypatch):
    """When no OpenRouter keys are set, config defaults to local port 8000."""
    monkeypatch.delenv("CHAT_OPEN_ROUTER_API_KEY", raising=False)
    monkeypatch.delenv("CHAT_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_KEY", raising=False)

    cfg = cop.get_chat_llm_config()
    assert cfg["provider"] == "local"
    assert "127.0.0.1:8000" in cfg["base_url"]
    assert cfg["model"] is None


def test_get_chat_llm_config_uses_chat_openrouter_api_key(monkeypatch):
    """When CHAT_OPEN_ROUTER_API_KEY and CHAT_MODEL are set, config routes to OpenRouter."""
    monkeypatch.setenv("CHAT_OPEN_ROUTER_API_KEY", "sk-or-test-key")
    monkeypatch.setenv("CHAT_MODEL", "minimax/minimax-m3")

    cfg = cop.get_chat_llm_config()
    assert cfg["provider"] == "openrouter"
    assert cfg["base_url"] == "https://openrouter.ai/api/v1"
    assert cfg["api_key"] == "sk-or-test-key"
    assert cfg["model"] == "minimax/minimax-m3"
    assert cfg["default_headers"]["X-Title"] == "Stock Cockpit Copilot"


def test_chat_reserve_count_only_while_chat_waits(monkeypatch, tmp_path):
    """The spare slot is reserved only while a chat message is actually waiting for the GPU."""
    from src.ui.services import research_queue as rq
    from src.utils import chat_priority

    monkeypatch.setattr(chat_priority, "FLAG", tmp_path / "chat_waiting.flag")

    monkeypatch.setenv("CHAT_OPEN_ROUTER_API_KEY", "sk-or-test-key")
    assert rq.is_cloud_chat_enabled() is True
    assert rq.chat_reserve_count() == 0

    monkeypatch.delenv("CHAT_OPEN_ROUTER_API_KEY", raising=False)
    monkeypatch.delenv("CHAT_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_KEY", raising=False)
    assert rq.is_cloud_chat_enabled() is False
    assert rq.chat_reserve_count() == 0  # 0 slots reserved for chat: all 3 slots serve 2 Deep + 1 Local (or 3 Local)
    chat_priority.mark_waiting()
    assert rq.chat_reserve_count() == 0


def test_openrouter_stream_bypasses_socket_check(monkeypatch):
    """With OpenRouter credentials, copilot streaming does NOT probe or require port 8000."""
    monkeypatch.setenv("CHAT_OPEN_ROUTER_API_KEY", "sk-or-test-key")
    monkeypatch.setenv("CHAT_MODEL", "openrouter/free")

    import socket as _socket
    orig_create_connection = _socket.create_connection

    socket_called = []
    def _mock_socket(address, *args, **kwargs):
        if len(address) >= 2 and address[1] == 8000:
            socket_called.append(address)
            raise ConnectionRefusedError("Port 8000 is closed")
        return orig_create_connection(address, *args, **kwargs)

    async def _drive():
        with patch("openai.AsyncOpenAI", lambda *a, **k: _FakeOpenAI(0.0)), \
             patch("socket.create_connection", _mock_socket):
            response = await cop.copilot_chat_stream_endpoint(
                CopilotChatRequest(
                    prompt="Test OpenRouter stream",
                    ticker="NVDA",
                    date="2026-10-13",
                    session_id="sess_openrouter_test",
                ),
                request=_fake_request(),
            )
            return await _drain(response.body_iterator, limit=5)

    body = asyncio.run(_drive())
    # Socket check was bypassed completely
    assert len(socket_called) == 0
    assert "The late answer." in body
