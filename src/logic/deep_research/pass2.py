"""pass2.py — Dual-model Pass 2 LLM inference (Model A proprietary + Model B independent)."""
from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

from src import config
from src.clients.llm_client import cloud_mode, query_local_llm

logger = logging.getLogger(__name__)

# Only serialize on single-slot servers; when LLM_LOCAL_CONCURRENCY >= 2, llm_client.py's
# slot + KV-budget semaphores safely schedule across llama-server --parallel slots.
_LOCAL_GPU_LOCK = threading.Lock()


def _gpu_guard():
    return contextlib.nullcontext() if int(getattr(config, "LLM_LOCAL_CONCURRENCY", 1)) >= 2 else _LOCAL_GPU_LOCK


@dataclass
class Pass2Result:
    response: str = ""        # Model A (proprietary / Pine Gem)
    ind_response: str = ""    # Model B (independent macro)


def _detect_provider(use_remote: bool) -> tuple[bool, str]:
    """Return ``(will_use_remote, provider_label)``."""
    if not use_remote:
        return False, "local-gpu (llama-cpp-server)"
    has_key = bool(
        os.getenv("META_AI_API_KEY")
        or os.getenv("OPENROUTER_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
    )
    if not has_key:
        return False, "cloud tier (no remote key)" if cloud_mode() else "local-gpu (no remote key)"
    meta_key = os.getenv("META_AI_API_KEY")
    if meta_key:
        model = os.getenv("META_LLM", "muse-spark-1.2-contributor")
    else:
        candidate_model = (
            os.getenv("CHAT_MODEL")
            or os.getenv("OPENROUTER_MODEL")
            or os.getenv("SMART_LLM")
            or os.getenv("FAST_LLM")
            or "openrouter/free"
        )
        model = candidate_model.lstrip("=").strip() if candidate_model else "openrouter/free"
    return True, f"cloud tier ({model})" if cloud_mode() else f"remote API ({model})"


def _wrap_up_burst_model() -> Optional[str]:
    """When the user clicks '⚡ Finish', burst not-yet-started synthesis calls to the fast external
    OpenRouter model (~20s vs ~9 min local prefill+decode) while keeping normal runs 100% on Local GPU."""
    has_or = bool(
        os.getenv("OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_KEY")
        or os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
    )
    if not has_or:
        return None
    m = (
        os.getenv("WRAP_UP_MODEL")
        or os.getenv("FAST_LLM")
        or os.getenv("WRITER_MODEL")
        or os.getenv("OPENROUTER_MODEL")
        or "z-ai/glm-5.3-flash"
    )
    return m.lstrip("=").strip() if m else "z-ai/glm-5.3-flash"


def _call_model(
    system_prompt: str,
    user_prompt: str,
    image_paths: list,
    date_str: str,
    use_remote: bool,
    label: str,
    ticker: str,
    is_independent: bool = False,
    max_tool_batches: Optional[int] = None,
    stats_out: Optional[dict] = None,
    max_tokens: int = 16384,
) -> str:
    """Run one LLM pass: normal runs stay on Local GPU (unless use_remote); '⚡ Finish' bursts to external cloud."""
    resp = None
    tool_ctx = f"The simulated date is {date_str}. Treat {date_str} as the present day.{' [INDEPENDENT]' if is_independent else ''}"
    allow_tools = (max_tool_batches is None) or (max_tool_batches > 0)
    from src.utils.research_wrap_up import is_wrap_up_requested

    burst_model = _wrap_up_burst_model() if (not use_remote and is_wrap_up_requested(ticker=ticker)) else None
    if burst_model:
        try:
            logger.info(
                f"[{ticker}] ⚡ Wrap-up burst: offloading {label} synthesis to external model ({burst_model}, 0 tool loops)..."
            )
            resp = query_local_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_mode=False,
                use_openrouter=True,
                model=burst_model,
                image_paths=[],
                use_tools=False,
                max_tokens=min(max_tokens, 8192),
                summarize_tool_context=tool_ctx,
                max_tool_batches=0,
                stats_out=stats_out,
                reasoning_effort="low",
                max_cont_attempts=0,
            )
        except Exception as e_b:
            logger.warning(f"[{ticker}] Wrap-up cloud burst for {label} failed ({e_b}) — falling back to Local GPU.")
            resp = None

    if not resp and use_remote:
        try:
            resp = query_local_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_mode=False,
                use_openrouter=True,
                image_paths=image_paths,
                use_tools=allow_tools,
                max_tokens=max_tokens,
                summarize_tool_context=tool_ctx,
                max_tool_batches=max_tool_batches,
                stats_out=stats_out,
                reasoning_effort="low",
            )
        except Exception as e:
            logger.warning(f"[{ticker}] Remote API inference for {label} failed ({e}) — falling back to Local GPU!")
            resp = None

    if not resp and cloud_mode():
        logger.error(
            f"[{ticker}] Cloud tier: external {label} returned empty — local fallback is disabled "
            f"for CLOUD runs. Check the remote provider key/model."
        )
        return ""

    if not resp:
        # Serialize multimodal (mmproj Vision) requests on llama-server — concurrent image encodes
        # can OOM/crash llama-server — while text-only calls still share --parallel slots.
        lock_ctx = _LOCAL_GPU_LOCK if image_paths else _gpu_guard()
        with lock_ctx:
            logger.info(f"[{ticker}] Executing {label} with Local GPU LLM Server (max_tokens={max_tokens})...")
            resp = query_local_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_mode=False,
                use_openrouter=False,
                image_paths=image_paths,
                use_tools=allow_tools,
                disable_thinking=True,
                max_tokens=max_tokens,
                summarize_tool_context=tool_ctx,
                max_tool_batches=max_tool_batches,
                stats_out=stats_out,
            )
    return resp or ""


def run_pass2(
    ticker: str,
    date_str: str,
    system_prompt: str,
    user_prompt: str,
    system_prompt_independent: str,
    independent_user_prompt: str,
    image_paths_model_a: list,
    image_paths_model_b: list,
    force_local: bool = False,
    skip_model_b: bool = False,
    max_tool_batches_a: int = 3,
    max_tool_batches_b: int = 3,
    stats_a: Optional[dict] = None,
    stats_b: Optional[dict] = None,
    max_tokens: int = 16384,
) -> Pass2Result:
    """Run Model A (and conditionally Model B), concurrent when remote key is present."""
    use_remote = not force_local
    will_use_remote, provider_label = _detect_provider(use_remote)

    logger.info(
        f"[{ticker}] Pass 2 — Model A (Pine Gem){' + Model B (Independent)' if not skip_model_b else ' (Model B Skipped)'}: {provider_label}"
    )

    if skip_model_b:
        logger.info(f"[{ticker}] Pass 2 — launching Model A (max tool batches: {max_tool_batches_a})...")
        response = _call_model(
            system_prompt, user_prompt, image_paths_model_a,
            date_str, will_use_remote, "Model A (Pine Gem)", ticker, False,
            max_tool_batches=max_tool_batches_a, stats_out=stats_a, max_tokens=max_tokens,
        )
        return Pass2Result(response=response, ind_response="")

    # Run Models A & B concurrently whenever 2 slots are actually free.
    # 3 slots total: with 1 active Deep job, A+B take slots 1+2 and Local Triage keeps slot 3 (halves wall time).
    # With 2+ active Deep jobs each job stays sequential (1 slot each) so we never oversubscribe the -c 256k KV.
    from src.utils.research_wrap_up import is_wrap_up_requested as _wrap_p2_chk
    if will_use_remote or _wrap_p2_chk(ticker=ticker):
        run_concurrent = True
    else:
        try:
            from src.ui.services.research_queue import get_active_deep_research_count

            _slots = int(getattr(config, "LLM_LOCAL_CONCURRENCY", 3) or 3)
            _deep = int(get_active_deep_research_count() or 0)
            # This job is already counted in _deep; concurrent A+B needs one spare slot for B.
            run_concurrent = bool(_deep <= 1 and (_slots - _deep) >= 2)
        except Exception as e_p2:
            logger.debug(f"[{ticker}] Pass 2 concurrency probe failed ({e_p2}); running sequentially")
            run_concurrent = False

    if run_concurrent:
        logger.info(
            f"[{ticker}] Pass 2 — launching Models A & B CONCURRENTLY "
            f"({'remote' if will_use_remote else 'local-gpu, 2 free slots'})..."
        )
        # Wall-clock cap: a hung HTTP socket used to wedge the single GPU slot for 9+ hours
        # (max MODEL_B 33,800s). Explicit shutdown(wait=False) ensures TimeoutError actually
        # unblocks instead of hanging inside ThreadPoolExecutor.__exit__'s shutdown(wait=True).
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            fut_a = executor.submit(
                _call_model, system_prompt, user_prompt, image_paths_model_a,
                date_str, will_use_remote, "Model A (Pine Gem)", ticker, False,
                max_tool_batches_a, stats_a, max_tokens,
            )
            fut_b = executor.submit(
                _call_model, system_prompt_independent, independent_user_prompt, image_paths_model_b,
                date_str, will_use_remote, "Model B (Independent)", ticker, True,
                max_tool_batches_b, stats_b, max_tokens,
            )
            deadline = time.monotonic() + 1500.0
            try:
                response = fut_a.result(timeout=max(0.1, deadline - time.monotonic()))
            except concurrent.futures.TimeoutError:
                logger.warning(f"[{ticker}] Pass 2 Model A timed out after 1500s; continuing with Model B only")
                response = ""
            try:
                ind_response = fut_b.result(timeout=max(0.1, deadline - time.monotonic()))
            except concurrent.futures.TimeoutError:
                logger.warning(f"[{ticker}] Pass 2 Model B timed out after 1500s; continuing with Model A only")
                ind_response = ""
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
    else:
        logger.info(f"[{ticker}] Pass 2 — launching Model A sequentially on Local GPU (max tool batches: {max_tool_batches_a})...")
        response = _call_model(
            system_prompt, user_prompt, image_paths_model_a,
            date_str, False, "Model A (Pine Gem)", ticker, False,
            max_tool_batches=max_tool_batches_a, stats_out=stats_a, max_tokens=max_tokens,
        )
        logger.info(f"[{ticker}] Pass 2 — launching Model B sequentially on Local GPU (max tool batches: {max_tool_batches_b})...")
        ind_response = _call_model(
            system_prompt_independent, independent_user_prompt, image_paths_model_b,
            date_str, False, "Model B (Independent)", ticker, True,
            max_tool_batches=max_tool_batches_b, stats_out=stats_b, max_tokens=max_tokens,
        )

    return Pass2Result(response=response, ind_response=ind_response)
