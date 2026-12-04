"""debate.py — Multi-Agent Bull vs Bear debate (local LLM, free path)."""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from src.clients.llm_client import API_URL, cloud_mode, query_local_llm
from src.logic.deep_research.pass2 import _gpu_guard

logger = logging.getLogger(__name__)

_MAX_LOCAL_DEBATE_CHARS = int(os.getenv("MAX_LOCAL_DEBATE_CHARS", "200000"))

_BULL_SYS = (
    "You are a rigorous, evidence-based Bullish Technical & Fundamental Analyst operating under Ponytail Finance rules (Occam's Razor, minimal bloat, hard math). "
    "Your job is to identify valid positive drivers, catalyst timelines, and support levels for this ticker. "
    "CRITICAL RULES: Every claim must cite an exact Data Window field name or verified news item. "
    "Never fabricate moving average levels or invent technical indicators. Never contradict the pre-decoded Section 2d-1 engine math. "
    "Measured lane priors: RR_SETUP+PB is the proven lane, COIL is measured negative (-0.31R) — attack any COIL long thesis. "
    "A quality oversold leader (rising 200 SMA, market-wide flush, no ticker-specific guidance cut) is a measured bottom-fish, not a knife. "
    "Output your bull case in a concise, punchy markdown format."
)

_BEAR_SYS = (
    "You are a skeptical, disciplined Bearish Technical & Fundamental Analyst operating under Ponytail Finance rules (Occam's Razor, minimal bloat, hard math). "
    "Your job is to identify risks, overhead supply resistance, catalyst timing risks, and valuation/extension headwinds. "
    "CRITICAL RULES: Every claim must cite an exact Data Window field name or verified news item. "
    "Never fabricate moving average levels or invent technical indicators. Never contradict the pre-decoded Section 2d-1 engine math. "
    "Do not fight the tape phase: in REBOUND_RECOVERY (SPY > 5 EMA, +2% off the 10d low, rising 200 SMA) Stage-2 RS leaders historically "
    "win ~65% over 21d — bear cases must rest on ticker-specific facts, not on SPY being below its lagging 20 EMA. "
    "Output your bear case in a concise, punchy markdown format."
)


@dataclass
class DebateResult:
    bull_case: str = ""
    bear_case: str = ""
    bull_rebuttal: str = ""
    bear_rebuttal: str = ""


def _local_server_up() -> bool:
    try:
        with urllib.request.urlopen(f"{API_URL}/models", timeout=1.0) as r:
            return r.status == 200
    except Exception:
        return False


def _run_agent(
    sys_prompt: str,
    user_prompt: str,
    max_tokens: int = 4096,
    force_local: bool = False,
    local_up: bool = True,
    force_remote: bool = False,
) -> str:
    res = ""
    if (local_up or force_local) and not force_remote:
        local_prompt = (
            user_prompt[:_MAX_LOCAL_DEBATE_CHARS]
            if len(user_prompt) > _MAX_LOCAL_DEBATE_CHARS
            else user_prompt
        )
        local_max_toks = min(max_tokens, 6144)
        # Run Bull and Bear concurrently across the 2 Deep GPU slots when LLM_LOCAL_CONCURRENCY >= 2
        with _gpu_guard():
            res = query_local_llm(
                system_prompt=sys_prompt,
                user_prompt=local_prompt,
                use_openrouter=False,
                use_tools=False,
                disable_thinking=True,
                max_tokens=local_max_toks,
            )
    if (not res or not res.strip()) and not force_local:
        res = query_local_llm(
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            use_openrouter=True,
            use_tools=False,
            disable_thinking=True,
            reasoning_effort="low",
            model=os.getenv("DEBATE_MODEL") or os.getenv("FAST_LLM") or None,
            max_tokens=max_tokens,
        )
    return res


def run_debate(
    ticker: str,
    date_str: str,
    debate_payload: str,
    tdir: Path,
    dw_str: str = "",
    force_local: bool = False,
    max_tokens: int = 4096,
    force_remote: bool = False,
) -> DebateResult:
    """Run Bull/Bear debate + rebuttals (local LLM by default, external for CLOUD tier).

    Uses ``{ticker}_debate_v2.json`` as a cache so re-runs skip the LLM calls.
    Returns a :class:`DebateResult`.
    """
    import concurrent.futures
    import hashlib

    force_remote = force_remote or cloud_mode()

    safe = ticker.replace(":", "_")
    cache_file = tdir / f"{safe}_debate_v2.json"
    
    # Hash only the Data Window string
    hash_target = dw_str
    if not hash_target and "DATA PAYLOAD:" in debate_payload:
        hash_target = debate_payload.split("DATA PAYLOAD:")[1].strip()
    elif not hash_target:
        hash_target = debate_payload
    payload_hash = hashlib.sha256(hash_target.encode("utf-8")).hexdigest()[:16]

    if cache_file.exists() and not os.getenv("FORCE_REDO_DEBATE"):
        try:
            d = json.loads(cache_file.read_text(encoding="utf-8"))
            if d.get("payload_hash") == payload_hash and str(d.get("bull_case") or "").strip() and str(d.get("bear_case") or "").strip():
                logger.info(f"[{ticker}] Found cached Multi-Agent Debate with matching DW hash — skipping to Pass 2...")
                return DebateResult(
                    bull_case=d.get("bull_case", ""),
                    bear_case=d.get("bear_case", ""),
                    bull_rebuttal=d.get("bull_rebuttal", ""),
                    bear_rebuttal=d.get("bear_rebuttal", ""),
                )
            else:
                logger.info(f"[{ticker}] Cached debate has stale payload hash ({d.get('payload_hash')} != {payload_hash}), re-running debate...")
        except Exception as e:
            logger.warning(f"[{ticker}] Failed to read cached debate ({e}), recomputing...")

    local_up = _local_server_up() and not force_remote
    if os.getenv("_DR_ACTIVE_TIER") in ("MID", "CLOUD"):
        max_tokens = int(os.getenv("MID_DEBATE_MAX_TOKENS", "1536"))
    def _await_pair(f1, f2, label: str, timeout_s: float = 600.0) -> tuple[str, str]:
        deadline = time.monotonic() + timeout_s
        vals = []
        for tag, fut in (("Bull", f1), ("Bear", f2)):
            rem = max(0.1, deadline - time.monotonic())
            try:
                vals.append(fut.result(timeout=rem))
            except concurrent.futures.TimeoutError:
                logger.warning(f"[{ticker}] {label} {tag} agent timed out after {timeout_s:.0f}s; continuing without it")
                vals.append("")
        return vals[0], vals[1]

    logger.info(f"[{ticker}] Running Bull and Bear Agents (workers=2, max_tokens={max_tokens})...")
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        f_bull = executor.submit(_run_agent, _BULL_SYS, f"TICKER: {ticker}\n\nDATA PAYLOAD:\n{debate_payload}", max_tokens, force_local, local_up, force_remote)
        f_bear = executor.submit(_run_agent, _BEAR_SYS, f"TICKER: {ticker}\n\nDATA PAYLOAD:\n{debate_payload}", max_tokens, force_local, local_up, force_remote)
        bull_case, bear_case = _await_pair(f_bull, f_bear, "Debate Round 1", 600.0)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    bull_rebuttal = ""
    bear_rebuttal = ""
    from src.utils.research_wrap_up import is_wrap_up_requested
    if is_wrap_up_requested(ticker=ticker):
        logger.info(f"[{ticker}] ⚡ Wrap-up requested — skipping Round 2 rebuttals and advancing directly to Pass 2.")
    elif str(bull_case or "").strip() and str(bear_case or "").strip():
        logger.info(f"[{ticker}] Running Rebuttal Agents (workers=2)...")
        executor_r = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        try:
            f_bull_reb = executor_r.submit(
                _run_agent,
                _BULL_SYS + " You are now in the rebuttal phase. Read the Bear Case below and systematically destroy their arguments.",
                f"TICKER: {ticker}\n\nDATA PAYLOAD:\n{debate_payload}\n\n--- THE BEAR CASE ---\n{bear_case}",
                max_tokens,
                force_local,
                local_up,
                force_remote,
            )
            f_bear_reb = executor_r.submit(
                _run_agent,
                _BEAR_SYS + " You are now in the rebuttal phase. Read the Bull Case below and systematically destroy their arguments.",
                f"TICKER: {ticker}\n\nDATA PAYLOAD:\n{debate_payload}\n\n--- THE BULL CASE ---\n{bull_case}",
                max_tokens,
                force_local,
                local_up,
                force_remote,
            )
            bull_rebuttal, bear_rebuttal = _await_pair(f_bull_reb, f_bear_reb, "Debate Round 2", 600.0)
        finally:
            executor_r.shutdown(wait=False, cancel_futures=True)

    # Cache to disk
    if str(bull_case or "").strip() and str(bear_case or "").strip():
        try:
            tdir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps({
                    "payload_hash": payload_hash,
                    "bull_case": bull_case,
                    "bear_case": bear_case,
                    "bull_rebuttal": bull_rebuttal,
                    "bear_rebuttal": bear_rebuttal,
                }, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"[{ticker}] Failed to cache debate: {e}")

    return DebateResult(
        bull_case=bull_case,
        bear_case=bear_case,
        bull_rebuttal=bull_rebuttal,
        bear_rebuttal=bear_rebuttal,
    )


def format_debate_markdown(ticker: str, date_str: str, result: DebateResult) -> str:
    if not result or not (str(result.bull_case or "").strip() or str(result.bear_case or "").strip()):
        return ""
    return (
        f"# {ticker} | BULL VS BEAR MULTI-AGENT DEBATE ({date_str})\n\n"
        f"## Bull Case (Opening)\n{result.bull_case.strip()}\n\n"
        f"## Bear Case (Opening)\n{result.bear_case.strip()}\n\n"
        f"## Bull Rebuttal\n{result.bull_rebuttal.strip()}\n\n"
        f"## Bear Rebuttal\n{result.bear_rebuttal.strip()}\n"
    )


def format_debate_block(result: DebateResult) -> str:
    if not result or not (str(result.bull_case or "").strip() or str(result.bear_case or "").strip()):
        return ""
    return (
        "--- 2f. LOCAL RESEARCHER DEBATE (MULTI-AGENT) ---\n"
        "Local analysts conducted a debate on this ticker citing Data Window ground truth:\n\n"
        "🟢 BULL CASE:\n"
        f"{result.bull_case}\n\n"
        "🔴 BEAR CASE:\n"
        f"{result.bear_case}\n\n"
        "🟢 BULL REBUTTAL:\n"
        f"{result.bull_rebuttal}\n\n"
        "🔴 BEAR REBUTTAL:\n"
        f"{result.bear_rebuttal}\n\n"
        "You are the Portfolio Manager (Judge). You MUST settle these disagreements in your final thesis and either formulate the trade plan or state NO TRADE and the level where it becomes one."
    )
