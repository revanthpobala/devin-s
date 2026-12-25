from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Any

from src import config
from src.clients.search_client import is_junk_url

logger = logging.getLogger(__name__)

# Configurable model (defaults to gemini-flash-lite-latest, the cheapest tier overridable via GEMINI_GROUNDING_MODEL)
DEFAULT_GROUNDING_MODEL = os.getenv("GEMINI_GROUNDING_MODEL", "gemini-flash-lite-latest")

# Free tier: 5,000 grounded queries/month (Gemini 3 family) — generous relative to
# our ~10-12 finalists/day * 1-2 questions/day usage. Track anyway so an unexpected
# spike doesn't silently roll into paid overage ($14/1,000 queries).
USAGE_FILE = config.BASE_DIR / "data" / "gemini_grounding_usage.json"
MONTHLY_FREE_CAP = int(os.getenv("GEMINI_GROUNDING_MONTHLY_CAP", "5000"))
# A billing-cap flag is only trusted for this long, then the API is re-probed (a rate-limit 429 must
# never permanently disable grounding while the console still shows spend under the cap).
CAP_RECHECK_HOURS = float(os.getenv("GEMINI_GROUNDING_CAP_RECHECK_HOURS", "6"))
GROUNDING_TIMEOUT_SEC = float(os.getenv("GEMINI_GROUNDING_TIMEOUT_SEC", "60"))

_SEMAPHORE = threading.BoundedSemaphore(value=2)
_USAGE_LOCK = threading.Lock()
_SPENDING_CAP_EXCEEDED = False


def _has_quota() -> bool:
    global _SPENDING_CAP_EXCEEDED
    with _USAGE_LOCK:
        now = datetime.now(timezone.utc)
        month_key = now.strftime("%Y-%m")
        usage: dict[str, Any] = {}
        if USAGE_FILE.exists():
            try:
                usage = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            except Exception:
                usage = {}
        if usage.get("month") != month_key:
            _SPENDING_CAP_EXCEEDED = False
            return True
        if _SPENDING_CAP_EXCEEDED:
            return False
        if usage.get("spending_cap_exceeded"):
            # The sticky flag used to poison the whole month off one misread error (a 429 rate limit
            # was being classified as a billing cap while the console showed $30.55/$100.00 spent).
            # Re-probe after CAP_RECHECK_HOURS instead of hard-failing until month rollover.
            try:
                stamped = datetime.fromisoformat(str(usage.get("cap_exceeded_at") or ""))
                if stamped.tzinfo is None:
                    stamped = stamped.replace(tzinfo=timezone.utc)
                age_h = (now - stamped).total_seconds() / 3600.0
            except Exception:
                age_h = CAP_RECHECK_HOURS + 1.0
            if age_h < CAP_RECHECK_HOURS:
                _SPENDING_CAP_EXCEEDED = True
                logger.debug(f"Gemini grounding cap flagged {age_h:.1f}h ago; re-probing in {CAP_RECHECK_HOURS - age_h:.1f}h.")
                return False
            logger.info("Gemini grounding spending-cap flag is stale; re-probing the API.")
            _SPENDING_CAP_EXCEEDED = False
        try:
            count = int(usage.get("count", 0))
        except (ValueError, TypeError):
            count = 0
        if count >= MONTHLY_FREE_CAP:
            logger.warning(f"Gemini grounding monthly free cap ({MONTHLY_FREE_CAP}) reached.")
            return False
        return True


def _record_spending_cap_exceeded() -> None:
    global _SPENDING_CAP_EXCEEDED
    _SPENDING_CAP_EXCEEDED = True
    with _USAGE_LOCK:
        now = datetime.now(timezone.utc)
        month_key = now.strftime("%Y-%m")
        usage: dict[str, Any] = {}
        if USAGE_FILE.exists():
            try:
                usage = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            except Exception:
                usage = {}
        usage["month"] = month_key
        usage["spending_cap_exceeded"] = True
        usage["cap_exceeded_at"] = now.isoformat(timespec="seconds")
        try:
            USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            USAGE_FILE.write_text(json.dumps(usage, indent=2), encoding="utf-8")
        except Exception as e_write:
            logger.debug(f"Failed to record spending cap state: {e_write}")


def _record_quota_usage() -> None:
    with _USAGE_LOCK:
        now = datetime.now(timezone.utc)
        month_key = now.strftime("%Y-%m")
        usage: dict[str, Any] = {}
        if USAGE_FILE.exists():
            try:
                usage = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            except Exception:
                usage = {}
        if usage.get("month") != month_key:
            usage = {"month": month_key, "count": 0}
        try:
            count = int(usage.get("count", 0))
        except (ValueError, TypeError):
            count = 0
        usage["count"] = count + 1
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        USAGE_FILE.write_text(json.dumps(usage, indent=2), encoding="utf-8")


def ask_grounded(question: str, model: str | None = None) -> dict[str, Any]:
    """Ask a single grounded research question. Returns {"text": str, "citations": [...]}.

    Uses GEMINI_GROUNDING_MODEL env var (defaults to 'gemini-3.5-flash-lite') if model is not provided.
    Includes concurrency throttling via semaphore, exponential backoff on 429/rate limits, and
    records quota usage only on successful non-empty text responses.
    """
    if os.getenv("DISABLE_PAID_GROUNDING", "").strip().lower() in ("1", "true", "yes", "on"):
        logger.debug("DISABLE_PAID_GROUNDING enabled — skipping Google Grounding call.")
        return {"text": "", "citations": []}
    if not _has_quota():
        return {"text": "", "citations": []}
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.warning("GEMINI_API_KEY not set - skipping grounded search.")
        return {"text": "", "citations": []}
    target_model = model or os.getenv("GEMINI_GROUNDING_MODEL", DEFAULT_GROUNDING_MODEL)

    max_retries = 3
    for attempt in range(max_retries):
        with _SEMAPHORE:
            try:
                from google import genai

                client = genai.Client(api_key=api_key)
                interaction = client.interactions.create(
                    model=target_model,
                    input=question,
                    tools=[{"type": "google_search"}],
                    timeout=GROUNDING_TIMEOUT_SEC,
                )
                text, citations = "", []
                seen_urls = set()
                for step in getattr(interaction, "steps", []) or []:
                    if getattr(step, "type", None) == "model_output":
                        for block in getattr(step, "content", []) or []:
                            if getattr(block, "type", None) == "text":
                                text += getattr(block, "text", "") or ""
                                for ann in getattr(block, "annotations", []) or []:
                                    ann_type = getattr(ann, "type", None)
                                    ann_url = getattr(ann, "url", "") or ""
                                    ann_title = getattr(ann, "title", "") or ann_url
                                    if ann_type == "url_citation" and not (
                                        is_junk_url(ann_url) or is_junk_url(ann_title)
                                    ):
                                        if ann_url not in seen_urls:
                                            seen_urls.add(ann_url)
                                            citations.append({"title": ann_title, "url": ann_url})
                if text.strip():
                    _record_quota_usage()
                    return {"text": text, "citations": citations}
                else:
                    logger.debug(f"Gemini grounding returned empty text for question: {question[:60]}")
                    return {"text": "", "citations": []}
            except Exception as e:
                err_str = str(e).lower()
                # Check payment/billing depletion before rate-limit: Google 402 messages mention
                # "higher rate limits", which previously masked prepayment depletion and retried 3x.
                is_payment_required = any(
                    x in err_str
                    for x in ("402", "payment_required", "credits are depleted", "prepayment credits")
                )
                is_rate_limit = not is_payment_required and any(
                    x in err_str for x in ("429", "rate", "resourceexhausted", "too_many_requests", "quota exceeded")
                )
                if is_payment_required or (
                    not is_rate_limit
                    and any(x in err_str for x in ("spending cap", "spend cap", "project has exceeded", "billing"))
                ):
                    logger.warning(
                        f"Gemini grounding billing/credit cap reached: {e}. "
                        "Fast-failing future grounding calls. (Manage billing at https://aistudio.google.com/billing)"
                    )
                    _record_spending_cap_exceeded()
                    return {"text": "", "citations": []}
                if is_rate_limit and attempt < max_retries - 1:
                    backoff = (2 ** attempt) * 1.5 + random.uniform(0.1, 0.5)
                    logger.warning(
                        f"Gemini grounding rate limit (attempt {attempt+1}/{max_retries}), retrying in {backoff:.1f}s: {e}"
                    )
                    time.sleep(backoff)
                    continue
                logger.warning(f"Gemini grounded search failed for '{question[:80]}': {e}")
                return {"text": "", "citations": []}
    return {"text": "", "citations": []}


def format_grounded_block(ticker: str, question: str, model: str | None = None) -> str:
    result = ask_grounded(question, model=model)
    res_text = str(result.get("text", ""))
    if not res_text:
        return f"--- GOOGLE-GROUNDED RESEARCH ({ticker}) ---\n(unavailable)\n"
    return f"--- GOOGLE-GROUNDED RESEARCH ({ticker}) ---\n{res_text}\n"
