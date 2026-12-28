from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any, Dict, Optional

import pandas as pd

from openai import OpenAI

from src import config  # Ensure load_dotenv is triggered
from src.clients.search_client import search_web

logger = logging.getLogger(__name__)

API_URL = os.getenv("LOCAL_LLM_API_URL", "http://127.0.0.1:8000/v1")


def cloud_mode() -> bool:
    """True for a CLOUD-tier deep research subprocess: every LLM call must go external."""
    return os.getenv("DEEP_RESEARCH_CLOUD", "").strip().lower() in ("1", "true", "yes", "on")


class LocalLLMUnreachableError(RuntimeError):
    """The local llama-server is not listening.

    Raised instead of returning "" so a dead GPU server aborts the run loudly
    rather than letting downstream stages synthesize a thesis from no LLM output.
    """


def local_llm_ready(timeout: float = 2.0) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(f"{API_URL}/models", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _local_llm_process() -> int | None:
    """PID of a llama-server process on this machine, if any.

    A server that is still loading its weights has no listening port yet, so the
    probe alone cannot tell 'booting' from 'dead' — the process can.
    """
    try:
        import psutil
    except Exception:
        return None
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (p.info.get("name") or "").lower()
            cmd = " ".join(p.info.get("cmdline") or []).lower()
            if name.startswith("llama-server") or "llama-server" in cmd or "llama_server" in cmd:
                return p.info["pid"]
        except Exception:
            continue
    return None


def local_llm_status(timeout: float = 2.0) -> str:
    """'online' | 'starting' (process alive, port not answering yet) | 'offline'."""
    if local_llm_ready(timeout):
        return "online"
    return "starting" if _local_llm_process() else "offline"


def _local_llm_banner(state: str = "offline", detail: str = "") -> str:
    if state == "starting":
        return (
            "\n"
            "  ============================================================\n"
            "   !!  LOCAL LLM STILL STARTING\n"
            f"   llama-server is loading but {API_URL} is not answering yet.\n"
            "   Waiting for it to finish loading...\n"
            "  ============================================================\n"
        )
    if state == "timeout":
        return (
            "\n"
            "  ============================================================\n"
            "   !!  LOCAL LLM DID NOT START IN TIME\n"
            f"   llama-server is running but {API_URL} never answered.\n"
            f"   {detail}\n"
            "   Check the llama-server log for a load failure or OOM.\n"
            "  ============================================================\n"
        )
    return (
        "\n"
        "  ============================================================\n"
        "   !!  LOCAL LLM NOT CONNECTED\n"
        f"   {API_URL} is not listening.\n"
        "   Start llama-cpp-server: scripts/launchers/start_llm_server*.bat\n"
        "   Aborting - no report will be written from an empty LLM response.\n"
        "  ============================================================\n"
    )


def assert_local_llm_ready(timeout: float = 2.0, wait_s: float | None = None) -> None:
    """Block until the local server answers, tolerating a server that is booting.

    Only waits when a llama-server process actually exists (it is loading); a port
    with no process behind it fails immediately instead of hanging for minutes.
    """
    import sys

    if local_llm_ready(timeout):
        return
    pid = _local_llm_process()
    wait_s = float(os.getenv("LLM_STARTUP_WAIT_SEC", "600")) if wait_s is None else wait_s
    if pid is None:
        print(_local_llm_banner("offline"), file=sys.stderr, flush=True)
        raise LocalLLMUnreachableError(
            f"Local LLM server is unreachable at {API_URL} (nothing listening). "
            "Start llama-cpp-server (scripts/launchers/start_llm_server*.bat) before running local inference."
        )

    logger.info(f"[local] llama-server (pid {pid}) is up but not answering yet — waiting up to {wait_s:.0f}s")
    print(_local_llm_banner("starting"), file=sys.stderr, flush=True)
    started = time.time()
    next_note = 30.0
    while time.time() - started < wait_s:
        time.sleep(2.0)
        if local_llm_ready(1.0):
            logger.info(f"[local] llama-server ready after {time.time() - started:.0f}s")
            return
        if _local_llm_process() is None:
            logger.error("[local] llama-server process died while loading")
            break
        if time.time() - started >= next_note:
            logger.info(f"[local] still waiting for llama-server to load ({time.time() - started:.0f}s)")
            next_note += 30.0

    print(_local_llm_banner("timeout", f"Gave up after {wait_s:.0f}s."), file=sys.stderr, flush=True)
    raise LocalLLMUnreachableError(
        f"Local LLM server at {API_URL} did not become ready within {wait_s:.0f}s. "
        "Check the llama-server log for a load failure or OOM."
    )


def _is_connection_error(exc: BaseException) -> bool:
    """True when the failure is 'server not there', not 'model produced bad output'."""
    for e in (exc, exc.__cause__, exc.__context__):
        if e is None:
            continue
        if type(e).__name__ in (
            "APIConnectionError",
            "ConnectError",
            "ConnectTimeout",
            "NewConnectionError",
            "MaxRetryError",
            "RemoteProtocolError",
        ):
            return True
        text = str(e).lower()
        if "connection refused" in text or "failed to establish a new connection" in text:
            return True
    return False

_LOCAL_LLM_CONCURRENCY = max(1, int(getattr(config, "LLM_LOCAL_CONCURRENCY", 3)))
_local_llm_semaphore = threading.Semaphore(_LOCAL_LLM_CONCURRENCY)

_LOCAL_IS_GLIMMER: bool | None = None
_LOCAL_IS_GLIMMER_TS: float = 0.0
_LOCAL_IS_GLIMMER_TTL_S: float = 15.0


def _probe_local_is_glimmer() -> bool:
    """Detect whether the local llama-server is serving Muse Glimmer (vs Qwen etc.)
    by scanning /v1/models ids+aliases. Cached briefly so model swaps on port 8000
    take effect without restarting long-lived Python services."""
    global _LOCAL_IS_GLIMMER, _LOCAL_IS_GLIMMER_TS
    now = time.monotonic()
    if _LOCAL_IS_GLIMMER is not None and (now - _LOCAL_IS_GLIMMER_TS) < _LOCAL_IS_GLIMMER_TTL_S:
        return _LOCAL_IS_GLIMMER
    try:
        import httpx
        import json as _json
        r = httpx.get(f"{API_URL}/models", timeout=5)
        r.raise_for_status()
        _LOCAL_IS_GLIMMER = "glimmer" in _json.dumps(r.json()).lower()
        _LOCAL_IS_GLIMMER_TS = now
    except Exception:
        return bool(_LOCAL_IS_GLIMMER)
    return _LOCAL_IS_GLIMMER


def _wait_for_spare_slot(max_wait_s: float = 90.0) -> None:
    """No slot reserved for chat: all 3 GPU slots serve research (2 Deep + 1 Local, or 3 Local when Deep is empty)."""
    return


def _local_slots_idle(timeout_s: float = 2.0) -> bool:
    """True when the local llama-server /slots endpoint responds with 0 processing slots."""
    try:
        import httpx

        root = API_URL.rstrip("/").removesuffix("/v1")
        r = httpx.get(f"{root}/slots", timeout=timeout_s)
        r.raise_for_status()
        slots = r.json()
        return isinstance(slots, list) and bool(slots) and not any(s.get("is_processing") for s in slots if isinstance(s, dict))
    except Exception:
        return False


def should_use_local_judge(force_remote: bool = False) -> bool:
    """Route arbitration to local GPU when forced or when llama-server is reachable and idle."""
    if force_remote or cloud_mode():
        return False
    if os.getenv("FORCE_LOCAL_JUDGE", "0").lower() in ("1", "true", "yes") or os.getenv("FORCE_LOCAL_WRITER", "0").lower() in ("1", "true", "yes"):
        return True
    if os.getenv("LOCAL_JUDGE_WHEN_IDLE", "1").lower() in ("0", "false", "no"):
        return False
    return _local_slots_idle()


# llama-server with -kvu shares ONE KV cache across all slots: when the in-flight requests together pass -c,
# the server fails every one of them with "Context size has been exceeded". Research jobs run in separate
# processes, so the in-flight token total is kept in a file ledger. 0 disables the gate.
_KV_BUDGET = int(os.getenv("LLM_LOCAL_KV_BUDGET", "240000"))
_KV_LEDGER = os.path.join(tempfile.gettempdir(), "devin_llm_kv_ledger.json")
_KV_HOLD_S = float(os.getenv("LLM_REQUEST_TIMEOUT_SEC", "2400")) + 120


def _pid_alive(pid) -> bool:
    """A reservation whose owning process died (killed job) must not hold budget until it expires."""
    try:
        import psutil

        return psutil.pid_exists(int(pid))
    except Exception:
        return True


@contextlib.contextmanager
def _ledger_lock():
    lock = _KV_LEDGER + ".lock"
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError):
            # PermissionError covers the Windows delete-pending / sharing-violation race:
            # another process is in os.remove() or an AV scanner holds the file briefly.
            # Same logical "lock held" state as FileExistsError -> retry, don't escape.
            try:
                if time.time() - os.path.getmtime(lock) > 10:
                    os.remove(lock)
            except OSError:
                pass
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        try:
            os.remove(lock)
        except OSError:
            pass


def _ledger_update(fn):
    with _ledger_lock():
        try:
            with open(_KV_LEDGER, encoding="utf-8") as f:
                ledger = json.load(f)
        except (OSError, ValueError):
            ledger = {}
        now = time.time()
        ledger = {k: v for k, v in ledger.items()
                  if isinstance(v, list) and len(v) == 3 and v[1] > now and _pid_alive(v[2])}
        result = fn(ledger)
        tmp = f"{_KV_LEDGER}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ledger, f)
        os.replace(tmp, _KV_LEDGER)
        return result


def _estimate_request_tokens(kwargs: dict) -> int:
    chars = _message_text_chars(kwargs.get("messages") or [])
    if kwargs.get("tools"):
        chars += len(json.dumps(kwargs["tools"]))
    return int(chars / 3.5) + int(kwargs.get("max_tokens") or 0)


@contextlib.contextmanager
def _kv_reservation(tokens: int):
    if _KV_BUDGET <= 0:
        yield
        return
    key = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    tokens = min(tokens, _KV_BUDGET)

    def _try(ledger):
        if ledger and sum(v[0] for v in ledger.values()) + tokens > _KV_BUDGET:
            return False
        ledger[key] = [tokens, time.time() + _KV_HOLD_S, os.getpid()]
        return True

    t0 = time.time()
    while not _ledger_update(_try):
        if time.time() - t0 < 2.5:
            logger.info(f"[local] waiting for KV budget: need ~{tokens:,} of {_KV_BUDGET:,} tokens")
        time.sleep(2.0)
    if time.time() - t0 > 5:
        logger.info(f"[local] KV budget granted after {time.time() - t0:.0f}s (~{tokens:,} tokens)")
    try:
        yield
    finally:
        _ledger_update(lambda ledger: ledger.pop(key, None))


def _consume_stream(stream_response, on_first_chunk=None):
    collected_chunks = []
    finish_reason = None
    released = False
    for chunk in stream_response:
        if not released and on_first_chunk is not None:
            released = True
            on_first_chunk()
        if chunk.choices and len(chunk.choices) > 0:
            delta = chunk.choices[0].delta
            if hasattr(delta, "content") and delta.content:
                collected_chunks.append(delta.content)
            if chunk.choices[0].finish_reason:
                finish_reason = chunk.choices[0].finish_reason
    full_content = "".join(collected_chunks)

    class _DummyMessage:
        def __init__(self, content):
            self.content = content
            self.tool_calls = None

    class _DummyChoice:
        def __init__(self, content, finish_reason):
            self.message = _DummyMessage(content)
            self.finish_reason = finish_reason

    class _DummyResponse:
        def __init__(self, content, finish_reason):
            self.choices = [_DummyChoice(content, finish_reason)]

    return _DummyResponse(full_content, finish_reason)


_VISION_LOCK_PATH = os.path.join(tempfile.gettempdir(), "devin_llm_vision.lock")
_VISION_LOCK_ENABLED = os.getenv("LLM_VISION_SERIAL", "1").lower() not in ("0", "false", "no")
_vision_depth = threading.local()


def _messages_have_images(messages) -> bool:
    for m in messages or []:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in content
        ):
            return True
    return False


def _needs_vision_encode(messages) -> bool:
    """True only on Round 0 (before any assistant/tool turn), when mmproj actually encodes image bytes."""
    if not _messages_have_images(messages):
        return False
    return not any(isinstance(m, dict) and m.get("role") in ("assistant", "tool") for m in (messages or []))


@contextlib.contextmanager
def _local_vision_lock(wait_s: float = 1800.0):
    """Serialize multimodal requests across processes.

    Two image requests in flight at once have killed llama-server (vision encoder
    OOM), and the in-process GPU lock cannot see the other research-queue workers.
    The OS releases the lock when the holder dies, so a killed job cannot wedge it.
    """
    if not _VISION_LOCK_ENABLED:
        yield
        return
    depth = getattr(_vision_depth, "n", 0)
    if depth:
        _vision_depth.n = depth + 1
        try:
            yield
        finally:
            _vision_depth.n = depth
        return
    fh = open(_VISION_LOCK_PATH, "a+b")
    if os.path.getsize(_VISION_LOCK_PATH) == 0:
        fh.write(b"0")
        fh.flush()
    waited = False
    deadline = time.time() + wait_s
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() > deadline:
                fh.close()
                raise
            if not waited:
                logger.info("[local] another vision request is in flight; queueing this one")
                waited = True
            time.sleep(0.5)
    _vision_depth.n = 1
    try:
        yield
    finally:
        _vision_depth.n = 0
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _create_completion(client, provider: str, **kwargs):
    """
    Wrap chat.completions.create with an optional non-blocking retry mechanism
    or a strict block to prevent thread pool starvation during heavy local inference.
    """
    if provider != "local":
        return client.chat.completions.create(**kwargs)

    attempts = 4
    for attempt in range(attempts):
        with _local_llm_semaphore:
            _wait_for_spare_slot()
            with _kv_reservation(_estimate_request_tokens(kwargs)):
                with contextlib.ExitStack() as vstack:
                    if _needs_vision_encode(kwargs.get("messages")):
                        vstack.enter_context(_local_vision_lock())
                    try:
                        resp = client.chat.completions.create(**kwargs)
                        # Release vision lock on first streamed chunk (mmproj + prefill complete; text decode runs in parallel)
                        return _consume_stream(resp, on_first_chunk=vstack.close) if kwargs.get("stream") else resp
                    except Exception as e:
                        if "context size has been exceeded" not in str(e).lower() or attempt == attempts - 1:
                            raise
        wait_s = 15 * (attempt + 1)
        logger.warning(f"[local] KV cache full (another request overflowed it); retrying in {wait_s}s")
        time.sleep(wait_s)


class _DummyFunction:
    def __init__(self, name: str, arguments):
        self.name = name
        self.arguments = json.dumps(arguments) if isinstance(arguments, dict) else str(arguments)


class _DummyToolCall:
    def __init__(self, id_str: str, name: str, arguments):
        self.id = id_str
        self.function = _DummyFunction(name, arguments)


def _parse_text_tool_calls(text: str) -> list:
    """
    Parse text-based tool calls emitted by local LLM models when raw text formatting is used.
    Supports:
    1. XML-style (<tool_call><function=...><parameter=...>...</parameter></function></tool_call>)
    2. JSON-style (<tool_call>{"name": "...", "arguments": {...}}</tool_call>)
    3. Python invocation style (e.g. execute_python_code(ticker="...", code="..."))
    """
    if not text:
        return []

    parsed_calls = []

    # 1. XML style: <tool_call><function=name><parameter=key>val</parameter></function></tool_call>
    if "<tool_call>" in text or "<function=" in text:
        xml_matches = list(re.finditer(r"<tool_call>\s*<function=([^>]+)>([\s\S]*?)</function>\s*</tool_call>", text))
        if not xml_matches:
            xml_matches = list(re.finditer(r"<function=([^>]+)>([\s\S]*?)</function>", text))

        for idx, match in enumerate(xml_matches):
            fn_name = match.group(1).strip()
            fn_body = match.group(2)
            args = {}
            for p_match in re.finditer(r"<parameter=([^>]+)>([\s\S]*?)</parameter>", fn_body):
                p_name = p_match.group(1).strip()
                p_val = p_match.group(2).strip()
                args[p_name] = p_val

            call_id = f"call_text_{int(time.time())}_{idx}"
            dummy_tc = _DummyToolCall(call_id, fn_name, args)
            parsed_calls.append(dummy_tc)

        # 2. JSON style inside <tool_call> tags
        if not parsed_calls:
            json_matches = list(re.finditer(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", text))
            for idx, match in enumerate(json_matches):
                try:
                    j_data = json.loads(match.group(1))
                    fn_name = j_data.get("name") or j_data.get("function", {}).get("name")
                    fn_args = j_data.get("arguments") or j_data.get("function", {}).get("arguments") or {}
                    if isinstance(fn_args, str):
                        try:
                            fn_args = json.loads(fn_args)
                        except Exception:
                            pass
                    if fn_name:
                        call_id = f"call_text_json_{int(time.time())}_{idx}"
                        parsed_calls.append(_DummyToolCall(call_id, fn_name, fn_args if isinstance(fn_args, dict) else {}))
                except Exception:
                    pass

    # 3. Python-style function invocation syntax for known tool names
    if not parsed_calls:
        known_tools = {
            "execute_python_code", "get_candles", "fetch_gex", "fetch_options_chain",
            "get_realtime_quote", "fetch_finnhub_news", "fetch_alpaca_news",
            "fetch_darkpool_levels", "scrape_tradingview_options_finder",
            "fetch_prediction_market", "invoke_skill", "run_quantitative_plugin",
            "run_monte_carlo_simulation", "fetch_historical_zone_analytics",
            "detect_candlestick_patterns", "fetch_tastytrade_volatility_and_options",
            "fetch_schwab_options_flow", "fetch_options_flow", "fetch_macro_etf_flow",
            "fetch_schwab_positions", "fetch_filled_trades", "fetch_earnings_release",
            "fetch_sec_filings", "scrape_tradingview_chart", "query_schwab_screener", "get_open_signals", "evaluate_entry_candidates"
        }
        if any(tool_name in text for tool_name in known_tools):
            tools_regex = '|'.join(re.escape(t) for t in sorted(known_tools, key=len, reverse=True))
            py_pattern = re.compile(
                rf'\b({tools_regex})\s*\(([\s\S]*?)\)(?=\s*(?:\b(?:{tools_regex})\s*\(|\n\n|\Z))'
            )
            for idx, m in enumerate(py_pattern.finditer(text)):
                fn_name = m.group(1)
                raw_call = f"{fn_name}({m.group(2)})"
                call_args = None
                try:
                    import ast
                    tree = ast.parse(raw_call)
                    if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Call):
                        call_node = tree.body[0].value
                        args_dict = {}
                        for kw in call_node.keywords:
                            try:
                                args_dict[kw.arg] = ast.literal_eval(kw.value)
                            except Exception:
                                pass
                        if args_dict:
                            call_args = args_dict
                except Exception:
                    pass

                if not call_args:
                    # Fallback simple regex extraction for ticker and code/levels
                    call_args = {}
                    m_tick = re.search(r'ticker\s*=\s*[\'"]([A-Za-z0-9_.\-]+)[\'"]', m.group(2))
                    if m_tick:
                        call_args["ticker"] = m_tick.group(1)
                    m_code = re.search(r'code\s*=\s*(?:"""([\s\S]*?)"""|\'\'\'([\s\S]*?)\'\'\'|[\'"]([\s\S]*?)[\'"])', m.group(2))
                    if m_code:
                        call_args["code"] = m_code.group(1) or m_code.group(2) or m_code.group(3) or ""

                if call_args:
                    call_id = f"call_text_py_{int(time.time())}_{idx}"
                    parsed_calls.append(_DummyToolCall(call_id, fn_name, call_args))

    return parsed_calls


import io

def _stop_tool_calls(kwargs: dict, provider: str) -> None:
    """End the tool loop without changing the rendered prompt on the local server.

    Qwen's chat template prints the tool definitions at the very start of the system message, so dropping `tools`
    changes the first tokens and forces llama.cpp to re-prefill the whole ~50k-token prompt (the cached prefix
    stops matching at token 0). Keeping `tools` and setting tool_choice="none" keeps the prefix cacheable.
    """
    if provider == "local" and kwargs.get("tools"):
        kwargs["tool_choice"] = "none"
    else:
        kwargs.pop("tools", None)
        kwargs.pop("tool_choice", None)


_IMAGE_CHAR_EQUIV = 5000  # ~1.2k vision tokens per 1280px chart


def _tool_call_key(tool_call) -> str:
    fn = getattr(tool_call, "function", None)
    args = getattr(fn, "arguments", "") or ""
    try:
        args = json.dumps(json.loads(args), sort_keys=True)
    except (TypeError, ValueError):
        pass
    return f"{getattr(fn, 'name', '')}:{args}"


def _message_text_chars(messages: list) -> int:
    """Characters of real text in a chat history. Image parts are base64 blobs that cost a few hundred vision tokens,
    not 100k+ characters, so each counts as a fixed ~1k-token equivalent toward the context-volume safety limit."""
    total = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        if isinstance(content, list):
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    total += len(str(p.get("text", "")))
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    total += _IMAGE_CHAR_EQUIV
        else:
            total += len(str(content or ""))
    return total


def encode_image_to_base64(image_path: str, max_dim: int = int(os.getenv("LLM_IMAGE_MAX_DIM", "1280"))) -> str:
    try:
        from PIL import Image
        with Image.open(image_path) as img:
            img = img.convert("RGB")
            w, h = img.size
            if max(w, h) > max_dim:
                scale = max_dim / max(w, h)
                new_w = int(w * scale)
                new_h = int(h * scale)
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        with open(image_path, "rb") as image_file:
            return base64.b64encode(image_file.read()).decode("utf-8")


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "fetch_earnings_calendar",
            "description": "Deterministic ground-truth lookup for the next confirmed earnings date and days remaining. ALWAYS use this deterministic tool instead of web search when verifying earnings gates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g., 'AAPL')",
                    }
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_web",
            "description": "Performs concurrent multi-source web search (Brave + DuckDuckGo + Parallel.ai). Use this for non-deterministic catalyst research: breaking news, analyst commentary, product announcements, and sentiment. For deterministic earnings dates, use fetch_earnings_calendar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query. ALWAYS include the current date/year! (e.g., 'AAPL product AI announcement August 2026', 'site:finviz.com AAPL 2026')",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction instruction for the external fast summarizer (e.g. 'extract exact dates, numbers, and source URLs for guidance or contract wins verbatim').",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "discover_and_score_theme",
            "description": "Grounded ecosystem / value-chain / theme discovery. Every returned ticker MUST be cited by an SEC EDGAR 10-K/10-Q/8-K filing, a Finnhub peer list, or a cited Brave/Google grounded web source (LLM guesses are discarded). Returns live Stage-2 status, 5d lag, 6m/12-1m relative strength, pullback and dossier verdict. Use for freeform questions like 'NVDA optical fiber and liquid cooling suppliers', 'GOOGL capex beneficiaries', 'tariff reshoring industrials', 'GLP-1 injector supply chain'. Set queue_top_n>0 ONLY when the user explicitly asks to research/queue the best names.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The theme / supply-chain / value-chain question, e.g. 'optical fiber and liquid cooling suppliers for AI data centers'"},
                    "anchor_ticker": {"type": "string", "description": "Optional anchor company ticker, e.g. 'NVDA' or 'GOOGL', to center the chain on"},
                    "queue_top_n": {"type": "integer", "description": "0 (default) = return the table only. 1-5 = also queue the top N unmoved Stage-2 candidates into Deep Research."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_finnhub_news",
            "description": "Fetches recent fundamental company news from Finnhub for a given ticker (heavy output is distilled verbatim by an external fast model per your optional `focus`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g., 'AMZN')",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction instruction for the external fast summarizer (e.g. 'extract catalysts, analyst upgrades/downgrades, and guidance changes verbatim').",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_alpaca_news",
            "description": "Fetches recent market news articles from Alpaca for a given ticker (heavy output is distilled verbatim by an external fast model per your optional `focus`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g., 'AMZN')",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction instruction for the external fast summarizer.",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_realtime_quote",
            "description": "Fetches the real-time exact price for a ticker (the LIVE price, which may differ from the closed Data Window).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol",
                    }
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_options_chain",
            "description": "Fetches live options chain data (Schwab primary) with unified CALL and PUT quotes, bid/ask spreads, mids, and Greeks. Returns front + ~35 DTE + 6-12M LEAPS + 1.5-3Y LEAPS (2028/2029) when present in range, with 0.60-0.85 |delta| ITM strikes included for >=180 DTE, or pass exact `expiration` ('YYYY-MM-DD') for one specific date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["BOTH", "CALL", "PUT"],
                        "description": "Chain side ('BOTH' provides a unified paired Call+Put table across active strikes).",
                    },
                    "strike_low": {
                        "type": "number",
                        "description": "Lower bound of strike prices (derive from chart zones)",
                    },
                    "strike_high": {
                        "type": "number",
                        "description": "Upper bound of strike prices (derive from chart zones)",
                    },
                    "min_dte": {
                        "type": "integer",
                        "description": "Minimum days to expiry (default 14, or 120+ for multi-month / LEAPS)",
                    },
                    "max_dte": {
                        "type": "integer",
                        "description": "Maximum days to expiry (default 300; pass 800-1100 to compare 2027 vs 2028/2029 LEAPS — auto-widens strike window to 0.65-1.35x spot for >=180 DTE)",
                    },
                    "expiration": {
                        "type": "string",
                        "description": "Optional exact expiration date (YYYY-MM-DD) to fetch that single chain from Schwab (e.g. '2027-01-22' or '2027-06-17').",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scrape_tradingview_options_finder",
            "description": "Opens TradingView Options Suite for the ticker, applies custom parameters (prediction_period: 'Next week', 'Next 2 weeks', 'Next month', 'Next 3 months', 'Next 6 months'; expected_move; min_volume; moneyness), and returns pre-computed multi-leg options spreads (Bull Call Spread, Bull Put Spread, Jade Lizard) with exact Max Profit, Max Loss, R:R, and Breakevens across both tactical (30d) and multi-quarter swing horizons.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. AAPL, HOOD, UBER)",
                    },
                    "prediction_period": {
                        "type": "string",
                        "enum": ["Next week", "Next 2 weeks", "Next month", "Next 3 months", "Next 6 months"],
                        "description": "Target time horizon / expiry window ('Next month' for 30d tactical swing, 'Next 3 months' or 'Next 6 months' for multi-quarter swing/LEAPS).",
                    },
                    "expected_move": {
                        "type": "string",
                        "enum": ["+5% to +10%", "+10% to +15%", "+15% to +20%", "-5% to -10%", "-10% to -15%"],
                        "description": "Expected price direction and percentage magnitude.",
                    },
                    "min_volume": {
                        "type": "string",
                        "enum": ["100 to 500", "500 to 2 K", "2 K to 10 K", "Above 10 K"],
                        "description": "Minimum option liquidity tier.",
                    },
                    "moneyness": {
                        "type": "string",
                        "enum": ["Out of the money", "At the money", "In the money"],
                        "description": "Moneyness filter preference.",
                    },
                    "capture_volume_charts": {
                        "type": "boolean",
                        "description": "Whether to capture high-res dialog screenshots of the Volume Heatmap and Expiration charts.",
                    },
                },
                "required": ["ticker", "prediction_period", "expected_move"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_historical_zone_and_regime_analytics",
            "description": "Calculates deep historical statistics from the 1-year OHLCV data: zone dwell duration, consecutive bars in zone, 30-day touch count, Darvas box duration, volume accumulation ratio, and realized vs implied volatility spread.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g., 'AMD')",
                    },
                    "lookback_bars": {
                        "type": "integer",
                        "description": "Number of bars to analyze (default: 60, max: 250)",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_quantitative_plugin",
            "description": "Runs a specialized quantitative market analytics plugin ('order_flow', 'earnings_history', 'squeeze_expansion', 'htf_confluence', 'candlestick_patterns', 'tastytrade_volatility', 'schwab_analytics', 'valuation', 'grounded_search', or 'all') on the trailing 1-year data and Data Window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'CRWD', 'AMD', 'CRWV', 'AMZN')",
                    },
                    "plugin_name": {
                        "type": "string",
                        "enum": ["all", "order_flow", "earnings_history", "squeeze_expansion", "htf_confluence", "candlestick_patterns", "tastytrade_volatility", "schwab_analytics", "options_skew_gex", "monte_carlo", "valuation"],
                        "description": "The specific analytics plugin to execute. Use 'grounded_search' for free web + Alpaca/Finnhub news grounding with local citations; 'valuation' for SEC XBRL core EPS/P/E, reverse-DCF implied 5Y growth, Bear/Base/Bull fair value, and 20%-discount buy price; 'options_skew_gex' for Net Dealer Gamma Exposure (GEX), 25-delta skew, call/put walls, and gamma flip; 'schwab_analytics' for active broker holdings & 90d unusual options sweeps; 'tastytrade_volatility' for IV Rank and borrow rates; 'monte_carlo' for 20,000-path simulation.",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_monte_carlo_simulation",
            "description": "Runs an on-demand 20,000-path Geometric Brownian Motion Monte Carlo simulation across 21d, 45d, 63d, and 126d horizons. Computes P(Target before Stop), P(Stop before Target), 5th-95th percentile price cones, barrier touch probabilities, and Volatility Risk Premium (VRP). ONLY invoke this tool when the user specifically asks for Monte Carlo simulations, probability distribution cones, or touch odds.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'AMZN', 'AAPL', 'NVDA')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_tastytrade_volatility_and_options",
            "description": "Queries Tastytrade for institutional volatility analytics: exact IV Rank, IV Percentile, 30d/60d/90d Historical Volatility (HV), IV-HV volatility spread, 1-5 Star Option Liquidity Rating, Short Borrow Rate / Lendability (Easy vs Hard to borrow), Beta, and SPY correlation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'AMZN', 'AAPL', 'NVDA')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_options_flow",
            "description": "Queries real-time institutional options flow, unusual sweeps, whale blocks, Put/Call volume ratio, session traded dollar premiums, and 4-pillar AI flow intelligence (Institutional Bias, Whale Clusters, Dealer GEX, Tactical Playbook) for any stock or ETF ticker (e.g. 'SPY', 'QQQ', 'NVDA', 'AAPL'). Use when the user asks about options flow, sweeps, whale activity, or smart money positioning.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock or ETF ticker symbol (e.g. 'SPY', 'QQQ', 'NVDA')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_macro_etf_flow",
            "description": "Fetches the Big 4 Macro ETF Flow & Dealer Gamma Exposure matrix across SPY, QQQ, IWM, and SMH (gamma flips, call/put walls, intermarket spreads, options flow regimes) plus the SPX/NDX cash-index gamma sidecar (the deepest dealer books: 0-1DTE and 45DTE flips and walls; SPX also carries price-only OR/GEX/EM/swing plans and volatility telemetry with no volume/VWAP/RVOL, while NDX is levels only) plus the Index Trade Structure per ETF: session VWAP, 15m Opening Range, prior-day high/low, RVOL, expected-move guard, timing gate, volatility context (IVR/IV30/HV30/IV-HV/25d skew/VIX), net option Greeks, and the intraday (0-2DTE) + swing (14-45DTE) plan state with entry/stop/target and MEASURED/UNMEASURED verdicts. Use when the user asks about macro market regime, index options flow, index trade plans, VWAP/opening-range levels, whether an index setup is armed/blocked/triggered, semiconductor drag, or market-wide positioning.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_schwab_options_flow",
            "description": (
                "Queries Charles Schwab API for real-time institutional options flow, sweeps, whale blocks, per-expiration "
                "ATM IV term structure, 25-delta put/call skew, and open-interest call/put walls (0DTE up to 400d LEAPS). "
                "Specify `query_intent` + exact filters (`contract_type`, `min_dte`/`max_dte`, `moneyness` OTM/ATM/ITM, "
                "`strike_low`/`strike_high`, `aggressor_side` ASK_BUY/BID_SELL, `sort_by='vol_to_oi'`) to isolate the exact "
                "smart-money positioning you want (e.g. fresh OTM call sweeps vs downside put hedging around a support zone)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'META', 'AAPL', 'NVDA')",
                    },
                    "query_intent": {
                        "type": "string",
                        "description": "Plain-English description of what options signal you want to verify (e.g. 'check fresh OTM call sweeps 14-60 DTE vs put hedging below $95 support').",
                    },
                    "contract_type": {
                        "type": "string",
                        "enum": ["ALL", "CALL", "PUT"],
                        "description": "Filter by option side (default: 'ALL').",
                    },
                    "min_dte": {
                        "type": "integer",
                        "description": "Minimum days to expiration (e.g. 0 for 0DTE/weekly, 14 for swing, 90 for LEAPS).",
                    },
                    "max_dte": {
                        "type": "integer",
                        "description": "Maximum days to expiration (default 90; pass up to 400 to inspect long-dated LEAPS/macro positioning).",
                    },
                    "moneyness": {
                        "type": "string",
                        "enum": ["ALL", "OTM", "ATM", "ITM"],
                        "description": "Filter to OTM (pure directional/hedge convexity), ATM, or ITM stock-replacement prints (default: 'ALL').",
                    },
                    "strike_low": {
                        "type": "number",
                        "description": "Optional lower strike bound ($), e.g. below your entry/stop zone.",
                    },
                    "strike_high": {
                        "type": "number",
                        "description": "Optional upper strike bound ($), e.g. around target/resistance.",
                    },
                    "aggressor_side": {
                        "type": "string",
                        "enum": ["ALL", "ASK_BUY", "BID_SELL"],
                        "description": "'ASK_BUY' isolates aggressive ask lifts; 'BID_SELL' isolates bid hits / premium writing (default: 'ALL').",
                    },
                    "order_filter": {
                        "type": "string",
                        "enum": ["ALL", "UNUSUAL_ONLY", "WHALES_ONLY"],
                        "description": "'UNUSUAL_ONLY' keeps Sweeps/Whales where Vol > OI; 'WHALES_ONLY' keeps >=$250k blocks (default: 'ALL').",
                    },
                    "min_vol_oi": {
                        "type": "number",
                        "description": "Minimum Volume/Open-Interest ratio (e.g. 1.5 or 2.0 to isolate fresh opening positions).",
                    },
                    "min_premium_usd": {
                        "type": "number",
                        "description": "Minimum session dollar premium on the strike (e.g. 50000 or 250000).",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["premium", "vol_to_oi", "volume", "dte"],
                        "description": "Sort order: 'vol_to_oi' surfaces fresh opening sweeps; 'premium' surfaces largest dollar whales (default: 'premium').",
                    },
                    "top_n": {
                        "type": "integer",
                        "description": "Number of prints to display (default: 25, max: 60).",
                    },
                    "include_breakdown": {
                        "type": "boolean",
                        "description": "Include per-expiration Call/Put premium, ATM IV, 25d skew, and OI Call/Put walls table (default: true).",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reevaluate_plan",
            "description": "Re-evaluates a researched trade plan against current structure instead of retiring it. Use whenever the user says a plan or stop was hit, a level broke, or asks to re-evaluate / re-arm / 'should I still take this'. Returns RE_ARMED with a fresh entry, stop, T1 and R:R rebuilt from the current 20-day low/high, recent swing and ATR, or WAIT_FOR_LEVEL naming the price that would make the setup pay again. Never call a plan dead just because a stop was touched.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string", "description": "Ticker to re-evaluate (e.g. 'QQQ', 'SPY', 'MCK')"},
                    "side": {"type": "string", "description": "'LONG' or 'SHORT' (default LONG)"},
                    "live_price": {"type": "number", "description": "Optional live price; defaults to the last daily close"},
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_exhaustion_playbook",
            "description": "Runs the deterministic 3-pillar selling-exhaustion & bounce playbook for any ETF/stock (e.g. 'QQQ', 'SPY', 'SMH', 'NVDA'): 1) RSI2/RSI14/Z-score stretch, RVOL capitulation, intraday range position, Monthly OpEx gamma-flush warning, Put Wall, and air-pocket support floors below spot; 2) 20-year historical forward returns on matching 2-day drops (1d/5d/21d/1Y win% & median dip); 3) Live option stress-test matrix showing exact cost, daily theta, move needed for +$target_profit_usd (including -1.5pt IV crush), and survival after a -5% dip.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string", "description": "Ticker symbol (e.g. 'QQQ', 'SPY', 'NVDA')"},
                    "target_profit_usd": {"type": "number", "description": "Optional dollar profit target; defaults to the account's 1R risk budget"},
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_gex",
            "description": "Calculates Net Dealer Gamma Exposure (GEX) in $/1% move, 0-1 DTE Intraday GEX, <=45 DTE Swing GEX, Institutional Call Wall, Put Wall, Zero-Gamma Flip Point, and Net Dealer Regime (LONG_GAMMA dampening volatility vs SHORT_GAMMA amplifying moves).",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock or ETF ticker symbol (e.g. 'SPCX', 'SPY', 'NVDA', 'AAPL')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_schwab_positions",
            "description": "Queries the user's real-time Charles Schwab brokerage portfolio positions (equity shares, cost basis, unrealized P/L, options contracts, LEAPS, covered calls) across all linked accounts for a given ticker, or all open portfolio holdings if no ticker is specified.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "Optional stock ticker symbol (e.g. 'AMZN', 'GOOGL'). If omitted, returns an executive overview of all open Schwab positions.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_filled_trades",
            "description": "Retrieves the user's real filled and closed trades (Charles Schwab brokerage executions, options contracts, equity fills, and closed alert positions) for a given ticker. Returns completed execution details: fill price, execution timestamp, quantity, instruction, and notional value. Excludes canceled, pending, and unfilled orders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'GOOGL', 'AAPL', 'NVDA'). Defaults to the active ticker.",
                    },
                    "days": {
                        "type": "integer",
                        "description": "Calendar days of execution history to retrieve (default: 60, max: 90).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scrape_tradingview_chart",
            "description": "Triggers a live TradingView Playwright scraper for a ticker to generate fresh naked + 90d zoom chart screenshots and a fresh 300-bar Data Window CSV with 85 quantitative indicator columns.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'PYPL', 'NVDA', 'TSLA')",
                    },
                    "lookback_days": {
                        "type": "integer",
                        "description": "Chart lookback days (default: 90)",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Force a fresh re-scrape even if today's artifacts already exist (default: true)",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_prior_research",
            "description": "Retrieves the most recent prior research summary and trade plan from 'reports/<date>/<ticker>_summary.md' within the last lookback_days (default 14 days). Use this to audit active stalk states, track thesis evolution, and check whether prior limit orders or triggers have played out.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g., 'HOOD', 'AAPL', 'NVDA')",
                    },
                    "lookback_days": {
                        "type": "integer",
                        "description": "Maximum calendar days to look back for prior research (default: 14)",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction instruction for the external fast summarizer (e.g. 'extract prior entry/stop/target levels, verdict, and thesis drift items verbatim').",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_prior_plan_outcome",
            "description": (
                "Deterministic prior-plan outcome for a ticker's STORED plan: for every armed level "
                "(breakout trigger, entry zone low/top, prior 20-day high, T1, T2, tactical stop, "
                "invalidation) it states crossed-or-not, WHEN it first crossed (daily date + latest-session "
                "intraday timestamp), and whether it HELD on close — plus the position judged at the live "
                "price (in zone / running / stopped / invalidated, R:R at market to T1 and T2, and "
                "RUNNING_ACTIONABLE vs RUNNING_NO_ROOM). ALWAYS use this tool — never the spot price alone — "
                "when the user asks whether a level broke out, held, retested, or stopped out."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'GOOGL', 'AAPL', 'NVDA')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_candles",
            "description": (
                "Deterministic candle and level evaluation for a ticker. Returns the day's "
                "high/low/close and the live quote, plus for EVERY level you name: crossed or "
                "not, the FIRST TOUCH time (or 'never touched'), and whether it HELD on close — "
                "and R:R at market from the stored plan. ALWAYS use this tool — never the report's "
                "spot price or your own arithmetic — when the user names a price level, asks "
                "whether price crossed / broke / touched / held / retested a level, or asks for "
                "the day's high or low. Intraday candles reuse the Schwab intraday history; daily "
                "bars come from Schwab price history. Pass the user's exact levels in `levels`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'GOOGL', 'AAPL', 'NVDA')",
                    },
                    "interval": {
                        "type": "string",
                        "enum": ["1m", "5m"],
                        "description": "Which intraday series drives the first-touch time (default 5m). Daily, 5m and 1m candles are all returned either way.",
                    },
                    "days": {
                        "type": "integer",
                        "description": "How many daily bars to include (default 5, max 60)",
                    },
                    "levels": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "The exact price levels to evaluate (e.g. [355.0, 344.0]). Pass every level the user named, plus the plan's stop and targets when relevant.",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "detect_candlestick_patterns",
            "description": (
                "Scans the 1-year OHLCV dataset for high-conviction candlestick and price action patterns:\n"
                "1. Bullish Pin Bars / Hammers (lower rejection wicks, buyer absorption at key floors).\n"
                "2. Bearish Shooting Stars (upper rejection wicks, seller defense at overhead supply).\n"
                "3. Gap Fill Retests (detects if price is testing an earnings or momentum gap window).\n"
                "4. Inside Day Compressions (Harami volatility squeeze before ignition).\n"
                "5. Bullish & Bearish Engulfing Bars."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'AMZN', 'AAPL', 'NVDA')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_darkpool_levels",
            "description": (
                "Fetches the off-exchange (FINRA TRF) tape for a ticker. DESCRIPTIVE ONLY, no measured edge:\n"
                "1. Window: latest <=10k regular-session trades (a tail of the session, minutes reported).\n"
                "2. Volume clusters: price levels with the most off-exchange volume (not validated support/resistance).\n"
                "3. Largest prints: >=1,000 shares and >=$250k.\n"
                "4. Inferred buy/sell lean (NBBO quote rule, tick-rule fallback; midpoint prints unclassified)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'NVDA', 'AAPL', 'SPY')",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_sec_filings",

            "description": (
                "Queries official U.S. SEC EDGAR records for a company:\n"
                "1. Recent Filings: 10-K (Annual), 10-Q (Quarterly), 8-K (Material Events/Dilution), Form 4 (Insider Transactions) with direct SEC.gov URLs.\n"
                "2. XBRL GAAP Financial Facts: Trailing 4 quarters of verified Revenue, Operating Income, Net Income, Cash & Equivalents, and Long-Term Debt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'AVGO', 'FLY', 'AAPL')",
                    },
                    "form_type": {
                        "type": "string",
                        "enum": ["ALL", "10-K", "10-Q", "8-K", "4"],
                        "description": "Form filter preference (default: 'ALL')",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of recent filings to return (default: 5)",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction instruction for the external fast summarizer (e.g. 'extract Q4 revenue/EPS guidance, ATM dilution/offerings, cash vs debt maturities, and insider Form 4 sales verbatim').",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_earnings_release",
            "description": (
                "Fetches the OFFICIAL earnings press release (Exhibit 99.1) from the most recent "
                "8-K filing with Item 2.02 (Results of Operations) directly from SEC EDGAR. "
                "Returns verbatim GAAP Revenue, EPS, Net Income, segment breakdowns, and management guidance "
                "(heavy releases are distilled verbatim by an external fast model per your `focus` instruction). "
                "USE THIS — not search_web or your training data — whenever asking about actual reported earnings."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'GOOGL', 'NOW', 'MSFT')",
                    },
                    "focus": {
                        "type": "string",
                        "description": "Optional extraction directive for the external fast summarizer (e.g. 'extract revenue, EPS, gross margin, next-quarter guidance range, and segment growth verbatim').",
                    },
                },
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_prediction_market",
            "description": "Queries Kalshi prediction markets for implied probabilities (odds) on macro events, earnings, and other binary outcomes. Use when the user asks about market expectations, prediction market odds, or probability of macro events (e.g. Fed rate decisions, CPI, recession).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query for Kalshi markets (e.g. 'Fed rate July 2026', 'CPI June', 'Apple earnings'). Matches against active market titles.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "invoke_skill",
            "description": (
                "Consults specialized institutional trading skill cards, execution timing gates, post-mortem empirical lessons, "
                "options spread architecture, and catastrophe risk controls. You can invoke this tool multiple times (N times) "
                "to retrieve specific tactical rules and historical precedents before finalizing your decision."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": (
                            "Name of the skill to invoke. Available: "
                            "'execution_timing_gates' (Midday lull 11:15-12:45 MT filter, power hour index momentum exception), "
                            "'postmortem_learnings' (Empirical win/loss patterns and edge from session audits), "
                            "'catastrophe_risk_controls' (Hard 1.25x ATR stop cap, trailing discipline, circuit breakers), "
                            "'options_spread_architect' (IV rank mapping, debit vs credit spreads, strike geometry), "
                            "'weinstein_stage_rules' (Stage 1-5 definitions, 20 EMA/200 SMA confluence), "
                            "or 'list' to see all available skills."
                        ),
                    },
                    "topic": {
                        "type": "string",
                        "description": "Optional specific focus or question (e.g., '11:45 MT entry on QQQ', '1.25x ATR stop cap', 'Stage 4 declining rule').",
                    },
                },
                "required": ["skill_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_python_code",
            "description": (
                "Executes arbitrary Python code in a secure sandboxed environment with read-only market data. "
                "Preloads pandas as pd, numpy as np, the 300-bar dataframe `df`, `df_daily`, `df_intraday`, "
                "and Data Window `dw`. Use print(...) to output calculated quantitative values. "
                "Has a 5-second timeout and security filter."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "The Python code snippet to execute. Must use print(...) to output results.",
                    },
                    "ticker": {
                        "type": "string",
                        "description": "The stock ticker symbol (e.g. 'GOOGL')",
                    },
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evaluate_entry_candidates",
            "description": (
                "Deterministic, live-refreshed entry evaluation. Returns in-zone scanner candidates ranked with the engine's R:R, "
                "live spot, distance to entry, and the anti-chase verdict (ENTER / LIMIT ONLY / NO ENTRY AT MARKET). "
                "Use for 'which stocks are good to enter', 'which stocks are oversold and can enter', or any entry decision. "
                "Present the output verbatim; do not recompute R:R or claim a setup is in-zone without it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "posture": {"type": "string", "enum": ["all", "oversold", "pullback", "earnings", "mover"], "description": "Signal lane filter (default all)."},
                    "days": {"type": "integer", "description": "Lookback window in days (default 5)."},
                    "cap": {"type": "integer", "description": "Max rows to evaluate (default 8)."},
                    "min_rr": {"type": "number", "description": "Minimum engine R:R at signal (e.g. 2.0)."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_open_signals",
            "description": (
                "Deterministic open scanner signals from the research DB (RSI2, R:R setups, earnings drift) with entry zone, stop, T1, "
                "last stored spot, R:R at market, PB gate, and IN_ZONE status. Use for 'which stocks are oversold and can enter', "
                "'which stocks can I buy on pullback', or any 'what is actionable' question. posture='oversold' selects the RSI2 lane; "
                "posture='pullback' selects R:R setups; posture='earnings' selects earnings drift. Set in_zone_only=True to keep only "
                "signals whose last stored spot is inside the entry band. Verify spot with get_realtime_quote before acting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "posture": {"type": "string", "enum": ["all", "oversold", "pullback", "earnings", "mover"], "description": "Signal lane filter (default all)."},
                    "in_zone_only": {"type": "boolean", "description": "Only signals whose last stored spot is inside the entry band."},
                    "days": {"type": "integer", "description": "Lookback window in days (default 5)."},
                    "cap": {"type": "integer", "description": "Max rows per lane (default 15)."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_watchlist_decisions",
            "description": (
                "Active Watchlist rows joined to the deep-research decision label: BUY ON PULLBACK, BUY NOW, "
                "WAIT FOR CONFIRMATION, AVOID, HOLD, TRIM, SELL ON RALLY, SELL NOW. Returns ticker, date, status, "
                "verdict, lane, entry zone, stop, T1, spot and R:R. Use for 'provide me the stocks to buy on pullback', "
                "'show me the AVOID list', 'what is armed/stalking', or any question that maps to the Watchlist "
                "DECISION/ACTION filters. Do not substitute scanner signals for this report-level action."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Decision label filter, e.g. 'BUY ON PULLBACK', 'BUY NOW', 'WAIT', 'AVOID', 'HOLD', 'TRIM', 'SELL ON RALLY' (default ALL)."},
                    "verdict": {"type": "string", "description": "Watchlist verdict filter, e.g. ENTER, ARMED, STALK, WATCH, HOLD, TRIM, SKIP (default ALL)."},
                    "status": {"type": "string", "description": "Execution status filter, e.g. IN_ZONE, STALKING, IN_TRADE, TARGET_HIT, INVALIDATED (default ALL)."},
                    "lane": {"type": "string", "description": "Setup lane filter, e.g. RR_SETUP, CODE20, OVERSOLD, COIL, LONG_TERM_COMPOUNDER (default ALL)."},
                    "cap": {"type": "integer", "description": "Max rows (default 30)."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_schwab_screener",
            "description": (
                "Reads the Schwab 1000 screener manifest (schwab_survivors.json / short_survivors.json) for a date. "
                "Filter setups by side ('long', 'short', 'both'), technical posture ('oversold', 'dip_buy', 'pullback', 'breakout', 'short_stall', 'all'), "
                "or minimum priority score. If the manifest is missing it reports that NO screener run exists for the date; "
                "it never reads survivors.json, which is the research queue (watch_runaway / mover rows), not screener output. "
                "Set trigger_new_scan=True to dispatch a fresh live scan across the Schwab 1000 universe."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "side": {
                        "type": "string",
                        "enum": ["long", "short", "both"],
                        "description": "Screener side (default: 'long')",
                    },
                    "posture": {
                        "type": "string",
                        "enum": ["all", "oversold", "dip_buy", "pullback", "breakout", "short_stall"],
                        "description": "Specific technical setup posture: 'oversold' (Connors Extreme Reversal Z0-Z3 / oversold movers), 'dip_buy' (open runway bases), 'pullback' (20 EMA continuation stalking), 'breakout' (volume expansion), 'short_stall' (ceiling rejection stalls).",
                    },
                    "min_score": {
                        "type": "number",
                        "description": "Minimum priority score filter (e.g. 50.0 or 70.0 for high priority)",
                    },
                    "top": {
                        "type": "integer",
                        "description": "Maximum number of candidates to return (default: 10)",
                    },
                    "trigger_new_scan": {
                        "type": "boolean",
                        "description": "If true, triggers an immediate fresh scan across all 983 Schwab 1000 stocks in the background.",
                    },
                    "autonomous": {
                        "type": "boolean",
                        "description": "If triggering a new scan, whether to automatically dispatch top high-priority setups into deep research.",
                    },
                },
                "required": [],
            },
        },
    },
]


def run_quantitative_plugin_tool(ticker: str, plugin_name: str = "all", date_str: str = None, is_independent: bool = False) -> str:
    """Executes quantitative analytics plugins on demand for the LLM."""
    if is_independent:
        return "not available in independent mode"
    import pandas as pd
    import json
    from src.plugins.plugin_manager import plugin_manager

    ticker = ticker.upper()
    date_str = date_str or time.strftime("%Y-%m-%d")

    chart_dir = config.BASE_DIR / "data" / "raw" / date_str / ticker
    csv_path = chart_dir / f"{ticker}_datawindow.csv"
    dw_path = chart_dir / f"{ticker}_datawindow.json"

    for cand in [
        config.BASE_DIR / "data" / "raw" / date_str / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "raw" / date_str / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / "_DEEP_RESEARCH" / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / "force" / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / ticker / f"{ticker}_datawindow.csv",
    ]:
        if cand.exists():
            csv_path = cand
            dw_cand = cand.parent / f"{ticker}_datawindow.json"
            if dw_cand.exists():
                dw_path = dw_cand
            break

    p_key = plugin_name.lower().strip().replace("-", "_").replace(" ", "_")
    if p_key in ("orderflow", "order_flow_plugin"):
        p_key = "order_flow"
    elif p_key in ("squeeze", "squeeze_expansion_plugin"):
        p_key = "squeeze_expansion"
    elif p_key in ("earnings", "earnings_history_plugin"):
        p_key = "earnings_history"
    elif p_key in ("htf", "htf_confluence_plugin"):
        p_key = "htf_confluence"
    elif p_key in ("candlesticks", "candlestick", "patterns", "candles", "candle", "candlestick_patterns_plugin"):
        p_key = "candlestick_patterns"
    elif p_key in ("tastytrade", "tasty", "iv", "volatility", "tastytrade_volatility", "tastytrade_plugin"):
        p_key = "tastytrade_volatility"
    elif p_key in ("monte_carlo", "montecarlo", "mc", "sim", "simulation", "monte_carlo_plugin"):
        p_key = "monte_carlo"
    elif p_key in ("schwab", "schwab_analytics", "schwab_plugin", "schwab_holdings", "schwab_flow"):
        p_key = "schwab_analytics"
    elif p_key in ("options_skew_gex", "skew_gex", "gex", "gamma", "options_gex", "options_skew", "options_skew_gex_plugin"):
        p_key = "options_skew_gex"
    elif p_key in ("valuation", "fair_value", "dcf", "valuation_plugin"):
        p_key = "valuation"
    elif p_key in ("grounded", "web_grounding", "grounded_search", "grounded_search_plugin", "search_ground"):
        p_key = "grounded_search"

    if not csv_path.exists():
        if p_key in ("options_skew_gex", "tastytrade_volatility", "schwab_analytics", "valuation", "grounded_search"):
            df = pd.DataFrame()
            dw = {}
        else:
            return f"Error: No historical datawindow.csv found for {ticker} on {date_str}."
    else:
        df = pd.read_csv(csv_path) if csv_path.exists() else pd.DataFrame()
        dw = json.loads(dw_path.read_text(encoding="utf-8")) if dw_path.exists() else {}

    if p_key == "all":
        res = plugin_manager.run_all(ticker, df, dw)
    else:
        plugin = plugin_manager.get_plugin(p_key)
        if not plugin:
            return f"Error: Unknown plugin '{plugin_name}'. Available: {list(plugin_manager._plugins.keys())}"
        res = plugin.run(ticker, df, dw)

    if "_monte_carlo_markdown" in res:
        return res["_monte_carlo_markdown"]

    lines = [f"### Quantitative Plugin Results for {ticker} [Plugin: {p_key}]"]
    for k, v in res.items():
        if isinstance(v, list):
            lines.append(f"- **{k}**:")
            for item in v:
                lines.append(f"  • {item}")
        elif isinstance(v, dict):
            lines.append(f"- **{k}**:")
            for sub_k, sub_v in v.items():
                lines.append(f"  • {sub_k}: {sub_v}")
        else:
            lines.append(f"- **{k}**: {v}")

    return "\n".join(lines)


def query_schwab_screener_tool(
    side: str = "long",
    posture: str = "all",
    min_score: float = 0.0,
    top: int = 10,
    trigger_new_scan: bool = False,
    autonomous: bool = False,
    date_str: str = None,
) -> str:
    """Queries or triggers the Schwab 1000 screener engine across 983 stocks."""
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src import config
    from src.ui.state import _SCHWAB_SCAN_STATE

    date_str = date_str or datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    output_lines = []

    if trigger_new_scan:
        try:
            from src.ui.routes.screener import trigger_schwab_screener_scan, SchwabScanRequest
            if _SCHWAB_SCAN_STATE.get("running"):
                output_lines.append(f"⚡ **A Schwab 1000 scan is already active in the background** (Side: {_SCHWAB_SCAN_STATE.get('side', '').upper()}).")
            else:
                req = SchwabScanRequest(top=top, side=side, autonomous=autonomous, date=date_str)
                trigger_schwab_screener_scan(req)
                scan_type = "Autonomous Scan & Research" if autonomous else "Constituent Scan"
                output_lines.append(f"🚀 **Triggered on-demand Schwab 1000 {scan_type}** ({side.upper()} side, top {top}) across 983 stocks in the background.\n")
        except Exception as e_scan:
            output_lines.append(f"⚠️ Failed to trigger scan: {e_scan}\n")

    # Screener manifests only. survivors.json is the research queue:
    # alert_db._sync_to_survivors_file appends watch_runaway rows to it, so it must
    # never be presented as a screener result (that is how chat reported 196 queue
    # names as "10 MONITOR candidates").
    raw_dir = config.BASE_DIR / "data" / "raw" / date_str
    side_lower = (side or "long").lower()
    manifest_specs = []
    if side_lower in ("long", "both"):
        manifest_specs.append(("LONG", raw_dir / "schwab_survivors.json"))
    if side_lower in ("short", "both"):
        manifest_specs.append(("SHORT", raw_dir / "short_survivors.json"))

    all_candidates = []
    missing = []
    loaded = []
    for scan_side, fpath in manifest_specs:
        if not fpath.exists():
            missing.append(fpath.name)
            continue
        try:
            c_list = json.loads(fpath.read_text(encoding="utf-8"))
            if isinstance(c_list, list):
                for c in c_list:
                    if isinstance(c, dict):
                        c["_scan_side"] = scan_side
                        all_candidates.append(c)
                loaded.append(f"{fpath.name} ({len(c_list)} rows)")
        except Exception as e:
            output_lines.append(f"⚠️ Could not read {fpath.name}: {e}")

    try:
        from src.screener.continuous_screener_daemon import get_continuous_screener_status
        _st = get_continuous_screener_status() or {}
    except Exception:
        _st = {}
    status_line = (
        f"last_scan={_st.get('last_scan_time') or 'never'} | scan_count={_st.get('scan_count', 0)} | "
        f"market_hours={_st.get('market_hours')} | paused={_st.get('paused')} | "
        f"status={_st.get('last_status') or 'unknown'}"
    )

    if not all_candidates:
        latest = ""
        try:
            dates = sorted(
                [d.name for d in (config.BASE_DIR / "data" / "raw").glob("202*")
                 if (d / "schwab_survivors.json").exists() or (d / "short_survivors.json").exists()],
                reverse=True,
            )
            if dates:
                latest = f"\n- Latest screener manifest on disk: {dates[0]}"
        except Exception:
            pass
        output_lines.append(
            f"### ⚠️ NO SCHWAB SCREENER MANIFEST FOR {date_str}\n"
            f"- Missing: {', '.join(missing) or 'manifest'}\n"
            f"- Continuous screener: {status_line}{latest}\n"
            f"- This is NOT a scan result. survivors.json is the research queue (watch_runaway / mover rows), "
            f"not screener output; it is deliberately not read here.\n"
            f"- Do not describe a screener run, candidates, MONITOR tags, or 'no edge' from this. "
            f"Say no screener run exists for the date."
        )
        return "\n".join(output_lines)

    posture_clean = (posture or "all").lower().strip()
    filtered = []
    seen_syms = set()

    for c in all_candidates:
        if not isinstance(c, dict):
            continue
        sym = (c.get("Symbol") or c.get("Ticker") or "").upper()
        if not sym or sym in seen_syms:
            continue

        score = float(c.get("priority_score") or c.get("buy_score") or c.get("sell_score") or 0.0)
        if min_score > 0 and score < min_score:
            continue

        setup_str = str(c.get("screener_setup") or c.get("setup_posture") or c.get("lane") or "").upper()
        is_rev = bool(c.get("is_extreme_reversal", False))
        rev_z = float(c.get("rev_zone_long") or c.get("rev_zone_short") or 0.0)
        crsi = float(c.get("crsi_3", 50.0)) if c.get("crsi_3") is not None else 50.0

        if posture_clean in ("oversold", "reversal"):
            if not (is_rev or rev_z > 0 or "OVERSOLD" in setup_str or "DIP BUY" in setup_str or "REVERSAL" in setup_str or crsi <= 25):
                continue
        elif posture_clean in ("dip_buy", "runway"):
            if not ("DIP BUY" in setup_str or "RUNWAY" in setup_str):
                continue
        elif posture_clean in ("pullback", "continuation", "20_ema"):
            if not ("PULLBACK" in setup_str or "20 EMA" in setup_str):
                continue
        elif posture_clean in ("breakout", "mover"):
            if not ("BREAKOUT" in setup_str or "MOVER" in setup_str):
                continue
        elif posture_clean in ("short_stall", "exhaustion", "ceiling"):
            if not ("STALL" in setup_str or "CEILING" in setup_str or "REJECTION" in setup_str):
                continue

        seen_syms.add(sym)
        filtered.append(c)

    filtered = sorted(
        filtered,
        key=lambda x: (
            float(x.get("priority_score") or x.get("buy_score") or 0.0),
            bool(x.get("pb_funnel", False)),
            bool(x.get("is_extreme_reversal", False)),
        ),
        reverse=True,
    )[:top]

    if not filtered:
        output_lines.append(
            f"No screener candidates matched posture='{posture}', side='{side}', min_score={min_score} "
            f"in {', '.join(loaded)} on {date_str} ({status_line})."
        )
        return "\n".join(output_lines)

    output_lines.append(
        f"### 🎯 Schwab 1000 Screener Candidates ({side.upper()} | Posture: {posture.upper()} | Date: {date_str})\n"
        f"Source: {', '.join(loaded)} | Continuous screener: {status_line}"
    )
    output_lines.append("| Ticker | Side | Price | Entry | Stop | T1 | Score | PB | Stage | Setup | Edge |")
    output_lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

    for c in filtered:
        sym = c.get("Symbol") or c.get("Ticker") or c.get("symbol") or ""
        cand_side = c.get("_scan_side", "LONG")
        px = f"${float(c.get('price', 0)):.2f}" if c.get('price') else "—"
        setup = c.get("screener_setup") or c.get("setup_posture") or c.get("lane") or "—"
        stg = f"Stage {c.get('weinstein_stage')}" if c.get('weinstein_stage') else "—"
        entry_px = c.get("support_level") if cand_side == "LONG" else c.get("ceiling_level")
        entry = f"${float(entry_px):.2f}" if entry_px else "—"
        stop = f"${float(c.get('stop_level', 0)):.2f}" if c.get('stop_level') else "—"
        t1 = f"${float(c.get('target_level', 0)):.2f}" if c.get('target_level') else "—"
        sc = f"{float(c.get('priority_score', 0)):.1f}" if c.get('priority_score') else "—"
        pb = "PB" if c.get("pb_funnel") else ("no-PB" if c.get("pb_funnel") is False else "—")

        edge_notes = []
        if c.get("is_extreme_reversal") or (c.get("rev_zone_long") or 0) > 0:
            edge_notes.append(f"Connors Z{int(c.get('rev_zone_long', 0))} Reversal")
        if c.get("nr7"):
            edge_notes.append("NR7 Squeeze")
        tt = c.get("tastytrade") or {}
        if isinstance(tt, dict) and tt.get("iv_rank") is not None:
            edge_notes.append(f"IVR {float(tt['iv_rank']):.0f}%")
        edge_str = ", ".join(edge_notes) or str(c.get("lane") or "—")

        output_lines.append(
            f"| **${sym}** | {cand_side} | {px} | {entry} | {stop} | {t1} | {sc} | {pb} | {stg} | {setup} | {edge_str} |"
        )

    return "\n".join(output_lines)


def get_open_signals_tool(posture: str = "all", in_zone_only: bool = False, days: int = 5, cap: int = 15) -> str:
    """Deterministic open scanner signals (RSI2, R:R setups, earnings drift) with in-zone status.

    For 'which stocks are oversold and can enter' this is the measured lane, not the screener manifest.
    """
    from src.ui.services.copilot_context import _build_scanner_signals_context

    out = _build_scanner_signals_context(days=days, cap=cap, posture=posture, in_zone_only=in_zone_only, refresh_spot=True)
    if not out:
        return (
            f"No open deterministic scanner signals for posture='{posture}', in_zone_only={in_zone_only} "
            f"in the last {days} days. For the screener's Connors Z0-Z3 oversold lane, call "
            f"query_schwab_screener(posture='oversold'); if that manifest is missing, no screener run exists."
        )
    return out


def evaluate_entry_candidates_tool(posture: str = "all", days: int = 5, cap: int = 8, min_rr: float = 0.0) -> str:
    """Deterministic, live-refreshed entry evaluation: rank in-zone scanner candidates with the engine's R:R."""
    from src.ui.services.copilot_context import _open_signal_rows

    rows = _open_signal_rows(days=days, cap=cap, posture=posture, refresh_spot=True)
    if not rows:
        return "No open scanner signals for the requested lane."

    def _rank(r):
        return (r["zone_state"] == "IN_ZONE", r["rr_signal"] or 0.0, bool(r["pb_funnel"]))

    lines = ["### 🎯 DETERMINISTIC ENTRY EVALUATION (live-refreshed quotes)"]
    for r in sorted(rows, key=_rank, reverse=True):
        rr = r["rr_signal"]
        if rr is not None and rr < min_rr:
            continue
        state = r["zone_state"]
        if r["pb_funnel"] is False:
            verdict = "NO ENTRY (no-PB measured exclusion)"
        elif state == "IN_ZONE":
            verdict = "ENTER (in-zone)" if rr is None or rr >= 2.0 else "LIMIT ONLY (R:R < 2.0 at market)"
        elif state == "BELOW_STOP":
            verdict = "INVALIDATED (below stop)"
        else:
            verdict = "NO ENTRY AT MARKET (outside zone)"
        spot = r["spot"]
        dist = r["dist_to_entry_pct"]
        rr_str = f"{rr:.2f}" if rr is not None else "—"
        spot_str = f"${spot:.2f}" if spot else "unknown"
        dist_str = f"{dist:+.1f}%" if dist is not None else "—"
        lines.append(
            f"- {r['ticker']} {r['date']}: {state} | {verdict} | entry {r['entry_low'] or 0:.2f}-{r['entry_high'] or 0:.2f}, "
            f"stop {r['stop'] or 0:.2f}, T1 {r['target_1'] or 0:.2f}, spot {spot_str}, {dist_str} vs entry, "
            f"R:R@signal {rr_str}, PB {r['pb_funnel']}, gate {r['gate_status']}, lane {r['lane']}"
        )
    if len(lines) == 1:
        return "No in-zone candidates clearing the requested R:R floor after live refresh."
    return "\n".join(lines)


def get_watchlist_decisions_tool(action: str = "ALL", verdict: str = "ALL", status: str = "ALL",
                                 lane: str = "ALL", cap: int = 30) -> str:
    """Active Watchlist rows joined to the report decision label (BUY ON PULLBACK, AVOID, ...)."""
    from src.ui.routes.watchlist import get_watch_targets

    data = get_watch_targets(refresh=False) or {}
    rows = data.get("targets") or []

    def _norm(v: Any) -> str:
        return " ".join(str(v or "").upper().replace("_", " ").split())

    def _match(val: Any, want: str) -> bool:
        if not want or want == "ALL":
            return True
        v = _norm(val)
        return bool(v) and (v == want or v.startswith(want) or want in v)

    action_u, verdict_u, status_u, lane_u = _norm(action), _norm(verdict), _norm(status), _norm(lane)
    out = []
    for t in rows:
        if not _match(t.get("decision_label"), action_u):
            continue
        if not _match(t.get("verdict"), verdict_u):
            continue
        if not _match(t.get("status"), status_u):
            continue
        if not _match(t.get("setup_lane"), lane_u):
            continue
        out.append(t)

    if not out:
        return (
            f"No active Watchlist rows match action='{action}', verdict='{verdict}', "
            f"status='{status}', lane='{lane}'."
        )
    out = out[:max(1, min(int(cap or 30), 100))]
    lines = [f"### 🎯 WATCHLIST DECISIONS (action={action_u}, verdict={verdict_u}, status={status_u}, lane={lane_u})"]
    for t in out:
        try:
            rr = f"{float(t.get('rr_ratio')):.2f}" if t.get("rr_ratio") not in (None, "") else "--"
        except (TypeError, ValueError):
            rr = "--"
        lines.append(
            f"- {t.get('ticker')} {t.get('date')} | status={t.get('status')} | verdict={t.get('verdict')} | "
            f"action={t.get('decision_label') or '--'} | lane={t.get('setup_lane') or '--'} | "
            f"entry {float(t.get('entry_zone_low') or 0):.2f}-{float(t.get('entry_zone_high') or 0):.2f} | "
            f"stop {float(t.get('tactical_stop') or 0):.2f} | T1 {float(t.get('target_1') or 0):.2f} | "
            f"spot {float(t.get('last_price') or 0):.2f} | R:R {rr}"
        )
    return "\n".join(lines)


def execute_python_code_tool(code: str, ticker: str = "AMD", date_str: str = None, is_independent: bool = False) -> str:
    """Safely executes a Python code snippet with pre-loaded read-only df, df_daily, df_intraday, dw, and math/pandas modules with a 5-second timeout."""
    import io
    import sys
    import math
    import json
    import concurrent.futures
    import numpy as np
    import pandas as pd
    from datetime import datetime

    # Security check: Block destructive OS commands, network calls, or file modifications
    forbidden_terms = [
        "os.system", "os.remove", "os.rmdir", "shutil.rmtree", "subprocess", "socket",
        "write_text", "to_csv", "__import__('os')", "open(", "eval(", "exec(",
        "__import__", "requests", "urllib", "http.client",
    ]
    for term in forbidden_terms:
        if term in code:
            return f"Security Error: '{term}' is not permitted in the quantitative sandbox."

    ticker = (ticker or "AMD").upper()
    date_str = date_str or time.strftime("%Y-%m-%d")

    csv_name = f"{ticker}_datawindow_independent.csv" if is_independent else f"{ticker}_datawindow.csv"
    dw_name = f"{ticker}_datawindow_independent.json" if is_independent else f"{ticker}_datawindow.json"

    # Locate datawindow.csv and datawindow.json strictly for date_str
    chart_dir = config.BASE_DIR / "data" / "raw" / date_str / ticker
    csv_path = chart_dir / csv_name
    dw_path = chart_dir / dw_name

    if not csv_path.exists():
        triage_date_dir = config.BASE_DIR / "data" / "triage" / date_str
        for sub in ["_DEEP_RESEARCH", "force", ""]:
            cand = triage_date_dir / sub / ticker / csv_name if sub else triage_date_dir / ticker / csv_name
            if cand.exists():
                csv_path = cand
                dw_path = cand.parent / dw_name
                break

    if not csv_path.exists():
        triage_root = config.BASE_DIR / "data" / "triage"
        for d in sorted(triage_root.glob("*/"), reverse=True):
            for sub in ["_DEEP_RESEARCH", "force", ""]:
                cand = d / sub / ticker / csv_name if sub else d / ticker / csv_name
                if cand.exists():
                    csv_path = cand
                    dw_path = cand.parent / dw_name
                    break

    df = pd.read_csv(csv_path) if csv_path.exists() else pd.DataFrame()
    dw = json.loads(dw_path.read_text(encoding="utf-8")) if dw_path.exists() else {}

    if is_independent and not df.empty:
        allowlist = {"time", "date", "open", "high", "low", "close", "volume"}
        keep_cols = [c for c in df.columns if c.lower() in allowlist]
        df = df[keep_cols]
        dw = {}

    # Preload df_daily and df_intraday from live Schwab candle service.
    # CRITICAL: wrap in a strict timeout — fetch_candles can block indefinitely on
    # network errors (Schwab auth refresh, slow Wi-Fi). The 5s exec-sandbox timeout
    # does NOT cover this setup phase, so we gate it separately.
    df_daily = pd.DataFrame()
    df_intraday = pd.DataFrame()
    try:
        from src.tracking.candle_service import fetch_candles
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _preload_ex:
            _preload_future = _preload_ex.submit(fetch_candles, ticker, "5m", 5)
            try:
                candle_res = _preload_future.result(timeout=4.0)
                if candle_res.get("df_daily") is not None and not candle_res["df_daily"].empty:
                    df_daily = candle_res["df_daily"].copy(deep=True)
                if candle_res.get("df_intraday") is not None and not candle_res["df_intraday"].empty:
                    df_intraday = candle_res["df_intraday"].copy(deep=True)
            except concurrent.futures.TimeoutError:
                logger.debug(f"Candle preload timed out for sandbox {ticker} — running without live candles")
    except Exception as e_c:
        logger.debug(f"Could not preload live candles into sandbox for {ticker}: {e_c}")

    if df_daily.empty and not df.empty:
        df_daily = df.copy(deep=True)

    if not df_daily.empty and "date" in df_daily.columns:
        try:
            if not isinstance(df_daily.index, pd.DatetimeIndex):
                dt_idx = pd.to_datetime(df_daily["date"], errors="coerce")
                if not dt_idx.isna().all():
                    df_daily.index = dt_idx
        except Exception:
            pass

    if not df.empty and any(c in df.columns for c in ("date", "time")):
        try:
            c_name = "date" if "date" in df.columns else "time"
            if not isinstance(df.index, pd.DatetimeIndex):
                dt_idx = pd.to_datetime(df[c_name], errors="coerce")
                if not dt_idx.isna().all():
                    df.index = dt_idx
        except Exception:
            pass

    try:
        import scipy
        import scipy.stats as stats
    except ImportError:
        scipy = None
        stats = None

    try:
        import talib
    except ImportError:
        talib = None

    # Sandbox environment with read-only copies
    sandbox_globals = {
        "pd": pd,
        "np": np,
        "scipy": scipy,
        "stats": stats,
        "talib": talib,
        "math": math,
        "json": json,
        "datetime": datetime,
        "df": df.copy(deep=True),
        "df_daily": df_daily.copy(deep=True),
        "df_intraday": df_intraday.copy(deep=True),
        "dw": json.loads(json.dumps(dw)),
        "ticker": ticker,
        "print": print,  # overridden inside _run_sandbox with thread-safe version
    }

    def _run_sandbox():
        stdout_buf = io.StringIO()

        # Thread-safe print: write directly into the buffer rather than redirecting
        # the shared sys.stdout global (which is NOT thread-safe and causes silent
        # output loss when multiple tool calls run concurrently).
        def _sandbox_print(*args, sep=" ", end="\n", **kwargs):
            stdout_buf.write(sep.join(str(a) for a in args) + end)

        sandbox_globals["print"] = _sandbox_print

        try:
            exec(code, sandbox_globals)
            output = stdout_buf.getvalue()
            if not output.strip():
                output = "(Code executed successfully with no print output. Tip: Use print(...) to return calculated values.)"
            return output.strip()
        except Exception as exec_err:
            raise exec_err

    # Strict 5.0-second timeout
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_run_sandbox)
        try:
            return future.result(timeout=5.0)
        except concurrent.futures.TimeoutError:
            return "Execution Timeout Error: Python execution exceeded 5.0 second sandbox limit."
        except Exception as e:
            return f"Python Execution Error: {type(e).__name__}: {str(e)}"


def fetch_historical_zone_and_regime_analytics_tool(ticker: str, lookback_bars: int = 60, date_str: str = None, is_independent: bool = False) -> str:
    """Computes on-demand deep historical analytics from datawindow.csv for the LLM brain."""
    if is_independent:
        return "not available in independent mode"
    import pandas as pd
    ticker = ticker.upper()
    date_str = date_str or time.strftime("%Y-%m-%d")
    chart_dir = config.BASE_DIR / "data" / "raw" / date_str / ticker
    csv_path = chart_dir / f"{ticker}_datawindow.csv"
    for cand in [
        config.BASE_DIR / "data" / "raw" / date_str / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "raw" / date_str / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / "_DEEP_RESEARCH" / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / "force" / ticker / f"{ticker}_datawindow.csv",
        config.BASE_DIR / "data" / "triage" / date_str / ticker / f"{ticker}_datawindow.csv",
    ]:
        if cand.exists():
            csv_path = cand
            break

    if not csv_path.exists():
        return f"Error: No historical datawindow.csv found for {ticker} on {date_str}."

    df = pd.read_csv(csv_path)
    if df.empty:
        return f"Error: Empty CSV for {ticker}."

    lines = [f"### Quantitative Zone & Regime Analytics for {ticker} (Lookback: {lookback_bars} bars)"]
    curr_c = float(df['close'].iloc[-1]) if 'close' in df.columns else 0.0
    lines.append(f"- Current Price: ${curr_c:.2f}")

    # 1. Zone Analytics
    z_bot = float(df['Long Entry Zone Bot'].iloc[-1]) if 'Long Entry Zone Bot' in df.columns else 0.0
    z_top = float(df['Long Entry Zone Top'].iloc[-1]) if 'Long Entry Zone Top' in df.columns else 0.0
    if z_bot > 0 and z_top > 0 and 'low' in df.columns and 'high' in df.columns:
        in_zone = (df['low'] <= z_top) & (df['high'] >= z_bot)
        consec_zone = 0
        for z in reversed(in_zone):
            if z: consec_zone += 1
            else: break
        touches = int(in_zone.tail(lookback_bars).sum())
        lines.append(f"- Long Entry Zone: ${z_bot:.2f} – ${z_top:.2f}")
        lines.append(f"- Consecutive Bars in Zone: {consec_zone}")
        lines.append(f"- Zone Touches in last {lookback_bars} bars: {touches} touches")
        if consec_zone >= 5:
            lines.append("- Dwell Assessment: ⚠️ LINGERING / SATURATED (Support weakening risk)")
        elif consec_zone == 1 and touches <= 3:
            lines.append("- Dwell Assessment: ✅ FRESH RE-TEST (High-conviction buyer defense)")
        elif touches >= 8:
            lines.append("- Dwell Assessment: ⚔️ HEAVILY CONTESTED ZONE (Compression at boundary)")

    # 2. Darvas Base Duration
    if 'Darvas Box Top' in df.columns and 'high' in df.columns:
        box_top = float(df['Darvas Box Top'].iloc[-1])
        if box_top > 0:
            under_box = df['high'] <= box_top
            consec_box = 0
            for u in reversed(under_box):
                if u: consec_box += 1
                else: break
            lines.append(f"- Darvas Base Ceiling: ${box_top:.2f}")
            lines.append(f"- Compression Duration: {consec_box} consecutive bars inside base")
            if consec_box >= 12:
                lines.append(f"- Base Readiness: 🚀 MATURE BASE ({consec_box} bars) — High energy compression ready for expansion")

    # 3. Volume Flow (60-day)
    c_col = next((c for c in df.columns if c.lower() == 'close'), None)
    v_col = next((c for c in df.columns if c.lower() == 'volume'), None)
    if c_col and v_col and len(df) >= 20:
        c_ser = pd.to_numeric(df[c_col], errors='coerce').tail(60)
        v_ser = pd.to_numeric(df[v_col], errors='coerce').tail(60)
        up_vol = float(v_ser[c_ser > c_ser.shift(1)].sum())
        dn_vol = float(v_ser[c_ser < c_ser.shift(1)].sum())
        if dn_vol > 0:
            ratio = round(up_vol / dn_vol, 3)
            lines.append(f"- Volume Accumulation Ratio (60d): {ratio:.3f}x (Up-volume / Down-volume)")
            lines.append(f"- Institutional Flow: {'Institutional Accumulation' if ratio >= 1.15 else 'Institutional Distribution' if ratio <= 0.85 else 'Balanced Flow'}")

    return "\n".join(lines)


def fetch_prior_research_tool(ticker: str, lookback_days: int = 14, date_str: str = None, is_independent: bool = False) -> str:
    """Retrieves the most recent prior research summary and trade plan from reports/<date>/<ticker>_summary.md."""
    if is_independent:
        return "not available in independent mode"
    import re
    from datetime import datetime

    reports_dir = config.BASE_DIR / "reports"
    if not reports_dir.exists():
        return f"No prior research found for {ticker} (reports/ directory does not exist)."

    date_cutoff = date_str or datetime.now().strftime("%Y-%m-%d")
    dates = sorted([d.name for d in reports_dir.glob("202*") if d.is_dir() and d.name < date_cutoff], reverse=True)

    for d in dates[:lookback_days]:
        p = reports_dir / d / f"{ticker}_summary.md"
        if p.exists():
            try:
                text = p.read_text(encoding="utf-8")
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                header = lines[0] if lines else f"# {ticker} | {d}"

                tldr_match = re.search(r"## ⚡ TLDR / EXECUTIVE SUMMARY\s*\n(.*?)(?=\n##|\Z)", text, re.DOTALL)
                tldr = tldr_match.group(1).strip() if tldr_match else ""

                plan_a_match = re.search(r"### Plan A.*?\n(.*?)(?=\n###|\n##|\Z)", text, re.DOTALL)
                plan_a = plan_a_match.group(1).strip() if plan_a_match else ""

                pm_audit_match = re.search(r"## 🧐 SENIOR PM PONYTAIL AUDIT.*?\n(.*?)(?=\n##|\Z)", text, re.DOTALL)
                pm_audit = pm_audit_match.group(1).strip() if pm_audit_match else ""

                try:
                    d_obj = datetime.strptime(d, "%Y-%m-%d")
                    curr_obj = datetime.strptime(date_cutoff, "%Y-%m-%d")
                    days_ago = (curr_obj - d_obj).days
                except Exception:
                    days_ago = "N/A"

                output = [
                    f"### PRIOR RESEARCH SUMMARY FOR {ticker} (From {d} — {days_ago} days ago)",
                    f"**File:** `reports/{d}/{ticker}_summary.md`",
                    f"**Header:** {header}",
                    "",
                    "#### Prior Executive Summary & Verdict:",
                    tldr,
                ]
                if plan_a:
                    output.extend(["", "#### Prior Plan A Levels:", plan_a])
                if pm_audit:
                    output.extend(["", "#### Prior Senior PM Audit & Invalidation Level:", pm_audit])

                return "\n".join(output)
            except Exception as e:
                return f"Error reading prior report for {ticker} from {d}: {e}"

    return f"No prior research found for {ticker} in reports/ prior to {date_cutoff} (looked back {min(len(dates), lookback_days)} dates)."


def format_schwab_positions_tool(ticker: Optional[str] = None) -> str:
    """Format user's real Schwab brokerage portfolio positions into a structured text report for the LLM."""
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions, get_portfolio_summary
        t_clean = (ticker or "").strip().upper()
        if not t_clean or t_clean in ("ALL", "PORTFOLIO", "NONE", "GLOBAL"):
            summary = get_portfolio_summary()
            all_pos = get_portfolio_positions()
            lines = [
                f"### 💼 TOTAL SCHWAB PORTFOLIO SUMMARY (Synced: {summary.get('last_synced', 'Live')}):",
                f"• Total Liquidation Value: **${summary.get('total_liquidation_value', 0.0):,.2f}**",
                f"• Cash Balance: **${summary.get('total_cash_balance', 0.0):,.2f}** | Day P/L: **${summary.get('total_day_pnl', 0.0):+,.2f} ({summary.get('total_day_pnl_pct', 0.0):+.2f}%)**",
                f"• Total Unrealized P/L: **${summary.get('total_unrealized_pnl', 0.0):+,.2f} ({summary.get('total_unrealized_pnl_pct', 0.0):+.2f}%)**",
                f"• Total Positions Count: {len(all_pos)}",
                "",
                "#### Active Holdings by Market Value:",
            ]
            for p in all_pos[:20]:
                sym = p.get("symbol", "")
                qty = float(p.get("quantity") or 0.0)
                mkt_val = float(p.get("market_value") or 0.0)
                unreal = float(p.get("unrealized_profit_loss") or 0.0)
                u_pct = float(p.get("unrealized_profit_loss_pct") or 0.0)
                acct = f"{p.get('account_type', '')} {p.get('account_number_masked', '')}".strip()
                lines.append(f"• **{sym}** ({acct}): {qty:+.2f} units | Mkt Val: ${mkt_val:,.2f} | P/L: ${unreal:+,.2f} ({u_pct:+.1f}%)")
            return "\n".join(lines)
        else:
            schwab_all = get_portfolio_positions(search=t_clean)
            schwab_matches = [
                p for p in schwab_all
                if p.get("underlying_symbol", "").upper() == t_clean or p.get("symbol", "").upper().startswith(t_clean)
            ]
            if not schwab_matches:
                return f"No open Schwab brokerage positions found for {t_clean} in data/schwab_portfolio.db."
            
            lines = [f"### 💼 SCHWAB BROKERAGE POSITIONS FOR ${t_clean}:"]
            total_mkt = sum(float(p.get("market_value") or 0.0) for p in schwab_matches)
            total_unreal = sum(float(p.get("unrealized_profit_loss") or 0.0) for p in schwab_matches)
            total_day = sum(float(p.get("day_profit_loss") or 0.0) for p in schwab_matches)
            lines.append(f"• Total Market Value: **${total_mkt:,.2f}** | Total Unrealized P/L: **${total_unreal:+,.2f}** | Day P/L: **${total_day:+,.2f}**\n")
            for p in schwab_matches:
                acct = f"{p.get('account_type', 'ACCT')} ({p.get('account_number_masked', '')})"
                qty = float(p.get("quantity") or 0.0)
                mkt_val = float(p.get("market_value") or 0.0)
                unreal = float(p.get("unrealized_profit_loss") or 0.0)
                u_pct = float(p.get("unrealized_profit_loss_pct") or 0.0)
                avg_px = float(p.get("average_price") or 0.0)
                curr_px = float(p.get("current_price") or 0.0)
                if p.get("asset_type") == "OPTION":
                    desc = p.get("description") or p.get("symbol")
                    lines.append(f"• [OPTION] {qty:+.0f}x {desc} in {acct} | Avg: ${avg_px:.2f} | Mark: ${curr_px:.2f} | Mkt Val: ${mkt_val:,.2f} | P/L: ${unreal:+,.2f} ({u_pct:+.1f}%)")
                else:
                    lines.append(f"• [EQUITY] {qty:.2f} shares in {acct} | Cost Basis: ${avg_px:.2f}/sh | Price: ${curr_px:.2f} | Mkt Val: ${mkt_val:,.2f} | P/L: ${unreal:+,.2f} ({u_pct:+.1f}%)")
            return "\n".join(lines)
    except Exception as e:
        return f"Error retrieving Schwab positions: {e}"


def format_filled_trades_tool(ticker: Optional[str] = None, days: int = 60) -> str:
    """Format user's real filled and closed Schwab and system trades into a structured report for the LLM."""
    try:
        from src.ui.routes.research import get_ticker_trades_endpoint
        t_clean = (ticker or "").strip().upper()
        if not t_clean or t_clean in ("NONE", "GLOBAL"):
            return "Please specify a ticker symbol (e.g. 'GOOGL', 'AAPL') to fetch filled trade history."

        data = get_ticker_trades_endpoint(t_clean, refresh=False)
        trades = data.get("trades") or []
        summary = data.get("summary") or {}

        if not trades:
            return (
                f"### 💼 FILLED & CLOSED TRADES FOR ${t_clean} (Last {days} Days):\n"
                f"No filled or closed historical executions found for ${t_clean} across linked Schwab brokerage accounts or alert positions "
                "(canceled, replaced, and unfilled orders are excluded)."
            )

        schwab_cnt = summary.get("schwab_trades_count", 0)
        opt_cnt = summary.get("options_trades_count", 0)
        eq_cnt = summary.get("equity_trades_count", 0)

        lines = [
            f"### 💼 VERIFIED FILLED & CLOSED TRADES FOR ${t_clean} (Last {days} Days):",
            f"• Total Completed Fills: **{len(trades)}** ({schwab_cnt} Schwab executions, {opt_cnt} options fills, {eq_cnt} equity fills)",
            f"• Win/Loss (closed AI alerts): {summary.get('wins', 0)}W / {summary.get('losses', 0)}L | Win Rate: {summary.get('win_rate_pct', 0)}%",
            "",
            "#### Execution Ledger (Chronological Fills):",
        ]

        for t in trades[:25]:
            dt = t.get("fill_date") or t.get("date") or "N/A"
            src = t.get("source") or "Schwab Broker"
            asset = t.get("asset_type") or "EQUITY"
            inst = t.get("instruction") or t.get("side") or "TRADE"
            st = t.get("status") or "FILLED"
            qty = t.get("quantity") or 0
            fill_p = f"${float(t['fill_price']):.2f}" if t.get("fill_price") is not None else "N/A"
            notional = f"${float(t['pnl_dollars']):,.2f}" if t.get("pnl_dollars") is not None else (f"${float(t['notional']):,.2f}" if t.get("notional") is not None else "")
            acct = f"({t['account']})" if t.get("account") else ""
            name = t.get("name") or f"{inst} {asset}"
            desc = name.split(":", 1)[1].strip() if ":" in name else name
            notes = t.get("notes") or ""

            bullet = f"• **{dt}** | `{st}` {asset} **{inst}** {acct}: {qty}x {desc} @ {fill_p}"
            if notional:
                bullet += f" (Notional: {notional})"
            if notes:
                bullet += f" — {notes}"
            lines.append(bullet)

        if len(trades) > 25:
            lines.append(f"... and {len(trades) - 25} earlier filled executions.")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error in format_filled_trades_tool: {e}", exc_info=True)
        return f"Error retrieving filled trades for {ticker}: {e}"


def fetch_darkpool_levels_tool(ticker: str) -> str:
    """Fetch on-demand off-exchange / Dark Pool volume clusters and signature blocks."""
    try:
        from src.data.darkpool import format_darkpool_block
        return format_darkpool_block(ticker)
    except Exception as e:
        return f"Dark pool levels unavailable for {ticker}: {e}"


def invoke_skill(skill_name: str, topic: str = "") -> dict:
    """Reads and returns an institutional skill card from skills/ directory."""
    skills_dir = config.BASE_DIR / "skills"
    s_clean = str(skill_name).lower().strip()
    if s_clean.endswith(".md"):
        s_clean = s_clean[:-3]

    if s_clean in ("list", "all", "?", "help", ""):
        available = [f.stem for f in sorted(skills_dir.glob("*.md"))] if skills_dir.exists() else []
        return {"status": "ok", "skills": available, "content": f"Available Skills: {', '.join(available)}"}

    skill_file = skills_dir / f"{s_clean}.md"
    if not skill_file.exists() and skills_dir.exists():
        for f in skills_dir.glob("*.md"):
            if s_clean in f.stem or f.stem in s_clean:
                skill_file = f
                break

    if not skill_file.exists():
        available = [f.stem for f in sorted(skills_dir.glob("*.md"))] if skills_dir.exists() else []
        return {"status": "error", "error": f"Skill '{skill_name}' not found. Available skills: {', '.join(available)}", "skills": available, "content": ""}

    try:
        content = skill_file.read_text(encoding="utf-8")
        return {"status": "success", "skill_name": skill_file.stem, "topic": topic, "content": content}
    except Exception as e:
        return {"status": "error", "error": f"Error reading skill '{skill_name}': {e}", "content": ""}


def execute_tool_call(tool_call, date_str: str = None, is_independent: bool = False, chat_ticker: Optional[str] = None):
    """Executes the mapped python function for a given tool call with TTL artifact caching."""
    from src.data.artifact_cache import artifact_cache
    
    function_name = tool_call.function.name
    date_str = date_str or time.strftime("%Y-%m-%d")

    try:
        args = json.loads(tool_call.function.arguments) if tool_call.function.arguments else {}
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse arguments for tool {function_name}: {e}")
        return f"Error: Invalid JSON arguments provided for tool '{function_name}': {str(e)}. Please correct your JSON and try again."

    from src.clients import options_client
    # Chat names its own ticker per call; the research-pipeline global (last researched name) must not rewrite it.
    active_ticker = None if chat_ticker is not None else options_client._ACTIVE_TICKER
    req_ticker = (args.get("ticker") or args.get("symbol") or active_ticker or chat_ticker or "GLOBAL").upper()

    if active_ticker and req_ticker != active_ticker and function_name not in ("search_web", "fetch_prediction_market", "query_schwab_screener"):
        logger.warning(
            f"Cross-contamination guardrail: LLM attempted tool '{function_name}' for ticker '{req_ticker}' "
            f"while researching '{active_ticker}'. Overriding to '{active_ticker}'."
        )
        req_ticker = active_ticker
        args["ticker"] = active_ticker
        if "symbol" in args:
            args["symbol"] = active_ticker

    ticker = req_ticker

    # Check TTL Artifact Cache first
    cache_key = function_name
    if function_name in ("search_web", "fetch_prediction_market"):
        query_raw = str(args.get("query", ""))
        query_slug = re.sub(r'[^\w\-]', '_', query_raw)[:40]
        query_slug = re.sub(r'_+', '_', query_slug).strip('_')
        cache_key = f"{function_name}_{query_slug}" if query_slug else function_name
    elif function_name == "scrape_tradingview_options_finder":
        period_slug = re.sub(r'[^\w\-]', '_', str(args.get("prediction_period", "month"))).strip('_')
        move_slug = re.sub(r'[^\w\-]', '_', str(args.get("expected_move", "5to10")).replace("%", "").replace("+", "").replace("-", "down_")).strip('_')
        cache_key = f"tv_options_{period_slug}_{move_slug}"
    elif function_name == "fetch_options_chain":
        direction_slug = re.sub(r'[^\w\-]', '_', str(args.get("direction", "BOTH")).upper()).strip('_')
        min_dte_slug = re.sub(r'[^\w\-]', '_', str(args.get("min_dte", 14))).strip('_')
        max_dte_slug = re.sub(r'[^\w\-]', '_', str(args.get("max_dte", 60))).strip('_')
        cache_key = f"options_chain_{direction_slug}_{min_dte_slug}_{max_dte_slug}"
    elif function_name == "fetch_gex":
        cache_key = "gex"
    elif function_name in ("fetch_schwab_options_flow", "fetch_options_flow", "get_options_flow"):
        import hashlib
        _flow_sig = json.dumps({k: v for k, v in sorted(args.items()) if k not in ("ticker", "symbol") and v is not None}, sort_keys=True)
        cache_key = "schwab_flow" if _flow_sig == "{}" else f"schwab_flow_{hashlib.md5(_flow_sig.encode('utf-8')).hexdigest()[:8]}"
    elif function_name == "run_quantitative_plugin":
        plugin_slug = re.sub(r'[^\w\-]', '_', str(args.get("plugin_name", "all")).lower()).strip('_')
        cache_key = f"quant_plugin_{plugin_slug}"
    elif function_name == "run_monte_carlo_simulation":
        cache_key = "monte_carlo_sim"
    elif function_name == "fetch_prior_research":
        lookback_slug = re.sub(r'[^\w\-]', '_', str(args.get("lookback_days", 14))).strip('_')
        cache_key = f"prior_research_{lookback_slug}"
    elif function_name == "get_prior_plan_outcome":
        cache_key = "prior_plan_outcome"
    elif function_name == "fetch_filled_trades":
        days_slug = re.sub(r'[^\w\-]', '_', str(args.get("days", 60))).strip('_')
        cache_key = f"filled_trades_{days_slug}"
    elif function_name == "fetch_earnings_release":
        cache_key = "earnings_release"
    elif function_name == "fetch_sec_filings":
        form_slug = re.sub(r'[^\w\-]', '_', str(args.get("form_type", "ALL")).upper()).strip('_')
        limit_slug = re.sub(r'[^\w\-]', '_', str(args.get("limit", 5))).strip('_')
        cache_key = f"sec_filings_{form_slug}_{limit_slug}"
    elif function_name == "execute_python_code":
        import hashlib
        code_hash = hashlib.md5(str(args.get("code", "")).encode("utf-8")).hexdigest()[:8]
        cache_key = f"py_code_{code_hash}"

    # get_candles answers "did it cross" from live bars: never serve it from the 5-minute artifact cache.
    cached_val = None if function_name == "get_candles" else artifact_cache.get(date_str, ticker, cache_key)
    if cached_val is not None:
        return cached_val

    if function_name == "search_web":
        query = args.get("query")
        logger.info(f"LLM executed tool: search_web(query='{query}')")
        results = search_web(query, max_results=3, backend="auto")
        if not results:
            return "No results found."

        output = f"Search Results for '{query}':\n"
        for r in results:
            output += f"- [{r['title']}] {r['body']}\n"
        artifact_cache.save(date_str, ticker, cache_key, output)
        return output
    if function_name == "discover_and_score_theme":
        query = str(args.get("query") or "")
        anchor = str(args.get("anchor_ticker") or "")
        try:
            top_n = int(args.get("queue_top_n") or 0)
        except (TypeError, ValueError):
            top_n = 0
        logger.info(f"LLM executed tool: discover_and_score_theme(query='{query}', anchor='{anchor}', queue={top_n})")
        from src.logic.ecosystem_discovery import discover_and_score_theme, format_theme_markdown

        out = format_theme_markdown(discover_and_score_theme(query, anchor, queue_top_n=top_n))
        artifact_cache.save(date_str, ticker, cache_key, out)
        return out
    elif function_name == "fetch_earnings_calendar":
        from src.clients.earnings_client import format_earnings_fact_block

        logger.info(f"LLM executed deterministic tool: fetch_earnings_calendar(ticker='{ticker}')")
        res_str = format_earnings_fact_block(ticker)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "get_realtime_quote":
        from src.clients.options_client import get_realtime_quote

        logger.info(f"LLM executed tool: get_realtime_quote(ticker='{ticker}')")
        result = get_realtime_quote(ticker)
        res_str = result or "No real-time quote data returned."
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_options_chain":
        from src.clients.options_client import fetch_options_chain_tool

        logger.info(f"LLM executed tool: fetch_options_chain(ticker='{ticker}')")
        result = fetch_options_chain_tool(**args)
        res_str = result or "No options chain data returned."
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_finnhub_news":
        from src.clients.news_client import _fetch_finnhub_news
        
        logger.info(f"LLM executed tool: fetch_finnhub_news(ticker='{ticker}')")
        result = _fetch_finnhub_news(ticker, days=3)
        res_str = result or f"No Finnhub news found for {ticker}."
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_alpaca_news":
        from src.clients.news_client import get_ticker_news
        
        logger.info(f"LLM executed tool: fetch_alpaca_news(ticker='{ticker}')")
        result_dict = get_ticker_news(ticker, days=3)
        res_str = result_dict.get("raw_news") if result_dict and result_dict.get("raw_news") else f"No Alpaca/Yahoo news found for {ticker}."
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_darkpool_levels":
        from src.data.darkpool import format_darkpool_block
        logger.info(f"LLM executed tool: fetch_darkpool_levels(ticker='{ticker}')")
        res_str = format_darkpool_block(ticker)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "scrape_tradingview_options_finder":
        from src.data.tv_options_scraper import scrape_tv_options_finder_tool

        logger.info(f"LLM executed tool: scrape_tradingview_options_finder(ticker='{ticker}', args={args})")
        res_str = scrape_tv_options_finder_tool(**args)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_prediction_market":
        from src.clients.kalshi_client import fetch_prediction_market
        query = args.get("query")
        logger.info(f"LLM executed tool: fetch_prediction_market(query='{query}')")
        res_str = fetch_prediction_market(query)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "invoke_skill":
        skill_name = str(args.get("skill_name", "")).lower().strip()
        topic = str(args.get("topic", "")).strip()
        skills_dir = config.BASE_DIR / "skills"

        if skill_name.endswith(".md"):
            skill_name = skill_name[:-3]

        logger.info(f"LLM executed tool: invoke_skill(skill_name='{skill_name}', topic='{topic}')")

        if skill_name in ("list", "all", "?", "help", ""):
            available = [f.stem for f in sorted(skills_dir.glob("*.md"))] if skills_dir.exists() else []
            return f"Available Skills: {', '.join(available)}. Call invoke_skill(skill_name='<name>') to load."

        skill_file = skills_dir / f"{skill_name}.md"
        if not skill_file.exists():
            cand = None
            if skills_dir.exists():
                for f in skills_dir.glob("*.md"):
                    if skill_name in f.stem or f.stem in skill_name:
                        cand = f
                        break
            if cand:
                skill_file = cand
            else:
                available = [f.stem for f in sorted(skills_dir.glob("*.md"))] if skills_dir.exists() else []
                return f"Error: Skill '{skill_name}' not found. Available skills: {', '.join(available)}"

        try:
            content = skill_file.read_text(encoding="utf-8")
            header = f"=== SKILL CONSULTED: {skill_file.stem} ==="
            if topic:
                header += f" (Focus: {topic})"
            return f"{header}\n\n{content}"
        except Exception as e:
            return f"Error reading skill '{skill_name}': {e}"
    elif function_name == "fetch_historical_zone_and_regime_analytics":
        lookback = int(args.get("lookback_bars", 60))
        logger.info(f"LLM executed tool: fetch_historical_zone_and_regime_analytics(ticker='{ticker}', lookback={lookback})")
        res_str = fetch_historical_zone_and_regime_analytics_tool(ticker, lookback_bars=lookback, date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "execute_python_code":
        code = args.get("code", "")
        t = (args.get("ticker") or ticker or "").upper()
        logger.info(f"Chat executed tool: execute_python_code(ticker='{t}', code_len={len(code)})")
        res_str = execute_python_code_tool(code=code, ticker=t, date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, t, f"{cache_key}_src", {"code": code, "output": res_str, "independent": is_independent})
        return res_str
    elif function_name == "run_quantitative_plugin":
        plugin_name = args.get("plugin_name", "all")
        logger.info(f"LLM executed tool: run_quantitative_plugin(ticker='{ticker}', plugin='{plugin_name}')")
        res_str = run_quantitative_plugin_tool(ticker, plugin_name=plugin_name, date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "run_monte_carlo_simulation":
        t_req = (args.get("ticker") or ticker or "").upper()
        logger.info(f"LLM executed tool: run_monte_carlo_simulation(ticker='{t_req}')")
        res_str = run_quantitative_plugin_tool(t_req, plugin_name="monte_carlo", date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, t_req, cache_key, res_str)
        return res_str
    elif function_name == "fetch_prior_research":
        lookback = int(args.get("lookback_days", 14))
        logger.info(f"LLM executed tool: fetch_prior_research(ticker='{ticker}', lookback_days={lookback})")
        res_str = fetch_prior_research_tool(ticker=ticker, lookback_days=lookback, date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "get_prior_plan_outcome":
        logger.info(f"LLM executed tool: get_prior_plan_outcome(ticker='{ticker}')")
        try:
            from src.tracking.plan_outcome import build_prior_plan_outcome, plan_outcome_markdown

            outcome = build_prior_plan_outcome(ticker=ticker, plan_date=date_str)
            res_str = plan_outcome_markdown(outcome)
            if outcome.get("judgment"):
                j = outcome["judgment"]
                res_str += f"\n\nSTRUCTURED: {json.dumps({'levels': outcome.get('levels'), 'judgment': j}, default=str)}"
        except Exception as e_ppo:
            res_str = f"Prior plan outcome unavailable for {ticker}: {e_ppo}"
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "get_candles":
        logger.info(
            f"LLM executed tool: get_candles(ticker='{ticker}', interval={args.get('interval', '5m')}, "
            f"days={args.get('days', 5)}, levels={args.get('levels')})"
        )
        from src.tracking.candle_service import get_candles_tool

        raw_levels = args.get("levels") or []
        levels = []
        for lv in raw_levels:
            try:
                levels.append(float(lv))
            except (TypeError, ValueError):
                continue
        res_str = get_candles_tool(
            ticker=ticker,
            interval=str(args.get("interval") or "5m"),
            days=int(args.get("days") or 5),
            levels=levels,
        )
        return res_str
    elif function_name == "detect_candlestick_patterns":
        logger.info(f"LLM executed tool: detect_candlestick_patterns(ticker='{ticker}')")
        res_str = run_quantitative_plugin_tool(ticker, plugin_name="candlestick_patterns", date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "fetch_tastytrade_volatility_and_options":
        logger.info(f"LLM executed tool: fetch_tastytrade_volatility_and_options(ticker='{ticker}')")
        res_str = run_quantitative_plugin_tool(ticker, plugin_name="tastytrade_volatility", date_str=date_str, is_independent=is_independent)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name in ("fetch_schwab_options_flow", "fetch_options_flow", "get_options_flow"):
        from src.clients.schwab_client import get_unusual_options_flow
        t_req = (args.get("ticker") or ticker or "").upper()
        flow_kw = {
            k: args[k]
            for k in (
                "contract_type", "min_dte", "max_dte", "moneyness", "strike_low", "strike_high",
                "aggressor_side", "order_filter", "min_vol_oi", "min_premium_usd",
                "sort_by", "top_n", "include_breakdown", "query_intent",
            )
            if k in args and args[k] is not None
        }
        logger.info(f"LLM executed tool: {function_name}(ticker='{t_req}'{', ' + str(flow_kw) if flow_kw else ''})")
        res_str = get_unusual_options_flow(t_req, **flow_kw)
        artifact_cache.save(date_str, t_req, cache_key, res_str)
        return res_str
    elif function_name in ("fetch_macro_etf_flow", "get_macro_etf_flow"):
        from src.data.etf_flow_engine import get_etf_regime_summary
        logger.info(f"LLM executed tool: {function_name}()")
        res_str = get_etf_regime_summary()
        artifact_cache.save(date_str, "GLOBAL", cache_key, res_str)
        return res_str
    elif function_name == "reevaluate_plan":
        t_req = (args.get("ticker") or ticker or "").upper()
        logger.info(f"LLM executed tool: reevaluate_plan(ticker='{t_req}')")
        from src.tracking.plan_outcome import reevaluate_plan as _reeval

        res = _reeval(t_req, side=str(args.get("side") or "LONG"), live_price=args.get("live_price"))
        res_str = json.dumps(res, indent=2, default=str)
        artifact_cache.save(date_str, t_req or "GLOBAL", cache_key, res_str)
        return res_str
    elif function_name == "analyze_exhaustion_playbook":
        t_req = (args.get("ticker") or ticker or "QQQ").upper()
        raw_tgt = args.get("target_profit_usd")
        tgt = float(raw_tgt) if raw_tgt else None
        logger.info(f"LLM executed tool: analyze_exhaustion_playbook(ticker='{t_req}', target={tgt})")
        from src.tracking.catalyst_ledger import analyze_exhaustion_playbook as _aep
        return json.dumps(_aep(t_req, tgt), indent=2, default=str)
    elif function_name == "fetch_gex":
        t_req = (args.get("ticker") or ticker or "").upper()
        logger.info(f"LLM executed tool: fetch_gex(ticker='{t_req}')")
        from src.data.gex import format_gex_block
        res_str = format_gex_block(t_req)
        if not res_str:
            res_str = f"Net Dealer Gamma Exposure (GEX) unavailable for {t_req} (no active options chain with open interest and IV)."
        artifact_cache.save(date_str, t_req, cache_key, res_str)
        return res_str
    elif function_name == "fetch_schwab_positions":
        t_req = args.get("ticker") or ticker
        logger.info(f"LLM executed tool: fetch_schwab_positions(ticker='{t_req}')")
        return format_schwab_positions_tool(t_req)
    elif function_name == "fetch_filled_trades":
        t_req = (args.get("ticker") or args.get("symbol") or ticker or chat_ticker or "").upper()
        days = int(args.get("days", 60))
        logger.info(f"LLM executed tool: fetch_filled_trades(ticker='{t_req}', days={days})")
        res_str = format_filled_trades_tool(t_req, days=days)
        artifact_cache.save(date_str, t_req or "GLOBAL", cache_key, res_str)
        return res_str
    elif function_name == "fetch_earnings_release":
        from src.clients.sec_edgar_client import fetch_earnings_press_release
        t_req = (args.get("ticker") or ticker or "").upper()
        logger.info(f"LLM executed tool: fetch_earnings_release(ticker='{t_req}')")
        res_str = fetch_earnings_press_release(t_req)
        artifact_cache.save(date_str, t_req, cache_key, res_str)
        return res_str
    elif function_name == "fetch_sec_filings":
        from src.clients.sec_edgar_client import format_sec_report
        form_type = args.get("form_type", "ALL")
        limit = int(args.get("limit", 5))
        logger.info(f"LLM executed tool: fetch_sec_filings(ticker='{ticker}', form_type='{form_type}', limit={limit})")
        res_str = format_sec_report(ticker=ticker, form_type=form_type, limit=limit)
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "scrape_tradingview_chart":
        lookback = int(args.get("lookback_days", 90))
        force_flag = bool(args.get("force", True))
        logger.info(f"LLM executed tool: scrape_tradingview_chart(ticker='{ticker}', lookback_days={lookback}, force={force_flag})")
        out_raw = config.BASE_DIR / "data" / "raw" / date_str
        out_raw.mkdir(parents=True, exist_ok=True)

        # Pick a Chrome profile that is NOT currently in use by another scraper,
        # so we never collide on the Singleton lock with a running batch scrape.
        # Among the existing profiles prefer one signed into TradingView: the
        # saved chart layout is private, so a signed-out profile lands on
        # TradingView's "Can't open this chart layout" page with no canvas.
        chrome_profile = None
        try:
            import psutil

            from src.data.tv_scraper import signed_in_profiles

            profiles = signed_in_profiles() or ["tv_chrome_profile_1"]

            def _locked(p_name: str) -> bool:
                for proc in psutil.process_iter(["name", "cmdline"]):
                    try:
                        if "chrome" in (proc.name() or "").lower():
                            if p_name in " ".join(proc.cmdline() or []):
                                return True
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                return False

            free = [p for p in profiles if not _locked(p)]
            chrome_profile = (free or profiles)[0]
            logger.info(f"[scrape_tradingview_chart:{ticker}] using Chrome profile '{chrome_profile}' (free={bool(free)})")
        except Exception as e_prof:
            logger.debug(f"[scrape_tradingview_chart:{ticker}] profile selection failed, defaulting: {e_prof}")

        try:
            from src.data.tv_scraper import TVScraper
            scraper = TVScraper(chrome_profile=chrome_profile, target_date=date_str)
            scraper.capture_ticker(ticker, lookback_days=lookback)

            json_p = out_raw / ticker / f"{ticker}_datawindow.json"
            if not json_p.exists():
                json_p = out_raw / f"{ticker}_datawindow.json"

            if json_p.exists():
                dw = json.loads(json_p.read_text(encoding="utf-8"))
                c = dw.get("close", "N/A")
                score = dw.get("Long Buy Score", "N/A")
                res_str = (
                    f"✅ TradingView chart & Data Window scrape complete for {ticker} (Date: {date_str}). "
                    f"Latest Close: ${c}, Long Buy Score: {score}. "
                    f"Artifacts updated in data/raw/{date_str}/{ticker}/."
                )
            else:
                res_str = f"TradingView scrape complete for {ticker} (Date: {date_str})."

            # Auto re-run the quantitative plugins now that a real datawindow exists,
            # so the LLM gets full VP/AVWAP/gamma results in one tool call.
            try:
                plugin_res = run_quantitative_plugin_tool(ticker, plugin_name="all", date_str=date_str)
                res_str += "\n\n" + plugin_res
            except Exception as e_pr:
                logger.debug(f"[scrape_tradingview_chart:{ticker}] post-scrape plugin re-run failed: {e_pr}")
        except Exception as e:
            logger.error(f"TradingView chart scrape failed for {ticker}: {e}", exc_info=True)
            res_str = f"TradingView scrape failed for {ticker}: {str(e)}"
        artifact_cache.save(date_str, ticker, cache_key, res_str)
        return res_str
    elif function_name == "evaluate_entry_candidates":
        logger.info(f"Chat executed tool: evaluate_entry_candidates(posture={args.get('posture', 'all')}, min_rr={args.get('min_rr', 0.0)})")
        return evaluate_entry_candidates_tool(
            posture=args.get("posture", "all"),
            days=int(args.get("days", 5)),
            cap=int(args.get("cap", 8)),
            min_rr=float(args.get("min_rr", 0.0)),
        )
    elif function_name == "get_open_signals":
        logger.info(f"Chat executed tool: get_open_signals(posture={args.get('posture', 'all')}, in_zone_only={args.get('in_zone_only', False)})")
        return get_open_signals_tool(
            posture=args.get("posture", "all"),
            in_zone_only=bool(args.get("in_zone_only", False)),
            days=int(args.get("days", 5)),
            cap=int(args.get("cap", 15)),
        )
    elif function_name == "get_watchlist_decisions":
        logger.info(
            f"Chat executed tool: get_watchlist_decisions(action={args.get('action', 'ALL')}, "
            f"verdict={args.get('verdict', 'ALL')}, status={args.get('status', 'ALL')})"
        )
        return get_watchlist_decisions_tool(
            action=args.get("action", "ALL"),
            verdict=args.get("verdict", "ALL"),
            status=args.get("status", "ALL"),
            lane=args.get("lane", "ALL"),
            cap=int(args.get("cap", 30)),
        )
    elif function_name == "query_schwab_screener":
        side = args.get("side", "long")
        posture = args.get("posture", "all")
        min_score = float(args.get("min_score") or 0.0)
        top = int(args.get("top") or 10)
        trigger_new_scan = bool(args.get("trigger_new_scan", False))
        autonomous = bool(args.get("autonomous", False))
        logger.info(f"Chat executed tool: query_schwab_screener(side='{side}', posture='{posture}', min_score={min_score}, trigger={trigger_new_scan})")
        res_str = query_schwab_screener_tool(
            side=side,
            posture=posture,
            min_score=min_score,
            top=top,
            trigger_new_scan=trigger_new_scan,
            autonomous=autonomous,
            date_str=date_str,
        )
        return res_str
    else:
        logger.warning(f"Unknown tool called: {function_name}")
        return f"Error: Tool '{function_name}' is not supported."


_HEAVY_SUMMARIZE_TOOLS = frozenset({
    "fetch_sec_filings",
    "fetch_earnings_release",
    "search_web",
    "fetch_finnhub_news",
    "fetch_alpaca_news",
    "fetch_prior_research",
})


def summarize_heavy_tool_external(
    fn_name: str,
    raw_text: str,
    focus: str = "",
    max_chars: int = 2200,
) -> str:
    """Offload heavy document/SEC/news summarization to a fast external OpenRouter model
    (zero local GPU slots used), preserving every number/date/URL verbatim with zero fabrication."""
    if not raw_text or (len(raw_text) <= 1200 and not focus):
        return raw_text
    if os.getenv("EXTERNAL_TOOL_SUMMARIZER", "1").strip().lower() in ("0", "false", "no"):
        return raw_text
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("_TEST_ALLOW_EXT_SUMMARIZER"):
        return raw_text
    try:
        or_key = (
            os.getenv("OPENROUTER_API_KEY")
            or os.getenv("OPENROUTER_KEY")
            or os.getenv("CHAT_OPEN_ROUTER_API_KEY")
            or os.getenv("CHAT_OPENROUTER_API_KEY")
        )
        if not or_key or or_key.strip().lower() in ("none", "false", "0"):
            return raw_text
        model = (
            os.getenv("TOOL_SUMMARIZER_MODEL")
            or os.getenv("FAST_LLM")
            or os.getenv("DEBATE_MODEL")
            or "z-ai/glm-5.3-flash"
        )
        client, resolved_model, prov = _build_client_and_model(True, model=model)
        if prov != "openrouter":
            return raw_text
        client.max_retries = 0
        focus_line = f"\nSPECIFIC EXTRACTION FOCUS FROM LEAD ANALYST: {focus.strip()}\n" if focus and focus.strip() else ""
        sys_p = (
            "You are a deterministic institutional financial document extractor. "
            "Compress the RAW SOURCE below into dense, concise markdown bullets.\n"
            "STRICT ZERO-HALLUCINATION RULES:\n"
            "1. Copy EVERY dollar figure, EPS, percentage, guidance range, share count, filing date, and URL VERBATIM from RAW SOURCE.\n"
            "2. NEVER invent, estimate, extrapolate, or add any fact or number not explicitly in RAW SOURCE.\n"
            "3. If a requested focus item is absent, write 'Not disclosed in source'.\n"
            f"4. Stay strictly under {max_chars} characters."
        )
        usr_p = f"TOOL: {fn_name}{focus_line}\n--- RAW SOURCE ---\n{raw_text[:28000]}"
        req_kw = dict(
            model=resolved_model,
            messages=[{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}],
            max_tokens=1200,
            temperature=0.0,
            timeout=30.0,
        )
        try:
            resp = client.chat.completions.create(**req_kw, extra_body={"reasoning": {"effort": "low"}})
        except Exception as e_eb:
            if "400" not in str(e_eb):
                raise
            resp = client.chat.completions.create(**req_kw)
        out = _choice_text(resp.choices[0]).strip()
        if out and len(out) >= 80:
            # Always preserve SEC.gov / primary source URLs if the summarizer omitted them
            urls = re.findall(r"https?://(?:www\.)?sec\.gov/\S+", raw_text)
            missing_urls = [u.rstrip(").,;") for u in dict.fromkeys(urls) if u.rstrip(").,;") not in out][:3]
            if missing_urls:
                out += "\n- Primary SEC URLs: " + ", ".join(missing_urls)
            logger.info(
                f"[ExtSummarizer] Compressed '{fn_name}' via {resolved_model}: {len(raw_text):,} -> {len(out):,} chars"
            )
            return f"[External Verbatim Extract via {resolved_model} | raw {len(raw_text):,} chars]\n{out}"
    except Exception as e:
        logger.debug(f"[ExtSummarizer] Skipped for {fn_name} ({type(e).__name__}: {e}); using raw output")
    return raw_text


def _choice_text(choice) -> str:
    """Return message.content; fall back to reasoning only when generation did not hit finish_reason='length'."""
    msg = choice.message
    raw = getattr(msg, "content", None) or ""
    if raw.strip() or getattr(choice, "finish_reason", None) == "length":
        return raw
    return _extract_text(msg)


def _extract_text(message) -> str:
    """Return the message content, falling back to reasoning_content ONLY on non-tool-call turns."""
    content = getattr(message, "content", None)
    if content:
        return content
    # On native tool-calling turns, message.content is legitimately empty; never stuff raw thinking into history.
    if getattr(message, "tool_calls", None):
        return ""
    extra = getattr(message, "model_extra", None) or {}
    reasoning = (
        extra.get("reasoning_content")
        or getattr(message, "reasoning_content", None)
        or extra.get("reasoning")
        or getattr(message, "reasoning", None)
    )
    if reasoning:
        cleaned_reasoning = _clean_llm_response(reasoning)
        if cleaned_reasoning and "<tool_call>" not in cleaned_reasoning:
            logger.warning("LLM returned empty content; using sanitized reasoning as fallback.")
            return cleaned_reasoning
    return ""


def _clean_llm_response(text: str) -> str:
    """Sanitize LLM output by removing thinking traces, raw tool calls, draft tool plans,
    and unclosed scratchpad tags cut off mid-generation."""
    if not text:
        return ""
    cleaned = text
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"<thinking>.*?</thinking>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"<tool_call>.*?</tool_call>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"<function=.*?>.*?</function>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"<parameter=.*?>.*?</parameter>", "", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"<!--\s*tools:[\s\S]*?-->", "", cleaned)
    cleaned = re.sub(r"⚙️\s*\*Executing live tool.*?\(s\):.*?\*", "", cleaned)
    cleaned = re.sub(r"(?i)(?:^|\n)\s*Plan of tool calls:?[\s\S]*?(?=\n\n|\Z)", "", cleaned)
    cleaned = re.sub(r"(?i)(?:^|\n)\s*\d+\.\s+fetch_[a-zA-Z0-9_]+[^\n]*", "", cleaned)
    cleaned = re.sub(r"(?i)(?:^|\n)\s*call:fetch_[a-zA-Z0-9_]+[^\n]*", "", cleaned)
    # Strip unclosed thinking or tool call tags
    if "<think>" in cleaned and "</think>" not in cleaned:
        cleaned = cleaned.split("<think>")[0]
    if "<thinking>" in cleaned and "</thinking>" not in cleaned:
        cleaned = cleaned.split("<thinking>")[0]
    if "<tool_call>" in cleaned and "</tool_call>" not in cleaned:
        cleaned = cleaned.split("<tool_call>")[0]
    if "<function=" in cleaned and "</function>" not in cleaned:
        cleaned = cleaned.split("<function=")[0]
    return cleaned.strip()


def _extract_json_response(llm_response: str) -> dict:
    """Robust JSON extraction from LLM response with multiple fallback strategies."""
    if not llm_response:
        return {}

    # Strategy 0: Strip any <think>...</think> reasoning trace (some local models
    # emit it even with thinking disabled, or wrap JSON inside it). Keeps only the
    # post-think content so the JSON parse below is never polluted by prose.
    _json_str = llm_response
    if "<think>" in _json_str:
        _json_str = _json_str.split("</think>")[-1]
    elif "<thinking>" in _json_str:
        _json_str = _json_str.split("</thinking>")[-1]

    # Strategy 1: Clean markdown code blocks. Strip any leading "> " quote, the
    # "```json\n" opening fence (and a lone "```" opening), then any trailing
    # "```" closing fence. We strip fences from BOTH ends so a fenced block like
    # "```json\n{...}\n```" reduces to just the JSON.
    json_str = _json_str.strip()
    if json_str.startswith("> "):
        json_str = json_str[2:].strip()
    if json_str.startswith("```json"):
        json_str = json_str[len("```json") :].strip()
    elif json_str.startswith("```"):
        json_str = json_str[3:].strip()
    if json_str.endswith("```"):
        json_str = json_str[:-3].strip()

    # Strategy 2: Find outermost braces
    start_idx = json_str.find("{")
    end_idx = json_str.rfind("}")
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        json_str = json_str[start_idx : end_idx + 1]

    # Strategy 3: Try to parse
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        pass

    # Strategy 4: Repair a TRUNCATED json_schema output (model hit max_tokens
    # mid-object). Close any unterminated string, then balance braces/brackets,
    # then see if it parses. This rescues the 200-OK-but-malformed case without
    # burning a full retry round-trip.
    repaired = _complete_truncated_json(json_str)
    if repaired is not None:
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            pass

    # Strategy 5: Try json_repair as last resort
    try:
        import json_repair

        repaired = json_repair.repair_json(json_str, return_objects=True)
        if isinstance(repaired, dict):
            return repaired
    except Exception:
        pass

    logger.warning(f"Failed to parse LLM JSON response: {llm_response[:100]}...")
    return {}


def _complete_truncated_json(s: str):
    """Best-effort completion of a JSON string cut off mid-generation.

    Returns a balanced JSON string (may still be semantically incomplete, but
    structurally parseable so json.loads succeeds) or None if it looks fine.
    """
    if not s or s.isspace():
        return None
    # Already balanced? leave to json.loads / json_repair.
    if s.count("{") == s.count("}") and s.count("[") == s.count("]"):
        # but an unterminated string still needs closing quote
        if (
            s.rstrip().endswith(('"', "}", "]", "true", "false", "null"))
            or s.rstrip()[-1].isdigit()
        ):
            return None
    # Close an open string if we're mid-value
    work = s
    # Count quotes that are NOT escaped
    quote_count = len(re.findall(r'(?<!\\)"', work))
    if quote_count % 2 == 1:
        work = work + '"'
    # Balance brackets/braces (closing in reverse order of opens)
    open_b = work.count("{") - work.count("}")
    open_p = work.count("[") - work.count("]")
    # trim a dangling comma + value fragment before closing
    work = work.rstrip()
    if work.endswith(","):
        work = work[:-1]
    # if the last token is a key with no value (ends with ':'), drop the whole
    # trailing '"key":' fragment (back to the preceding comma/bracket).
    if work.rstrip().endswith(":"):
        work = re.sub(r',\s*"[^"]*"\s*:\s*$', "", work)
        work = re.sub(r'\s*"[^"]*"\s*:\s*$', "", work)
    # Close brackets in LIFO order: arrays first (innermost), then objects.
    work += "]" * max(open_p, 0) + "}" * max(open_b, 0)
    return work



def _build_client_and_model(use_openrouter: bool, model: str | None = None):
    """Resolve the (client, model, provider_tag) triple from env config.

    LOCAL-FIRST for local research. When the caller passes use_openrouter=False
    (swing triage, position monitor — the "free local" tasks), the LOCAL
    9B server is ALWAYS used, regardless of which remote keys (NVIDIA /
    OpenRouter) are present in the environment. Remote providers are strictly
    OPT-IN: only reached when use_openrouter=True is explicitly requested
    (e.g. paid deep research).

    Priority when use_openrouter=True:
      1. Meta AI              — META_AI_API_KEY set
      2. OpenRouter (paid)    — OPENROUTER_KEY set
      3. NVIDIA NIM           — NVIDIA_API_KEY / NVDIA_DEV_API_KEY (+ model) set
      4. Local Unsloth server (fallback)
    Returns (client, model, provider_tag). provider_tag is "meta" | "openrouter" | "nvidia" | "local".

    A CLOUD-tier deep research run (DEEP_RESEARCH_CLOUD=1) forces use_openrouter=True so
    every call from that subprocess goes to an external provider, even local-first helpers.
    """
    if cloud_mode():
        use_openrouter = True
    meta_key = os.getenv("META_AI_API_KEY")
    openrouter_key = (
        os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_KEY")
        or os.getenv("OPENROUTER_API_KEY")
    )

    # LOCAL-FIRST: any use_openrouter=False call uses the local 9B. No remote
    # key can hijack the free local-research path. The local 9B can be
    # slow under load (thinking + grammar + high token budgets), so we use a
    # generous client timeout — a request that's merely queued behind
    # other workers should not be aborted mid-generation.
    if not use_openrouter:
        import httpx
        logger.info("Using Local LLM Server (local-first for local research)...")
        _local_timeout = int(os.getenv("LOCAL_LLM_TIMEOUT", "1800"))
        client = OpenAI(
            base_url=API_URL,
            api_key="sk-no-key-required",
            timeout=httpx.Timeout(
                connect=10.0,
                read=_local_timeout,   # allow full generation time (default was 600s → too short for 100k+ prompts)
                write=30.0,
                pool=10.0,
            ),
        )
        _probe_local_is_glimmer()
        try:
            models = client.models.list()
            model = models.data[0].id
        except Exception:
            model = "gpt-4"  # matches the llama-server -a alias
        return client, model, "local"

    # Below: explicit opt-in to remote (use_openrouter=True).
    # META FIRST: Meta AI API is checked first if META_AI_API_KEY is available.
    if meta_key:
        resolved_model = model or os.getenv("META_LLM", "muse-spark-1.2-contributor")
        logger.info(
            f"Routing request to Meta AI (Model: {resolved_model})"
        )
        client = OpenAI(
            base_url=os.getenv("META_BASE_URL", "https://api.meta.ai/v1"),
            api_key=meta_key,
            timeout=180,
        )
        return client, resolved_model, "meta"

    # OPENROUTER SECOND: the paid deep-research pass sets use_openrouter=True and
    # points at OPENROUTER_MODEL (default minimax/minimax-m3) — Minimax M3 is the
    # MULTIMODAL model we provisioned for chart vision, available on OpenRouter.
    # NVIDIA NIM is kept as the fallback (its VL model, e.g. nemotron-nano-12b-v2-vl,
    # is a different model than the intended Minimax). Local 9B is last resort.
    if openrouter_key:
        candidate_model = (
            model
            or os.getenv("CHAT_MODEL")
            or os.getenv("OPENROUTER_MODEL")
            or os.getenv("SMART_LLM")
            or os.getenv("FAST_LLM")
            or "openrouter/free"
        )
        resolved_model = candidate_model.lstrip("=").strip() if candidate_model else "openrouter/free"
        logger.info(
            f"Routing request to OpenRouter (Model: {resolved_model})"
        )
        client = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=openrouter_key,
            timeout=int(os.getenv("OPENROUTER_TIMEOUT", "600")),
            default_headers={"HTTP-Referer": "http://localhost", "X-Title": "Swing Triage"},
        )
        return client, resolved_model, "openrouter"



    logger.warning(
        "use_openrouter=True but no remote key/model configured — falling back to Local LLM Server."
    )
    client = OpenAI(
        base_url=API_URL,
        api_key="sk-no-key-required",
        timeout=600,
    )
    _probe_local_is_glimmer()
    try:
        models = client.models.list()
        model = models.data[0].id
    except Exception:
        model = "gpt-4"
    return client, model, "local"


def query_local_llm(
    system_prompt: str,
    user_prompt: str = "",
    json_mode: bool = False,
    max_tokens: int = 4096,
    use_openrouter: bool = False,
    image_paths: list | None = None,
    use_tools: bool = False,
    disable_thinking: bool = False,
    model: str | None = None,
    json_schema: dict | None = None,
    summarize_tool_context: str | None = None,
    messages: list | None = None,
    max_tool_batches: int | None = None,
    stats_out: dict | None = None,
    reasoning_effort: str | None = None,
    chat_ticker: str | None = None,
    date_str: str | None = None,
    max_cont_attempts: int | None = None,
) -> str:
    """
    Run inference via local FastAPI Unsloth server, Meta AI, NVIDIA NIM (free), or OpenRouter,
    using the standard OpenAI SDK. Supports native tool calling loops.

    Provider priority (all env-driven, nothing hardcoded to a specific model so a
    NVIDIA free-model swap never breaks the pipeline):
      Meta AI (META_AI_API_KEY) -> OpenRouter (OPENROUTER_KEY) -> NVIDIA NIM (NVIDIA_API_KEY / NVDIA_DEV_API_KEY) -> Local server.
    `model` selects a specific NVIDIA/Meta/OpenRouter model;
    when None, META_LLM (or OPENROUTER_MODEL) env is used.

    Raises :class:`LocalLLMUnreachableError` when the resolved provider is the
    local server and it is not listening (connection refused / dropped).
    """
    provider = None
    try:
        from src.logic.anti_hallucination import ensure_anti_hallucination_directive
        if system_prompt:
            system_prompt = ensure_anti_hallucination_directive(system_prompt)

        if messages and isinstance(messages, list):
            # Use pre-constructed multi-turn chat messages
            messages = list(messages)
            if system_prompt and (not messages or messages[0].get("role") != "system"):
                messages.insert(0, {"role": "system", "content": system_prompt})
            elif messages and messages[0].get("role") == "system":
                messages[0]["content"] = ensure_anti_hallucination_directive(messages[0].get("content") or "")
        else:
            user_content = []
            if user_prompt and user_prompt.strip():
                user_content.append({"type": "text", "text": user_prompt})
            else:
                # NVIDIA NIM rejects empty `content` with HTTP 400. Provide a
                # minimal placeholder when the caller passes nothing (e.g. a
                # vision-only request with no text prompt).
                user_content.append({"type": "text", "text": "Analyze the provided chart and context."})

            if image_paths and isinstance(image_paths, list):
                valid_paths = [p for p in image_paths if os.path.exists(p)]
                for path in valid_paths:
                    base64_img = encode_image_to_base64(path)
                    user_content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{base64_img}"},
                        }
                    )

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ]

        client, model, provider = _build_client_and_model(use_openrouter, model=model)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            # Deterministic sampling: fixed seed + greedy (temp 0) so local runs
            # are reproducible and stable (no sampling noise -> consistent JSON,
            # easier validation). Harmless for remote providers that ignore it.
            "seed": 42,
        }

        # Qwen3.x / reasoning models (e.g. the local Qwen3.5-9B via llama-server)
        # will otherwise burn the token budget on chain-of-thought and return an
        # empty `content` with finish_reason='length'. Disable thinking for direct
        # summarization / extraction tasks. NVIDIA models ignore this extra_body.
        if provider == "openrouter":
            eff = reasoning_effort or ("none" if disable_thinking else None)
            if eff:
                kwargs.setdefault("extra_body", {})["reasoning"] = (
                    {"enabled": False} if eff == "none" else {"effort": eff}
                )
        if provider == "local":
            extra_body = kwargs.setdefault("extra_body", {})
            extra_body["cache_prompt"] = True
            template_kwargs = {}
            _model_l = (model or "").lower()
            _is_glimmer = (
                _probe_local_is_glimmer()
                or "glimmer" in _model_l
                or os.getenv("LOCAL_LLM_IS_GLIMMER", "").lower() in ("1", "true", "yes")
            )
            if _is_glimmer:
                # Muse Glimmer template uses named reasoning_effort levels
                # (low/medium/high/xhigh) — Qwen's enable_thinking is ignored.
                # "none"/disable maps to "low" (the minimum; cannot fully disable).
                if reasoning_effort and reasoning_effort != "none":
                    template_kwargs["reasoning_effort"] = reasoning_effort
                elif disable_thinking or reasoning_effort == "none":
                    template_kwargs["reasoning_effort"] = "low"
            elif disable_thinking:
                template_kwargs["enable_thinking"] = False
            if template_kwargs:
                extra_body["chat_template_kwargs"] = template_kwargs

        # Only attach tool definitions when the caller explicitly wants tool-calling.
        # NVIDIA's free models change often; some don't support function calling and
        # return HTTP 400 if `tools` is sent. We therefore guard: try with tools, and
        # on a 400/unsupported-tool error, retry the whole loop WITHOUT tools so a
        # model swap never crashes the run.
        if use_tools and provider != "local":
            # For non-local providers, default tools ON but allow opt-out via env
            # (e.g. a text-only / non-tool-capable NVIDIA model).
            if os.getenv("NVIDIA_TOOLS", "on").lower() in ("off", "false", "0"):
                use_tools = False

        attach_tools = use_tools
        if attach_tools:
            kwargs["tools"] = TOOLS
            kwargs["tool_choice"] = "auto"
            kwargs["parallel_tool_calls"] = True
            
            # Explicitly instruct the LLM on autonomous research and parallel tool execution
            tool_mandate = (
                "\n\n[QUANTITATIVE EXECUTION & AUTONOMOUS RESEARCH MANDATE]:\n"
                "You have full access to real-time market data, quantitative execution, and analytical tools:\n"
                "- `execute_python_code`: Execute Python code in a secure sandboxed environment with read-only market data. Pre-loaded with pandas `pd`, numpy `np`, math, datetime, the 300-bar dataframe `df`, `df_daily` (recent daily bars with DatetimeIndex), `df_intraday` (5m candles), and Data Window `dw`. Use `print(...)` to output calculated values.\n"
                "- `get_candles`: Deterministic daily/5m/1m candles plus, per named level, crossed-or-not, first-touch time, held-on-close, and R:R at market. Use it for every level question — never compute crossings yourself.\n"
                "- `fetch_gex`: Net Dealer Gamma Exposure (GEX in $/1%), zero-gamma flip point, call/put walls, and regime.\n"
                "- `fetch_options_chain`: Look up live bid/ask, Greeks, open interest, and strike geometry.\n"
                "- `get_realtime_quote`: Live spot price, bid/ask, and intraday range.\n"
                "- `run_quantitative_plugin`: Run institutional plugins (order flow, squeeze expansion, candlestick patterns, tastytrade volatility).\n"
                "- `scrape_tradingview_options_finder`: Strategy Finder spread search.\n"
                "- `fetch_sec_filings`: Official U.S. SEC EDGAR filings (10-K, 10-Q, 8-K, Form 4) and financial facts.\n"
                "- `fetch_earnings_release`: DETERMINISTIC primary-source 8-K Item 2.02 press release from SEC EDGAR. ALWAYS use this — never hallucinate earnings numbers from training memory.\n"
                "- `scrape_tradingview_chart`: Fresh Playwright chart & Data Window scrape.\n"
                "- `fetch_earnings_calendar`, `fetch_prior_research`, `search_web`, and `fetch_prediction_market` (Kalshi odds).\\n\\n"
                "MANDATE:\n"
                "1. If you require calculations, options chains, quotes, or plugins, emit ALL tool calls immediately in PARALLEL in your first response.\n"
                "2. CRITICAL: Do NOT output conversational planning text, thoughts, or preambles before calling tools. Emit pure tool calls directly.\n"
                "3. After receiving the tool calculation results, synthesize all empirical evidence and output your complete, exhaustive Markdown Deep Research Report."
            )
            if messages and messages[0].get("role") == "system":
                messages[0]["content"] = (messages[0].get("content") or "") + tool_mandate

        if not attach_tools:
            if provider == "local":
                # STRUCTURED OUTPUT (LOCAL).
                if json_schema:
                    kwargs["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "triage", "schema": json_schema},
                    }
                elif json_mode:
                    kwargs["response_format"] = {"type": "json_object"}
            else:
                # REMOTE providers (NVIDIA NIM / OpenRouter)
                if json_schema:
                    kwargs["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "triage", "schema": json_schema},
                    }
                elif json_mode:
                    kwargs["response_format"] = {"type": "json_object"}

        # Tool execution loop with native parallel execution support
        t_start = time.time()
        MAX_TOOL_CALLS = int(os.getenv("MAX_TOOL_CALLS", "50"))
        tool_call_count = 0
        total_individual_tool_calls = 0
        seen_tool_calls: set = set()

        # Per-request output timeout (seconds): kill a single hung completion instead of
        # blocking the whole run for an unbounded time. A healthy local-GPU generation from a
        # ~550k-char prompt can take 15+ min to emit its first token, so default is generous;
        # only set lower if you confirm the model is actually wedged.
        _REQ_TIMEOUT_SEC = float(os.getenv("LLM_REQUEST_TIMEOUT_SEC", "2400"))

        def _populate_stats(res_text: str):
            if isinstance(stats_out, dict):
                stats_out["seconds"] = round(time.time() - t_start, 3)
                stats_out["tool_rounds"] = tool_call_count
                stats_out["tool_calls"] = total_individual_tool_calls
                stats_out["tokens"] = len(res_text) // 4
            try:
                from src.logic.anti_hallucination import audit_llm_response
                audit = audit_llm_response(res_text)
                if audit.get("violations"):
                    logger.warning(f"[ANTI-HALLUCINATION AUDIT] {len(audit['violations'])} violation(s): {audit['violations']}")
                elif audit.get("warnings"):
                    logger.debug(f"[ANTI-HALLUCINATION AUDIT] warnings: {audit['warnings']}")
                if isinstance(stats_out, dict):
                    stats_out["anti_hallucination"] = audit
            except Exception as e_audit:
                logger.debug(f"[ANTI-HALLUCINATION AUDIT] Check skipped: {e_audit}")

        while tool_call_count < MAX_TOOL_CALLS:
            try:
                if not attach_tools and provider == "local":
                    kwargs["stream"] = True
                _req_result: list = [None]
                _req_exc: list = [None]

                def _run_req(_k=kwargs):
                    try:
                        _req_result[0] = _create_completion(client, provider, **_k)
                    except Exception as _e:  # noqa: BLE001 - re-raised below
                        _req_exc[0] = _e

                _req_thread = threading.Thread(target=_run_req, daemon=True)
                _req_thread.start()
                _req_thread.join(_REQ_TIMEOUT_SEC)
                if _req_thread.is_alive():
                    logger.error(
                        f"[{provider}] LLM request exceeded per-request timeout of {_REQ_TIMEOUT_SEC:.0f}s "
                        f"with no output; aborting this attempt."
                    )
                    raise TimeoutError(
                        f"LLM request timed out after {_REQ_TIMEOUT_SEC:.0f}s with no output (provider={provider})"
                    )
                if _req_exc[0] is not None:
                    raise _req_exc[0]
                response = _req_result[0]
            except Exception as e:
                err_str = str(e).lower()
                # If OpenRouter rejects reasoning config (e.g. "Reasoning is mandatory for this endpoint and cannot be disabled")
                if provider == "openrouter" and "reasoning" in err_str and ("mandatory" in err_str or "cannot be disabled" in err_str or "unsupported" in err_str):
                    extra = kwargs.get("extra_body")
                    if isinstance(extra, dict) and "reasoning" in extra:
                        if extra["reasoning"] == {"enabled": False} and "unsupported" not in err_str:
                            logger.warning(
                                f"OpenRouter rejected reasoning payload ({e}); retrying with reasoning enabled (low effort)."
                            )
                            extra["reasoning"] = {"effort": "low"}
                            continue
                        logger.warning(
                            f"OpenRouter rejected reasoning payload ({e}); retrying without reasoning override."
                        )
                        extra.pop("reasoning", None)
                        if not extra:
                            kwargs.pop("extra_body", None)
                        continue
                # If tool calling fails (HTTP 400 or HTTP 500 JSON parse errors) — retry cleanly without tools.
                if attach_tools and ("400" in str(e) or "500" in str(e) or "tool" in str(e).lower()):
                    logger.warning(
                        f"Tool calling rejected by {provider} ({e}); retrying without tools."
                    )
                    kwargs.pop("tools", None)
                    kwargs.pop("tool_choice", None)
                    kwargs.pop("parallel_tool_calls", None)
                    attach_tools = False
                    if messages and messages[0].get("role") == "system":
                        messages[0]["content"] = system_prompt
                    kwargs["messages"] = messages[:2]
                    response = _create_completion(client, provider, **kwargs)
                else:
                    raise
            message = response.choices[0].message
            raw_content = getattr(message, "content", None) or ""
            content_text = raw_content

            # Check for native tool calls or text-based tool calls emitted directly into content
            effective_tool_calls = message.tool_calls or []
            if not effective_tool_calls and attach_tools and content_text:
                parsed_tcs = _parse_text_tool_calls(content_text)
                if parsed_tcs:
                    effective_tool_calls = parsed_tcs
                    logger.info(
                        f"Intercepted {len(parsed_tcs)} text-formatted tool call(s) from LLM output: {[tc.function.name for tc in parsed_tcs]}"
                    )

            # If the model wants to call tools
            if effective_tool_calls:
                # Add the assistant's message to the history
                if message.tool_calls:
                    messages.append(message)
                else:
                    messages.append({"role": "assistant", "content": content_text})
                
                # Extract simulated date if present in context
                sim_date = None
                if summarize_tool_context:
                    m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", summarize_tool_context)
                    if m_date:
                        sim_date = m_date.group(1)
                
                is_ind = bool("[INDEPENDENT]" in (summarize_tool_context or ""))
                def _process_tool_call(tool_call):
                    fn_name = getattr(getattr(tool_call, "function", None), "name", "unknown")
                    try:
                        tool_result = execute_tool_call(
                            tool_call,
                            date_str=date_str or sim_date,
                            is_independent=is_ind,
                            chat_ticker=chat_ticker,
                        )
                        tool_result_str = tool_result if isinstance(tool_result, str) else str(tool_result)
                    except Exception as e_tool:
                        logger.error(f"Error executing tool {fn_name}: {e_tool}")
                        tool_result_str = f"Error executing tool {fn_name}: {e_tool}"

                    # Pair heavy document/SEC/news tools with the external fast summarizer BEFORE slicing,
                    # keeping full document coverage (guidance/debt/risks) while shrinking local GPU prefill.
                    if fn_name in _HEAVY_SUMMARIZE_TOOLS and len(tool_result_str) > 1200:
                        _focus = ""
                        try:
                            _raw_args = getattr(getattr(tool_call, "function", None), "arguments", "")
                            _parsed_a = json.loads(_raw_args) if isinstance(_raw_args, str) and _raw_args.strip() else (_raw_args if isinstance(_raw_args, dict) else {})
                            _focus = str(_parsed_a.get("focus") or "")
                        except Exception:
                            _focus = ""
                        tool_result_str = summarize_heavy_tool_external(fn_name, tool_result_str, focus=_focus)

                    # Guardrail: Cap individual tool output string (sized for 256k context so chains/candles aren't chopped)
                    max_tool_chars = int(os.getenv("MAX_TOOL_OUTPUT_CHARS", "12000"))
                    if len(tool_result_str) > max_tool_chars:
                        logger.info(
                            f"Capping tool '{fn_name}' output from {len(tool_result_str):,} to {max_tool_chars:,} chars for context health."
                        )
                        tool_result_str = (
                            tool_result_str[:max_tool_chars]
                            + f"\n... [Output truncated to {max_tool_chars} chars to preserve LLM context budget]"
                        )

                    return {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": fn_name,
                        "content": tool_result_str,
                    }

                tool_msgs: dict = {}
                fresh_calls = []
                for tc in effective_tool_calls:
                    key = _tool_call_key(tc)
                    if key in seen_tool_calls:
                        tool_msgs[id(tc)] = {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": getattr(getattr(tc, "function", None), "name", "unknown"),
                            "content": "Duplicate call: the identical result is already earlier in this conversation. Use it; do not call this again.",
                        }
                    else:
                        seen_tool_calls.add(key)
                        fresh_calls.append(tc)
                if fresh_calls:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=len(fresh_calls)) as executor:
                        for tc, msg in zip(fresh_calls, executor.map(_process_tool_call, fresh_calls)):
                            tool_msgs[id(tc)] = msg
                for tc in effective_tool_calls:
                    messages.append(tool_msgs[id(tc)])
                if not fresh_calls:
                    logger.info(f"All {len(effective_tool_calls)} tool call(s) were repeats; forcing final answer.")
                    max_tool_batches = 0

                tool_call_count += 1
                total_individual_tool_calls += len(effective_tool_calls)
                logger.info(
                    f"Parallel tool batch {tool_call_count} ({len(effective_tool_calls)} calls) complete. Requesting next action from LLM..."
                )

                MAX_ALLOWED_TOOL_BATCHES = max_tool_batches if max_tool_batches is not None else int(os.getenv("MAX_TOOL_BATCHES", "8"))
                MAX_TOTAL_MSG_CHARS = int(os.getenv("MAX_TOTAL_MSG_CHARS", "750000"))
                
                # Check accumulated message character length or user-requested fast wrap-up
                from src.utils.research_wrap_up import is_wrap_up_requested
                _wrap_now = is_wrap_up_requested()
                total_msg_chars = _message_text_chars(messages)
                if _wrap_now or tool_call_count >= MAX_ALLOWED_TOOL_BATCHES or total_msg_chars > MAX_TOTAL_MSG_CHARS:
                    if _wrap_now:
                        logger.info("⚡ User requested fast wrap-up — stopping further tool calls and finalizing report now.")
                    else:
                        logger.info(
                            f"Reached safety limit of tool batches ({tool_call_count}/{MAX_ALLOWED_TOOL_BATCHES}) "
                            f"or msg volume ({total_msg_chars:,}/{MAX_TOTAL_MSG_CHARS:,} chars). Directing model to output final markdown report."
                        )
                    _stop_tool_calls(kwargs, provider)
                    messages.append({
                        "role": "user",
                        "content": (
                            "PRIORITY WRAP-UP REQUESTED BY USER: Stop calling additional tools now. "
                            "Immediately synthesize everything gathered so far into your complete, final, high-conviction Markdown Deep Research Report starting with '# TICKER | ...'."
                            if _wrap_now else
                            "You have completed your quantitative calculations and data collection passes. "
                            "Now output your complete, exhaustive Markdown Deep Research Report starting with '# TICKER | ...'."
                        )
                    })
                    # Mid-Pass-2 burst: if we were on Local GPU when '⚡ Finish' arrived right after a tool batch,
                    # burst the final report synthesis to the fast external cloud model (~20s vs ~8 min local).
                    if _wrap_now and provider == "local":
                        try:
                            _bm = (
                                os.getenv("WRAP_UP_MODEL")
                                or os.getenv("FAST_LLM")
                                or os.getenv("WRITER_MODEL")
                                or "z-ai/glm-5.3-flash"
                            ).lstrip("=").strip()
                            _or_c, _or_m, _or_p = _build_client_and_model(True, model=_bm)
                            if _or_p == "openrouter":
                                logger.info(f"⚡ Wrap-up mid-loop burst: routing final report synthesis to {_or_m} (OpenRouter)...")
                                # Convert any tool_calls / role='tool' turns into clean text blocks so EVERY OpenRouter
                                # provider accepts the conversation without needing tools=[] schemas or failing 400 validation.
                                _txt_msgs = []
                                _tool_digest = []
                                for _m in messages:
                                    if isinstance(_m, dict):
                                        _role = _m.get("role", "user")
                                        _cnt = _m.get("content", "")
                                        if isinstance(_cnt, list):
                                            _cnt = "\n".join(p.get("text", "") for p in _cnt if isinstance(p, dict) and p.get("type") == "text")
                                        if _role == "tool":
                                            _tool_digest.append(f"### Tool Result ({_m.get('name', 'tool')}):\n{_cnt}")
                                        else:
                                            if _tool_digest and _role == "user":
                                                _cnt = "\n\n".join(_tool_digest) + "\n\n" + str(_cnt or "")
                                                _tool_digest.clear()
                                            _txt_msgs.append({"role": _role, "content": str(_cnt or "")})
                                    else:
                                        # Assistant ChatCompletionMessage from tool-calling turn (skip empty tool_calls shell)
                                        _ac = getattr(_m, "content", None) or ""
                                        if str(_ac).strip():
                                            _txt_msgs.append({"role": "assistant", "content": str(_ac)})
                                if _tool_digest:
                                    _txt_msgs.append({"role": "user", "content": "\n\n".join(_tool_digest)})
                                _b_kw = dict(
                                    model=_or_m,
                                    messages=_txt_msgs,
                                    max_tokens=min(int(kwargs.get("max_tokens") or 8192), 8192),
                                    temperature=float(kwargs.get("temperature") or 0.2),
                                    timeout=90.0,
                                    extra_body={"reasoning": {"effort": "low"}},
                                )
                                try:
                                    _b_resp = _or_c.chat.completions.create(**_b_kw)
                                except Exception as _er_r:
                                    if "reasoning" in str(_er_r).lower():
                                        _b_kw.pop("extra_body", None)
                                        _b_resp = _or_c.chat.completions.create(**_b_kw)
                                    else:
                                        raise
                                _b_txt = _clean_llm_response(_extract_text(_b_resp.choices[0].message))
                                if _b_txt and len(_b_txt) >= 300:
                                    _populate_stats(_b_txt)
                                    return _b_txt
                        except Exception as _eb_wrap:
                            logger.warning(f"Wrap-up mid-loop cloud burst failed ({_eb_wrap}); finishing on Local GPU.")
            else:
                # Model returned a final string response
                finish_reason = getattr(response.choices[0], "finish_reason", None)
                content = _choice_text(response.choices[0])

                # Check if output was truncated due to output token limit (finish_reason='length')
                full_content = re.sub(r"(.)\1{60,}", lambda m: m.group(1) * 40, content or "")
                cont_attempts = 0

                is_report_like = bool(re.search(r"(?m)^#+\s+", full_content)) or len(full_content) > 2000
                MAX_CONT_ATTEMPTS = (
                    max_cont_attempts
                    if max_cont_attempts is not None
                    else int(os.getenv("MAX_CONT_ATTEMPTS", "3"))
                )
                # Never re-run a 6-min local pass on 0 chars (llama-server already has thinking off; let caller fallback)
                # or when local output is already a complete >=9k-char report.
                if provider == "local" and (not full_content.strip() or len(full_content) >= 9000):
                    eff_max_cont = 0
                else:
                    eff_max_cont = max(1, MAX_CONT_ATTEMPTS) if not full_content.strip() else MAX_CONT_ATTEMPTS
                from src.utils.research_wrap_up import is_wrap_up_requested as _is_wrap_cont
                while finish_reason == "length" and cont_attempts < eff_max_cont and (is_report_like or cont_attempts == 0) and not (_is_wrap_cont() and len(full_content) >= 1500):
                    cont_attempts += 1
                    if cont_attempts > MAX_CONT_ATTEMPTS:
                        logger.warning(f"Max auto-continuation passes ({MAX_CONT_ATTEMPTS}) reached. Aborting continuation.")
                        break

                    logger.warning(
                        f"[{provider}:{model}] Output truncated (finish_reason='length') at {len(full_content)} chars. "
                        f"Auto-continuation pass {cont_attempts}..."
                    )

                    # Build continuation payload (without tools)
                    kwargs_cont = dict(kwargs)
                    _stop_tool_calls(kwargs_cont, provider)

                    cont_messages = list(messages)
                    if full_content.strip():
                        cont_messages.append({"role": "assistant", "content": full_content})
                        cont_messages.append({
                            "role": "user",
                            "content": (
                                "Your response was cut off due to the model output token limit. "
                                "Please CONTINUE your analysis from the exact character/word where you stopped. "
                                "CRITICAL: Maintain strict mathematical continuity for all options spreads and strike calculations "
                                "(e.g., Max Profit + Max Loss == Spread Width * 100). Do NOT repeat headings or sections you already wrote."
                            )
                        })
                    else:
                        cont_messages.append({
                            "role": "user",
                            "content": "Your previous response hit the token limit before outputting the final report. Please SKIP your reasoning preamble and output the final required format directly."
                        })
                        # A reasoning model can spend the entire budget in reasoning_content before emitting
                        # any `content` (Inkling at effort 0 still burns ~180 tokens). Retrying with the same
                        # max_tokens reproduces the empty response, so give the continuation real headroom.
                        if provider == "openrouter":
                            eb_cont = dict(kwargs_cont.get("extra_body") or {})
                            if eb_cont.get("reasoning") != {"enabled": False}:
                                eb_cont["reasoning"] = {"effort": "low"}
                            kwargs_cont["extra_body"] = eb_cont
                        try:
                            cur_tok = int(kwargs_cont.get("max_tokens") or 0)
                        except (TypeError, ValueError):
                            cur_tok = 0
                        if cur_tok and cur_tok < 16384:
                            kwargs_cont["max_tokens"] = min(max(cur_tok * 2, 2048), 16384)
                    kwargs_cont["messages"] = cont_messages

                    try:
                        cont_response = _create_completion(client, provider, **kwargs_cont)
                        cont_choice = cont_response.choices[0]
                        cont_finish = getattr(cont_choice, "finish_reason", None)
                        cont_text = _choice_text(cont_choice)
                        if cont_text and cont_text.strip():
                            full_content = f"{full_content}\n{cont_text.strip()}" if full_content else cont_text.strip()
                            is_report_like = bool(re.search(r"(?m)^#+\s+", full_content)) or len(full_content) > 2000
                        elif full_content.strip():
                            # Continuation made zero forward progress (e.g. budget consumed by thinking); stop looping.
                            break
                        finish_reason = cont_finish
                    except Exception as ce:
                        logger.error(f"Auto-continuation pass failed: {ce}")
                        break

                if not full_content:
                    logger.error(f"API returned empty content. Full response: {response}")
                    
                final_text = _clean_llm_response(full_content)
                _populate_stats(final_text)
                return final_text

        logger.warning("Max tool calls reached. Forcing LLM to finish.")
        # Force a final completion without tools
        kwargs.pop("tools", None)
        kwargs.pop("tool_choice", None)
        final_response = _create_completion(client, provider, **kwargs)
        final_text = _clean_llm_response(_choice_text(final_response.choices[0]))
        _populate_stats(final_text)
        return final_text

    except Exception as e:
        if provider == "local" and _is_connection_error(e):
            import sys

            print(_local_llm_banner(), file=sys.stderr, flush=True)
            logger.error(f"Local LLM server unreachable at {API_URL}: {e}")
            raise LocalLLMUnreachableError(
                f"Local LLM server unreachable at {API_URL}: {e}"
            ) from e
        logger.error(f"API LLM inference failed: {e}", exc_info=True)
        return ""
