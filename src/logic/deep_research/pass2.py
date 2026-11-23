"""pass2.py — Dual-model Pass 2 LLM inference (Model A proprietary + Model B independent)."""
from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import os
import threading
from dataclasses import dataclass
from typing import Optional

from src import config
from src.clients.llm_client import query_local_llm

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
        os.getenv("META_AI_API_KEY") or os.getenv("OPENROUTER_KEY") or os.getenv("OPENROUTER_API_KEY")
    )
    if not has_key:
        return False, "local-gpu (no remote key)"
    meta_key = os.getenv("META_AI_API_KEY")
    if meta_key:
        model = os.getenv("META_LLM", "muse-spark-1.2-contributor")
    else:
        candidate_model = (
            os.getenv("OPENROUTER_MODEL")
            or os.getenv("SMART_LLM")
            or os.getenv("FAST_LLM")
            or "openrouter/free"
        )
        model = candidate_model.lstrip("=").strip() if candidate_model else "openrouter/free"
    return True, f"remote API ({model})"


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
    """Run one LLM pass: remote first, local-GPU fallback."""
    resp = None
    tool_ctx = f"The simulated date is {date_str}. Treat {date_str} as the present day.{' [INDEPENDENT]' if is_independent else ''}"
    if use_remote:
        try:
            resp = query_local_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_mode=False,
                use_openrouter=True,
                image_paths=image_paths,
                use_tools=True,
                max_tokens=max_tokens,
                summarize_tool_context=tool_ctx,
                max_tool_batches=max_tool_batches,
                stats_out=stats_out,
            )
        except Exception as e:
            logger.warning(f"[{ticker}] Remote API inference for {label} failed ({e}) — falling back to Local GPU!")
            resp = None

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
                use_tools=True,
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

    # If using remote API or if local llama-server has >= 2 concurrent slots configured,
    # Models A & B can safely execute concurrently across parallel worker threads.
    local_concurrency = getattr(config, "LLM_LOCAL_CONCURRENCY", 1)
    if will_use_remote or local_concurrency >= 2:
        logger.info(
            f"[{ticker}] Pass 2 — launching Models A & B CONCURRENTLY "
            f"({provider_label if will_use_remote else f'local-gpu, {local_concurrency} slots'})..."
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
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
            response = fut_a.result()
            ind_response = fut_b.result()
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
