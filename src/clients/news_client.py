import logging
import os
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

# Load credentials
ALPACA_KEY = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
ALPACA_SECRET = os.getenv("ALPACA_SECRET_KEY")
ALPACA_URL = os.getenv("ALPACA_API_URL") or "https://data.alpaca.markets"

# Translate trading URL domains to their market data equivalents
if "paper-api.alpaca.markets" in ALPACA_URL:
    DATA_HOST = ALPACA_URL.replace("paper-api.alpaca.markets", "data.alpaca.markets")
elif "api.alpaca.markets" in ALPACA_URL:
    DATA_HOST = ALPACA_URL.replace("api.alpaca.markets", "data.alpaca.markets")
else:
    DATA_HOST = ALPACA_URL

# Strip any path suffixes from the domain host
if "/v2" in DATA_HOST:
    DATA_HOST = DATA_HOST.split("/v2")[0]


def analyze_sentiment_deterministically(headline: str, summary: str) -> tuple[str, str]:
    """
    Perform a 100% deterministic lexicon-based sentiment analysis and catalyst tagging.
    """
    text = (headline + " " + summary).lower()

    # Positive and negative word lists
    pos_words = [
        "gain",
        "beat",
        "rally",
        "upgrade",
        "outperform",
        "bull",
        "growth",
        "high",
        "rise",
        "positive",
        "strong",
        "advance",
        "surge",
    ]
    neg_words = [
        "fall",
        "drop",
        "miss",
        "downgrade",
        "underperform",
        "bear",
        "decline",
        "low",
        "slump",
        "negative",
        "weak",
        "plunge",
        "slide",
    ]

    pos_count = sum(text.count(word) for word in pos_words)
    neg_count = sum(text.count(word) for word in neg_words)

    # Determine catalyst category
    catalyst = "General Market"
    if any(w in text for w in ["earnings", "revenue", "eps", "profit", "net income"]):
        catalyst = "Earnings"
    elif any(
        w in text for w in ["upgrade", "downgrade", "price target", "rating", "target raised"]
    ):
        catalyst = "Analyst Rating"
    elif any(w in text for w in ["dividend", "split", "merger", "acquisition", "buyback"]):
        catalyst = "Corporate Action"

    sentiment = "NEUTRAL"
    if pos_count > neg_count:
        sentiment = "BULLISH"
    elif neg_count > pos_count:
        sentiment = "BEARISH"

    return sentiment, catalyst


def analyze_sentiment_local_llm(headline: str, summary: str, days: int = 2) -> tuple[str, str]:
    """
    Classify news sentiment and catalyst using a local LLM via Ollama.
    Falls back to lexicon-based analysis if Ollama is unavailable or fails.
    """
    import json

    url = os.getenv("LOCAL_LLM_URL", "http://localhost:11434/api/generate")
    model = os.getenv("LOCAL_LLM_MODEL", "llama3")

    prompt = f"""
You are a financial analyst. Read the following news headlines and summaries for a ticker over the last {days} days.

News Context:
{headline}

Extract the primary recent catalyst and its sentiment. You must output ONLY a raw JSON object matching exactly this schema:
{{
  "catalyst": "<summary of the main driving catalyst, e.g. 'Q3 beat + raised FY guidance'>",
  "catalyst_type": "<one of: earnings|upgrade|contract|product|litigation|none>",
  "sentiment": "<one of: bullish|bearish|neutral>",
  "corroborates_direction": <boolean true/false>,
  "event_flags": ["<array of specific keywords like 'guidance raise'>"],
  "as_of": "<current date>"
}}

CRITICAL INSTRUCTION: Keep your internal `<think>` block extremely concise (under 30 words). 
Do NOT write an essay. Output the JSON immediately.
"""
    try:
        from src.clients.llm_client import query_local_llm

        # Pass headline/summary as JSON user prompt.
        user_prompt = json.dumps({"headline": headline, "summary": summary})

        response_text = query_local_llm(
            system_prompt=prompt,
            user_prompt=user_prompt,
            json_mode=True,
            use_openrouter=False,
            use_tools=False,
            max_tokens=1024,
            disable_thinking=True,
        )
        if response_text:
            if "</think>" in response_text:
                json_str = response_text.split("</think>")[-1].strip()
            else:
                json_str = response_text.strip()

            if json_str.startswith("```json"):
                json_str = json_str.split("```json")[1].split("```")[0].strip()
            elif json_str.startswith("```"):
                json_str = json_str.split("```")[1].split("```")[0].strip()

            parsed = json.loads(json_str)

            sentiment = parsed.get("sentiment", "neutral").upper().strip()
            catalyst = parsed.get("catalyst", "none").strip()

            # Standardize outputs
            if sentiment not in ["BULLISH", "BEARISH", "NEUTRAL"]:
                sentiment = "NEUTRAL"

            logger.info(f"Local LLM parsed sentiment: {sentiment} | Catalyst: {catalyst}")
            return parsed

        raise Exception("Empty response from local LLM")
    except Exception as e:
        logger.warning(
            f"Local LLM sentiment query failed or timed out: {e}. Falling back to lexicon scoring."
        )

    return analyze_sentiment_deterministically(headline, summary)


def _fetch_finnhub_news(symbol: str, days: int = 2) -> str:
    """Fetch recent company news from Finnhub and return formatted context text.

    Delegates to the shared, rate-limited finnhub_client. Returns "" if no key,
    no articles, or on error so callers can fall back to Alpaca/Yahoo.
    """
    try:
        from src.clients.finnhub_client import get_ticker_news_context

        return get_ticker_news_context(symbol, days=days)
    except Exception as e:
        logger.warning(f"Finnhub news fetch failed for {symbol}: {e}")
        return ""


def get_alpaca_news_window(symbol: str, start_date: str, end_date: str, limit: int = 15, sort: str = "asc") -> list:
    """Historical Alpaca news for an explicit [start_date, end_date] window (YYYY-MM-DD).

    Alpaca's /v1beta1/news accepts RFC3339 start/end, so an evaluation can request exactly
    the headlines from the session the stock moved — never a look-ahead 'today' window.
    """
    from datetime import datetime as _dt

    if not ALPACA_KEY or not ALPACA_SECRET:
        return []
    try:
        s = _dt.strptime(str(start_date)[:10], "%Y-%m-%d")
        e = _dt.strptime(str(end_date)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return []
    if e < s:
        s, e = e, s
    e = e.replace(hour=23, minute=59, second=59)
    headers = {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}
    params = {
        "symbols": symbol.upper().strip(),
        "start": s.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": e.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": max(1, min(int(limit), 50)),
        "sort": "desc" if str(sort).lower() == "desc" else "asc",
    }
    try:
        r = requests.get(f"{DATA_HOST}/v1beta1/news", headers=headers, params=params, timeout=(4, 10))
        if r.status_code != 200:
            logger.warning(f"Alpaca news window returned {r.status_code} for {symbol}")
            return []
        data = r.json() if r.content else {}
        return list(data.get("news") or [])
    except Exception as e:
        logger.warning(f"Alpaca news window failed for {symbol}: {e}")
        return []


def fetch_window_headlines(symbol: str, center_date: str, pad_days: int = 1, max_items: int = 15) -> Dict[str, Any]:
    """Date-bounded historical headlines around a single session: Finnhub window -> Alpaca window fallback.

    Returns {"source": str|None, "start": str, "end": str, "headlines": [{"date", "headline", "summary"}],
    "text": str}. Zero look-ahead: the window is [center_date - pad_days, center_date + pad_days].
    """
    from datetime import datetime as _dt, timedelta as _td

    try:
        c = _dt.strptime(str(center_date)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return {"source": None, "start": None, "end": None, "headlines": [], "text": ""}
    start = (c - _td(days=pad_days)).strftime("%Y-%m-%d")
    end = (c + _td(days=pad_days)).strftime("%Y-%m-%d")
    out: List[Dict[str, str]] = []
    source = None
    try:
        from src.clients.finnhub_client import get_company_news_window

        for art in get_company_news_window(symbol, start, end):
            headline = str(art.get("headline") or "").strip()
            if not headline:
                continue
            try:
                d_str = _dt.fromtimestamp(float(art.get("datetime") or 0)).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                d_str = start
            out.append({"date": d_str, "headline": headline, "summary": str(art.get("summary") or "").strip()})
        if out:
            source = "finnhub"
    except Exception as e:
        logger.debug(f"Finnhub window failed for {symbol}: {e}")
    if not out:
        try:
            for art in get_alpaca_news_window(symbol, start, end, limit=max_items):
                headline = str(art.get("headline") or "").strip()
                if not headline:
                    continue
                out.append({
                    "date": str(art.get("created_at") or "")[:10] or start,
                    "headline": headline,
                    "summary": str(art.get("summary") or "").strip(),
                })
            if out:
                source = "alpaca"
        except Exception as e:
            logger.debug(f"Alpaca window failed for {symbol}: {e}")
    seen = set()
    deduped = []
    for h in out:
        key = h["headline"].lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(h)
        if len(deduped) >= max_items:
            break
    text = "\n".join(f"[{h['date']}] {h['headline']}" + (f"\nSummary: {h['summary']}" if h["summary"] else "")
                     for h in deduped)
    return {"source": source, "start": start, "end": end, "headlines": deduped, "text": text}


def get_ticker_news(symbol: str, days: int = 2) -> Dict[str, Any]:
    """
    Fetch the latest news article for a given ticker symbol using Alpaca News API.
    Returns a dictionary of deterministic metrics.
    """
    from datetime import datetime, timedelta

    symbol = symbol.upper().strip()
    default_result = {
        "url": "",
        "source": "",
        "catalyst": "No recent news found",
        "catalyst_type": "none",
        "sentiment": "NEUTRAL",
        "corroborates_direction": False,
        "event_flags": [],
        "as_of": datetime.now().strftime("%Y-%m-%d"),
    }

    # Bypassing Alpaca News for indices since they don't have company-specific news
    if symbol in ["SPX", "VIX", "COMP"]:
        return default_result

    # 0. Try Finnhub company-news first (free tier, already a project dependency)
    #    — it needs no Alpaca keys, so it must run before the Alpaca-creds guard.
    finnhub_ctx = _fetch_finnhub_news(symbol, days)
    if finnhub_ctx:
        logger.info(f"Using Finnhub news for {symbol}.")
        parsed_json = analyze_sentiment_local_llm(finnhub_ctx, "", days=days)
        if type(parsed_json) is dict:
            parsed_json["raw_news"] = finnhub_ctx
            return parsed_json
        sentiment, catalyst = parsed_json
        default_result["sentiment"] = sentiment
        default_result["catalyst"] = catalyst
        default_result["raw_news"] = finnhub_ctx
        return default_result

    if not ALPACA_KEY or not ALPACA_SECRET:
        logger.warning("Alpaca keys are not configured. Bypassing news fetch.")
        return default_result

    headers = {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}
    url = f"{DATA_HOST}/v1beta1/news"

    # Calculate date range
    end_date = datetime.now()
    start_date = end_date - timedelta(days=days)

    try:
        logger.info(f"Fetching recent {days} days of news for {symbol} from Alpaca News API...")

        # Alpaca supports start/end in RFC3339, but we can also just fetch a larger limit and filter
        params = {
            "symbols": symbol,
            "start": start_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": 15,
        }

        response = requests.get(url, headers=headers, params=params, timeout=5)
        if response.status_code != 200:
            logger.warning(f"Alpaca News API returned code {response.status_code}: {response.text}")

        data = response.json() if response.status_code == 200 else {}
        articles = data.get("news", [])

        news_context = ""
        first_url = ""
        first_source = ""
        if articles:
            for art in articles:
                if not first_url:
                    first_url = art.get("url", "") or ""
                    first_source = art.get("source", "") or ""
                date_str = art.get("created_at", "")[:10]
                news_context += (
                    f"[{date_str}] {art.get('headline', '')}\nSummary: {art.get('summary', '')}\n\n"
                )
        else:
            logger.info(f"No news from Alpaca for {symbol}. Attempting Yahoo Finance fallback...")
            import yfinance as yf

            ticker_obj = yf.Ticker(symbol)
            yf_news = ticker_obj.news
            if yf_news:
                for art in yf_news:
                    pub_time = art.get("providerPublishTime", 0)
                    # Convert unix timestamp to YYYY-MM-DD
                    date_str = (
                        datetime.fromtimestamp(pub_time).strftime("%Y-%m-%d") if pub_time else ""
                    )
                    news_context += f"[{date_str}] {art.get('title', '')}\nPublisher: {art.get('publisher', '')}\n\n"

        if not news_context:
            logger.info(f"No news articles returned for {symbol} from Alpaca or Yahoo.")
            return default_result

        # Query local LLM for sentiment/catalyst classification
        parsed_json = analyze_sentiment_local_llm(news_context, "", days=days)
        if type(parsed_json) is dict:
            logger.info(f"Successfully processed recent news for {symbol}")
            parsed_json["raw_news"] = news_context
            parsed_json["url"] = first_url
            parsed_json["source"] = first_source
            return parsed_json
        else:
            # Fallback to deterministic if LLM failed and returned tuple
            sentiment, catalyst = parsed_json
            default_result["sentiment"] = sentiment
            default_result["catalyst"] = catalyst
            default_result["raw_news"] = news_context
            default_result["url"] = first_url
            default_result["source"] = first_source
            return default_result

    except Exception as e:
        logger.error(f"Failed to fetch news for {symbol}: {e}")
        return default_result


def _alpaca_news_text(symbol: str, days: int = 3, limit: int = 15) -> str:
    from datetime import datetime, timedelta

    if not ALPACA_KEY or not ALPACA_SECRET:
        return ""
    end = datetime.utcnow()
    params = {
        "symbols": symbol,
        "start": (end - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": limit,
    }
    headers = {"APCA-API-KEY-ID": ALPACA_KEY, "APCA-API-SECRET-KEY": ALPACA_SECRET}
    try:
        r = requests.get(f"{DATA_HOST}/v1beta1/news", headers=headers, params=params, timeout=(3, 5))
        if r.status_code != 200:
            return ""
        return "".join(
            f"[{(a.get('created_at') or '')[:10]}] {a.get('headline', '')}\nSummary: {a.get('summary', '')}\n\n"
            for a in r.json().get("news", [])
        )
    except Exception as e:
        logger.warning(f"Alpaca news fetch failed for {symbol}: {e}")
        return ""


def _yahoo_news_text(symbol: str, limit: int = 10) -> str:
    try:
        import yfinance as yf

        out = ""
        for item in (yf.Ticker(symbol).news or [])[:limit]:
            c = item.get("content") or item
            title = c.get("title") or ""
            if title:
                out += f"[{(c.get('pubDate') or '')[:10]}] {title}\nSummary: {c.get('summary') or ''}\n\n"
        return out
    except Exception as e:
        logger.warning(f"Yahoo news fetch failed for {symbol}: {e}")
        return ""


def _fetch_rss_items(
    url: str,
    source_label: str,
    limit: int = 8,
    days: Optional[int] = None,
) -> List[Dict[str, str]]:
    """Fetch and parse standard RSS 2.0 items using stdlib XML (zero extra dependencies)."""
    import email.utils
    import html
    import re
    import xml.etree.ElementTree as ET
    from datetime import datetime, timedelta, timezone

    cutoff = None
    if days is not None and int(days) > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%d")

    def _norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (s or "").lower())

    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; StockResearch/1.0)"},
            timeout=(3, 6),
        )
        if r.status_code != 200 or not r.content:
            return []
        root = ET.fromstring(r.content)
        out: List[Dict[str, str]] = []
        for item in root.findall(".//item"):
            title = html.unescape((item.findtext("title") or "").strip())
            if not title:
                continue
            link = (item.findtext("link") or "").strip()
            pub_raw = (item.findtext("pubDate") or "").strip()
            date_str = ""
            if pub_raw:
                try:
                    date_str = email.utils.parsedate_to_datetime(pub_raw).strftime("%Y-%m-%d")
                except Exception:
                    date_str = pub_raw[:10]
            if cutoff and date_str and len(date_str) == 10 and date_str < cutoff:
                continue
            desc_raw = (item.findtext("description") or "").strip()
            summary = re.sub(r"<[^>]+>", " ", html.unescape(desc_raw))
            summary = re.sub(r"\s+", " ", summary).strip()[:400]
            # Google News RSS descriptions normally just repeat "Title Publisher"
            nt, ns = _norm(title), _norm(summary)
            if ns and nt and (ns == nt or ns.startswith(nt[: min(len(nt), 24)]) and len(ns) <= len(nt) + 25):
                summary = ""
            out.append({
                "date": date_str,
                "title": title,
                "url": link,
                "summary": summary,
                "source": source_label,
            })
            if len(out) >= max(1, int(limit)):
                break
        return out
    except Exception as e:
        logger.debug(f"RSS fetch failed ({source_label}): {e}")
        return []


def get_google_news_rss(query: str, limit: int = 8, days: Optional[int] = None) -> List[Dict[str, str]]:
    """Free, keyless Google News RSS search."""
    from urllib.parse import quote_plus

    q = (query or "").strip()
    if not q:
        return []
    url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"
    return _fetch_rss_items(url, "google_news_rss", limit=limit, days=days)


def get_yahoo_finance_rss(symbol: str, limit: int = 8, days: Optional[int] = None) -> List[Dict[str, str]]:
    """Free, keyless Yahoo Finance ticker headline RSS."""
    from urllib.parse import quote_plus

    sym = (symbol or "").upper().strip()
    if not sym:
        return []
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote_plus(sym)}&region=US&lang=en-US"
    return _fetch_rss_items(url, "yahoo_finance_rss", limit=limit, days=days)


def _format_rss_text(items: List[Dict[str, str]]) -> str:
    return "".join(
        f"[{it.get('date') or ''}] {it.get('title') or ''}\n"
        + (f"Summary: {it['summary']}\n\n" if it.get("summary") else "\n")
        for it in items
        if it.get("title")
    )


def get_fresh_news(ticker: str, date_str: Optional[str] = None, days: int = 3) -> str:
    """Ticker news for deep research: Finnhub + Alpaca + free Yahoo/Google News RSS."""
    sym = (ticker or "").upper().strip()
    parts = [t for t in (_fetch_finnhub_news(sym, days), _alpaca_news_text(sym, days)) if t]
    yf_items = get_yahoo_finance_rss(sym, limit=4, days=days)
    gn_items = get_google_news_rss(f"{sym} stock", limit=4, days=days)
    rss_items = yf_items + gn_items
    if rss_items:
        seen = set()
        deduped = []
        for it in rss_items:
            k = (it.get("title") or "").strip().lower()
            if k and k not in seen:
                seen.add(k)
                deduped.append(it)
        rss_txt = _format_rss_text(deduped[:8])
        if rss_txt:
            parts.append(rss_txt)
    if not parts:
        y = _yahoo_news_text(sym)
        parts = [y] if y else []
    return "\n".join(parts)


def get_macro_news(date_str: Optional[str] = None) -> str:
    """Macro timeline (CPI/FOMC/NFP) plus Finnhub general market headlines."""
    parts = []
    try:
        from src.clients.macro_client import get_upcoming_macro_events

        parts.append(get_upcoming_macro_events(date_str))
    except Exception as e:
        logger.debug(f"Macro timeline failed: {e}")
    try:
        from src.clients.finnhub_client import format_news_context, get_general_news

        gen = format_news_context(get_general_news(), days=2, max_items=8)
        if gen:
            parts.append(gen)
    except Exception as e:
        logger.debug(f"Finnhub general news failed: {e}")
    return "\n\n".join(p for p in parts if p)
