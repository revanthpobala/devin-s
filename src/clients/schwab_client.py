import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Optional, Dict, List, Any

import httpx
try:
    import schwab
except ImportError:
    schwab = None  # type: ignore[assignment]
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
    if schwab is None:
        raise RuntimeError("schwab package is not installed")
        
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

# Schwab Trader API addresses cash indexes with a $ prefix (post-TDA format, no .X suffix).
SCHWAB_INDEX_SYMBOLS = {
    "SPX": "$SPX",
    "NDX": "$NDX",
    "VIX": "$VIX",
    "RUT": "$RUT",
    "DJI": "$DJI",
    "COMP": "$COMPX",
    "TNX": "$TNX",
}
_SCHWAB_INDEX_REV = {v: k for k, v in SCHWAB_INDEX_SYMBOLS.items()}


def to_schwab_symbol(symbol: str) -> str:
    s = str(symbol or "").upper().strip()
    if not s:
        return ""
    if s.startswith("^"):
        s = s[1:]
    if s.startswith("$"):
        return s[:-2] if s.endswith(".X") else s
    s = s.replace(".", "/")
    return SCHWAB_INDEX_SYMBOLS.get(s, s)


def _canonical_quote_key(symbol: str) -> str:
    s = str(symbol or "").upper().strip()
    if s.startswith("^"):
        s = s[1:]
    if s.startswith("$"):
        s = s[:-2] if s.endswith(".X") else s
        return _SCHWAB_INDEX_REV.get(s, s.lstrip("$"))
    return s.replace(".", "/")


def _cached_quotes_any_age(symbols) -> dict[str, dict]:
    """Last known quote per symbol regardless of TTL, flagged stale -- a link blip must not zero the desk."""
    out: dict[str, dict] = {}
    for x in symbols:
        s = _canonical_quote_key(x)
        hit = _QUOTE_CACHE.get(s)
        if hit and hit[1]:
            out[s] = {**hit[1], "stale": True, "stale_age_sec": round(time.time() - hit[0], 1)}
    return out


def get_realtime_quotes_batch(symbols: list[str]) -> dict[str, dict]:
    """
    Fetch live real-time equity/ETF/index quotes from Schwab API for multiple symbols in a single batch request.
    Cash indices (SPX, NDX, VIX, RUT, DJI, COMP, TNX) are mapped to $SPX etc. and returned under canonical keys.
    """
    global _SCHWAB_AUTH_COOLDOWN_UNTIL, _SCHWAB_429_COOLDOWN_UNTIL
    if not symbols:
        return {}

    now_ts = time.time()
    if now_ts < _SCHWAB_429_COOLDOWN_UNTIL:
        # Rate limit cooldown active: serve the last known quote (stale-flagged) instead of nothing
        return _cached_quotes_any_age(symbols)

    results = {}
    to_fetch = []
    req_to_canon: Dict[str, str] = {}

    for s in symbols:
        canon = _canonical_quote_key(s)
        if not canon:
            continue
        cached = _QUOTE_CACHE.get(canon)
        if cached and (now_ts - cached[0] < _QUOTE_CACHE_TTL):
            results[canon] = cached[1]
        else:
            schwab_s = to_schwab_symbol(canon)
            if schwab_s not in req_to_canon:
                req_to_canon[schwab_s] = canon
                to_fetch.append(schwab_s)

    if not to_fetch:
        return results

    from src.clients import net_health

    if not net_health.link_up():
        logger.debug("Schwab batch quotes skipped: outbound link down; serving last known quotes")
        return {**results, **_cached_quotes_any_age(to_fetch)}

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
                    # price_source records which field supplied the price: prev_close is never a live print.
                    trade_ts = q.get("tradeTime")
                    if q.get("mark"):
                        price_source, last_px = "mark", q["mark"]
                    elif q.get("lastPrice"):
                        price_source, last_px = "last", q["lastPrice"]
                    elif reg.get("regularMarketLastPrice"):
                        price_source, last_px = "regular_last", reg["regularMarketLastPrice"]
                        trade_ts = reg.get("regularMarketTradeTime") or trade_ts
                    elif ext.get("lastPrice") and ext.get("tradeTime"):
                        price_source, last_px = "ext_last", ext["lastPrice"]
                        trade_ts = ext.get("tradeTime") or trade_ts
                    elif q.get("closePrice"):
                        price_source, last_px = "prev_close", q["closePrice"]
                    else:
                        price_source, last_px = "ext_last", ext.get("lastPrice")
                    if last_px is not None and float(last_px) > 0:
                        book = ext if price_source == "ext_last" else q
                        is_extended = bool(q.get("postMarketChange") or q.get("postMarketPercentChange") or price_source == "ext_last")
                        f_raw = sym_val.get("fundamental") or {}
                        is_etf_sym = (
                            str(sym_val.get("assetSubType") or "").upper() in ("ETF", "ETN", "CEF")
                            or sym_key in {"SPY", "QQQ", "IWM", "DIA", "SMH", "SOXX", "VOO", "VTI", "TLT", "GLD", "XLF", "XLK", "XLE", "XLV", "ARKK"}
                        )
                        # Schwab reports trust mark-to-market gains as GAAP EPS/PE on ETFs (e.g. QQQ P/E 5.43, EPS $112); strip company-only fields on ETFs
                        fund_fields = (
                            (("div_yield", "divYield"), ("shares_outstanding", "sharesOutstanding"))
                            if is_etf_sym else (
                                ("pe_ratio", "peRatio"), ("eps_ttm", "eps"), ("market_cap", "marketCap"),
                                ("div_yield", "divYield"), ("last_earnings", "lastEarningsDate"),
                                ("shares_outstanding", "sharesOutstanding"),
                            )
                        )
                        fund = {k: f_raw.get(src) for k, src in fund_fields if f_raw.get(src) is not None}
                        q_dict = {
                            "symbol": sym_key,
                            "last_price": float(last_px),
                            "bid": float(book.get("bidPrice") or 0.0),
                            "ask": float(book.get("askPrice") or 0.0),
                            "net_change": float(q.get("netChange") or q.get("markChange") or 0.0),
                            "net_percent_change": float(q.get("netPercentChange") or q.get("markPercentChange") or 0.0),
                            "high": float(q.get("highPrice") or 0.0),
                            "low": float(q.get("lowPrice") or 0.0),
                            "open": float(q.get("openPrice") or 0.0),
                            "close": float(q.get("closePrice") or 0.0),
                            "volume": int(q.get("totalVolume") or 0),
                            "quote_time": q.get("quoteTime"),
                            "trade_time": trade_ts,
                            "bid_size": book.get("bidSize"),
                            "ask_size": book.get("askSize"),
                            "price_source": price_source,
                            "is_extended_hours": is_extended,
                            "post_market_change": float(q.get("postMarketChange") or 0.0),
                            "post_market_percent_change": float(q.get("postMarketPercentChange") or 0.0),
                            "source": "SCHWAB",
                            "fundamental": fund,
                        }
                        out_key = req_to_canon.get(sym_key) or _canonical_quote_key(sym_key)
                        q_dict["symbol"] = out_key
                        _QUOTE_CACHE[out_key] = (now_ts, q_dict)
                        results[out_key] = q_dict
            elif resp is not None:
                logger.warning(f"Schwab batch quotes HTTP {resp.status_code} for {chunk}: {resp.text[:150]}")
    except Exception as e:
        logger.warning(f"Schwab batch quotes error for {to_fetch}: {e!r}")

    return results


def get_realtime_quote(symbol: str) -> Optional[dict]:
    """
    Fetch live real-time equity/ETF/index quote from Schwab API for a single symbol.
    Returns dict with last_price, bid, ask, net_change, net_percent_change,
    high, low, open, close, volume, or None on failure.
    """
    canon = _canonical_quote_key(symbol)
    if not canon:
        return None
    res = get_realtime_quotes_batch([canon])
    return res.get(canon)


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


def get_intraday_candles(
    symbol: str,
    frequency: int = 5,
    lookback_bars: int = 30,
    lookback_days: int = 2,
    need_extended_hours_data: Optional[bool] = None,
    allow_yf_fallback: bool = True,
    timeout: float = 6.0,
) -> list[dict]:
    """
    Fetch recent fine-grained intraday candles from Schwab API (frequency=1 for 1m, frequency=5 for 5m).
    Returns list of candle dicts: [{"open": float, "high": float, "low": float, "close": float, "volume": int, "datetime": int}, ...]
    Falls back to yfinance if Schwab API call encounters issues (unless allow_yf_fallback=False).
    """
    canon = _canonical_quote_key(symbol)
    if not canon:
        return []
    schwab_sym = to_schwab_symbol(canon)

    try:
        import concurrent.futures
        client = get_schwab_client()
        start_dt = datetime.now() - timedelta(days=max(2, int(lookback_days or 2)))
        kwargs = {} if need_extended_hours_data is None else {"need_extended_hours_data": need_extended_hours_data}
        def _fetch_schwab():
            if frequency == 1:
                return client.get_price_history_every_minute(schwab_sym, start_datetime=start_dt, **kwargs)
            return client.get_price_history_every_five_minutes(schwab_sym, start_datetime=start_dt, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            resp = ex.submit(_fetch_schwab).result(timeout=timeout)

        if resp.status_code == 200:
            data = resp.json()
            candles = data.get("candles") or []
            if candles:
                return candles[-lookback_bars:]
    except Exception as e_schwab:
        logger.debug(f"Schwab get_intraday_candles error for {schwab_sym}: {e_schwab}")

    if not allow_yf_fallback:
        return []

    # Fallback to yfinance with 5s timeout
    try:
        import concurrent.futures
        import yfinance as yf
        yf_sym = f"^{canon}" if canon in SCHWAB_INDEX_SYMBOLS else canon.replace("/", "-")
        interval = "1m" if frequency == 1 else "5m"
        def _fetch_yf():
            days = max(2, min(int(lookback_days or 2), 59))
            return yf.download(yf_sym, period=f"{days}d", interval=interval, progress=False)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            f = ex.submit(_fetch_yf)
            df = f.result(timeout=5.0)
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
        logger.debug(f"yfinance fallback candles failed for {canon}: {e_yf}")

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



def get_unusual_options_flow(
    ticker: str,
    contract_type: str = "ALL",
    min_dte: Optional[int] = None,
    max_dte: Optional[int] = None,
    moneyness: str = "ALL",
    strike_low: Optional[float] = None,
    strike_high: Optional[float] = None,
    aggressor_side: str = "ALL",
    order_filter: str = "ALL",
    min_vol_oi: Optional[float] = None,
    min_premium_usd: Optional[float] = None,
    sort_by: str = "premium",
    top_n: int = 25,
    include_breakdown: bool = True,
    query_intent: str = "",
) -> str:
    """
    Targeted Schwab options-flow & positioning query engine.
    Supports DTE windowing (0DTE up to 400d LEAPS), CALL/PUT filtering, OTM/ATM/ITM or strike-band slicing,
    ASK_BUY vs BID_SELL aggressor filtering, Vol/OI fresh-opening sorting, and per-expiration IV skew + OI walls.
    """
    sym = ticker.upper().strip()
    req_days = int(max_dte) if (max_dte is not None and int(max_dte) > 90) else None
    data = get_unusual_options_flow_data(sym, days_out_override=req_days)
    if data.get("status") == "error":
        return f"Error: {data.get('error')}"

    all_anomalies = data.get("anomalies", [])
    exp_rows = data.get("expiry_breakdown", []) or []
    if not all_anomalies and not exp_rows:
        return f"No unusual options flow detected for {sym} in the next {data.get('days_out', 90)} days."

    spot = float(data.get("underlying_price") or 0.0)
    ctype_u = str(contract_type or "ALL").upper().strip()
    money_u = str(moneyness or "ALL").upper().strip()
    agg_u = str(aggressor_side or "ALL").upper().strip()
    ord_u = str(order_filter or "ALL").upper().strip()
    sort_l = str(sort_by or "premium").lower().strip()
    cap_n = max(5, min(int(top_n or 25), 60))

    filtered = []
    for a in all_anomalies:
        dte_a = int(a.get("dte", 0))
        if min_dte is not None and dte_a < int(min_dte):
            continue
        if max_dte is not None and dte_a > int(max_dte):
            continue
        cp_u = str(a.get("type") or a.get("c_p") or "").upper()
        if ctype_u in ("CALL", "CALLS") and not cp_u.startswith("C"):
            continue
        if ctype_u in ("PUT", "PUTS") and not cp_u.startswith("P"):
            continue
        st_v = float(a.get("strike", 0.0))
        if strike_low is not None and st_v < float(strike_low):
            continue
        if strike_high is not None and st_v > float(strike_high):
            continue
        if spot > 0 and money_u in ("OTM", "ITM", "ATM"):
            itm_flag = bool(a.get("in_the_money"))
            atm_band = abs(st_v - spot) / spot <= 0.02
            if money_u == "ATM" and not atm_band:
                continue
            if money_u == "OTM" and itm_flag:
                continue
            if money_u == "ITM" and not itm_flag:
                continue
        bs_u = str(a.get("b_s") or "").upper()
        if agg_u in ("ASK_BUY", "BUY", "ASK") and bs_u != "BUY":
            continue
        if agg_u in ("BID_SELL", "SELL", "BID") and bs_u != "SELL":
            continue
        ot_u = str(a.get("order_type") or "").upper()
        if ord_u == "UNUSUAL_ONLY" and ot_u not in ("WHALE", "SWEEP"):
            continue
        if ord_u == "WHALES_ONLY" and ot_u != "WHALE" and float(a.get("premium") or 0) < 250_000:
            continue
        if min_vol_oi is not None and float(a.get("vol_to_oi") or 0.0) < float(min_vol_oi):
            continue
        if min_premium_usd is not None and float(a.get("premium") or 0.0) < float(min_premium_usd):
            continue
        filtered.append(a)

    if sort_l in ("vol_to_oi", "vol_oi", "unusual"):
        filtered.sort(key=lambda x: (float(x.get("vol_to_oi") or 0), int(x.get("premium") or 0)), reverse=True)
    elif sort_l == "volume":
        filtered.sort(key=lambda x: (int(x.get("volume") or 0), int(x.get("premium") or 0)), reverse=True)
    elif sort_l == "dte":
        filtered.sort(key=lambda x: (int(x.get("dte") or 0), -int(x.get("premium") or 0)))
    else:
        filtered.sort(key=lambda x: (int(x.get("premium") or 0), int(x.get("timestamp_epoch") or 0)), reverse=True)

    c_vol = int(data.get("total_call_volume") or 0)
    p_vol = int(data.get("total_put_volume") or 0)
    c_prem = float(data.get("total_call_premium") or 0.0)
    p_prem = float(data.get("total_put_premium") or 0.0)
    tot_prem = c_prem + p_prem
    c_pct = round((c_prem / tot_prem) * 100) if tot_prem > 0 else 50
    p_pct = 100 - c_pct
    p_to_c = float(data.get("put_to_call") or 1.0)
    bias_label = data.get("sentiment_label") or "Balanced Flow"
    bull_dir = float(data.get("bullish_premium") or 0.0)
    bear_dir = float(data.get("bearish_premium") or 0.0)

    active_filters = []
    if ctype_u != "ALL":
        active_filters.append(f"type={ctype_u}")
    if min_dte is not None or max_dte is not None:
        active_filters.append(f"DTE={min_dte if min_dte is not None else 0}..{max_dte if max_dte is not None else data.get('days_out', 90)}")
    if money_u != "ALL":
        active_filters.append(f"moneyness={money_u}")
    if strike_low is not None or strike_high is not None:
        active_filters.append(f"strikes=${strike_low or 0}..${strike_high or 'max'}")
    if agg_u != "ALL":
        active_filters.append(f"aggressor={agg_u}")
    if ord_u != "ALL":
        active_filters.append(f"class={ord_u}")
    if min_vol_oi is not None:
        active_filters.append(f"vol/OI>={min_vol_oi}x")
    if min_premium_usd is not None:
        active_filters.append(f"prem>=${int(min_premium_usd):,}")
    if sort_l != "premium":
        active_filters.append(f"sort={sort_l}")

    output = [
        f"### 🔥 SCHWAB INSTITUTIONAL OPTIONS FLOW & POSITIONING: ${sym} (Spot: ${spot:.2f})" if spot > 0 else f"### 🔥 SCHWAB INSTITUTIONAL OPTIONS FLOW & POSITIONING: ${sym}",
    ]
    if query_intent and str(query_intent).strip():
        output.append(f"• **Analyst Query Intent:** {str(query_intent).strip()}")
    if active_filters:
        output.append(f"• **Applied Query Filters:** `{', '.join(active_filters)}` ({len(filtered)} matching institutional prints out of {len(all_anomalies)} total)")
    output.extend([
        f"• **Chain-Wide Sentiment ({data.get('days_out', 90)}d):** {bias_label}",
        f"• **Put / Call Volume Ratio:** **{p_to_c:.2f}** ({c_vol:,} Calls vs {p_vol:,} Puts)",
        f"• **Session Dollar Premium:** **${tot_prem/1e6:.2f}M Total** (Calls: {c_pct}% [${c_prem/1e6:.2f}M] · Puts: {p_pct}% [${p_prem/1e6:.2f}M])",
        f"• **Aggressive Directional Flow (Ask-Buy vs Bid-Sell):** Bullish **${bull_dir/1e6:.2f}M** vs Bearish **${bear_dir/1e6:.2f}M** (Net: **{(bull_dir - bear_dir)/1e6:+.2f}M**)",
    ])

    # Per-Expiration Term Structure, Skew & OI Walls (filtered to requested DTE window)
    if include_breakdown and exp_rows:
        f_exps = [
            e for e in exp_rows
            if (min_dte is None or e["dte"] >= int(min_dte)) and (max_dte is None or e["dte"] <= int(max_dte))
        ]
        if f_exps:
            output.append("\n#### 📅 Per-Expiration Positioning, IV Term Structure & OI Walls:")
            output.append("| Expiry (DTE) | Call Prem | Put Prem | Net Dir Flow | ATM IV | 25d Put-Call Skew | Call OI Wall | Put OI Wall |")
            output.append("|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|")
            for e in f_exps[:10]:
                cp_s = f"${e['call_prem']/1e6:.2f}M" if e["call_prem"] >= 1e6 else f"${e['call_prem']/1e3:.0f}k"
                pp_s = f"${e['put_prem']/1e6:.2f}M" if e["put_prem"] >= 1e6 else f"${e['put_prem']/1e3:.0f}k"
                nd = e["net_dir_prem"]
                nd_s = f"{'+' if nd >= 0 else '-'}${abs(nd)/1e6:.2f}M" if abs(nd) >= 1e6 else f"{'+' if nd >= 0 else '-'}${abs(nd)/1e3:.0f}k"
                iv_s = f"{e['atm_iv']:.1f}%" if e["atm_iv"] is not None else "--"
                sk_s = f"{e['skew_25d']:+.1f}%" if e["skew_25d"] is not None else "--"
                cw_s = f"${e['call_wall_strike']:.1f} ({e['call_wall_oi']:,})" if e["call_wall_strike"] else "--"
                pw_s = f"${e['put_wall_strike']:.1f} ({e['put_wall_oi']:,})" if e["put_wall_strike"] else "--"
                output.append(f"| {e['expiry']} ({e['dte']}d) | {cp_s} | {pp_s} | **{nd_s}** | {iv_s} | {sk_s} | {cw_s} | {pw_s} |")

    # Strike-level institutional clusters inside filtered slice
    if filtered:
        call_ask_by_strike: Dict[float, int] = {}
        put_ask_by_strike: Dict[float, int] = {}
        for a in filtered:
            st_k = float(a.get("strike", 0.0))
            pr_k = int(a.get("premium") or 0)
            if a.get("c_p") == "Call" and a.get("b_s") == "BUY":
                call_ask_by_strike[st_k] = call_ask_by_strike.get(st_k, 0) + pr_k
            elif a.get("c_p") == "Put" and a.get("b_s") == "BUY":
                put_ask_by_strike[st_k] = put_ask_by_strike.get(st_k, 0) + pr_k
        top_c_strikes = sorted(call_ask_by_strike.items(), key=lambda kv: kv[1], reverse=True)[:4]
        top_p_strikes = sorted(put_ask_by_strike.items(), key=lambda kv: kv[1], reverse=True)[:4]
        if top_c_strikes or top_p_strikes:
            c_txt = ", ".join(f"${k:g} (${v/1e3:.0f}k)" for k, v in top_c_strikes) or "none"
            p_txt = ", ".join(f"${k:g} (${v/1e3:.0f}k)" for k, v in top_p_strikes) or "none"
            output.append(f"\n• **Aggressive Ask-Lift Strike Magnets:** Call Buying: {c_txt} | Put Buying: {p_txt}")

    # 4-Pillar AI Flow Intelligence
    try:
        from src.data.etf_flow_engine import generate_options_flow_ai_summary
        ai_digest = generate_options_flow_ai_summary(sym, data)
        bullets = ai_digest.get("bullets", [])
        if bullets:
            output.append("\n#### 🧠 Flow Intelligence (deterministic, descriptive):")
            for b in bullets:
                output.append(f"- **{b.get('title', 'Insight')}:** {b.get('text', '')}")

        # 0DTE Tactical Decision Setup (gems/revanth-0dte) — measured only, otherwise context
        zero_dte = ai_digest.get("zero_dte_setup")
        if zero_dte and zero_dte.get("verdict_label"):
            measured = zero_dte.get("measured") is True
            if measured:
                output.append(f"\n#### ⚡ 0DTE TACTICAL ACTION PLAY (gems/revanth-0dte.md):")
                output.append(f"**{sym} — {zero_dte.get('verdict_label')}** | Conviction: **{zero_dte.get('conviction', 7)}/10** | Expiry: **{zero_dte.get('expiry', '0DTE')}**")
                output.append(f"• **THE PLAY:** `{zero_dte.get('play', '')}`")
                output.append(f"• **ENTRY:** `{zero_dte.get('entry', '--')}`  |  **STOP:** `{zero_dte.get('stop', '--')}`  |  **TARGET 1:** `{zero_dte.get('target1', '--')}`")
                output.append(f"• **TIME-BOX:** {zero_dte.get('time_box', 'Flat before 3:45 PM ET EOD')}")
                output.append(f"• **WHY (Card & Tape):** {zero_dte.get('why', '')}")
                output.append(f"• **KILL IT IF:** {zero_dte.get('kill_it_if', '')}")
            else:
                output.append(f"\n#### ⚡ 0DTE FLOW CONTEXT — UNMEASURED, NOT A TRADE (gems/revanth-0dte.md):")
                output.append(f"**{sym} — {zero_dte.get('verdict_label')}** | Expiry: **{zero_dte.get('expiry', '0DTE')}**")
                output.append(f"• **REFERENCE CONTRACT:** `{zero_dte.get('play', '')}`")
                output.append(f"• **REFERENCE SPOT:** `{zero_dte.get('entry', '--')}`  |  **INVALIDATION REF:** `{zero_dte.get('stop', '--')}`  |  **GAMMA WALL REF:** `{zero_dte.get('target1', '--')}`")
                output.append(f"• **TIME-BOX:** {zero_dte.get('time_box', 'Flat before 3:45 PM ET EOD')}")
                output.append(f"• **WHY (descriptive):** {zero_dte.get('why', '')}")
                output.append(f"• **INVALIDATION IF:** {zero_dte.get('kill_it_if', '')}")
                output.append("• **NOT A TRADE:** flow bias and GEX walls are context-only; never use them to take, size or veto a trade.")
    except Exception as e_ai:
        logger.debug(f"AI summary generation failed in tool output: {e_ai}")

    # Whale Tape Table
    hdr_scope = "Filtered Prints" if active_filters else f"Largest Session-Notional Contracts (next {data.get('days_out', 90)} days)"
    output.append(f"\n#### 🐋 {hdr_scope}:")
    if not filtered:
        output.append("_No prints matched your exact filter combination — widen `min_dte`/`max_dte`, lower `min_vol_oi`/`min_premium_usd`, or set `aggressor_side='ALL'`._")
    else:
        output.append("| Time | Type | Strike | Expiry (DTE) | Side | Price | Flow | Class | Delta | IV | Volume | OI | Vol/OI | Session Prem |")
        output.append("|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|")
        for a in filtered[:cap_n]:
            t_type = a.get("c_p") or a.get("type", "CALL")
            strike = f"${float(a.get('strike', 0)):.1f}"
            exp = f"{a.get('expiry', '')} ({a.get('dte', 0)}d)"
            side = a.get("side", "Mid")
            px = f"${float(a.get('price', 0)):.2f}"
            bs = a.get("b_s", "BUY")
            otype = "≥$1M" if a.get("order_type") == "Whale" else a.get("order_type", "Sweep")
            dlt = f"{float(a.get('delta', 0)):+.2f}"
            iv_p = f"{float(a.get('iv', 0)):.0f}%" if float(a.get("iv") or 0) > 0 else "--"
            vol = f"{int(a.get('volume', 0)):,}"
            oi = f"{int(a.get('open_interest', 0)):,}"
            v_oi = f"{a.get('vol_to_oi', 1)}x"
            prem = a.get("premium", 0)
            prem_str = f"${prem/1e6:.2f}M" if prem >= 1e6 else f"${prem/1000:.0f}k"
            output.append(f"| {a.get('time', '--')} | {t_type} | {strike} | {exp} | {side} | {px} | **{bs}** | {otype} | {dlt} | {iv_p} | {vol} | {oi} | {v_oi} | **{prem_str}** |")
        output.append("\n_Side is the last print's location vs the current quote, not the direction of the session's volume; volume and premium are cumulative session totals. Class `≥$1M` means cumulative session notional, not a single block._")

    output.append(f"\n[⚡ Open Dedicated Options Flow Page in New Tab](/options-flow/{sym})")
    return "\n".join(output)


_OPTIONS_FLOW_CACHE = {}
_CACHE_TTL = 60  # seconds


# Shared raw option-chain cache: GEX and session-flow both need the same Schwab /chains
# payload, so coalesce into one non-blocking bounded call per (sym, shape) per TTL.
_CHAIN_RAW_CACHE: Dict[str, tuple] = {}
_CHAIN_RAW_LOCKS: Dict[str, threading.Lock] = {}
_CHAIN_RAW_LOCKS_GUARD = threading.Lock()
_CHAIN_FETCH_SEQ = 0
_CHAIN_RAW_TTL_RTH = 60.0
_CHAIN_RAW_TTL_CLOSED = 900.0  # chains are static outside RTH; don't spam re-downloads

CHAIN_INDEX_SYMBOLS = SCHWAB_INDEX_SYMBOLS


def _market_hours_now() -> bool:
    try:
        from src.utils.market_calendar import ET, is_trading_day, session_close_hm

        n = datetime.now(ET)
        if not is_trading_day(n.date()):
            return False
        ch, cm = session_close_hm(n.date())
        t = n.hour * 60 + n.minute
        return (9 * 60 + 15) <= t <= (ch * 60 + cm + 30)
    except Exception:
        return True


def fetch_schwab_option_chain_raw(sym: str, strike_count: int = 100, days_out: int = 45,
                                  force_refresh: bool = False) -> dict:
    """One bounded Schwab /chains call shared by GEX + session-flow so they stop
    downloading the same chain twice per cycle. Raises RuntimeError on transport/HTTP
    failure; callers check data['status']. Concurrent callers (including force_refresh)
    for the same key coalesce onto a single in-flight request."""
    global _CHAIN_FETCH_SEQ
    schwab_sym = to_schwab_symbol(sym)
    key = f"{schwab_sym}:{strike_count}:{days_out}"
    ttl = _CHAIN_RAW_TTL_RTH if _market_hours_now() else _CHAIN_RAW_TTL_CLOSED
    hit = _CHAIN_RAW_CACHE.get(key)
    if not force_refresh and hit and time.time() - hit[0] < ttl:
        return hit[1]
    client = get_schwab_client()
    with _CHAIN_RAW_LOCKS_GUARD:
        lock = _CHAIN_RAW_LOCKS.setdefault(key, threading.Lock())
        seq_at_entry = _CHAIN_FETCH_SEQ
    with lock:
        hit = _CHAIN_RAW_CACHE.get(key)
        if hit and (
            (not force_refresh and time.time() - hit[0] < ttl)
            or (hit[2] > seq_at_entry and hit[3] is client)
        ):
            return hit[1]
        to_date = (datetime.now() + timedelta(days=days_out)).date()
        import concurrent.futures
        last_err = "no attempt"
        is_heavy_index = schwab_sym in ("$SPX", "$NDX")
        call_timeout = 10.0 if is_heavy_index else 6.0
        ladder = (strike_count, 50, 30) if is_heavy_index else ((strike_count, 50) if strike_count > 50 else (strike_count,))
        for s in dict.fromkeys(ladder):
            # ponytail: explicit shutdown(wait=False) — `with ThreadPoolExecutor` calls
            # shutdown(wait=True) on exit, blocking 60s+ on a hung socket despite timeout.
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                r = pool.submit(
                    client.get_option_chain,
                    schwab_sym,
                    contract_type=client.Options.ContractType.ALL,
                    strike_count=s,
                    to_date=to_date,
                ).result(timeout=call_timeout)
            except concurrent.futures.TimeoutError:
                last_err = f"TimeoutError(strike_count={s})"
                continue  # oversized ETF/index chain payload timed out: step down strike_count
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}".rstrip(": ")
                break
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("status") == "SUCCESS":
                    with _CHAIN_RAW_LOCKS_GUARD:
                        _CHAIN_FETCH_SEQ += 1
                        seq_done = _CHAIN_FETCH_SEQ
                    _CHAIN_RAW_CACHE[key] = (time.time(), data, seq_done, client)
                return data
            body_preview = (r.text or "")[:200]
            last_err = f"HTTP {r.status_code} {body_preview}"
            # Only step down strike_count on oversized-body / server errors; stop on auth/not-found.
            if r.status_code < 500 and "buffer" not in body_preview.lower() and "overflow" not in body_preview.lower():
                break
    raise RuntimeError(f"Schwab option chain fetch failed for {schwab_sym}: {last_err}")


def get_unusual_options_flow_data(
    ticker: str,
    force_refresh: bool = False,
    days_out_override: Optional[int] = None,
    strike_count_override: Optional[int] = None,
) -> dict:
    """
    Fetches the option chain from Schwab API (default 90d, expandable up to 400d for LEAPS/macro flow)
    and returns structured institutional sweep metrics, per-expiration OI walls & IV skew, and anomaly tape.
    """
    sym = ticker.upper().strip()
    schwab_sym = sym.replace(".", "/")  # Handle share classes like BRK.B -> BRK/B
    now_ts = datetime.now().timestamp()

    is_index_etf = schwab_sym in {"SPY", "QQQ", "IWM", "DIA", "SMH", "SPX", "NDX", "$SPX", "$NDX"}
    default_days = 45 if is_index_etf else 90
    days_out = max(default_days, min(int(days_out_override), 400)) if days_out_override else default_days
    s_count = max(40, min(int(strike_count_override), 120)) if strike_count_override else 80
    cache_id = sym if (days_out == default_days and s_count == 80) else f"{sym}:{days_out}:{s_count}"

    if not force_refresh and cache_id in _OPTIONS_FLOW_CACHE:
        cached_ts, cached_data = _OPTIONS_FLOW_CACHE[cache_id]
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
    
    try:
        data = fetch_schwab_option_chain_raw(schwab_sym, strike_count=s_count,
                                             days_out=days_out, force_refresh=force_refresh)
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
    tape_count = 0
    expiry_stats: Dict[str, Dict[str, Any]] = {}

    import zoneinfo
    et_tz = zoneinfo.ZoneInfo("America/New_York")

    for side, exp_map in [("CALL", data.get("callExpDateMap", {})), ("PUT", data.get("putExpDateMap", {}))]:
        for exp_str, strikes in exp_map.items():
            exp_parts = exp_str.split(":")
            exp_date = exp_parts[0]
            exp_dte_hdr = int(exp_parts[1]) if len(exp_parts) > 1 and exp_parts[1].lstrip("-").isdigit() else 0
            es = expiry_stats.setdefault(exp_date, {
                "expiry": exp_date, "dte": exp_dte_hdr,
                "call_vol": 0, "put_vol": 0, "call_oi": 0, "put_oi": 0,
                "call_prem": 0, "put_prem": 0, "net_dir_prem": 0,
                "top_call_oi": (0, 0.0), "top_put_oi": (0, 0.0),
                "atm_ivs": [], "put25_ivs": [], "call25_ivs": [],
            })
            for strike, contracts in strikes.items():
                strike_f = float(strike)
                for c in contracts:
                    vol = int(c.get("totalVolume", 0))
                    oi = int(c.get("openInterest", 0))
                    iv_val = float(c.get("volatility", 0.0) or 0.0)
                    dlt_val = float(c.get("delta", 0.0) or 0.0)
                    if side == "CALL":
                        es["call_vol"] += max(0, vol)
                        es["call_oi"] += max(0, oi)
                        if oi > es["top_call_oi"][0]:
                            es["top_call_oi"] = (oi, strike_f)
                        if 0 < iv_val < 500 and 0.20 <= dlt_val <= 0.32:
                            es["call25_ivs"].append(iv_val)
                    else:
                        es["put_vol"] += max(0, vol)
                        es["put_oi"] += max(0, oi)
                        if oi > es["top_put_oi"][0]:
                            es["top_put_oi"] = (oi, strike_f)
                        if 0 < iv_val < 500 and -0.32 <= dlt_val <= -0.20:
                            es["put25_ivs"].append(iv_val)
                    if spot_price > 0 and 0 < iv_val < 500 and abs(strike_f - spot_price) / spot_price <= 0.025:
                        es["atm_ivs"].append(iv_val)
                    last_size = int(c.get("lastSize", 0))
                    bid = round(float(c.get("bid", 0.0)), 2)
                    ask = round(float(c.get("ask", 0.0)), 2)
                    last_px = round(float(c.get("last", 0.0)), 2)
                    mid = round((bid + ask) / 2.0, 2) if (bid + ask) > 0 else last_px
                    eff_px = last_px if last_px > 0 else mid

                    # Filter out zero session volume or zero price
                    if vol <= 0 or eff_px <= 0:
                        continue
                    # Every real print is tape, dust included; only the
                    # institutional subset below is surfaced as anomalies.
                    tape_count += 1

                    # True cumulative session notional volume traded on this strike
                    prem = int(vol * eff_px * 100)
                    if side == "CALL":
                        es["call_prem"] += prem
                    else:
                        es["put_prem"] += prem
                    if ask > 0 and eff_px >= ask - 0.01:
                        es["net_dir_prem"] += prem if side == "CALL" else -prem
                    elif bid > 0 and eff_px <= bid + 0.01:
                        es["net_dir_prem"] += -prem if side == "CALL" else prem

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
                        # Inside-spread/mid prints are honestly unlabeled: never
                        # count them as directional BUY/SELL premium.
                        bs = "MID"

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
                        "iv": round(float(c.get("volatility", 0.0) or 0.0), 1),
                        "gamma": round(float(c.get("gamma", 0.0) or 0.0), 4),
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
    # "Sweeps"/"anomalies" in the API mean the unusual prints (Whale, Sweep);
    # Blocks and Splits stay on the tape but are not flagged flow.
    unusual = [a for a in anomalies if a["order_type"] in ("Whale", "Sweep")]
    unusual_calls = [a for a in unusual if a["c_p"] == "Call"]
    unusual_puts = [a for a in unusual if a["c_p"] == "Put"]

    call_vol = sum(a["volume"] for a in calls)
    put_vol = sum(a["volume"] for a in puts)
    call_prem = sum(a["premium"] for a in calls)
    put_prem = sum(a["premium"] for a in puts)

    bullish_prem = sum(a["premium"] for a in anomalies if (a["c_p"] == "Call" and a["b_s"] == "BUY") or (a["c_p"] == "Put" and a["b_s"] == "SELL"))
    bearish_prem = sum(a["premium"] for a in anomalies if (a["c_p"] == "Put" and a["b_s"] == "BUY") or (a["c_p"] == "Call" and a["b_s"] == "SELL"))
    total_prem_dir = bullish_prem + bearish_prem
    sentiment_ratio = round(bullish_prem / total_prem_dir, 3) if total_prem_dir > 0 else 0.50

    put_to_call = round(put_vol / max(call_vol, 1), 3)
    tot_prem = call_prem + put_prem
    call_pct = round((call_prem / tot_prem) * 100) if tot_prem > 0 else 50
    put_pct = 100 - call_pct
    is_bear = ((put_to_call >= 1.20 and put_pct >= 52) or (put_pct >= 58 and put_to_call >= 0.95)) and call_pct < 58
    is_bull = (not is_bear) and (((put_to_call <= 0.82 and call_pct >= 52) or (call_pct >= 58 and put_to_call <= 1.05)) and put_pct < 58)

    if not anomalies:
        # Empty tape: put_to_call would compute as 0.0 and read as maximal
        # bullishness. There is no flow to have a direction.
        sentiment = "NEUTRAL"
        flow_sentiment = "Neutral"
        sentiment_label = "No Unusual Flow"
    elif is_bear:
        sentiment = "BEARISH_SWEEPS"
        flow_sentiment = "Bearish"
        sentiment_label = f"Heavy Put Activity (P/C {put_to_call:.2f} · Puts ${put_prem/1e6:.1f}M notional vs Calls ${call_prem/1e6:.1f}M notional)"
    elif is_bull:
        sentiment = "BULLISH_SWEEPS"
        flow_sentiment = "Bullish"
        sentiment_label = f"Bullish Call Activity (P/C {put_to_call:.2f} · Calls ${call_prem/1e6:.1f}M notional vs Puts ${put_prem/1e6:.1f}M notional)"
    else:
        sentiment = "MIXED"
        flow_sentiment = "Neutral"
        sentiment_label = f"Balanced / Two-Way Chain (P/C {put_to_call:.2f} · Calls ${call_prem/1e6:.1f}M notional vs Puts ${put_prem/1e6:.1f}M notional)"

    expiry_breakdown = []
    for ed, es in sorted(expiry_stats.items(), key=lambda kv: kv[0]):
        if es["call_vol"] + es["put_vol"] <= 0 and es["call_oi"] + es["put_oi"] <= 0:
            continue
        atm_iv = round(sum(es["atm_ivs"]) / len(es["atm_ivs"]), 1) if es["atm_ivs"] else None
        skew_25d = (
            round((sum(es["put25_ivs"]) / len(es["put25_ivs"])) - (sum(es["call25_ivs"]) / len(es["call25_ivs"])), 1)
            if es["put25_ivs"] and es["call25_ivs"] else None
        )
        expiry_breakdown.append({
            "expiry": ed,
            "dte": es["dte"],
            "call_vol": es["call_vol"],
            "put_vol": es["put_vol"],
            "call_oi": es["call_oi"],
            "put_oi": es["put_oi"],
            "call_prem": es["call_prem"],
            "put_prem": es["put_prem"],
            "net_dir_prem": es["net_dir_prem"],
            "atm_iv": atm_iv,
            "skew_25d": skew_25d,
            "call_wall_strike": es["top_call_oi"][1] if es["top_call_oi"][0] > 0 else None,
            "call_wall_oi": es["top_call_oi"][0],
            "put_wall_strike": es["top_put_oi"][1] if es["top_put_oi"][0] > 0 else None,
            "put_wall_oi": es["top_put_oi"][0],
        })

    result = {
        "ticker": sym,
        "status": "ok",
        "underlying_price": spot_price,
        "days_out": days_out,
        "total_anomalies_count": len(unusual),
        "tape_count": tape_count,
        "call_sweeps_count": len(unusual_calls),
        "put_sweeps_count": len(unusual_puts),
        "total_call_volume": call_vol,
        "total_put_volume": put_vol,
        "total_call_premium": call_prem,
        "total_put_premium": put_prem,
        "put_call_volume_ratio": put_to_call,
        "put_call_premium_ratio": round(put_prem / max(call_prem, 1), 2),
        "bullish_premium": bullish_prem,
        "bearish_premium": bearish_prem,
        "as_of": datetime.now(et_tz).strftime("%H:%M:%S"),
        "sentiment": sentiment,
        "flow_sentiment": flow_sentiment,
        "sentiment_score": sentiment_ratio,
        "put_to_call": put_to_call,
        "sentiment_label": sentiment_label,
        "anomalies": anomalies[:250],
        "expiry_breakdown": expiry_breakdown,
        "cached_at": datetime.now(et_tz).strftime("%I:%M:%S %p")
    }

    _OPTIONS_FLOW_CACHE[cache_id] = (now_ts, result)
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


