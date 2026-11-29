"""
macro_client.py
---------------
Pre-fetches real-time macro/tape context before every LLM call so that
the local Qwen model can execute STEP 2 (Catalyst Check) of revanth-0dte.md.

Sources (all FREE):
  - Finnhub  : market news (general + ticker + megacaps), earnings calendar,
                market status, live quote
  - FMP      : ^VIX live quote, biggest gainers/losers
  - Python   : FOMC calendar (hardcoded Fed schedule), OPEX calculator,
                time-of-day session label, VIX spike flags
"""

from __future__ import annotations

import re
import time
import logging
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

# ── 60-second in-process cache ────────────────────────────────────────────────
_cache: dict = {}
_cache_ts: dict = {}


def _cached_get(url: str, headers: dict | None = None, ttl: int = 60):
    now = datetime.now(timezone.utc).timestamp()
    if url in _cache and (now - _cache_ts.get(url, 0)) < ttl:
        return _cache[url]
    try:
        r = requests.get(url, headers=headers or {}, timeout=5)
        if r.status_code == 200:
            data = r.json()
            _cache[url] = data
            _cache_ts[url] = now
            return data
    except Exception as e:
        safe_msg = re.sub(r'apikey=[^&\s]+', 'apikey=[REDACTED]', str(e), flags=re.IGNORECASE)
        safe_url = re.sub(r'apikey=[^&\s]+', 'apikey=[REDACTED]', url[:60], flags=re.IGNORECASE)
        logger.warning(f"macro_client fetch [{safe_url}]: {safe_msg}")
    return None
    
def get_cached_kalshi_summary() -> str:
    from src import config
    import json
    cache_file = config.BASE_DIR / "data" / "kalshi_macro_cache.json"
    now = datetime.now(timezone.utc).timestamp()
    
    if cache_file.exists():
        try:
            cache_data = json.loads(cache_file.read_text(encoding="utf-8"))
            if now - cache_data.get("timestamp", 0) < 14400: # 4 hour TTL
                return cache_data.get("summary", "")
        except Exception:
            pass
            
    from src.clients.kalshi_client import get_llm_summarized_macro_odds
    summary = get_llm_summarized_macro_odds()
    
    if summary:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps({
                "timestamp": now,
                "summary": summary
            }), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to write Kalshi cache: {e}")
            
    return summary

_bls_cpi_cache = None
_bls_cpi_cache_ts = 0

def get_bls_cpi() -> str:
    global _bls_cpi_cache, _bls_cpi_cache_ts
    now = datetime.now(timezone.utc).timestamp()
    if _bls_cpi_cache and (now - _bls_cpi_cache_ts) < 3600:
        return _bls_cpi_cache

    try:
        import json
        url = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
        headers = {'Content-type': 'application/json'}
        year = datetime.now().year
        payload = {
            "seriesid": ["CUSR0000SA0", "CUUR0000SA0"],
            "startyear": str(year - 1),
            "endyear": str(year)
        }
        r = requests.post(url, json=payload, headers=headers, timeout=5)
        if r.status_code == 200:
            j = r.json()
            if j.get("status") == "REQUEST_SUCCEEDED":
                sa_series = next((s for s in j["Results"]["series"] if s["seriesID"] == "CUSR0000SA0"), None)
                nsa_series = next((s for s in j["Results"]["series"] if s["seriesID"] == "CUUR0000SA0"), None)
                
                if sa_series and nsa_series and sa_series["data"] and nsa_series["data"]:
                    sa_data = sa_series["data"]
                    nsa_data = nsa_series["data"]
                    latest = sa_data[0]
                    
                    mom = ((float(sa_data[0]["value"]) / float(sa_data[1]["value"])) - 1) * 100
                    
                    curr_nsa = float(nsa_data[0]["value"])
                    prev_year_nsa = next((x for x in nsa_data if x["period"] == latest["period"] and str(x["year"]) == str(int(latest["year"])-1)), None)
                    
                    if prev_year_nsa:
                        yoy = ((curr_nsa / float(prev_year_nsa["value"])) - 1) * 100
                        res = f"Latest actual CPI ({latest['periodName']} {latest['year']}): MoM {mom:+.1f}%, YoY {yoy:+.1f}%"
                        _bls_cpi_cache = res
                        _bls_cpi_cache_ts = now
                        return res
    except Exception as e:
        logger.warning(f"BLS API fetch failed: {e}")
    return ""


def _fh():
    return os.getenv("FINHUB_API_KEY", "")


def _fmp():
    return os.getenv("FIN_MODEL_PREP_API_KEY", "")


ET = ZoneInfo("America/New_York")

# ─────────────────────────────────────────────────────────────────────────────
# 1. TIME-OF-DAY SESSION LABEL  (gem §STEP 2 D + §TABLE E)
# ─────────────────────────────────────────────────────────────────────────────


def get_session_label() -> str:
    """Returns the current 0DTE session window with gem-specific guidance."""
    now = datetime.now(ET)
    h, m = now.hour, now.minute
    t = h * 60 + m  # minutes since midnight ET

    if t < 9 * 60 + 30:
        label = "PRE-MARKET — no 0DTE entries yet"
    elif t < 10 * 60:
        label = "9:30–10:00 OPENING DRIVE — let OR set; A-grade ignition only"
    elif t < 11 * 60 + 30:
        label = "10:00–11:30 PRIME TREND WINDOW — full menu, best window"
    elif t < 13 * 60 + 30:
        label = "11:30–13:30 LUNCH CHOP — demand A-grade; default skip B"
    elif t < 15 * 60:
        label = "13:30–15:00 AFTERNOON TREND — tradeable; mind pre-event drift"
    elif t < 15 * 60 + 45:
        label = "15:00–15:45 LATE — card blocks new entries; MANAGE ONLY"
    else:
        label = "≥15:45 EOD — card force-flats; NO POSITIONS HELD"

    return f"Session: {label}"


# ─────────────────────────────────────────────────────────────────────────────
# 2. FOMC CALENDAR  (hardcoded Fed schedule — updated annually)
#    Source: federalreserve.gov/monetarypolicy/fomccalendars.htm
# ─────────────────────────────────────────────────────────────────────────────

# 2026 FOMC decision dates (2:00 PM ET) — update each January
FOMC_DATES_2026 = [
    date(2026, 1, 29),
    date(2026, 3, 19),
    date(2026, 5, 7),
    date(2026, 6, 18),
    date(2026, 7, 30),
    date(2026, 9, 17),
    date(2026, 10, 29),
    date(2026, 12, 10),
]

CPI_DATES_2026 = [
    date(2026, 1, 13), date(2026, 2, 12), date(2026, 3, 12),
    date(2026, 4, 10), date(2026, 5, 14), date(2026, 6, 11),
    date(2026, 7, 10), date(2026, 8, 12), date(2026, 9, 11),
    date(2026, 10, 14), date(2026, 11, 12), date(2026, 12, 10),
]

NFP_DATES_2026 = [
    date(2026, 1, 2), date(2026, 2, 6), date(2026, 3, 6),
    date(2026, 4, 3), date(2026, 5, 1), date(2026, 6, 5),
    date(2026, 7, 3), date(2026, 8, 7), date(2026, 9, 4),
    date(2026, 10, 2), date(2026, 11, 6), date(2026, 12, 4),
]

def get_upcoming_macro_events(current_date_str: str = None) -> str:
    """
    Returns a deterministic string showing days until next FOMC, CPI, and NFP.
    """
    if current_date_str:
        today = datetime.strptime(current_date_str, "%Y-%m-%d").date()
    else:
        today = datetime.now(ET).date()

    def get_next(dates):
        for d in dates:
            if d >= today:
                return d, (d - today).days
        return None, None

    lines = []
    
    cpi_d, cpi_days = get_next(CPI_DATES_2026)
    if cpi_d:
        cpi_str = f"Next CPI: {cpi_d.isoformat()} ({cpi_d.strftime('%b %d')}, {cpi_days} days)"
        bls = get_bls_cpi()
        if bls:
            cpi_str += f" | {bls}"
        lines.append(cpi_str)
        
    fomc_d, fomc_days = get_next(FOMC_DATES_2026)
    if fomc_d:
        lines.append(f"Next FOMC: {fomc_d.isoformat()} ({fomc_d.strftime('%b %d')}, {fomc_days} days)")
        
    nfp_d, nfp_days = get_next(NFP_DATES_2026)
    if nfp_d:
        lines.append(f"Next NFP: {nfp_d.isoformat()} ({nfp_d.strftime('%b %d')}, {nfp_days} days)")

    if not lines:
        return "No upcoming 2026 macro events found."
        
    return "[MACRO TIMELINE] " + " | ".join(lines)


def get_fomc_alert() -> str:
    """
    Returns a FOMC warning if:
    - Today IS a FOMC day (with minutes-until flag if within 2h of 14:00 ET)
    - A FOMC meeting is tomorrow
    """
    now_et = datetime.now(ET)
    today = now_et.date()
    lines = []

    for fd in FOMC_DATES_2026:
        delta = (fd - today).days
        if delta == 0:
            # It's FOMC day — how many minutes until 14:00 ET?
            fomc_time = datetime(fd.year, fd.month, fd.day, 14, 0, tzinfo=ET)
            mins_until = int((fomc_time - now_et).total_seconds() / 60)
            if mins_until > 0:
                if mins_until <= 90:
                    lines.append(
                        f"⚠️  FOMC DECISION IN {mins_until} MIN (14:00 ET) — "
                        f"DO NOT BUY PREMIUM — WAIT UNTIL AFTER 14:30"
                    )
                else:
                    h_left = mins_until // 60
                    m_left = mins_until % 60
                    lines.append(
                        f"📅 FOMC DAY — decision at 14:00 ET "
                        f"(in {h_left}h {m_left}m) + Powell presser 14:30. "
                        f"Avoid premium <90 min before."
                    )
            else:
                # After 14:00 — Powell presser window
                mins_after = abs(mins_until)
                if mins_after <= 60:
                    lines.append(
                        f"🔔 FOMC decision released {mins_after}m ago — "
                        f"Powell presser in progress or just ended. "
                        f"Trade reaction carefully."
                    )
        elif delta == 1:
            lines.append(
                f"📅 FOMC tomorrow ({fd.strftime('%b %d')}) — elevated IV today; be cautious with premium."
            )

    return "\n".join(lines) if lines else ""


# ─────────────────────────────────────────────────────────────────────────────
# 3. OPEX CALCULATOR  (gem §STEP 2 A — "gamma pin risk")
# ─────────────────────────────────────────────────────────────────────────────


def _third_friday(y: int, m: int) -> date:
    """Return the third Friday of the given year/month."""
    first = date(y, m, 1)
    # Weekday: Monday=0 … Friday=4
    offset = (4 - first.weekday()) % 7  # days to first Friday
    return first + timedelta(days=offset + 14)


def get_opex_alert() -> str:
    """Returns OPEX warning if today is monthly or quarterly OpEx."""
    today = date.today()
    monthly_opex = _third_friday(today.year, today.month)

    if today == monthly_opex:
        # Quarterly OpEx: March, June, September, December
        if today.month in (3, 6, 9, 12):
            return (
                "⚠️  QUARTERLY OpEx TODAY (Triple Witching) — "
                "gamma pin risk, elevated vol/whip, unpredictable closes."
            )
        return (
            "📅 MONTHLY OpEx TODAY — gamma pin risk near round strikes; late-day pinning possible."
        )

    days_to_opex = (monthly_opex - today).days
    if 1 <= days_to_opex <= 2:
        return f"📅 OpEx in {days_to_opex} day(s) ({monthly_opex.strftime('%b %d')}) — mild gamma-pin awareness."

    return ""


# ─────────────────────────────────────────────────────────────────────────────
# 4. VIX  (live level + regime flag per gem rules)
# ─────────────────────────────────────────────────────────────────────────────


def _format_vix_flag(price: float, chg: float) -> str:
    """Classifies VIX level according to the institutional VIX Cheat Sheet matrix."""
    if price > 40:
        return "🔥 CRISIS MODE (>40) — Severe panic (2008/2020) | Strategy: Start buying cautiously for long-term | Signal: 🟢 STRONG BUY"
    elif price >= 30:
        return "🔴 EXTREME FEAR (30-40) — Panic selling, possible market bottom | Strategy: Look for reversal signals | Signal: 🟢 WATCH FOR BUY"
    elif price >= 25:
        return "🔴 HIGH VOLATILITY (25-30) — Fear rising, corrections likely | Strategy: Look for strong stocks at discounts | Signal: 🟢 BUY"
    elif price >= 20:
        return "🟠 CAUTION ZONE (20-25) — Volatility rising, uncertainty | Strategy: Watch for dip-buying setups | Signal: 🟠 BUY / HOLD"
    elif price >= 15:
        return "🟡 NORMAL MARKET (15-20) — Typical behavior, no extreme fear/greed | Strategy: Follow trend strategies | Signal: 🟡 HOLD"
    elif price >= 12:
        return "🟢 LOW VOLATILITY (12-15) — Stable market, reversals possible | Strategy: Stay invested, monitor weakness | Signal: 🟡 HOLD"
    else:
        return "🟢 TOO CALM (<12) — Market complacency, potential top forming | Strategy: Reduce risk, hedge, take profit | Signal: 🔴 SELL / HOLD"


def get_vix() -> str:
    # 1. Try FMP if available
    key = _fmp()
    if key:
        data = _cached_get(f"https://financialmodelingprep.com/stable/quote?symbol=^VIX&apikey={key}")
        if data and isinstance(data, list) and data:
            v = data[0]
            price = float(v.get("price", 0))
            chg = float(v.get("changePercentage", 0))
            _save_last_vix(price, chg)
            return f"VIX: {price:.2f} ({chg:+.2f}%) [{_format_vix_flag(price, chg)}]"

    # 2. Router index channel (shared Yahoo session, breaker, 15s cache), then the last good value
    from src.clients import net_health

    if net_health.link_up():
        try:
            from src.clients.quote_router import get_quote_router

            q = get_quote_router().get_index_quote("VIX")
            if q and q.last_price > 0:
                prev = q.close if q.close > 0 and q.close != q.last_price else q.last_price - q.net_change
                chg = q.net_percent_change or (((q.last_price - prev) / prev * 100) if prev > 0 else 0.0)
                _save_last_vix(q.last_price, chg)
                return f"VIX: {q.last_price:.2f} ({chg:+.2f}%) [{_format_vix_flag(q.last_price, chg)}]"
        except Exception as e:
            logger.debug(f"router VIX fetch failed: {e}")
    last = _load_last_vix()
    return last or "VIX: N/A"


VIX_STALE_MAX_S = 6 * 3600.0


def _vix_path():
    from src import config

    return config.BASE_DIR / "data" / "vix_last.json"


def _save_last_vix(price: float, chg: float) -> None:
    try:
        import json

        _vix_path().write_text(json.dumps({"price": price, "chg": chg, "ts": time.time()}), encoding="utf-8")
    except OSError:
        pass


def _load_last_vix() -> str | None:
    try:
        import json

        d = json.loads(_vix_path().read_text(encoding="utf-8"))
        age = time.time() - float(d["ts"])
        if age <= VIX_STALE_MAX_S:
            return f"VIX: {d['price']:.2f} ({d['chg']:+.2f}%) [{_format_vix_flag(d['price'], d['chg'])}] (stale {age / 60:.0f}m)"
    except (OSError, ValueError, KeyError):
        pass
    return None


_FG_CACHE: dict = {}


def get_fear_and_greed() -> str:
    """Fetches real-time CNN Fear & Greed Index score and market sentiment rating."""
    import urllib.request
    import json

    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.cnn.com",
        "Referer": "https://www.cnn.com/",
    }
    cached = _FG_CACHE.get("v")
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            fg = data.get("fear_and_greed", {})
            score = fg.get("score")
            rating = fg.get("rating", "neutral").upper()
            if score is not None:
                score_f = float(score)
                flag = (
                    "⚠️ EXTREME GREED (>75) — TOPPING / COMPLACENCY DANGER"
                    if score_f >= 75
                    else "🟢 GREED (55-75) — MOMENTUM EXPANSION"
                    if score_f >= 55
                    else "⚪ NEUTRAL (45-55) — BALANCED"
                    if score_f >= 45
                    else "🟢 FEAR (25-45) — VALUE ACCUMULATION ZONE"
                    if score_f >= 25
                    else "🟢 EXTREME FEAR (<25) — ASYMMETRIC REVERSAL BUYING OPPORTUNITY"
                )
                out = f"Fear & Greed Index: {score_f:.1f}/100 ({rating}) [{flag}]"
                _FG_CACHE["v"] = (time.time(), out)
                return out
    except Exception as e:
        logger.warning(f"Fear & Greed Index fetch failed: {e}")

    return cached[1] if cached else "Fear & Greed Index: N/A"


# ─────────────────────────────────────────────────────────────────────────────
# 5. LIVE QUOTE  (Finnhub)
# ─────────────────────────────────────────────────────────────────────────────


def get_live_quote(symbol: str) -> str:
    key = _fh()
    if not key:
        return ""
    data = _cached_get(f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={key}")
    if data and data.get("c"):
        c, o, h, l, pc = data["c"], data["o"], data["h"], data["l"], data["pc"]
        chg_pct = ((c - pc) / pc * 100) if pc else 0
        return f"{symbol}: ${c:.2f} ({chg_pct:+.2f}%)  H:{h:.2f} L:{l:.2f}  Open:{o:.2f}"
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# 6. EARNINGS CALENDAR  (Tastytrade + Deterministic earnings client — with ER flag)
# ─────────────────────────────────────────────────────────────────────────────


def get_todays_earnings(ticker: str | None = None) -> str:
    """Check for near-term earnings on the alerted ticker using Tastytrade and deterministic lookup."""
    if not ticker:
        return ""
    sym = ticker.strip().upper()
    try:
        from src.clients.earnings_client import resolve_next_earnings_date
        from src.clients.tastytrade_client import get_tastytrade_client

        d, src = resolve_next_earnings_date(sym)
        if not d:
            return f"Earnings: none scheduled near-term for {sym}"

        today = date.today()
        days_away = (d - today).days

        hour_str = ""
        eps_est_str = ""
        try:
            for m in get_tastytrade_client().get_market_metrics(sym) or []:
                if str(m.get("symbol", "")).upper() == sym:
                    earn = m.get("earnings") or {}
                    tod = earn.get("time-of-day")
                    if tod == "AMC":
                        hour_str = "after-mkt"
                    elif tod == "BTO":
                        hour_str = "pre-mkt"
                    elif tod:
                        hour_str = str(tod)
                    c_est = earn.get("consensus-estimate")
                    if c_est:
                        eps_est_str = f"  EPS est: {c_est}"
                    break
        except Exception:
            pass

        time_display = f" ({hour_str})" if hour_str else ""

        if days_away <= 1:
            return (
                f"🚨 ER ALERT: {sym} reports earnings ({d}{time_display}){eps_est_str} — "
                f"IV crush + binary risk. Gem rule: prefer debit spread, not naked."
            )
        elif days_away <= 7:
            return (
                f"⚠️ UPCOMING ER: {sym} reports earnings on {d}{time_display} ({days_away}d away){eps_est_str}. "
                f"Watch for IV expansion or binary risk into the print."
            )
        return f"Earnings scheduled: {sym} on {d} ({days_away}d out){eps_est_str} [Source: {src}]"
    except Exception as e:
        logger.debug(f"get_todays_earnings check failed for {ticker}: {e}")
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# 7. NEWS — ticker + megacaps + general tape  (Finnhub free)
#    Gem §STEP 2 B: "catalyst is usually macro or a megacap headline"
# ─────────────────────────────────────────────────────────────────────────────

MEGACAPS = ["AAPL", "NVDA", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "AVGO"]


def _fetch_company_news(symbol: str, max_items: int = 3, days: int = 2) -> list[str]:
    """Return formatted headline lines for a symbol (last N days)."""
    key = _fh()
    if not key:
        return []
    end = datetime.now(ET)
    start = end - timedelta(days=days)
    from_date = start.strftime("%Y-%m-%d")
    to_date = end.strftime("%Y-%m-%d")
    data = _cached_get(
        f"https://finnhub.io/api/v1/company-news?symbol={symbol}&from={from_date}&to={to_date}&token={key}"
    )
    if not data or not isinstance(data, list):
        return []

    lines = []
    seen = set()
    for item in data:
        headline = item.get("headline", "").strip()
        source = item.get("source", "")
        ts = item.get("datetime", 0)
        if not headline or headline in seen:
            continue
        seen.add(headline)
        try:
            time_str = datetime.fromtimestamp(ts, tz=ET).strftime("%H:%M ET")
        except Exception:
            time_str = "?"
        lines.append(f"  [{time_str}] {headline}  ({source})")
        if len(lines) >= max_items:
            break
    return lines


def get_ticker_news(ticker: str) -> str:
    lines = _fetch_company_news(ticker, max_items=4)
    if not lines:
        return ""
    return f"News ({ticker} today):\n" + "\n".join(lines)


def get_megacap_news() -> str:
    """Scan AAPL/NVDA/MSFT/AMZN/GOOGL/META for today's headlines."""
    all_lines = []
    for sym in MEGACAPS:
        lines = _fetch_company_news(sym, max_items=2)
        if lines:
            all_lines.append(f"  {sym}:")
            all_lines.extend(["  " + l for l in lines])
    if not all_lines:
        return ""
    return "Megacap headlines (AAPL/NVDA/MSFT/AMZN/GOOGL/META):\n" + "\n".join(all_lines)


def get_general_news(max_items: int = 4) -> str:
    key = _fh()
    if not key:
        return ""
    data = _cached_get(f"https://finnhub.io/api/v1/news?category=general&token={key}")
    if not data or not isinstance(data, list):
        return ""

    lines = []
    seen = set()
    for item in data:
        headline = item.get("headline", "").strip()
        source = item.get("source", "")
        ts = item.get("datetime", 0)
        if not headline or headline in seen:
            continue
        seen.add(headline)
        try:
            time_str = datetime.fromtimestamp(ts, tz=ET).strftime("%H:%M ET")
        except Exception:
            time_str = "?"
        lines.append(f"  [{time_str}] {headline}  ({source})")
        if len(lines) >= max_items:
            break

    return ("Market news (tape):\n" + "\n".join(lines)) if lines else ""


def get_sector_category_news(max_items: int = 6) -> str:
    """Fetch general market and sector news categorized by domain (Tech, Financials, Energy, Macro) without needing tickers."""
    lines_by_sector: dict[str, list[str]] = {}

    # 1. Try Finnhub general news first (free API key already in environment)
    key_fh = _fh()
    if key_fh:
        data = _cached_get(f"https://finnhub.io/api/v1/news?category=general&token={key_fh}", ttl=180)
        if data and isinstance(data, list):
            for item in data:
                headline = item.get("headline", "").strip()
                source = item.get("source", "")
                ts = item.get("datetime", 0)
                text = (headline + " " + item.get("summary", "")).lower()

                try:
                    time_str = datetime.fromtimestamp(ts, tz=ET).strftime("%H:%M ET")
                except Exception:
                    time_str = "?"

                # Sector/Domain classification
                sec = "Macro / Tape"
                if any(w in text for w in ["tech", "ai", "chip", "semiconductor", "software", "cloud", "apple", "nvidia"]):
                    sec = "Technology"
                elif any(w in text for w in ["bank", "fed", "rate", "yield", "inflation", "cpi", "treasury", "sec"]):
                    sec = "Financials & Fed"
                elif any(w in text for w in ["oil", "energy", "gas", "crude", "opec", "pipeline"]):
                    sec = "Energy"
                elif any(w in text for w in ["drug", "pharma", "fda", "health", "biotech", "vaccine"]):
                    sec = "Healthcare"

                if sec not in lines_by_sector:
                    lines_by_sector[sec] = []
                if len(lines_by_sector[sec]) < 2:
                    lines_by_sector[sec].append(f"  [{time_str}] ({sec}) {headline} — {source}")

    if not lines_by_sector:
        return ""

    formatted = ["Sector & Category Headlines (Tape):"]
    for sec, items in lines_by_sector.items():
        formatted.extend(items)
    return "\n".join(formatted[:max_items + 1])


# ─────────────────────────────────────────────────────────────────────────────
# 8. BIGGEST MOVERS  (FMP free)
# ─────────────────────────────────────────────────────────────────────────────


def get_biggest_movers() -> str:
    key = _fmp()
    if not key:
        return ""
    gainers = _cached_get(
        f"https://financialmodelingprep.com/stable/biggest-gainers?apikey={key}", ttl=120
    )
    losers = _cached_get(
        f"https://financialmodelingprep.com/stable/biggest-losers?apikey={key}", ttl=120
    )

    lines = []
    if gainers and isinstance(gainers, list):
        lines.append("Top gainers:")
        for g in gainers[:3]:
            lines.append(
                f"  {g.get('symbol', '?')} +{g.get('changesPercentage', 0):.1f}%  {g.get('name', '')[:30]}"
            )
    if losers and isinstance(losers, list):
        lines.append("Top losers:")
        for l in losers[:3]:
            lines.append(
                f"  {l.get('symbol', '?')} {l.get('changesPercentage', 0):.1f}%  {l.get('name', '')[:30]}"
            )

    return "\n".join(lines) if lines else ""


# ─────────────────────────────────────────────────────────────────────────────
# MAIN ENTRY — build full STEP 2 context block
# ─────────────────────────────────────────────────────────────────────────────


def build_macro_context(ticker: str | None = None) -> str:
    """
    Assembles the complete STEP 2 Catalyst Check block from revanth-0dte.md.
    Inject this into the LLM user_prompt before every alert analysis.
    """
    sections = []

    # ── A) Time-of-day session ────────────────────────────────────────────────
    sections.append(get_session_label())

    # ── B) FOMC warning ──────────────────────────────────────────────────────
    fomc = get_fomc_alert()
    if fomc:
        sections.append(fomc)

    try:
        from src.tracking import macro_calendar as mc
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions

        now_et = datetime.now(ET)
        rel = mc.context_text(now_et, mc.fetch_events(now_et), get_portfolio_positions() or [])
        if rel:
            sections.append(rel)
        from src.tracking import spread_check as sc

        spreads = sc.context_text(sc.spread_flags(get_portfolio_positions() or [], now_et.date()))
        if spreads:
            sections.append(spreads)
    except Exception as e:
        logger.debug(f"Economic release context unavailable: {e}")

    # ── C) OPEX ──────────────────────────────────────────────────────────────
    opex = get_opex_alert()
    if opex:
        sections.append(opex)

    # ── D) VIX with regime flag ───────────────────────────────────────────────
    sections.append(get_vix())
    sections.append(get_fear_and_greed())

    # ── E) Live quote for the alerted ticker ─────────────────────────────────
    if ticker:
        q = get_live_quote(ticker)
        if q:
            sections.append(f"Live quote — {q}")

    # ── F) Earnings today (with ER flag for alerted ticker) ──────────────────
    earnings = get_todays_earnings(ticker=ticker)
    if earnings:
        sections.append(earnings)

    # ── G) Ticker-specific news ───────────────────────────────────────────────
    if ticker:
        tnews = get_ticker_news(ticker)
        if tnews:
            sections.append(tnews)

    # ── H) Megacap headlines (AAPL/NVDA/MSFT/AMZN/GOOGL/META/TSLA/AVGO) ───────
    mega = get_megacap_news()
    if mega:
        sections.append(mega)

    # ── I) Sector & Category headlines (Technology, Financials, Energy, etc.) ──
    sec_news = get_sector_category_news(max_items=6)
    if sec_news:
        sections.append(sec_news)

    # ── J) General tape / macro news ─────────────────────────────────────────
    general = get_general_news(max_items=4)
    if general:
        sections.append(general)

    # ── K) Biggest movers ────────────────────────────────────────────────────
    movers = get_biggest_movers()
    if movers:
        sections.append(movers)
        
    # ── L) Kalshi Market Consensus (LLM-Summarized) ──────────────────────────
    kalshi_summary = get_cached_kalshi_summary()
    if kalshi_summary:
        sections.append(kalshi_summary)

    body = "\n\n".join(s for s in sections if s)
    return f"=== STEP 2: MACRO / TAPE CONTEXT ===\n{body}\n=== END STEP 2 ==="
