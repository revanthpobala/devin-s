"""grounded_pack.py — targeted Google-grounded research questions per ticker.

Each question is its own titled, citable SOURCES section. They run in parallel and are
disk-cached under the ticker's raw artifact dir so a re-run spends no grounding quota.
Citations (title + URL) are preserved for the report's numbered Sources list.
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

_TAIL = ("Dated facts with numbers only; write dates as YYYY-MM-DD; say \"unknown\" where a fact "
         "is not found. No opinions, no recommendations.")

TOPICS: List[Tuple[str, str, str]] = [
    ("results", "Latest results & guidance",
     "Latest quarterly results for {t}: revenue, EPS, gross and operating margins, free cash flow, "
     "segment or product-line growth, guidance for next quarter and the full year versus consensus, "
     "and the earnings report date. " + _TAIL),
    ("valuation", "Valuation & analysts",
     "{t} valuation and analyst view: forward P/E, EV/sales versus direct peers and versus its own "
     "5-year range, consensus price target low/median/high, and every rating or price-target change "
     "in the last 30 days with its date. " + _TAIL),
    ("competition", "Competitive position & industry",
     "{t} competitive position and industry: market share versus named rivals, the secular drivers "
     "of the business, and the main competitive threats with dates. " + _TAIL),
    ("catalysts", "Catalyst calendar",
     "Catalyst calendar for {t} over the next 6 months: the next earnings date, product launches, "
     "regulatory decisions, investor days, share-lockup expirations, index additions or removals, "
     "and the upcoming FOMC, CPI and NFP dates. " + _TAIL),
    ("risks", "Risks",
     "Known risks for {t}: litigation, regulation and investigations, customer concentration, debt "
     "maturities, insider selling, and short interest. " + _TAIL),
    ("sector", "Sector & market context",
     "{t} sector and market context: the sector's recent trend versus the S&P 500, the "
     "interest-rate backdrop, and market sentiment relevant to this stock. " + _TAIL),
    ("exposure", "Policy & macro exposure",
     "Policy and macro exposure for {t}: revenue by geography; subsidies, tax credits and "
     "government contracts; political or regulatory ties of executives and owners; dependence "
     "on AI and datacenter capex; China and tariff exposure; interest-rate sensitivity; and "
     "named key suppliers and customers with their tickers. " + _TAIL),
]

PLANNER_VERSION = 1
PLANNER_MAX_QUERIES = int(os.getenv("GROUNDED_PLANNER_MAX_QUERIES", "5"))
_BASELINE_TOPIC_KEYS = {topic for topic, _, _ in TOPICS}

_PLANNER_SCHEMA = {
    "type": "object",
    "properties": {
        "queries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "title": {"type": "string"},
                    "question": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["topic", "title", "question"],
            },
        }
    },
    "required": ["queries"],
}


def _planner_enabled() -> bool:
    return os.getenv("GROUNDED_DYNAMIC_PLANNER", "1").strip().lower() in ("1", "true", "yes", "on")


def _compact(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, str):
        return value[:700]
    if isinstance(value, dict):
        if depth >= 2:
            return str(value)[:500]
        return {str(k)[:60]: _compact(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, (list, tuple)):
        if depth >= 2:
            return [str(v)[:100] for v in value[:5]]
        return [_compact(v, depth + 1) for v in value[:8]]
    return str(value)[:300]


def _plan_path(cache_dir: Path, ticker: str) -> Path:
    return Path(cache_dir) / f"{ticker.replace(':', '_')}_grounded_plan.json"


def _topic_slug(value: Any, idx: int) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", str(value or "").lower()).strip("_")[:32]
    if not slug:
        slug = f"query_{idx + 1}"
    if slug not in _BASELINE_TOPIC_KEYS and not slug.startswith("dyn_"):
        slug = f"dyn_{slug}"
    return slug[:44]


def _validate_plan(data: Any, max_queries: int = PLANNER_MAX_QUERIES) -> List[Tuple[str, str, str]]:
    if not isinstance(data, dict) or not isinstance(data.get("queries"), list):
        return []
    out: List[Tuple[str, str, str]] = []
    seen = set()
    for idx, item in enumerate(data["queries"]):
        if not isinstance(item, dict):
            continue
        question = re.sub(r"\s+", " ", str(item.get("question") or "")).strip()
        if len(question) < 35:
            continue
        if len(question) > 2200:
            question = question[:2200]
        if "{t}" not in question:
            question = "{t}: " + question
        title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()[:90]
        slug = _topic_slug(item.get("topic"), idx)
        base = slug
        n = 2
        while slug in seen:
            slug = f"{base}_{n}"[:44]
            n += 1
        seen.add(slug)
        out.append((slug, title or f"Research query {idx + 1}", question))
        if len(out) >= max_queries:
            break
    return out if len(out) >= 2 else []


def _cached_plan(path: Path, date_str: str) -> List[Tuple[str, str, str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("planner_version") != PLANNER_VERSION:
            return []
        if date_str and str(data.get("date") or "") != str(date_str):
            return []
        return _validate_plan(data)
    except Exception:
        return []


def plan_grounded_queries(
    ticker: str,
    cache_dir: Path,
    date_str: str,
    dw_dict: dict | None,
    planner_context: dict | None,
) -> List[Tuple[str, str, str]]:
    """Use the local LLM to merge/replace the fixed grounded topics for this ticker.

    The selected plan is disk-cached so reruns ask the same questions without spending
    another planning inference. Any planner failure falls back to the static TOPICS.
    """
    if not _planner_enabled():
        return []
    path = _plan_path(cache_dir, ticker)
    if path.exists():
        cached = _cached_plan(path, date_str)
        if cached:
            logger.info(f"[{ticker}] Dynamic grounded planner cache hit ({len(cached)} queries).")
            return cached

    try:
        from src.clients.llm_client import _extract_json_response, cloud_mode, local_llm_ready, query_local_llm

        if not cloud_mode() and not local_llm_ready(timeout=1.0):
            logger.info(f"[{ticker}] Dynamic grounded planner skipped: local LLM unavailable; using static topics.")
            return []

        context_blob = json.dumps({
            "ticker": ticker,
            "date": date_str,
            "technical_data_window": _compact(dw_dict or {}),
            "research_context": _compact(planner_context or {}),
        }, default=str, ensure_ascii=False)[:7000]
        checklist = "\n".join(f"- {title}" for _, title, _ in TOPICS)
        system_prompt = (
            "You plan targeted Google-grounded research queries for one stock before deep research. "
            "Output JSON only. Produce 3 to 5 self-contained queries. Merge related baseline topics when natural, "
            "but preserve coverage of latest financial results/guidance, forward catalysts, valuation/market context, "
            "and key risks. Add ticker-specific angles suggested by the context, such as earnings proximity, customer/supplier "
            "concentration, regulation, litigation, debt, tariffs, or a short/management thesis. Each question must request "
            "dated facts and numbers, include the literal ticker placeholder {t}, and avoid opinions or recommendations."
        )
        user_prompt = (
            f"TICKER: {ticker}\nDATE: {date_str}\n\n"
            f"BASELINE COVERAGE CHECKLIST:\n{checklist}\n\n"
            f"CONTEXT:\n{context_blob}"
        )
        _cloud = cloud_mode()
        logger.info(f"[{ticker}] Dynamic grounded planner running on {'external model' if _cloud else 'local LLM'}...")
        raw = query_local_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_mode=True,
            json_schema=_PLANNER_SCHEMA,
            use_openrouter=_cloud,
            use_tools=False,
            disable_thinking=True,
            max_tokens=1000,
        ) or ""
        data = _extract_json_response(raw)
        topics = _validate_plan(data)
        if not topics:
            logger.warning(f"[{ticker}] Dynamic grounded planner returned no usable queries; using static topics.")
            return []
        payload = {
            "planner_version": PLANNER_VERSION,
            "ticker": ticker,
            "date": date_str,
            "queries": [{"topic": t, "title": title, "question": q} for t, title, q in topics],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"[{ticker}] dynamic grounded plan cache write failed: {e}")
        logger.info(f"[{ticker}] Dynamic grounded planner selected {len(topics)} queries: {', '.join(t for t, _, _ in topics)}")
        return topics
    except Exception as e:
        logger.warning(f"[{ticker}] Dynamic grounded planner failed ({e}); using static topics.")
        return []


def _cache_path(cache_dir: Path, ticker: str, topic: str) -> Path:
    return Path(cache_dir) / f"{ticker.replace(':', '_')}_grounded_{topic}.json"


def _ask_one(ticker: str, cache_dir: Path, topic: str, title: str, question: str) -> Dict[str, Any]:
    from src.clients.google_grounding_client import ask_grounded

    path = _cache_path(cache_dir, ticker, topic)
    if path.exists():
        try:
            out = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(out, dict) and out.get("topic") == topic and bool(str(out.get("text") or "").strip()):
                return out
        except Exception:
            pass
    logger.info(f"[{ticker}] Grounded {topic} fetch started.")
    res: Dict[str, Any] = {}
    try:
        res = ask_grounded(question.replace("{t}", ticker)) or {}
    except Exception as e:
        logger.debug(f"[{ticker}] grounded {topic} failed: {e}")
    out = {"topic": topic, "title": title, "text": str(res.get("text") or ""),
           "citations": [c for c in (res.get("citations") or []) if isinstance(c, dict)
                         and c.get("url")]}

    if not out["text"].strip():
        try:
            from src.clients.search_client import ask_brave_answers
            formatted_q = question.replace("{t}", ticker)
            res_brave = ask_brave_answers(formatted_q)
            if res_brave and res_brave.get("text", "").strip():
                out["text"] = res_brave["text"].strip()
                out["citations"] = res_brave.get("citations") or []
                out["source_backend"] = "brave_answers"
                logger.info(f"[{ticker}] Grounded {topic} populated via Brave Answers AI.")
        except Exception as e_ba:
            logger.debug(f"[{ticker}] Brave Answers fallback for {topic} failed: {e_ba}")

    if not out["text"].strip():
        try:
            from src.clients.search_client import search_web
            search_query = f"{ticker} {title} financial guidance news"
            search_results = search_web(search_query, max_results=3)
            if search_results:
                paragraphs = []
                fb_cites = []
                for sr in search_results:
                    b = str(sr.get("body") or "").strip()
                    t = str(sr.get("title") or "").strip()
                    u = str(sr.get("href") or "").strip()
                    if b:
                        paragraphs.append(f"{t}: {b}" if t else b)
                    if u:
                        fb_cites.append({"title": t or u, "url": u})
                if paragraphs:
                    out["text"] = "\n\n".join(paragraphs)
                    out["citations"] = fb_cites
                    out["source_backend"] = "search_web_fallback"
                    logger.info(f"[{ticker}] Grounded {topic} populated via search_web fallback ({len(paragraphs)} items).")
        except Exception as e_fb:
            logger.debug(f"[{ticker}] search_web fallback for {topic} failed: {e_fb}")

    logger.info(f"[{ticker}] Grounded {topic} fetch finished ({len(out['text'].strip())} chars).")
    if out["text"].strip():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(out, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"[{ticker}] grounded {topic} cache write failed: {e}")
    else:
        logger.warning(f"[{ticker}] grounded {topic} returned empty text — NOT caching empty failure.")
    return out


def fetch_grounded_pack(
    ticker: str,
    cache_dir: Path,
    date_str: str = "",
    dw_dict: dict | None = None,
    planner_context: dict | None = None,
) -> List[Dict[str, Any]]:
    """Ask grounded questions with controlled concurrency (max 2 parallel workers)."""
    topics = TOPICS
    if planner_context is not None:
        planned = plan_grounded_queries(ticker, Path(cache_dir), date_str, dw_dict, planner_context)
        if planned:
            topics = planned
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        return list(ex.map(lambda a: _ask_one(ticker, cache_dir, *a), topics))


def pack_sections(pack: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """One (title, body) source section per topic. Summary text only: numbers are traced to the
    section name, and the citation URLs (opaque redirects) cost ~2/3 of the block's tokens."""
    return [(f"Grounded: {item.get('title') or item.get('topic')}",
             str(item.get("text") or "").strip() or "(unavailable)") for item in pack]


def pack_block(ticker: str, pack: List[Dict[str, Any]]) -> str:
    """Single text block for the prompt builders that take one grounded string."""
    parts = []
    for title, body in pack_sections(pack):
        parts.append(f"--- GOOGLE-GROUNDED RESEARCH ({ticker}): {title} ---\n{body}\n")
    return "\n".join(parts)
