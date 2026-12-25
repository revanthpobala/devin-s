"""
src/plugins/grounded_search_plugin.py

Free grounded search plugin combining:
  - DuckDuckGo web search (`search_client.search_web(..., backend="ddgs")`)
  - Open web page excerpt fetching (stdlib urllib + HTMLParser; never bypasses paywalls/CAPTCHAs)
  - Alpaca News (`news_client.get_alpaca_news_window`)
  - Finnhub News (`finnhub_client.get_company_news`)
  - Local LLM cited synthesis (`llm_client.query_local_llm(..., use_openrouter=False)`)

Drops directly into `grounded_pack.py`'s `{topic, title, text, citations, source_backend}` schema
and registers cleanly under `PluginManager` as `grounded_search`.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List

import pandas as pd

from src.plugins.base_plugin import BaseAnalyticsPlugin

logger = logging.getLogger(__name__)

_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form"})
_BLOCK_TAGS = frozenset({"p", "div", "article", "section", "li", "h1", "h2", "h3", "h4", "br", "tr"})
_USER_AGENT = "Mozilla/5.0 (compatible; StockResearchBot/1.0)"
_MAX_FETCH_BYTES = 350_000
_NEWS_CACHE_TTL_SEC = 120.0
_NEWS_CACHE_LOCK = threading.Lock()
_NEWS_CACHE: Dict[tuple[str, str, int], tuple[float, List[Dict[str, Any]]]] = {}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if len(ln) > 25)


def _fetch_page_text(url: str, timeout: float = 5.0, max_chars: int = 2500) -> str:
    """Best-effort plain HTTP text extraction for open HTML pages (never bypasses paywalls/bots)."""
    u = str(url or "").strip()
    if not u.startswith(("http://", "https://")):
        return ""
    if u.lower().split("?", 1)[0].endswith((".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".csv", ".xlsx")):
        return ""
    try:
        from src.clients.search_client import is_junk_url

        if is_junk_url(u):
            return ""
    except Exception:
        pass
    try:
        req = urllib.request.Request(u, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,text/plain"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if ctype and "html" not in ctype and "text/plain" not in ctype:
                return ""
            raw = resp.read(_MAX_FETCH_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
        html = raw.decode(charset, errors="ignore")
        parser = _TextExtractor()
        parser.feed(html)
        extracted = parser.text()
        return extracted[:max_chars].strip()
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
        return ""
    except Exception as e:
        logger.debug(f"grounded_search page fetch failed for {u[:80]}: {e}")
        return ""


def _fmt_date(val: Any) -> str:
    if not val:
        return ""
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc).strftime("%Y-%m-%d")
        except Exception:
            return ""
    return str(val)[:10]


def _news_cache_get(provider: str, ticker: str, days: int) -> List[Dict[str, Any]] | None:
    key = (provider, ticker, int(days))
    with _NEWS_CACHE_LOCK:
        hit = _NEWS_CACHE.get(key)
        if hit and (time.monotonic() - hit[0]) < _NEWS_CACHE_TTL_SEC:
            return [dict(x) for x in hit[1]]
    return None


def _news_cache_put(provider: str, ticker: str, days: int, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    key = (provider, ticker, int(days))
    with _NEWS_CACHE_LOCK:
        _NEWS_CACHE[key] = (time.monotonic(), [dict(x) for x in rows])


def _safe_alpaca_news(ticker: str, days: int, limit: int = 8) -> List[Dict[str, Any]]:
    sym = str(ticker or "").strip().upper()
    cached = _news_cache_get("alpaca", sym, days)
    if cached is not None:
        return cached[:limit]
    try:
        from src.clients.news_client import get_alpaca_news_window

        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=max(1, int(days)))
        rows = get_alpaca_news_window(
            sym,
            start_dt.strftime("%Y-%m-%d"),
            end_dt.strftime("%Y-%m-%d"),
            limit=limit,
            sort="desc",
        )
        out: List[Dict[str, Any]] = []
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("headline") or "").strip()
            body = re.sub(r"\s+", " ", str(item.get("summary") or "")).strip()
            url = str(item.get("url") or "").strip()
            if title or body:
                out.append({
                    "title": title or sym,
                    "url": url,
                    "body": body[:1200],
                    "source": f"alpaca:{item.get('source') or 'news'}",
                    "date": _fmt_date(item.get("created_at") or item.get("updated_at")),
                })
        _news_cache_put("alpaca", sym, days, out)
        return out
    except Exception as e:
        logger.debug(f"[{sym}] Alpaca news failed in grounded_search: {e}")
        return []


def _safe_finnhub_news(ticker: str, days: int, limit: int = 6) -> List[Dict[str, Any]]:
    sym = str(ticker or "").strip().upper()
    cached = _news_cache_get("finnhub", sym, days)
    if cached is not None:
        return cached[:limit]
    try:
        from src.clients.finnhub_client import get_company_news

        rows = get_company_news(sym, days=max(1, int(days))) or []
        out: List[Dict[str, Any]] = []
        for item in rows[:limit]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("headline") or "").strip()
            body = re.sub(r"\s+", " ", str(item.get("summary") or "")).strip()
            url = str(item.get("url") or "").strip()
            if title or body:
                out.append({
                    "title": title or sym,
                    "url": url,
                    "body": body[:1200],
                    "source": f"finnhub:{item.get('source') or 'news'}",
                    "date": _fmt_date(item.get("datetime")),
                })
        _news_cache_put("finnhub", sym, days, out)
        return out
    except Exception as e:
        logger.debug(f"[{sym}] Finnhub news failed in grounded_search: {e}")
        return []


def _safe_ddg_web(query: str, max_results: int = 4) -> List[Dict[str, Any]]:
    try:
        from src.clients.search_client import search_web

        rows = search_web(query, max_results=max_results, backend="ddgs") or []
        out: List[Dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            body = re.sub(r"\s+", " ", str(item.get("body") or "")).strip()
            url = str(item.get("href") or "").strip()
            if title or body:
                out.append({
                    "title": title or url,
                    "url": url,
                    "body": body[:1200],
                    "source": "web:ddgs",
                    "date": "",
                })
        return out
    except Exception as e:
        logger.debug(f"DDGS web search failed in grounded_search: {e}")
        return []


def _safe_rss_news(ticker: str, days: int, limit: int = 6) -> List[Dict[str, Any]]:
    sym = str(ticker or "").strip().upper()
    if not sym:
        return []
    cached = _news_cache_get("rss", sym, days)
    if cached is not None:
        return cached[:limit]
    try:
        from src.clients.news_client import get_google_news_rss, get_yahoo_finance_rss

        per_feed = max(1, (limit + 1) // 2)
        yf_items = get_yahoo_finance_rss(sym, limit=per_feed, days=days)
        gn_items = get_google_news_rss(f"{sym} stock", limit=per_feed, days=days)
        # Interleave feeds so neither source starves the other when sliced to limit
        interleaved: List[Dict[str, str]] = []
        for i in range(max(len(yf_items), len(gn_items))):
            if i < len(yf_items):
                interleaved.append(yf_items[i])
            if i < len(gn_items):
                interleaved.append(gn_items[i])
        out: List[Dict[str, Any]] = []
        seen_titles: set[str] = set()
        for item in interleaved:
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            if not title or not url:
                continue
            tkey = re.sub(r"[^a-z0-9]+", "", title.lower())
            if tkey and tkey in seen_titles:
                continue
            seen_titles.add(tkey)
            out.append({
                "title": title,
                "url": url,
                "body": str(item.get("summary") or "").strip()[:1200],
                "date": str(item.get("date") or "")[:10],
                "source": str(item.get("source") or "rss"),
            })
        _news_cache_put("rss", sym, days, out)
        return out[:limit]
    except Exception as e:
        logger.debug(f"[{sym}] RSS news failed in grounded_search: {e}")
        return []


def collect_sources(
    ticker: str,
    query: str,
    *,
    max_web: int = 4,
    max_fetch: int = 2,
    days: int = 7,
) -> List[Dict[str, Any]]:
    """Collect deduplicated free evidence from Alpaca, Finnhub, Yahoo/Google News RSS, and DDG web (+ open HTML fetch)."""
    sym = str(ticker or "").strip().upper()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        f_web = ex.submit(_safe_ddg_web, query, max_web)
        f_alp = ex.submit(_safe_alpaca_news, sym, days, 8) if sym else None
        f_fh = ex.submit(_safe_finnhub_news, sym, days, 6) if sym else None
        f_rss = ex.submit(_safe_rss_news, sym, days, 8) if sym else None
        raw_items: List[Dict[str, Any]] = []
        for fut in (f_alp, f_fh, f_rss, f_web):
            if fut is None:
                continue
            try:
                raw_items.extend(fut.result() or [])
            except Exception:
                pass

    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    sources: List[Dict[str, Any]] = []
    for item in raw_items:
        url_key = str(item.get("url") or "").strip().lower()
        title_key = re.sub(r"[^a-z0-9]+", "", str(item.get("title") or "").lower())
        if (not url_key and not title_key) or (url_key and url_key in seen_urls) or (title_key and title_key in seen_titles):
            continue
        if url_key:
            seen_urls.add(url_key)
        if title_key:
            seen_titles.add(title_key)
        sources.append(dict(item))

    # Best-effort open-page fetch for top web results (adds real article content over 2-line snippets)
    web_candidates = [s for s in sources if s.get("source") == "web:ddgs" and s.get("url")][:max(0, int(max_fetch))]
    if web_candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(web_candidates))) as ex:
            fmap = {ex.submit(_fetch_page_text, s["url"]): s for s in web_candidates}
            for fut, src in fmap.items():
                try:
                    page_txt = fut.result()
                    if page_txt and len(page_txt) > len(src.get("body") or ""):
                        src["body"] = page_txt
                except Exception:
                    pass

    return sources


def _format_digest(sources: List[Dict[str, Any]], max_items: int = 10) -> str:
    lines: List[str] = []
    for i, s in enumerate(sources[:max_items], 1):
        meta = ", ".join(x for x in (s.get("source"), s.get("date")) if x)
        snippet = re.sub(r"\s+", " ", str(s.get("body") or "")).strip()[:450]
        header = f"[{i}] {s.get('title') or 'Source'}" + (f" ({meta})" if meta else "")
        lines.append(f"{header}: {snippet}" if snippet else header)
    return "\n\n".join(lines)


def _synthesize_local(ticker: str, question: str, sources: List[Dict[str, Any]]) -> str:
    if not sources:
        return ""
    blocks: List[str] = []
    for i, s in enumerate(sources[:12], 1):
        meta = ", ".join(x for x in (s.get("source"), s.get("date")) if x)
        body = str(s.get("body") or "").strip()[:1400]
        blocks.append(f"[{i}] {s.get('title') or 'Source'}" + (f" ({meta})" if meta else "") + f"\nURL: {s.get('url') or ''}\n{body}")
    evidence = "\n\n".join(blocks)
    sys_p = (
        "You are a grounded financial research extractor. Use ONLY the numbered sources provided. "
        "Cite every fact inline with [1], [2], etc. Include dates (YYYY-MM-DD) and exact numbers when present. "
        "Write 'unknown' where a requested fact is absent. No opinions, no trade recommendations, no invented facts."
    )
    user_p = f"TICKER: {ticker}\nQUESTION: {question}\n\nNUMBERED SOURCES:\n{evidence}"
    try:
        from src.clients.llm_client import LocalLLMUnreachableError, query_local_llm

        # query_local_llm hardcodes temperature=0.0 internally and does not accept a temperature kwarg.
        ans = query_local_llm(
            system_prompt=sys_p,
            user_prompt=user_p,
            json_mode=False,
            use_openrouter=False,
            use_tools=False,
            disable_thinking=True,
            max_tokens=900,
        )
        return str(ans or "").strip()
    except LocalLLMUnreachableError as e:
        logger.debug(f"[{ticker}] local grounded synthesis skipped (LLM offline): {e}")
        return ""
    except Exception as e:
        logger.warning(f"[{ticker}] local grounded synthesis failed: {type(e).__name__}: {e}")
        return ""


def search_and_ground(
    ticker: str,
    query: str,
    *,
    question: str = "",
    topic: str = "research",
    title: str = "",
    max_web: int = 4,
    max_fetch: int = 2,
    days: int = 7,
    synthesize: bool = True,
) -> Dict[str, Any]:
    """Run free multi-source grounded search (Alpaca + Finnhub + DDGS + open web) and cite facts locally."""
    sym = str(ticker or "").strip().upper()
    sources = collect_sources(sym, query, max_web=max_web, max_fetch=max_fetch, days=days)
    # Align [1], [2]... source indices 1:1 with URL-backed citations (matches grounded_pack's contract).
    cited_sources = [s for s in sources if s.get("url")][:12]
    if not cited_sources:
        cited_sources = sources[:12]
    citations = [
        {"title": s.get("title") or s.get("url"), "url": s.get("url") or "", "source": s.get("source") or "", "date": s.get("date") or ""}
        for s in cited_sources
        if s.get("url")
    ]
    text = _synthesize_local(sym, question or query, cited_sources) if (synthesize and cited_sources) else ""
    backend = "local_grounded"
    if not text and cited_sources:
        text = _format_digest(cited_sources)
        backend = "local_grounded_digest"
    return {
        "topic": topic,
        "title": title or f"Grounded Search: {sym}",
        "text": text,
        "citations": citations,
        "source_backend": backend,
        "sources_count": len(cited_sources),
    }


class GroundedSearchPlugin(BaseAnalyticsPlugin):
    """Analytics plugin providing free grounded web + Alpaca + Finnhub research with citations."""

    @property
    def name(self) -> str:
        return "grounded_search"

    @property
    def description(self) -> str:
        return (
            "Free grounded search combining DuckDuckGo web search, open web page excerpts, "
            "Alpaca News, and Finnhub News with local Qwen4 cited synthesis."
        )

    def run(self, ticker: str, df: pd.DataFrame, dw: Dict[str, Any]) -> Dict[str, Any]:
        sym = str(ticker or "").strip().upper()
        query = f"{sym} latest earnings guidance catalysts analyst news"
        res = search_and_ground(sym, query, topic="overview", title=f"{sym} news & web grounding")
        return {
            "grounded_search_summary": res.get("text", ""),
            "grounded_search_citations": res.get("citations", []),
            "grounded_search_sources_count": res.get("sources_count", 0),
            "grounded_search_backend": res.get("source_backend", "local_grounded"),
        }
