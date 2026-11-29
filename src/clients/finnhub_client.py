import logging
import os
import threading
from datetime import datetime, timedelta

import requests

logger = logging.getLogger(__name__)

# ── Finnhub free-tier rate limit: 60 calls / minute ────────────────────────────
# 157 survivors × (local + deep research) would blow past 60/min if fired in a
# burst, so we serialize behind a minimum inter-request interval and back off on
# 429. A 60s in-process cache (keyed by URL) further cuts redundant calls.
_fh_lock = threading.Lock()
_fh_last_call = 0.0
_fh_backoff_until = 0.0
_fh_min_interval = 1.1  # ~54 calls/min safe headroom under the 60/min cap
_fh_backoff_seconds = 10.0  # cool-down after a 429
_fh_down_until = 0.0
_fh_down_seconds = 180.0  # skip all calls after a network failure or 5xx

_cache: dict = {}
_cache_ts: dict = {}


def _fh_key() -> str:
    return os.getenv("FINHUB_API_KEY", "")


def _fh_throttle():
    global _fh_last_call
    with _fh_lock:
        now = __import__("time").time()
        wait = 0.0
        if now < _fh_backoff_until:
            wait = _fh_backoff_until - now
        elif _fh_last_call > 0:
            elapsed = now - _fh_last_call
            if elapsed < _fh_min_interval:
                wait = _fh_min_interval - elapsed
        if wait > 0:
            __import__("time").sleep(wait)
        _fh_last_call = __import__("time").time()


def _trigger_fh_backoff():
    global _fh_backoff_until
    with _fh_lock:
        _fh_backoff_until = max(_fh_backoff_until, __import__("time").time() + _fh_backoff_seconds)


def _mark_down():
    global _fh_down_until
    _fh_down_until = __import__("time").time() + _fh_down_seconds


def _cached_get(url: str, ttl: int = 60) -> object:
    now = __import__("time").time()
    if url in _cache and (now - _cache_ts.get(url, 0)) < ttl:
        return _cache[url]
    if now < _fh_down_until:
        return None
    _fh_throttle()
    try:
        r = requests.get(url, timeout=(6, 10))
        if r.status_code == 429:
            logger.warning("Finnhub 429 rate limit hit — backing off.")
            _trigger_fh_backoff()
            return None
        if r.status_code != 200:
            logger.warning(f"Finnhub returned {r.status_code}: {r.text[:120]}")
            if r.status_code >= 500:
                _mark_down()
            return None
        data = r.json()
        _cache[url] = data
        _cache_ts[url] = __import__("time").time()
        return data
    except Exception as e:
        logger.warning(f"Finnhub request failed: {e}")
        _mark_down()
        return None


def get_company_news(symbol: str, days: int = 2) -> list:
    """Recent company news from Finnhub as a list of article dicts.

    Returns [] if no key / no articles / error so callers can fall back.
    """
    key = _fh_key()
    if not key:
        return []
    end = datetime.now()
    start = end - timedelta(days=days)
    url = (
        f"https://finnhub.io/api/v1/company-news"
        f"?symbol={symbol.upper()}&from={start.strftime('%Y-%m-%d')}"
        f"&to={end.strftime('%Y-%m-%d')}&token={key}"
    )
    data = _cached_get(url)
    if not isinstance(data, list):
        return []
    return data


def get_company_news_window(symbol: str, start_date: str, end_date: str) -> list:
    """Historical company news for an explicit [start_date, end_date] window (YYYY-MM-DD).

    Used by the postmortem/attribution engine so an evaluation at Day 12 pulls the headlines
    from the day the stock actually moved — never today's news (zero look-ahead).
    """
    key = _fh_key()
    if not key:
        return []
    try:
        s = datetime.strptime(str(start_date)[:10], "%Y-%m-%d")
        e = datetime.strptime(str(end_date)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return []
    if e < s:
        s, e = e, s
    url = (
        f"https://finnhub.io/api/v1/company-news"
        f"?symbol={symbol.upper()}&from={s.strftime('%Y-%m-%d')}"
        f"&to={e.strftime('%Y-%m-%d')}&token={key}"
    )
    data = _cached_get(url, ttl=86400)
    if not isinstance(data, list):
        return []
    lo, hi = s.timestamp(), (e + timedelta(days=1)).timestamp()
    out = []
    for art in data:
        try:
            ts = float(art.get("datetime") or 0)
        except (TypeError, ValueError):
            continue
        if ts and not (lo <= ts < hi):
            continue
        out.append(art)
    out.sort(key=lambda a: float(a.get("datetime") or 0))
    return out


def get_general_news(days: int = 2, max_items: int = 8) -> list:
    """General market news from Finnhub as a list of article dicts."""
    key = _fh_key()
    if not key:
        return []
    url = f"https://finnhub.io/api/v1/news?category=general&token={key}"
    data = _cached_get(url, ttl=300)
    if not isinstance(data, list):
        return []
    return data


def format_news_context(articles: list, days: int = 2, max_items: int = 15) -> str:
    """Render Finnhub article dicts into the [date] headline / Summary text the
    LLM already consumes. Returns '' when empty."""
    if not articles:
        return ""
    ctx = ""
    seen = set()
    cutoff = datetime.now() - timedelta(days=days)
    for art in articles:
        ts = art.get("datetime", 0)
        try:
            dt = datetime.fromtimestamp(ts)
        except Exception:
            dt = None
        if dt and dt < cutoff:
            continue
        headline = art.get("headline", "").strip()
        if not headline or headline in seen:
            continue
        seen.add(headline)
        date_str = dt.strftime("%Y-%m-%d") if dt else ""
        ctx += f"[{date_str}] {headline}\nSummary: {art.get('summary', '')}\n\n"
        if len(seen) >= max_items:
            break
    return ctx.strip()


def get_ticker_news_context(symbol: str, days: int = 2) -> str:
    """Convenience: company news for a symbol rendered as LLM context text."""
    return format_news_context(get_company_news(symbol, days), days=days)


def get_analyst_ratings(symbol: str) -> dict:
    """Fetch analyst recommendation trends from Finnhub."""
    key = _fh_key()
    if not key: return {}
    url = f"https://finnhub.io/api/v1/stock/recommendation?symbol={symbol}&token={key}"
    data = _cached_get(url, ttl=3600)
    if not isinstance(data, list) or len(data) == 0:
        return {}
    return data[0]  # Return the most recent period


def get_insider_sentiment(symbol: str) -> dict:
    """Fetch insider sentiment for the current year from Finnhub."""
    key = _fh_key()
    if not key: return {}
    # Fetch from Jan 1st of current year to today
    from datetime import datetime
    today = datetime.now().strftime('%Y-%m-%d')
    start_of_year = f"{datetime.now().year}-01-01"
    url = f"https://finnhub.io/api/v1/stock/insider-sentiment?symbol={symbol}&from={start_of_year}&to={today}&token={key}"
    data = _cached_get(url, ttl=3600)
    if not isinstance(data, dict) or "data" not in data or not data["data"]:
        return {}
    
    # Aggregate the changes
    total_change = sum(month.get("change", 0) for month in data["data"])
    total_mspr = sum(month.get("mspr", 0) for month in data["data"])
    return {"total_change": total_change, "net_mspr": total_mspr, "months_counted": len(data["data"])}


def get_earnings_history(symbol: str) -> list:
    """Fetch recent earnings surprises from Finnhub."""
    key = _fh_key()
    if not key: return []
    url = f"https://finnhub.io/api/v1/stock/earnings?symbol={symbol}&token={key}"
    data = _cached_get(url, ttl=3600)
    if not isinstance(data, list):
        return []
    return data[:4]  # Return last 4 quarters


def get_basic_financials(symbol: str) -> dict:
    """Finnhub /stock/metric (free tier): growth, margins, valuation, leverage."""
    key = _fh_key()
    if not key: return {}
    data = _cached_get(f"https://finnhub.io/api/v1/stock/metric?symbol={symbol}&metric=all&token={key}", ttl=21600)
    m = data.get("metric") if isinstance(data, dict) else None
    return m if isinstance(m, dict) else {}


_FUNDAMENTAL_FIELDS = (
    ("Revenue Growth TTM YoY %", "revenueGrowthTTMYoy"), ("Revenue Growth Quarterly YoY %", "revenueGrowthQuarterlyYoy"),
    ("EPS Growth TTM YoY %", "epsGrowthTTMYoy"), ("EPS Growth Quarterly YoY %", "epsGrowthQuarterlyYoy"),
    ("Gross Margin TTM %", "grossMarginTTM"), ("Operating Margin TTM %", "operatingMarginTTM"),
    ("Net Profit Margin TTM %", "netProfitMarginTTM"), ("ROE TTM %", "roeTTM"),
    ("PE TTM", "peTTM"), ("Forward PE", "forwardPE"), ("Price/Sales TTM", "psTTM"), ("Price/Book", "pbQuarterly"),
    ("Current Ratio", "currentRatioQuarterly"), ("Debt/Equity", "totalDebt/totalEquityQuarterly"),
    ("Market Cap (USD M)", "marketCapitalization"), ("Beta", "beta"),
    ("Dividend Yield %", "dividendYieldIndicatedAnnual"), ("52W High", "52WeekHigh"), ("52W Low", "52WeekLow"),
)


def format_finnhub_fundamentals_block(symbol: str) -> str:
    m = get_basic_financials(symbol)
    rows = [f"{label}: {m[k]:.2f}" for label, k in _FUNDAMENTAL_FIELDS if isinstance(m.get(k), (int, float))]
    if not rows:
        return ""
    return f"--- PER-TICKER FUNDAMENTALS ({symbol} Finnhub) ---\n" + " | ".join(rows) + "\n\n"


def format_finnhub_institutional_block(symbol: str) -> str:
    """Compile analyst ratings, insider sentiment, and earnings surprises into a string block."""
    lines = []
    
    # 1. Analyst Ratings
    ratings = get_analyst_ratings(symbol)
    if ratings:
        period = ratings.get('period', '')
        sb, b, h, s, ss = ratings.get('strongBuy', 0), ratings.get('buy', 0), ratings.get('hold', 0), ratings.get('sell', 0), ratings.get('strongSell', 0)
        lines.append(f"Analyst Consensus ({period}): {sb} Strong Buy | {b} Buy | {h} Hold | {s} Sell | {ss} Strong Sell")

    # 2. Insider Sentiment
    insider = get_insider_sentiment(symbol)
    if insider:
        change = insider.get('total_change', 0)
        mspr = insider.get('net_mspr', 0)
        months = insider.get('months_counted', 1)
        direction = "BUYING" if change > 0 else "SELLING" if change < 0 else "NEUTRAL"
        lines.append(f"Insider Sentiment (YTD): Net {direction} ({change:,} shares changed) | Avg MSPR: {mspr/months:.2f}")

    # 3. Earnings Surprises
    earnings = get_earnings_history(symbol)
    if earnings:
        surprises = []
        for e in earnings:
            period = e.get('period', '')
            actual = e.get('actual')
            estimate = e.get('estimate')
            if actual is not None and estimate is not None:
                diff = actual - estimate
                indicator = "[+] BEAT" if diff > 0 else "[-] MISS" if diff < 0 else "[=] IN-LINE"
                surprises.append(f"[{period} {indicator} (Est: {estimate}, Act: {actual})]")
        if surprises:
            lines.append("Recent Earnings Surprises:")
            lines.append("  " + "\n  ".join(surprises))

    if not lines:
        return ""
    
    return "--- INSTITUTIONAL FLOW & SENTIMENT ---\n" + "\n".join(lines) + "\n"
