import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import httpx
import schwab
from dotenv import load_dotenv

import threading

logger = logging.getLogger(__name__)

# Load env in case it's run independently
load_dotenv()

SCHWAB_API_CLIENT_ID = os.getenv("SCHWAB_API_CLIENT_ID")
SCHWAB_API_CLIENT_SECRET = os.getenv("SCHWAB_API_CLIENT_SECRET")
SCHWAB_CALLBACK_URL = os.getenv("SCHWAB_CALLBACK_URL", "https://127.0.0.1")
TOKEN_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "data", "schwab_token.json")

_SCHWAB_CLIENT = None
_SCHWAB_AUTH_COOLDOWN_UNTIL = 0.0
_SCHWAB_429_COOLDOWN_UNTIL = 0.0


class SchwabTokenBucket:
    """
    Intelligent rate limiter to enforce Schwab API quotas (~120 req/min).
    Paces requests across all threads and processes smoothly (max ~3.5 req/sec),
    preventing burst-induced HTTP 429 and connection timeouts.
    """
    def __init__(self, rate_per_sec: float = 3.5, burst: int = 6):
        self.rate = rate_per_sec
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.last_check = time.time()
        self._lock = threading.Lock()

    def acquire(self, timeout: float = 15.0) -> bool:
        start_t = time.time()
        while True:
            with self._lock:
                now = time.time()
                elapsed = now - self.last_check
                self.last_check = now
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)

                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True

                needed = 1.0 - self.tokens
                wait_sec = max(0.02, needed / self.rate)

            if (time.time() - start_t) + wait_sec > timeout:
                return False
            time.sleep(min(wait_sec, 0.15))


_SCHWAB_RATE_LIMITER = SchwabTokenBucket(rate_per_sec=3.5, burst=6)


def get_schwab_client(force_new: bool = False):
    global _SCHWAB_CLIENT, _SCHWAB_AUTH_COOLDOWN_UNTIL
    if not force_new and _SCHWAB_CLIENT is not None:
        return _SCHWAB_CLIENT

    if time.time() < _SCHWAB_AUTH_COOLDOWN_UNTIL:
        raise Exception("Schwab refresh token is expired or revoked. In cooldown. Run 'python setup_schwab.py' to re-authenticate.")

    if not SCHWAB_API_CLIENT_ID or not SCHWAB_API_CLIENT_SECRET:
        raise ValueError("SCHWAB_API_CLIENT_ID or SCHWAB_API_CLIENT_SECRET is missing in .env")
        
    try:
        _SCHWAB_CLIENT = schwab.auth.client_from_token_file(
            TOKEN_PATH, 
            SCHWAB_API_CLIENT_ID, 
            SCHWAB_API_CLIENT_SECRET
        )
        if hasattr(_SCHWAB_CLIENT, "session"):
            _SCHWAB_CLIENT.session.timeout = httpx.Timeout(20.0, connect=10.0, read=15.0, write=5.0)
            if not getattr(_SCHWAB_CLIENT.session, "_rate_limiter_wrapped", False):
                _orig_send = _SCHWAB_CLIENT.session.send

                def _paced_send(request, *args, **kwargs):
                    _SCHWAB_RATE_LIMITER.acquire()
                    resp = _orig_send(request, *args, **kwargs)
                    if getattr(resp, "status_code", None) == 429:
                        global _SCHWAB_429_COOLDOWN_UNTIL
                        _SCHWAB_429_COOLDOWN_UNTIL = time.time() + 3.0
                        logger.warning("Schwab API returned HTTP 429 (rate limit exceeded); throttling for 3s.")
                    return resp

                _SCHWAB_CLIENT.session.send = _paced_send
                _SCHWAB_CLIENT.session._rate_limiter_wrapped = True
        _SCHWAB_AUTH_COOLDOWN_UNTIL = 0.0
        return _SCHWAB_CLIENT
    except FileNotFoundError:
        raise Exception("schwab_token.json not found. Please run python setup_schwab.py first.")
    except Exception as e:
        err_msg = str(e)
        if any(k in err_msg for k in ("invalid_grant", "Refresh token is invalid", "unsupported_token_type")):
            _SCHWAB_AUTH_COOLDOWN_UNTIL = time.time() + 300.0
            logger.warning("⚠️ Schwab refresh token is expired or revoked (invalid_grant). Run 'python setup_schwab.py' to re-authenticate. Schwab calls paused for 5m.")
        raise


def get_schwab_token_status() -> dict:
    """
    Returns live metadata on Schwab OAuth refresh token validity and expiration.
    Schwab refresh tokens have a strict 7-day (604,800 sec) lifespan.
    """
    if not os.path.exists(TOKEN_PATH):
        return {
            "configured": bool(SCHWAB_API_CLIENT_ID and SCHWAB_API_CLIENT_SECRET),
            "valid": False,
            "status": "NOT_CONFIGURED",
            "message": "schwab_token.json not found",
            "days_remaining": 0.0,
            "hours_remaining": 0.0,
            "seconds_remaining": 0,
            "created_at": None,
            "expires_at": None,
        }

    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)

        created_ts = data.get("creation_timestamp")
        if not created_ts:
            created_ts = int(os.path.getmtime(TOKEN_PATH))

        # Schwab refresh token expires in 7 days (7 * 86400 = 604800s)
        expires_ts = created_ts + 604800
        now_ts = int(time.time())
        seconds_remaining = expires_ts - now_ts
        days_remaining = max(0.0, round(seconds_remaining / 86400.0, 1))
        hours_remaining = max(0.0, round(seconds_remaining / 3600.0, 1))

        is_valid = seconds_remaining > 0
        if not is_valid:
            status = "EXPIRED"
        elif days_remaining <= 1.0:
            status = "EXPIRING_SOON"
        else:
            status = "VALID"

        created_dt = datetime.fromtimestamp(created_ts)
        expires_dt = datetime.fromtimestamp(expires_ts)

        return {
            "configured": bool(SCHWAB_API_CLIENT_ID and SCHWAB_API_CLIENT_SECRET),
            "valid": is_valid,
            "status": status,
            "seconds_remaining": max(0, seconds_remaining),
            "days_remaining": days_remaining,
            "hours_remaining": hours_remaining,
            "created_at": created_dt.strftime("%a %b %d, %I:%M %p"),
            "expires_at": expires_dt.strftime("%a %b %d, %I:%M %p"),
        }
    except Exception as e:
        return {
            "configured": bool(SCHWAB_API_CLIENT_ID and SCHWAB_API_CLIENT_SECRET),
            "valid": False,
            "status": "ERROR",
            "message": str(e),
            "days_remaining": 0.0,
            "hours_remaining": 0.0,
            "seconds_remaining": 0,
            "created_at": None,
            "expires_at": None,
        }



_QUOTE_CACHE = {}
_QUOTE_CACHE_TTL = 3.0  # seconds


def get_realtime_quotes_batch(symbols: list[str]) -> dict[str, dict]:
    """
    Fetch live real-time equity/ETF quotes from Schwab API for multiple symbols in a single batch request.
    Returns dict mapping symbol -> quote_info dict.
    """
    global _SCHWAB_AUTH_COOLDOWN_UNTIL, _SCHWAB_429_COOLDOWN_UNTIL
    if not symbols:
        return {}

    now_ts = time.time()
    if now_ts < _SCHWAB_429_COOLDOWN_UNTIL:
        # Rate limit cooldown active: serve whatever is cached
        return {
            s: _QUOTE_CACHE[s][1]
            for s in [str(x).upper().strip().replace(".", "/") for x in symbols]
            if s in _QUOTE_CACHE
        }

    results = {}
    to_fetch = []

    INDEX_TICKERS = {"VIX", "SPX", "NDX", "RUT", "DJI", "COMP", "TNX"}
    for s in symbols:
        s_u = str(s).upper().strip().replace(".", "/")
        if not s_u or s_u.startswith("^") or s_u.startswith("$") or s_u in INDEX_TICKERS:
            continue
        cached = _QUOTE_CACHE.get(s_u)
        if cached and (now_ts - cached[0] < _QUOTE_CACHE_TTL):
            results[s_u] = cached[1]
        else:
            to_fetch.append(s_u)

    if not to_fetch:
        return results

    from src.clients import net_health

    if not net_health.link_up():
        logger.debug("Schwab batch quotes skipped: outbound link down")
        return results

    try:
        client = get_schwab_client()
        # Chunk into slices of 50
        for i in range(0, len(to_fetch), 50):
            chunk = to_fetch[i : i + 50]
            resp = None
            import concurrent.futures
            try:
                def _do_get_quotes(cl, c):
                    return cl.get_quotes(c)
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    resp = pool.submit(_do_get_quotes, client, chunk).result(timeout=12.0)
                finally:
                    pool.shutdown(wait=False)
            except Exception as ex_call:
                logger.warning(f"Schwab batch get_quotes attempt failed for {chunk}: {ex_call!r}")
                if any(k in str(ex_call) for k in ("invalid_grant", "Refresh token is invalid", "unsupported_token_type")):
                    _SCHWAB_AUTH_COOLDOWN_UNTIL = time.time() + 300.0
                    break
                if isinstance(ex_call, concurrent.futures.TimeoutError):
                    break
                resp = None

            if resp is not None and resp.status_code == 401:
                try:
                    client = get_schwab_client(force_new=True)
                    resp = client.get_quotes(chunk)
                except Exception:
                    pass

            if resp is not None and resp.status_code == 429:
                try:
                    time.sleep(0.8)
                    resp = client.get_quotes(chunk)
                except Exception:
                    pass
                if resp is not None and resp.status_code == 429:
                    _SCHWAB_429_COOLDOWN_UNTIL = time.time() + 3.0
                    logger.debug(f"Schwab rate limit 429 sustained for {chunk}; cooling down 3s")
                    break

            if resp is not None and resp.status_code == 200:
                data = resp.json()
                for sym_key, sym_val in data.items():
                    if not isinstance(sym_val, dict):
                        continue
                    q = sym_val.get("quote") or {}
                    ext = sym_val.get("extended") or {}
                    reg = sym_val.get("regular") or {}
                    
                    # Determine true real-time price:
                    # In extended hours or active trading, quote.mark or quote.lastPrice gives current live auction/trade print.
                    # Fallback to regularMarketLastPrice or closePrice if mark/lastPrice are not populated.
                    last_px = (
                        q.get("mark")
                        or q.get("lastPrice")
                        or reg.get("regularMarketLastPrice")
                        or q.get("closePrice")
                        or ext.get("lastPrice")
                    )
                    if last_px is not None and float(last_px) > 0:
                        is_extended = bool(q.get("postMarketChange") or q.get("postMarketPercentChange"))
                        f_raw = sym_val.get("fundamental") or {}
                        fund = {k: f_raw.get(src) for k, src in (
                            ("pe_ratio", "peRatio"), ("eps_ttm", "eps"), ("market_cap", "marketCap"),
                            ("div_yield", "divYield"), ("last_earnings", "lastEarningsDate"),
                            ("shares_outstanding", "sharesOutstanding"),
                        ) if f_raw.get(src) is not None}
                        q_dict = {
                            "symbol": sym_key,
                            "last_price": float(last_px),
                            "bid": float(q.get("bidPrice") or 0.0),
                            "ask": float(q.get("askPrice") or 0.0),
                            "net_change": float(q.get("netChange") or q.get("markChange") or 0.0),
                            "net_percent_change": float(q.get("netPercentChange") or q.get("markPercentChange") or 0.0),
                            "high": float(q.get("highPrice") or 0.0),
                            "low": float(q.get("lowPrice") or 0.0),
                            "open": float(q.get("openPrice") or 0.0),
                            "close": float(q.get("closePrice") or 0.0),
                            "volume": int(q.get("totalVolume") or 0),
                            "quote_time": q.get("quoteTime"),
                            "is_extended_hours": is_extended,
                            "post_market_change": float(q.get("postMarketChange") or 0.0),
                            "post_market_percent_change": float(q.get("postMarketPercentChange") or 0.0),
                            "source": "SCHWAB",
                            "fundamental": fund,
                        }
                        _QUOTE_CACHE[sym_key] = (now_ts, q_dict)
                        results[sym_key] = q_dict
            elif resp is not None:
                logger.warning(f"Schwab batch quotes HTTP {resp.status_code} for {chunk}: {resp.text[:150]}")
    except Exception as e:
        logger.warning(f"Schwab batch quotes error for {to_fetch}: {e!r}")

    return results


def get_realtime_quote(symbol: str) -> Optional[dict]:
    """
    Fetch live real-time equity/ETF quote from Schwab API for a single symbol.
    Returns dict with last_price, bid, ask, net_change, net_percent_change,
    high, low, open, close, volume, or None on failure.
    """
    sym = str(symbol).upper().strip().replace(".", "/")
    if not sym or sym.startswith("^") or sym.startswith("$"):
        return None
    res = get_realtime_quotes_batch([sym])
    return res.get(sym)


def get_quote_fundamentals(symbol: str) -> Optional[dict]:
    """P/E, EPS TTM, market cap etc from the authenticated Schwab quote's `fundamental` block."""
    q = get_realtime_quote(symbol)
    return (q or {}).get("fundamental") or None


def get_last_price(symbol: str) -> Optional[float]:
    """Fetch single float last price from Schwab API."""
    q = get_realtime_quote(symbol)
    if q and q.get("last_price") and q["last_price"] > 0:
        return q["last_price"]
    return None


def get_intraday_candles(symbol: str, frequency: int = 5, lookback_bars: int = 30) -> list[dict]:
    """
    Fetch recent fine-grained intraday candles from Schwab API (frequency=1 for 1m, frequency=5 for 5m).
    Returns list of candle dicts: [{"open": float, "high": float, "low": float, "close": float, "volume": int, "datetime": int}, ...]
    Falls back to yfinance if Schwab API call encounters issues.
    """
    sym = str(symbol).upper().strip().replace(".", "/")
    if not sym or sym.startswith("^") or sym.startswith("$"):
        return []

    try:
        import concurrent.futures
        client = get_schwab_client()
        start_dt = datetime.now() - timedelta(days=2)
        def _fetch_schwab():
            if frequency == 1:
                return client.get_price_history_every_minute(sym, start_datetime=start_dt)
            return client.get_price_history_every_five_minutes(sym, start_datetime=start_dt)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            resp = ex.submit(_fetch_schwab).result(timeout=2.0)

        if resp.status_code == 200:
            data = resp.json()
            candles = data.get("candles") or []
            if candles:
                return candles[-lookback_bars:]
    except Exception as e_schwab:
        logger.debug(f"Schwab get_intraday_candles error for {sym}: {e_schwab}")

    # Fallback to yfinance with 2.5s timeout
    try:
        import concurrent.futures
        import yfinance as yf
        yf_sym = sym.replace("/", "-")
        interval = "1m" if frequency == 1 else "5m"
        def _fetch_yf():
            return yf.download(yf_sym, period="2d", interval=interval, progress=False)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            f = ex.submit(_fetch_yf)
            df = f.result(timeout=2.5)
        if not df.empty:
            candles = []
            for idx, row in df.tail(lookback_bars).iterrows():
                candles.append({
                    "open": float(row["Open"].iloc[0] if hasattr(row["Open"], "iloc") else row["Open"]),
                    "high": float(row["High"].iloc[0] if hasattr(row["High"], "iloc") else row["High"]),
                    "low": float(row["Low"].iloc[0] if hasattr(row["Low"], "iloc") else row["Low"]),
                    "close": float(row["Close"].iloc[0] if hasattr(row["Close"], "iloc") else row["Close"]),
                    "volume": int(row["Volume"].iloc[0] if hasattr(row["Volume"], "iloc") else row["Volume"]),
                    "datetime": int(idx.timestamp() * 1000) if hasattr(idx, "timestamp") else 0,
                })
            return candles
    except Exception as e_yf:
        logger.debug(f"yfinance fallback candles failed for {sym}: {e_yf}")

    return []


def calculate_intraday_atr(symbol: str, frequency: int = 5, period: int = 14) -> float:
    """
    Calculate recent intraday Average True Range (ATR) from Schwab broker candles.
    Used for catastrophic stop calibration and dynamic volatility buffers.
    """
    candles = get_intraday_candles(symbol, frequency=frequency, lookback_bars=period + 5)
    if not candles or len(candles) < 2:
        return 1.5  # safe default dollar ATR

    tr_list = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev_c = candles[i - 1]
        high = c["high"]
        low = c["low"]
        prev_close = prev_c["close"]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        tr_list.append(tr)

    if not tr_list:
        return 1.5

    recent_tr = tr_list[-period:]
    return round(sum(recent_tr) / len(recent_tr), 2)



def get_unusual_options_flow(ticker: str) -> str:
    """
    Fetches the option chain and returns full institutional options flow intelligence:
    Put/Call volume ratio, session traded premium distribution, 4-pillar AI digest,
    and the top whale orders & sweeps tape.
    """
    sym = ticker.upper().strip()
    data = get_unusual_options_flow_data(sym)
    if data.get("status") == "error":
        return f"Error: {data.get('error')}"

    anomalies = data.get("anomalies", [])
    if not anomalies:
        return f"No unusual options flow detected for {sym} in the next 90 days."

    spot = float(data.get("underlying_price") or 0.0)
    c_vol = int(data.get("total_call_volume") or 0)
    p_vol = int(data.get("total_put_volume") or 0)
    c_prem = float(data.get("total_call_premium") or 0.0)
    p_prem = float(data.get("total_put_premium") or 0.0)
    tot_prem = c_prem + p_prem
    c_pct = round((c_prem / tot_prem) * 100) if tot_prem > 0 else 50
    p_pct = 100 - c_pct
    p_to_c = float(data.get("put_to_call") or 1.0)
    bias_label = data.get("sentiment_label") or "Balanced Flow"

    output = [
        f"### 🔥 INSTITUTIONAL OPTIONS FLOW & WHALE DIGEST: ${sym} (Spot: ${spot:.2f})" if spot > 0 else f"### 🔥 INSTITUTIONAL OPTIONS FLOW & WHALE DIGEST: ${sym}",
        f"• **Flow Sentiment & Bias:** {bias_label}",
        f"• **Put / Call Volume Ratio:** **{p_to_c:.2f}** ({c_vol:,} Calls vs {p_vol:,} Puts)",
        f"• **Traded Session Dollar Premium:** **${tot_prem/1e6:.1f}M Total** (Calls: {c_pct}% [${c_prem/1e6:.1f}M] · Puts: {p_pct}% [${p_prem/1e6:.1f}M])",
    ]

    # 4-Pillar AI Flow Intelligence
    try:
        from src.data.etf_flow_engine import generate_options_flow_ai_summary
        ai_digest = generate_options_flow_ai_summary(sym, data)
        bullets = ai_digest.get("bullets", [])
        if bullets:
            output.append("\n#### 🧠 AI Flow Intelligence:")
            for b in bullets:
                output.append(f"- **{b.get('title', 'Insight')}:** {b.get('text', '')}")

        # 0DTE Tactical Decision Setup (gems/revanth-0dte)
        zero_dte = ai_digest.get("zero_dte_setup")
        if zero_dte and zero_dte.get("verdict_label"):
            output.append(f"\n#### ⚡ 0DTE TACTICAL ACTION PLAY (gems/revanth-0dte.md):")
            output.append(f"**{sym} — {zero_dte.get('verdict_label')}** | Conviction: **{zero_dte.get('conviction', 7)}/10** | Expiry: **{zero_dte.get('expiry', '0DTE')}**")
            output.append(f"• **THE PLAY:** `{zero_dte.get('play', '')}`")
            output.append(f"• **ENTRY:** `{zero_dte.get('entry', '--')}`  |  **STOP:** `{zero_dte.get('stop', '--')}`  |  **TARGET 1:** `{zero_dte.get('target1', '--')}`")
            output.append(f"• **TIME-BOX:** {zero_dte.get('time_box', 'Flat before 3:45 PM ET EOD')}")
            output.append(f"• **WHY (Card & Tape):** {zero_dte.get('why', '')}")
            output.append(f"• **KILL IT IF:** {zero_dte.get('kill_it_if', '')}")
    except Exception as e_ai:
        logger.debug(f"AI summary generation failed in tool output: {e_ai}")

    # Whale Tape Table
    output.append(f"\n#### 🐋 Top Institutional Whale Blocks & Sweeps (Next 90 Days):")
    output.append("| Time | Type | Strike | Expiry (DTE) | Side | Price | Flow | Class | Volume | OI | Vol/OI | Traded Prem |")
    output.append("|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|")

    for a in anomalies[:20]:
        t_type = a.get("c_p") or a.get("type", "CALL")
        strike = f"${float(a.get('strike', 0)):.1f}"
        exp = f"{a.get('expiry', '')} ({a.get('dte', 0)}d)"
        side = a.get("side", "Mid")
        px = f"${float(a.get('price', 0)):.2f}"
        bs = a.get("b_s", "BUY")
        otype = a.get("order_type", "Sweep")
        vol = f"{int(a.get('volume', 0)):,}"
        oi = f"{int(a.get('open_interest', 0)):,}"
        v_oi = f"{a.get('vol_to_oi', 1)}x"
        prem = a.get("premium", 0)
        prem_str = f"${prem/1e6:.2f}M" if prem >= 1e6 else f"${prem/1000:.0f}k"
        output.append(f"| {a.get('time', '--')} | {t_type} | {strike} | {exp} | {side} | {px} | **{bs}** | {otype} | {vol} | {oi} | {v_oi} | **{prem_str}** |")

    output.append(f"\n[⚡ Open Dedicated Options Flow Page in New Tab](/options-flow/{sym})")
    return "\n".join(output)


_OPTIONS_FLOW_CACHE = {}
_CACHE_TTL = 60  # seconds


def get_unusual_options_flow_data(ticker: str, force_refresh: bool = False) -> dict:
    """
    Fetches the 90-day option chain from Schwab API and returns structured
    institutional sweep metrics + anomaly contract table.
    """
    sym = ticker.upper().strip()
    schwab_sym = sym.replace(".", "/")  # Handle share classes like BRK.B -> BRK/B
    now_ts = datetime.now().timestamp()
    
    if not force_refresh and sym in _OPTIONS_FLOW_CACHE:
        cached_ts, cached_data = _OPTIONS_FLOW_CACHE[sym]
        if now_ts - cached_ts < _CACHE_TTL:
            return cached_data

    try:
        client = get_schwab_client()
    except Exception as e:
        logger.error(f"Failed to initialize Schwab client: {e}")
        return {
            "ticker": sym,
            "status": "error",
            "error": f"Schwab API client is not authenticated: {e}",
            "anomalies": []
        }

    now = datetime.now()
    is_index_etf = schwab_sym in {"SPY", "QQQ", "IWM", "DIA"}
    days_out = 45 if is_index_etf else 90
    s_count = 40 if is_index_etf else 70
    to_date = now + timedelta(days=days_out)
    
    try:
        # Note: Schwab API rejects from_date if it is today or in the past (HTTP 400).
        # Use tuned strike_count & date window to prevent massive payload timeouts on daily-expiration ETFs
        import concurrent.futures
        def _fetch_chain_direct():
            return client.get_option_chain(
                schwab_sym,
                contract_type=client.Options.ContractType.ALL,
                strike_count=s_count,
                to_date=to_date.date()
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _pool:
            _fut = _pool.submit(_fetch_chain_direct)
            r = _fut.result(timeout=2.5)

        if r.status_code != 200:
            err_detail = r.text[:300] if r.text else f"HTTP {r.status_code}"
            logger.error(f"Schwab API error for {sym}: HTTP {r.status_code} - {err_detail}")
            spot = 0.0
            try:
                from src.clients.quote_router import get_quote_router
                q = get_quote_router().get_quote(sym)
                if q and q.last_price > 0:
                    spot = q.last_price
            except Exception:
                pass
            return {
                "ticker": sym,
                "status": "error",
                "error": f"Schwab API returned HTTP {r.status_code}: {err_detail}",
                "underlying_price": spot,
                "anomalies": []
            }
        data = r.json()
    except Exception as e:
        logger.error(f"Failed to fetch option chain from Schwab for {sym}: {e}")
        spot = 0.0
        try:
            from src.clients.quote_router import get_quote_router
            q = get_quote_router().get_quote(sym)
            if q and q.last_price > 0:
                spot = q.last_price
        except Exception:
            pass
        return {
            "ticker": sym,
            "status": "error",
            "error": f"Schwab options feed timed out ({e}). Live spot & Tastytrade volatility active.",
            "underlying_price": spot,
            "anomalies": []
        }

    if data.get("status") != "SUCCESS":
        spot = 0.0
        try:
            from src.clients.quote_router import get_quote_router
            q = get_quote_router().get_quote(sym)
            if q and q.last_price > 0:
                spot = q.last_price
        except Exception:
            pass
        return {
            "ticker": sym,
            "status": "error",
            "error": f"Schwab returned status {data.get('status')}",
            "underlying_price": spot,
            "anomalies": []
        }

    spot_price = float(data.get("underlyingPrice", 0.0))
    anomalies = []

    import zoneinfo
    et_tz = zoneinfo.ZoneInfo("America/New_York")

    for side, exp_map in [("CALL", data.get("callExpDateMap", {})), ("PUT", data.get("putExpDateMap", {}))]:
        for exp_str, strikes in exp_map.items():
            exp_date = exp_str.split(":")[0]
            for strike, contracts in strikes.items():
                for c in contracts:
                    vol = int(c.get("totalVolume", 0))
                    oi = int(c.get("openInterest", 0))
                    last_size = int(c.get("lastSize", 0))
                    bid = round(float(c.get("bid", 0.0)), 2)
                    ask = round(float(c.get("ask", 0.0)), 2)
                    last_px = round(float(c.get("last", 0.0)), 2)
                    mid = round((bid + ask) / 2.0, 2) if (bid + ask) > 0 else last_px
                    eff_px = last_px if last_px > 0 else mid

                    # Filter out zero session volume or zero price
                    if vol <= 0 or eff_px <= 0:
                        continue

                    # True cumulative session notional volume traded on this strike
                    prem = int(vol * eff_px * 100)

                    # Institutional filter: exclude retail dust (<50 vol and <$25k premium) unless unusual (vol > oi)
                    if prem < 25_000 and vol < 50 and not (oi > 0 and vol > oi):
                        continue

                    days = c.get("daysToExpiration", 0)
                    strike_val = float(strike)
                    vol_to_oi = round(vol / max(oi, 1), 1)

                    ts = c.get("tradeTimeInLong", 0) or c.get("quoteTimeInLong", 0)
                    if ts:
                        try:
                            dt = datetime.fromtimestamp(ts / 1000, et_tz)
                            time_str = dt.strftime("%I:%M:%S %p")
                        except Exception:
                            time_str = "--"
                    else:
                        time_str = "--"

                    # 1. SIDE & BUY/SELL CLASSIFICATION (Aggressive Lift vs Bid Hit)
                    if ask > 0 and eff_px >= ask - 0.01:
                        side_tag = "Ask"
                        bs = "BUY"
                    elif bid > 0 and eff_px <= bid + 0.01:
                        side_tag = "Bid"
                        bs = "SELL"
                    else:
                        side_tag = "Mid"
                        bs = "BUY" if eff_px >= mid else "SELL"

                    # 2. TYPE CLASSIFICATION (Whale, Sweep, Block, Split)
                    is_unusual_purple = bool(oi > 0 and vol > oi and vol >= 50)
                    is_whale_orange = bool(prem >= 1_000_000)

                    if is_whale_orange:
                        order_type = "Whale"
                    elif vol >= 1_000 or is_unusual_purple:
                        order_type = "Sweep"
                    elif vol >= 200 or prem >= 100_000:
                        order_type = "Block"
                    else:
                        order_type = "Split"

                    anomalies.append({
                        "time": time_str,
                        "timestamp_epoch": ts,
                        "expiry": exp_date,
                        "ticker": sym,
                        "strike": strike_val,
                        "c_p": "Call" if side == "CALL" else "Put",
                        "type": side,
                        "spot": spot_price,
                        "side": side_tag,
                        "price": eff_px,
                        "b_s": bs,
                        "order_type": order_type,
                        "size": vol,
                        "last_size": last_size,
                        "premium": prem,
                        "is_unusual_purple": is_unusual_purple,
                        "is_whale_orange": is_whale_orange,
                        "dte": days,
                        "volume": vol,
                        "open_interest": oi,
                        "vol_to_oi": vol_to_oi,
                        "delta": round(float(c.get("delta", 0.0)), 3),
                        "bid": bid,
                        "ask": ask,
                        "mid": mid,
                        "notional_premium": prem,
                        "in_the_money": bool(c.get("inTheMoney", False)),
                        "distance_from_spot_pct": round(((strike_val - spot_price) / spot_price) * 100, 1) if spot_price else 0.0
                    })

    # Sort tape: largest premium first, then newest
    anomalies.sort(key=lambda x: (x.get("premium") or 0, x.get("timestamp_epoch") or 0), reverse=True)

    calls = [a for a in anomalies if a["c_p"] == "Call"]
    puts = [a for a in anomalies if a["c_p"] == "Put"]

    call_vol = sum(a["volume"] for a in calls)
    put_vol = sum(a["volume"] for a in puts)
    call_prem = sum(a["premium"] for a in calls)
    put_prem = sum(a["premium"] for a in puts)

    bullish_prem = sum(a["premium"] for a in anomalies if (a["c_p"] == "Call" and a["b_s"] == "BUY") or (a["c_p"] == "Put" and a["b_s"] == "SELL"))
    bearish_prem = sum(a["premium"] for a in anomalies if (a["c_p"] == "Put" and a["b_s"] == "BUY") or (a["c_p"] == "Call" and a["b_s"] == "SELL"))
    total_prem_dir = bullish_prem + bearish_prem
    sentiment_ratio = round(bullish_prem / total_prem_dir, 3) if total_prem_dir > 0 else 0.50

    put_to_call = round(put_vol / max(call_vol, 1), 3)

    if put_to_call >= 1.25 or sentiment_ratio <= 0.42:
        sentiment = "BEARISH_SWEEPS"
        flow_sentiment = "Bearish"
        sentiment_label = f"Heavy Bearish Put Flow (P/C {put_to_call:.2f} · Puts ${put_prem/1e6:.1f}M vs Calls ${call_prem/1e6:.1f}M)"
    elif put_to_call <= 0.80 or sentiment_ratio >= 0.58:
        sentiment = "BULLISH_SWEEPS"
        flow_sentiment = "Bullish"
        sentiment_label = f"Bullish Call Accumulation (P/C {put_to_call:.2f} · Calls ${call_prem/1e6:.1f}M vs Puts ${put_prem/1e6:.1f}M)"
    else:
        sentiment = "MIXED"
        flow_sentiment = "Neutral"
        sentiment_label = f"Balanced Flow (P/C {put_to_call:.2f})"

    result = {
        "ticker": sym,
        "status": "ok",
        "underlying_price": spot_price,
        "total_anomalies_count": len(anomalies),
        "tape_count": len(anomalies),
        "call_sweeps_count": len(calls),
        "put_sweeps_count": len(puts),
        "total_call_volume": call_vol,
        "total_put_volume": put_vol,
        "total_call_premium": call_prem,
        "total_put_premium": put_prem,
        "put_call_volume_ratio": put_to_call,
        "put_call_premium_ratio": round(put_prem / max(call_prem, 1), 2),
        "sentiment": sentiment,
        "flow_sentiment": flow_sentiment,
        "sentiment_score": sentiment_ratio,
        "put_to_call": put_to_call,
        "sentiment_label": sentiment_label,
        "anomalies": anomalies[:200],
        "cached_at": datetime.now().strftime("%I:%M:%S %p")
    }

    _OPTIONS_FLOW_CACHE[sym] = (now_ts, result)
    return result


_SCHWAB_POSITIONS_CACHE: tuple[float, dict] = (0.0, {})
_POSITIONS_SNAPSHOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                   "data", "schwab_positions_last.json")


def get_schwab_positions(force_refresh: bool = False) -> dict:
    """
    Fetches real-time account balances and open positions across all linked
    accounts using the authenticated Schwab Trader API with a 30s in-memory cache.
    A failed fetch returns the last good snapshot (memory, then disk, since research jobs are separate
    processes): an error here reads as "not held" and turns a held name's manage report into an entry plan.
    """
    global _SCHWAB_POSITIONS_CACHE
    now_ts = time.time()
    last_ts, cached_data = _SCHWAB_POSITIONS_CACHE
    if not force_refresh and (now_ts - last_ts < 30.0) and cached_data:
        return cached_data

    try:
        client = get_schwab_client()
        resp = client.get_accounts(fields=client.Account.Fields.POSITIONS)
        if resp.status_code != 200:
            raise RuntimeError(f"Schwab API returned HTTP {resp.status_code}: {resp.text}")

        data = resp.json()
        accounts_out = []
        total_positions_count = 0

        for acc in data:
            sec = acc.get("securitiesAccount", {})
            acc_type = sec.get("type", "UNKNOWN")
            acc_num = sec.get("accountNumber", "")
            masked_num = f"***{acc_num[-4:]}" if acc_num else "N/A"
            cur_bal = sec.get("currentBalances", {})

            positions_raw = sec.get("positions", [])
            positions_clean = []
            for p in positions_raw:
                inst = p.get("instrument", {})
                sym = inst.get("symbol")
                qty = p.get("longQuantity", 0) - p.get("shortQuantity", 0)
                avg_price = p.get("averagePrice", 0.0)
                market_val = p.get("marketValue", 0.0)
                day_pnl = p.get("currentDayProfitLoss", 0.0)
                day_pnl_pct = p.get("currentDayProfitLossPercentage", 0.0)

                positions_clean.append({
                    "symbol": sym,
                    "asset_type": inst.get("assetType"),
                    "quantity": qty,
                    "average_price": avg_price,
                    "market_value": market_val,
                    "day_pnl": day_pnl,
                    "day_pnl_pct": day_pnl_pct,
                })

            total_positions_count += len(positions_clean)
            accounts_out.append({
                "account_number": masked_num,
                "type": acc_type,
                "liquidation_value": cur_bal.get("liquidationValue", 0.0),
                "cash_balance": cur_bal.get("cashBalance", 0.0),
                "buying_power": cur_bal.get("buyingPower", 0.0),
                "available_funds": cur_bal.get("availableFunds", 0.0),
                "positions_count": len(positions_clean),
                "positions": positions_clean
            })

        result = {
            "status": "ok",
            "accounts_count": len(accounts_out),
            "total_positions_count": total_positions_count,
            "accounts": accounts_out
        }
        _SCHWAB_POSITIONS_CACHE = (now_ts, result)
        try:
            with open(_POSITIONS_SNAPSHOT, "w", encoding="utf-8") as f:
                json.dump(result, f)
        except OSError:
            pass
        return result
    except Exception as e:
        logger.error(f"Failed to fetch Schwab positions: {e}")
        if cached_data:
            return cached_data
        try:
            with open(_POSITIONS_SNAPSHOT, encoding="utf-8") as f:
                snap = json.load(f)
            logger.warning("Using last saved Schwab positions snapshot")
            return snap
        except (OSError, ValueError):
            pass
        return {
            "status": "error",
            "error": str(e),
            "accounts": []
        }


def _aggregate_schwab_holding(sym: str) -> dict:
    """One holding across all Schwab accounts: shares summed with a weighted cost, per-account split, and option legs
    on the same underlying. Empty dict when nothing is held."""
    data = get_schwab_positions()
    if data.get("status") != "ok":
        return {}
    shares, options = [], []
    for acc in data.get("accounts", []):
        for p in acc.get("positions", []):
            raw = (p.get("symbol") or "").upper().strip()
            qty = p.get("quantity") or 0
            if not raw or qty == 0:
                continue
            if str(p.get("asset_type") or "").upper() == "OPTION":
                if raw.split()[0] == sym:
                    options.append({**p, "account": acc.get("account_number")})
            elif raw == sym:
                shares.append({**p, "account": acc.get("account_number")})
    if not shares and not options:
        return {}
    qty = sum(x["quantity"] for x in shares)
    cost = sum(x["quantity"] * (x.get("average_price") or 0.0) for x in shares)
    return {
        "has_position": True,
        "source": "SCHWAB",
        "ticker": sym,
        "quantity": qty,
        "average_price": round(cost / qty, 4) if qty else 0.0,
        "market_value": sum(x.get("market_value") or 0.0 for x in shares),
        "day_pnl": sum(x.get("day_pnl") or 0.0 for x in shares),
        "day_pnl_pct": 0.0,
        "side": "LONG" if qty >= 0 else "SHORT",
        "account": ", ".join(str(x["account"]) for x in shares) or "N/A",
        "asset_type": "EQUITY" if shares else "OPTION",
        "accounts": [{"account": x["account"], "quantity": x["quantity"], "average_price": x.get("average_price")} for x in shares],
        "options": [{"symbol": o["symbol"], "quantity": o["quantity"], "average_price": o.get("average_price"),
                     "market_value": o.get("market_value"), "account": o["account"]} for o in options],
    }


def get_active_position_for_ticker(ticker: str) -> dict:
    """
    Checks if the user has an active position in `ticker` by checking:
    1. Authenticated Schwab Trader API positions.
    2. Local positions state (`data/positions.json`).
    
    Returns structured position dictionary if found, else {"has_position": False, "ticker": ticker}.
    """
    sym = (ticker or "").strip().upper()
    if not sym:
        return {"has_position": False, "ticker": ""}

    # 1. Check Schwab live positions: every account, shares summed, options on the name listed
    try:
        agg = _aggregate_schwab_holding(sym)
        if agg:
            return agg
    except Exception as e_schwab:
        logger.debug(f"Schwab position check for {sym}: {e_schwab}")

    # 2. Check local positions.json state
    try:
        from src.tracking.position_state import load_state
        state = load_state()
        if sym in state:
            rec = state[sym]
            raw_a = rec.get("raw_alert") or {}
            qty = raw_a.get("shares") or rec.get("shares") or 1
            entry = rec.get("entry_price") or rec.get("alert_price") or 0.0
            side = rec.get("side", "LONG").upper()
            last_px = rec.get("last_price") or entry
            stop = rec.get("stop")
            target = rec.get("target")

            diff = (last_px - entry) if "LONG" in side else (entry - last_px)
            tot_diff = diff * qty
            pct = ((last_px - entry) / entry * 100) if entry > 0 else 0.0

            return {
                "has_position": True,
                "source": "PORTFOLIO",
                "ticker": sym,
                "quantity": qty,
                "average_price": entry,
                "market_value": round(last_px * qty, 2),
                "day_pnl": round(tot_diff, 2),
                "day_pnl_pct": round(pct, 2),
                "side": side,
                "stop": stop,
                "target": target,
                "strategy": rec.get("strategy", "Swing Stalk"),
                "opened_at": rec.get("opened_at"),
                "last_price": last_px
            }
    except Exception as e_local:
        logger.debug(f"Local position check for {sym}: {e_local}")

    return {"has_position": False, "ticker": sym}


def get_all_active_positions() -> list[dict]:
    """
    Returns list of all active positions combined from:
    1. Authenticated Schwab Trader API positions.
    2. Local positions state (data/positions.json).
    """
    seen = set()
    all_pos = []

    # 1. Schwab: one aggregated row per equity symbol across accounts
    try:
        schwab_data = get_schwab_positions()
        if schwab_data.get("status") == "ok":
            syms = {(p.get("symbol") or "").upper().strip() for acc in schwab_data.get("accounts", [])
                    for p in acc.get("positions", []) if str(p.get("asset_type") or "").upper() != "OPTION" and p.get("quantity")}
            for pos_sym in sorted(x for x in syms if x):
                row = _aggregate_schwab_holding(pos_sym)
                if row and pos_sym not in seen:
                    seen.add(pos_sym)
                    all_pos.append(row)
    except Exception as e:
        logger.debug(f"Error getting Schwab all positions: {e}")

    # 2. Local positions.json
    try:
        from src.tracking.position_state import load_state
        state = load_state()
        for sym, rec in state.items():
            sym_u = (sym or "").upper().strip()
            if sym_u and sym_u not in seen:
                seen.add(sym_u)
                raw_a = rec.get("raw_alert") or {}
                qty = raw_a.get("shares") or rec.get("shares") or 1
                entry = rec.get("entry_price") or rec.get("alert_price") or 0.0
                side = rec.get("side", "LONG").upper()
                last_px = rec.get("last_price") or entry
                diff = (last_px - entry) if "LONG" in side or "BUY" in side else (entry - last_px)
                pnl_pct = (diff / entry) * 100 if entry > 0 else 0.0
                all_pos.append({
                    "has_position": True,
                    "source": "PORTFOLIO",
                    "ticker": sym_u,
                    "quantity": qty,
                    "average_price": entry,
                    "last_price": last_px,
                    "market_value": round(last_px * qty, 2),
                    "day_pnl": round(diff * qty, 2),
                    "day_pnl_pct": round(pnl_pct, 2),
                    "stop": rec.get("stop"),
                    "target": rec.get("target"),
                    "side": side,
                    "strategy": rec.get("strategy", "Intraday"),
                    "opened_at": rec.get("opened_at"),
                })
    except Exception as e:
        logger.debug(f"Error getting local all positions: {e}")

    return all_pos


if __name__ == "__main__":
    print("Testing Schwab Client Options Flow & Positions...")
    pos = get_schwab_positions()
    print("Positions status:", pos.get("status"))
    print("Accounts:", pos.get("accounts_count"))
    print("Positions count:", pos.get("total_positions_count"))


# ---------------------------------------------------------------------------
# Position Reconciliation (Fix #8)
# ---------------------------------------------------------------------------

def reconcile_positions() -> dict:
    """Diff Schwab's real position list against local positions.json.

    Returns a dict with:
      - schwab_only: tickers open at broker but NOT locally (human may have closed them)
      - local_only: tickers open locally but NOT at broker (stale local state)
      - mismatches: tickers in both but with differing quantities/prices
      - clean: True if no mismatches found

    Logs at WARNING level on any mismatch so a human sees it immediately.
    Call this periodically (e.g. from the orchestrator tick or a dedicated
    reconciliation interval) to keep local state trustworthy.
    """
    schwab_only = []
    local_only = []
    mismatches = []

    try:
        schwab_pos = get_schwab_positions()
        schwab_tickers = {}
        if schwab_pos.get("status") == "ok":
            for acc in schwab_pos.get("accounts", []):
                for p in acc.get("positions", []):
                    sym = (p.get("symbol") or "").upper().strip()
                    qty = p.get("quantity", 0)
                    if sym and qty != 0:
                        cur = schwab_tickers.get(sym)
                        if cur:
                            tot = cur["quantity"] + qty
                            cur["average_price"] = (
                                (cur["average_price"] * cur["quantity"] + p.get("average_price", 0.0) * qty) / tot if tot else cur["average_price"]
                            )
                            cur["quantity"], cur["market_value"] = tot, cur["market_value"] + p.get("market_value", 0.0)
                            cur["side"] = "LONG" if tot > 0 else "SHORT"
                            continue
                        schwab_tickers[sym] = {
                            "quantity": qty,
                            "average_price": p.get("average_price", 0.0),
                            "market_value": p.get("market_value", 0.0),
                            "side": "LONG" if qty > 0 else "SHORT",
                        }
    except Exception as e:
        logger.error(f"[reconcile] Failed to fetch Schwab positions: {e}")
        return {"schwab_only": [], "local_only": [], "mismatches": [], "clean": False}

    try:
        from src.tracking.position_state import load_state
        local_state = load_state()
    except Exception as e:
        logger.error(f"[reconcile] Failed to load local positions: {e}")
        return {"schwab_only": [], "local_only": [], "mismatches": [], "clean": False}

    local_tickers = set(local_state.keys())

    # Tickers in Schwab but not locally
    for sym in schwab_tickers:
        if sym not in local_tickers:
            schwab_only.append(sym)

    # Tickers in local but not Schwab
    for sym in local_tickers:
        if sym not in schwab_tickers:
            local_only.append(sym)

    # Tickers in both — check for quantity/price drift
    for sym in schwab_tickers:
        if sym in local_tickers:
            s = schwab_tickers[sym]
            rec = local_state[sym]
            local_qty = float(rec.get("quantity") or rec.get("shares") or 1)
            local_side = rec.get("side", "LONG").upper()
            local_entry = rec.get("entry_price") or rec.get("alert_price") or 0.0
            schwab_qty = s["quantity"]
            schwab_side = s["side"]

            if local_qty != schwab_qty:
                mismatches.append({
                    "ticker": sym,
                    "type": "QUANTITY_MISMATCH",
                    "local_qty": local_qty,
                    "schwab_qty": schwab_qty,
                })
            if local_side != schwab_side:
                mismatches.append({
                    "ticker": sym,
                    "type": "SIDE_MISMATCH",
                    "local_side": local_side,
                    "schwab_side": schwab_side,
                })
            if local_entry > 0 and abs(s["average_price"] - local_entry) > 0.01:
                mismatches.append({
                    "ticker": sym,
                    "type": "ENTRY_PRICE_MISMATCH",
                    "local_entry": local_entry,
                    "schwab_entry": s["average_price"],
                })

    has_issues = bool(schwab_only or local_only or mismatches)

    if has_issues:
        logger.warning(
            f"[RECONCILE] Position drift detected: "
            f"schwab_only={schwab_only}, local_only={local_only}, mismatches={mismatches}"
        )
    else:
        logger.info("[RECONCILE] Local state matches broker — no drift detected.")

    return {
        "schwab_only": schwab_only,
        "local_only": local_only,
        "mismatches": mismatches,
        "clean": not has_issues,
    }


# ---------------------------------------------------------------------------
# Order Placement (Fix #7) — gated behind TRADING_ENABLED (default OFF)
# ---------------------------------------------------------------------------

_TRADING_ENABLED = os.getenv("TRADING_ENABLED", "false").lower() in ("true", "1", "yes")


def _ensure_trading_enabled():
    """Raise if autonomous trading is not explicitly enabled."""
    if not _TRADING_ENABLED:
        raise RuntimeError(
            "TRADING_ENABLED is OFF (default). Set TRADING_ENABLED=true in .env "
            "to allow order placement. This flag must never be on by default."
        )


def _get_account_hash() -> str:
    """Fetch the primary Schwab account hash via the accounts endpoint."""
    client = get_schwab_client()
    resp = client.get_accounts()
    if resp.status_code != 200:
        raise RuntimeError(f"Failed to fetch accounts: HTTP {resp.status_code}")
    accounts = resp.json()
    if not accounts:
        raise RuntimeError("No Schwab accounts found.")
    # Primary account is the first one; account_hash is the id field.
    primary = accounts[0]
    acc_hash = primary.get("accountHash") or primary.get("id") or primary.get("accountId")
    if not acc_hash:
        # Fallback: some responses use securitiesAccount.accountNumber
        sec = primary.get("securitiesAccount", {})
        acc_hash = sec.get("accountNumber")
    if not acc_hash:
        raise RuntimeError("Could not extract account hash from Schwab accounts response.")
    return acc_hash


def place_equity_order(
    symbol: str,
    side: str,
    quantity: int,
    order_type: str = "MARKET",
    price: Optional[float] = None,
    duration: str = "DAY",
) -> dict:
    """Place an equity order (buy/sell).

    Gated behind TRADING_ENABLED (default OFF). Returns the order response
    from Schwab including the order ID. The caller must then poll for fill
    via poll_for_fill().
    """
    _ensure_trading_enabled()
    from schwab.orders.equities import (
        equity_buy_limit,
        equity_buy_market,
        equity_sell_limit,
        equity_sell_market,
        Duration,
    )

    dur = Duration.DAY if duration.upper() == "DAY" else Duration.GOOD_TILL_CANCEL
    if side.upper() == "BUY":
        if order_type.upper() == "LIMIT" and price is not None:
            order_spec = equity_buy_limit(symbol, quantity, price, duration=dur)
        else:
            order_spec = equity_buy_market(symbol, quantity, duration=dur)
    elif side.upper() == "SELL":
        if order_type.upper() == "LIMIT" and price is not None:
            order_spec = equity_sell_limit(symbol, quantity, price, duration=dur)
        else:
            order_spec = equity_sell_market(symbol, quantity, duration=dur)
    else:
        raise ValueError(f"Unknown equity side: {side}")

    account_hash = _get_account_hash()
    client = get_schwab_client()
    resp = client.place_order(account_hash, order_spec)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Order placement failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


def place_options_order(
    symbol: str,
    side: str,
    quantity: int,
    order_type: str = "LIMIT",
    price: Optional[float] = None,
    duration: str = "DAY",
) -> dict:
    """Place an options order (buy/sell to open/close).

    Gated behind TRADING_ENABLED (default OFF). Returns the order response
    from Schwab including the order ID. The caller must then poll for fill
    via poll_for_fill().
    """
    _ensure_trading_enabled()
    from schwab.orders.options import (
        option_buy_to_open_limit,
        option_buy_to_open_market,
        option_sell_to_open_limit,
        option_sell_to_open_market,
        option_buy_to_close_limit,
        option_buy_to_close_market,
        option_sell_to_close_limit,
        option_sell_to_close_market,
        Duration,
    )

    dur = Duration.DAY if duration.upper() == "DAY" else Duration.GOOD_TILL_CANCEL
    is_buy = side.upper() in ("BUY", "BUY_TO_OPEN", "BUY_TO_CLOSE")
    is_open = side.upper() in ("BUY_TO_OPEN", "SELL_TO_OPEN")

    if order_type.upper() != "LIMIT" or price is None:
        if is_buy:
            order_spec = option_buy_to_open_market(symbol, quantity, duration=dur) if is_open else option_buy_to_close_market(symbol, quantity, duration=dur)
        else:
            order_spec = option_sell_to_open_market(symbol, quantity, duration=dur) if is_open else option_sell_to_close_market(symbol, quantity, duration=dur)
    else:
        if is_buy and is_open:
            order_spec = option_buy_to_open_limit(symbol, quantity, price, duration=dur)
        elif is_buy and not is_open:
            order_spec = option_buy_to_close_limit(symbol, quantity, price, duration=dur)
        elif not is_buy and is_open:
            order_spec = option_sell_to_open_limit(symbol, quantity, price, duration=dur)
        else:
            order_spec = option_sell_to_close_limit(symbol, quantity, price, duration=dur)

    account_hash = _get_account_hash()
    client = get_schwab_client()
    resp = client.place_order(account_hash, order_spec)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Options order placement failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


def poll_for_fill(
    order_id: str,
    account_hash: Optional[str] = None,
    max_attempts: int = 30,
    interval_sec: float = 2.0,
) -> dict:
    """Poll Schwab for an order's fill status.

    Returns the order detail once status is FILLED or CANCELLED, or raises
    after max_attempts. Caller should use the order ID returned by
    place_equity_order() / place_options_order().
    """
    import time as _time

    if account_hash is None:
        account_hash = _get_account_hash()
    client = get_schwab_client()

    for attempt in range(max_attempts):
        try:
            resp = client.get_order(order_id, account_hash)
            if resp.status_code == 200:
                order_data = resp.json()
                status = str(order_data.get("status", "")).upper()
                if status in ("FILLED", "ACCEPTED"):
                    return order_data
                if status in ("CANCELLED", "REJECTED", "EXPIRED"):
                    return order_data
            _time.sleep(interval_sec)
        except Exception as e:
            logger.debug(f"[poll_for_fill] attempt {attempt+1}: {e}")
            _time.sleep(interval_sec)

    raise RuntimeError(f"Order {order_id} did not reach terminal status after {max_attempts} attempts.")


def cancel_order(order_id: str, account_hash: Optional[str] = None) -> dict:
    """Cancel a pending order by order_id. Returns the cancellation response."""
    _ensure_trading_enabled()
    if account_hash is None:
        account_hash = _get_account_hash()
    client = get_schwab_client()
    resp = client.cancel_order(order_id, account_hash)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Cancel failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


_SCHWAB_TRADES_CACHE: dict[str, tuple[float, list[dict]]] = {}
_SCHWAB_TRADES_CACHE_TTL = 60.0  # seconds


def get_schwab_trades_history(ticker: str, days: int = 60, force_refresh: bool = False) -> list[dict]:
    """
    Fetch all historical orders, executions, and settled transactions from Schwab
    across all linked accounts for a given ticker symbol (both equity and options).
    Returns normalized trade records with execution timestamps, fill prices, quantities,
    order types, instructions, and account masks.
    """
    global _SCHWAB_TRADES_CACHE
    sym = (ticker or "").upper().strip()
    if not sym:
        return []

    now_ts = time.time()
    if not force_refresh and sym in _SCHWAB_TRADES_CACHE:
        cached_ts, cached_list = _SCHWAB_TRADES_CACHE[sym]
        if now_ts - cached_ts < _SCHWAB_TRADES_CACHE_TTL:
            return cached_list

    trades: list[dict] = []
    seen_order_ids: set[str] = set()

    try:
        client = get_schwab_client()
        if not client:
            return []
    except Exception as e:
        logger.debug(f"Schwab client unavailable for trades history: {e}")
        return []

    from_dt = datetime.now() - timedelta(days=max(1, min(days, 60)))
    to_dt = datetime.now()

    # 1. Pull orders across all linked accounts
    try:
        resp = client.get_orders_for_all_linked_accounts(from_entered_datetime=from_dt, to_entered_datetime=to_dt)
        if resp.status_code == 200:
            for o in resp.json():
                matched_legs = []
                for leg in o.get("orderLegCollection", []):
                    inst = leg.get("instrument", {})
                    s = (inst.get("symbol") or "").upper().strip()
                    u = (inst.get("underlyingSymbol") or "").upper().strip()
                    if s == sym or u == sym or s.startswith(sym + " "):
                        matched_legs.append(leg)
                if not matched_legs:
                    continue

                order_id = str(o.get("orderId", ""))
                if order_id:
                    seen_order_ids.add(order_id)
                st = str(o.get("status", "UNKNOWN")).upper()
                if st != "FILLED":
                    continue  # only filled and completed executions

                qty = o.get("filledQuantity") or 0
                if not qty or float(qty) <= 0:
                    continue

                fill_p = None
                exec_legs = []
                for act in o.get("orderActivityCollection", []):
                    exec_legs.extend(act.get("executionLegs", []))
                if exec_legs:
                    fill_p = exec_legs[0].get("price")
                if fill_p is None:
                    fill_p = o.get("price")
                if fill_p is None or float(fill_p) <= 0:
                    continue

                leg = matched_legs[0]
                inst = leg.get("instrument", {})
                inst_type = inst.get("assetType", "EQUITY")
                desc = inst.get("description") or inst.get("symbol") or sym
                instruction = leg.get("instruction", "TRADE")

                close_time = o.get("closeTime") or o.get("enteredTime") or ""
                date_str = close_time[:10] if close_time else ""
                acc_num = str(o.get("accountNumber", ""))
                acc_mask = f"...{acc_num[-4:]}" if len(acc_num) >= 4 else acc_num

                notional = round(float(qty) * float(fill_p), 2) if (qty and fill_p) else None
                if inst_type == "OPTION" and notional:
                    notional = round(notional * 100, 2)

                trades.append({
                    "id": f"schwab_ord_{order_id}",
                    "name": f"Schwab {inst_type} {instruction}: {desc}",
                    "source": "Schwab Broker",
                    "side": "LONG" if "BUY" in instruction else "SHORT",
                    "status": st,
                    "order_type": o.get("orderType", "LIMIT"),
                    "instruction": instruction,
                    "asset_type": inst_type,
                    "symbol": inst.get("symbol"),
                    "fill_date": close_time[:19].replace("T", " ") if close_time else date_str,
                    "date": date_str,
                    "fill_price": fill_p,
                    "quantity": qty,
                    "pnl_dollars": notional,
                    "account": acc_mask,
                    "notes": f"Order #{order_id} · {o.get('orderType', 'LIMIT')} · Account {acc_mask}",
                })
    except Exception as e_ord:
        logger.debug(f"Schwab orders fetch failed for {sym}: {e_ord}")

    # 2. Pull settled transactions across all linked accounts
    try:
        acc_resp = client.get_account_numbers()
        if acc_resp.status_code == 200:
            for a in acc_resp.json():
                h = a.get("hashValue")
                mask = str(a.get("accountNumber", ""))
                mask_fmt = f"...{mask[-4:]}" if len(mask) >= 4 else mask
                tx_resp = client.get_transactions(h, start_date=from_dt)
                if tx_resp.status_code == 200:
                    for t in tx_resp.json():
                        tx_type = str(t.get("type", "")).upper()
                        if tx_type != "TRADE":
                            continue  # only real settled trades, skip RECEIVE_AND_DELIVER, journals, transfers

                        t_order_id = str(t.get("orderId", ""))
                        if t_order_id and t_order_id in seen_order_ids:
                            continue  # already covered by orders

                        for it in t.get("transferItems", []):
                            inst = it.get("instrument", {})
                            s = (inst.get("symbol") or "").upper().strip()
                            u = (inst.get("underlyingSymbol") or "").upper().strip()
                            root_sym = ""
                            for deliv in inst.get("optionDeliverables", []):
                                if deliv.get("rootSymbol"):
                                    root_sym = deliv.get("rootSymbol").upper().strip()

                            if s == sym or u == sym or root_sym == sym or s.startswith(sym + " "):
                                p = it.get("price")
                                if p is None or float(p) <= 0:
                                    continue
                                qty = it.get("amount", 0)
                                if not qty or float(qty) == 0:
                                    continue

                                act_id = t.get("activityId")
                                desc = inst.get("description") or inst.get("symbol") or sym
                                inst_type = inst.get("assetType", "EQUITY")
                                cost = it.get("cost")
                                t_time = t.get("time") or t.get("tradeDate") or ""
                                date_str = t_time[:10] if t_time else ""

                                trades.append({
                                    "id": f"schwab_tx_{act_id}",
                                    "name": f"Schwab {inst_type} {tx_type}: {desc}",
                                    "source": "Schwab Broker",
                                    "side": "LONG" if float(qty) > 0 else "SHORT",
                                    "status": "FILLED",
                                    "order_type": "SETTLED",
                                    "instruction": it.get("positionEffect") or tx_type,
                                    "asset_type": inst_type,
                                    "symbol": inst.get("symbol"),
                                    "fill_date": t_time[:19].replace("T", " ") if t_time else date_str,
                                    "date": date_str,
                                    "fill_price": p,
                                    "quantity": abs(float(qty)),
                                    "pnl_dollars": cost,
                                    "account": mask_fmt,
                                    "notes": f"Activity #{act_id} · {tx_type} · Account {mask_fmt}",
                                })
    except Exception as e_tx:
        logger.debug(f"Schwab transactions fetch failed for {sym}: {e_tx}")

    # Sort descending by date/time
    trades.sort(key=lambda x: str(x.get("fill_date") or x.get("date") or ""), reverse=True)

    _SCHWAB_TRADES_CACHE[sym] = (now_ts, trades)
    return trades


