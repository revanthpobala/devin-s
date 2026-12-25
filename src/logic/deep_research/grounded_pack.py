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

PLANNER_VERSION = 2
PLANNER_MAX_QUERIES = int(os.getenv("GROUNDED_PLANNER_MAX_QUERIES", "5"))
_BASELINE_TOPIC_KEYS = {topic for topic, _, _ in TOPICS}
_COMPANY_NAMES_CACHE: Dict[str, str] | None = None


def _lookup_company_name(ticker: str) -> str:
    """Best-effort local ticker -> legal company name lookup (never guesses)."""
    global _COMPANY_NAMES_CACHE
    if _COMPANY_NAMES_CACHE is None:
        try:
            from src import config

            p = Path(config.BASE_DIR) / "web" / "static" / "data" / "company_names.json"
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            _COMPANY_NAMES_CACHE = {str(k).upper(): str(v).strip() for k, v in data.items() if v} if isinstance(data, dict) else {}
        except Exception:
            _COMPANY_NAMES_CACHE = {}
    return _COMPANY_NAMES_CACHE.get(str(ticker or "").strip().upper(), "")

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

        company_name = str((planner_context or {}).get("company_name") or _lookup_company_name(ticker) or "").strip()
        context_blob = json.dumps({
            "ticker": ticker,
            "company_name": company_name or None,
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
            "dated facts and numbers, include the literal ticker placeholder {t}, and avoid opinions or recommendations. "
            "NEVER guess, expand, or invent a company name, ETF issuer, or business segment; use only the verified COMPANY "
            "name when provided, otherwise refer strictly to ticker {t}."
        )
        company_line = f"COMPANY: {company_name}" if company_name else "COMPANY: unknown (do NOT guess — refer to ticker {t} only)"
        user_prompt = (
            f"TICKER: {ticker}\n{company_line}\nDATE: {date_str}\n\n"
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


_DEFAULT_PAID_TOPICS = {"results", "valuation", "catalysts", "risks"}
_PAID_TOPIC_KEYWORDS = (
    "result", "earn", "guid", "financ", "margin", "revenue",
    "valu", "analyst", "target", "rating",
    "catalyst", "risk", "litig", "regulat", "debt", "short", "insider",
)


def _paid_topic_keys() -> set[str]:
    raw = os.getenv("GROUNDED_PAID_TOPICS", "").strip()
    if not raw:
        return set(_DEFAULT_PAID_TOPICS)
    return {t.strip().lower() for t in raw.split(",") if t.strip()}


def _is_paid_topic(topic: str, title: str = "") -> bool:
    """Route high-precision financial topics to paid Google grounding; broad topics to free plugin."""
    key = str(topic or "").strip().lower()
    paid_keys = _paid_topic_keys()
    if key in paid_keys:
        return True
    if key in _BASELINE_TOPIC_KEYS:
        return False
    hay = f"{key} {title}".lower()
    return any(kw in hay for kw in _PAID_TOPIC_KEYWORDS)


def _cache_path(cache_dir: Path, ticker: str, topic: str) -> Path:
    return Path(cache_dir) / f"{ticker.replace(':', '_')}_grounded_{topic}.json"


def _ask_one(
    ticker: str,
    cache_dir: Path,
    topic: str,
    title: str,
    question: str,
    *,
    force_free: bool = False,
) -> Dict[str, Any]:
    from src.clients.google_grounding_client import ask_grounded

    path = _cache_path(cache_dir, ticker, topic)
    free_only = force_free or os.getenv("DISABLE_PAID_GROUNDING", "").strip().lower() in ("1", "true", "yes", "on")
    if path.exists():
        try:
            out = json.loads(path.read_text(encoding="utf-8"))
            cached_backend = str(out.get("source_backend") or "")
            # Do not let a free idle-GPU fallback shadow a later live/manual Google Grounding run.
            stale_free = (not free_only) and cached_backend in ("search_web_fallback", "local_grounded", "local_grounded_digest")
            if isinstance(out, dict) and out.get("topic") == topic and bool(str(out.get("text") or "").strip()) and not stale_free:
                return out
        except Exception:
            pass
    logger.info(f"[{ticker}] Grounded {topic} fetch started.")
    res: Dict[str, Any] = {}
    if not free_only:
        try:
            res = ask_grounded(question.replace("{t}", ticker)) or {}
        except Exception as e:
            logger.debug(f"[{ticker}] grounded {topic} failed: {e}")
    out = {"topic": topic, "title": title, "text": str(res.get("text") or ""),
           "citations": [c for c in (res.get("citations") or []) if isinstance(c, dict)
                         and c.get("url")]}

    if not out["text"].strip() and not free_only:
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

    if not out["text"].strip() and free_only:
        try:
            from src.plugins.grounded_search_plugin import search_and_ground

            clean_title = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9\s\-]", " ", title)).strip()
            search_query = f"{ticker} {clean_title}" if clean_title else f"{ticker} latest earnings news"
            lg = search_and_ground(
                ticker,
                search_query,
                question=question.replace("{t}", ticker),
                topic=topic,
                title=title,
            )
            if lg and str(lg.get("text") or "").strip():
                out["text"] = str(lg["text"]).strip()
                out["citations"] = lg.get("citations") or []
                out["source_backend"] = lg.get("source_backend") or "local_grounded"
                logger.info(
                    f"[{ticker}] Grounded {topic} populated via grounded_search_plugin "
                    f"({lg.get('sources_count', 0)} sources, {out['source_backend']})."
                )
        except Exception as e_lg:
            logger.debug(f"[{ticker}] grounded_search_plugin for {topic} failed: {e_lg}")

    if not out["text"].strip():
        try:
            from src.clients.search_client import search_web
            clean_title = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9\s\-]", " ", title)).strip()
            search_query = f"{ticker} {clean_title}" if clean_title else f"{ticker} latest earnings news"
            search_results = search_web(search_query, max_results=3, backend="ddgs" if free_only else "auto")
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


def _ask_batched(ticker: str, cache_dir: Path, topics: List[Tuple[str, str, str]]) -> List[Dict[str, Any]]:
    """Ask all uncached topics in a single Google-grounded call when GROUNDED_PACK_BATCH=1."""
    from src.clients.google_grounding_client import ask_grounded

    results: Dict[str, Dict[str, Any]] = {}
    missing: List[Tuple[str, str, str]] = []
    for topic, title, question in topics:
        path = _cache_path(cache_dir, ticker, topic)
        if path.exists():
            try:
                out = json.loads(path.read_text(encoding="utf-8"))
                cached_backend = str(out.get("source_backend") or "")
                if isinstance(out, dict) and out.get("topic") == topic and str(out.get("text") or "").strip() and cached_backend not in ("search_web_fallback", "local_grounded", "local_grounded_digest"):
                    results[topic] = out
                    continue
            except Exception:
                pass
        missing.append((topic, title, question))

    if missing:
        prompt_parts = [
            f"Research {ticker} and answer EVERY section below using the exact heading format `### [<topic>]`.",
            "Dated facts with numbers only; write dates as YYYY-MM-DD; say \"unknown\" where not found. No opinions or recommendations.",
            "",
        ]
        for topic, title, question in missing:
            prompt_parts.append(f"### [{topic}] — {title}\n{question.replace('{t}', ticker)}\n")
        try:
            res = ask_grounded("\n".join(prompt_parts)) or {}
        except Exception as e:
            logger.warning(f"[{ticker}] batched grounded call failed: {e}")
            res = {}
        full_text = str(res.get("text") or "").strip()
        citations = [c for c in (res.get("citations") or []) if isinstance(c, dict) and c.get("url")]

        if full_text:
            sections: Dict[str, str] = {}
            cur_topic: str | None = None
            buf: List[str] = []
            for line in full_text.splitlines():
                m = re.match(r"^###\s*\[([a-z0-9_]+)\]", line.strip(), re.IGNORECASE)
                if m:
                    if cur_topic:
                        sections[cur_topic] = "\n".join(buf).strip()
                    cur_topic = m.group(1).lower()
                    buf = []
                else:
                    buf.append(line)
            if cur_topic:
                sections[cur_topic] = "\n".join(buf).strip()

            first_topic, first_title, _ = missing[0]
            for idx, (topic, title, _) in enumerate(missing):
                if sections:
                    text = sections.get(topic, "")
                    should_cache = bool(text)
                else:
                    text = full_text if idx == 0 else f"(combined in {first_title} section above)"
                    should_cache = True
                if not text:
                    logger.warning(f"[{ticker}] batched grounded response omitted [{topic}] — NOT caching.")
                    continue
                out = {
                    "topic": topic,
                    "title": title,
                    "text": text,
                    "citations": citations if (sections.get(topic) or idx == 0) else [],
                    "source_backend": "google_grounding_batched",
                }
                results[topic] = out
                if should_cache:
                    try:
                        p = _cache_path(cache_dir, ticker, topic)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(json.dumps(out, indent=2), encoding="utf-8")
                    except Exception as e:
                        logger.debug(f"[{ticker}] batched grounded {topic} cache write failed: {e}")

    return [results[t] for t, _, _ in topics if t in results]


def fetch_grounded_pack(
    ticker: str,
    cache_dir: Path,
    date_str: str = "",
    dw_dict: dict | None = None,
    planner_context: dict | None = None,
) -> List[Dict[str, Any]]:
    """Ask grounded questions with controlled concurrency (max 2 parallel workers).

    Env flags:
      - GROUNDED_HYBRID_MODE=1: free plugin (Alpaca + Finnhub + DDGS + open web) for broad topics
        (`competition`, `sector`, `exposure`), 1 batched Google-grounded call for core financial topics
        (`results`, `valuation`, `catalysts`, `risks`, overridable via `GROUNDED_PAID_TOPICS`).
      - GROUNDED_PACK_BATCH=1: all uncached topics in 1 batched Google-grounded call.
      - DISABLE_PAID_GROUNDING=1: 100% free path (no paid Google calls).
    """
    cache_dir = Path(cache_dir)
    topics = TOPICS
    if planner_context is not None:
        planned = plan_grounded_queries(ticker, cache_dir, date_str, dw_dict, planner_context)
        if planned:
            topics = planned
    free_only = os.getenv("DISABLE_PAID_GROUNDING", "").strip().lower() in ("1", "true", "yes", "on")
    hybrid = os.getenv("GROUNDED_HYBRID_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    batched = os.getenv("GROUNDED_PACK_BATCH", "").strip().lower() in ("1", "true", "yes", "on")

    if hybrid and not free_only:
        paid_topics = [t for t in topics if _is_paid_topic(t[0], t[1])]
        free_topics = [t for t in topics if not _is_paid_topic(t[0], t[1])]
        logger.info(
            f"[{ticker}] Hybrid grounded pack: {len(paid_topics)} paid (batched), {len(free_topics)} free (plugin/ddgs)."
        )
        by_topic: Dict[str, Dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            fut_free = (
                ex.submit(
                    lambda: [
                        _ask_one(ticker, cache_dir, *a, force_free=True)
                        for a in free_topics
                    ]
                )
                if free_topics
                else None
            )
            paid_out: List[Dict[str, Any]] = []
            if paid_topics:
                paid_out = _ask_batched(ticker, cache_dir, paid_topics)
                if not paid_out:
                    # Do NOT multiply paid retries after a failed/capped batch — fall back to free plugin/ddgs
                    logger.warning(
                        f"[{ticker}] Batched paid grounding returned empty — falling back to free sources for {len(paid_topics)} topics."
                    )
                    paid_out = [_ask_one(ticker, cache_dir, *a, force_free=True) for a in paid_topics]
            for item in paid_out:
                by_topic[item["topic"]] = item
            if fut_free is not None:
                for item in fut_free.result() or []:
                    by_topic[item["topic"]] = item
        return [by_topic[t] for t, _, _ in topics if t in by_topic]

    if batched and not free_only:
        out = _ask_batched(ticker, cache_dir, topics)
        if out:
            return out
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
