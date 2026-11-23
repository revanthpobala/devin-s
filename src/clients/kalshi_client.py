import base64
import json
import logging
import os
import re
import time
from pathlib import Path

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import serialization

from src import config
from src.clients.llm_client import query_local_llm

logger = logging.getLogger(__name__)

# Production public read-only market API (demo sandbox had no real liquidity/odds).
KALSHI_API_URL = os.getenv("KALSHI_API_URL", "https://api.elections.kalshi.com/trade-api/v2").rstrip("/")
_PUBLIC_HEADERS = {"Accept": "application/json", "User-Agent": "stock-research/1.0"}
_KALSHI_CACHE: dict[str, tuple[float, object]] = {}
_KALSHI_TTL_S = 60.0

_SERIES_BY_TOPIC = {
    "spx": ("KXINXU", "KXINX"),
    "spy": ("KXINXU", "KXINX"),
    "s&p": ("KXINXU", "KXINX"),
    "ndx": ("KXNASDAQ100U", "KXNASDAQ100"),
    "qqq": ("KXNASDAQ100U", "KXNASDAQ100"),
    "nasdaq": ("KXNASDAQ100U", "KXNASDAQ100"),
    "fed": ("KXFED",),
    "rate": ("KXFED",),
    "fomc": ("KXFED",),
    "cpi": ("KXCPI",),
    "inflation": ("KXCPI",),
    "gdp": ("KXGDP",),
    "recession": ("KXRECESS",),
}


def _kalshi_get(path: str, timeout: float = 8.0) -> dict:
    """Cached read-only GET against production Kalshi (public endpoints need no RSA auth)."""
    now = time.time()
    hit = _KALSHI_CACHE.get(path)
    if hit and (now - hit[0]) < _KALSHI_TTL_S:
        return hit[1]  # type: ignore[return-value]
    try:
        res = requests.get(f"{KALSHI_API_URL}{path}", headers=_PUBLIC_HEADERS, timeout=timeout)
        if res.status_code == 200:
            data = res.json()
            _KALSHI_CACHE[path] = (now, data)
            return data
        logger.debug(f"Kalshi GET {path} -> HTTP {res.status_code}")
    except Exception as e:
        logger.debug(f"Kalshi GET {path} error: {e}")
    return {}


def _mid_prob_pct(m: dict) -> float | None:
    """Compute implied probability (%) from live bid/ask dollars, falling back to last_price."""
    def _f(k: str) -> float:
        try:
            return float(m.get(k) or 0.0)
        except (TypeError, ValueError):
            return 0.0
    bid, ask, last = _f("yes_bid_dollars"), _f("yes_ask_dollars"), _f("last_price_dollars")
    if bid > 0 and ask > 0 and (ask - bid) <= 0.35:
        return round(((bid + ask) / 2.0) * 100.0, 1)
    if last > 0:
        return round(last * 100.0, 1)
    if bid > 0 and ask > 0:
        return round(((bid + ask) / 2.0) * 100.0, 1)
    return None


def _vol_num(m: dict) -> float:
    try:
        return float(m.get("volume_fp") or m.get("volume") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _event_sort_key(e: dict) -> str:
    """Chronological sort key for Kalshi events (prevents alphabetical '26DEC01' < '26NOV23' rollover bug)."""
    sd = str(e.get("strike_date") or "")
    if sd:
        return sd
    tk = str(e.get("event_ticker") or "")
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(?:H(\d{4}))?", tk)
    if m:
        months = {"JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
                  "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12"}
        mm = months.get(m.group(2), "99")
        return f"20{m.group(1)}-{mm}-{m.group(3)}T{m.group(4) or '2359'}"
    return f"9999-{tk}"


def _kalshi_event_markets(ev_tk: str, max_pages: int = 4) -> list[dict]:
    """Fetch ALL strikes for a single Kalshi event_ticker using cursor pagination (handles 300+ strike gap days)."""
    out: list[dict] = []
    cursor = ""
    for _ in range(max_pages):
        q = f"/markets?event_ticker={ev_tk}&limit=200" + (f"&cursor={cursor}" if cursor else "")
        d = _kalshi_get(q)
        ms = d.get("markets") or []
        out.extend(ms)
        cursor = str(d.get("cursor") or "")
        if not cursor or len(ms) < 200:
            break
    return out


def fetch_index_intraday_odds(symbol: str = "SPX") -> dict:
    """Read-only Kalshi crowd-implied probability ladder for SPX/SPY or NDX/QQQ (0DTE context).

    Picks the nearest upcoming settlement window (`close_time`), extracts active above-strike
    contracts (`floor_strike`), and estimates crowd-implied p50 median and p25-p75 range.
    Never places orders; purely descriptive context alongside Dealer GEX.
    """
    sym_u = str(symbol or "SPX").upper()
    series_list = ("KXNASDAQ100U", "KXNASDAQ100") if sym_u in ("QQQ", "NDX", "NDXP", "NQ") else ("KXINXU", "KXINX")
    idx_label = "Nasdaq-100" if sym_u in ("QQQ", "NDX", "NDXP", "NQ") else "S&P 500"

    raw_mkts: list[dict] = []
    chosen_series = ""
    for ser in series_list:
        evs = _kalshi_get(f"/events?series_ticker={ser}&status=open&limit=15").get("events") or []
        if evs:
            # Fetch all strikes for the nearest upcoming settlement event (chronological, cursor-paginated)
            evs_sorted = sorted(evs, key=_event_sort_key)
            ev_tk = evs_sorted[0].get("event_ticker")
            ms = _kalshi_event_markets(str(ev_tk))
            if ms:
                raw_mkts = ms
                chosen_series = ser
                break
        data = _kalshi_get(f"/markets?series_ticker={ser}&status=open&limit=200")
        ms = data.get("markets") or []
        if ms:
            raw_mkts = ms
            chosen_series = ser
            break
    if not raw_mkts:
        return {"available": False, "index": idx_label}

    # Group by nearest close_time (next intraday/EOD settlement window)
    by_close: dict[str, list[dict]] = {}
    for m in raw_mkts:
        ct = str(m.get("close_time") or "")
        if ct and m.get("floor_strike") is not None and "above" in str(m.get("title") or "").lower():
            by_close.setdefault(ct, []).append(m)
    if not by_close:
        return {"available": False, "index": idx_label}

    nearest_ct = sorted(by_close.keys())[0]
    ladder = []
    for m in by_close[nearest_ct]:
        prob = _mid_prob_pct(m)
        if prob is None:
            continue
        try:
            k = float(m["floor_strike"])
        except (TypeError, ValueError):
            continue
        ladder.append({
            "ticker": m.get("ticker"),
            "strike": k,
            "prob_above_pct": prob,
            "bid": float(m.get("yes_bid_dollars") or 0.0),
            "ask": float(m.get("yes_ask_dollars") or 0.0),
            "volume": _vol_num(m),
        })
    ladder.sort(key=lambda x: x["strike"])
    if not ladder:
        return {"available": False, "index": idx_label}

    # Focus on the active strikes bracketing 15%..85% probability (around the money)
    atm = [x for x in ladder if 10.0 <= x["prob_above_pct"] <= 90.0] or ladder
    p50_row = min(atm, key=lambda x: abs(x["prob_above_pct"] - 50.0))
    p75_row = min(atm, key=lambda x: abs(x["prob_above_pct"] - 75.0))
    p25_row = min(atm, key=lambda x: abs(x["prob_above_pct"] - 25.0))
    atm_sorted = sorted(atm, key=lambda x: abs(x["prob_above_pct"] - 50.0))[:6]
    atm_sorted.sort(key=lambda x: x["strike"])

    return {
        "available": True,
        "index": idx_label,
        "series": chosen_series,
        "close_time_utc": nearest_ct,
        "implied_median": p50_row["strike"],
        "implied_p25_p75": [p75_row["strike"], p25_row["strike"]],
        "ladder": atm_sorted,
        "total_volume": round(sum(x["volume"] for x in ladder), 1),
    }


def format_index_odds_block(symbol: str = "SPX") -> str:
    """Compact 3-line read-only Kalshi implied probability block for 0DTE / Copilot context.

    Because SPX and SPY track ~10:1, includes the approximate SPY/10 equivalent when `symbol == 'SPY'`.
    """
    sym_u = str(symbol or "SPX").upper()
    d = fetch_index_intraday_odds(sym_u)
    if not d.get("available"):
        return ""
    lo, hi = d["implied_p25_p75"]
    med = d["implied_median"]
    spy_eq = f" (~SPY ${med/10:.2f}, range ${lo/10:.2f}–${hi/10:.2f})" if sym_u == "SPY" else ""
    rungs = " | ".join(f">{r['strike']:g}: {r['prob_above_pct']:.0f}%" for r in d["ladder"][:5])
    return (
        f"--- KALSHI CROWD-IMPLIED {d['index'].upper()} ODDS ({d['series']}, settles {d['close_time_utc'][:16]}Z; read-only context) ---\n"
        f"- Implied Median: {med:,.0f} | 50%-CI Range (p75–p25): {lo:,.0f}–{hi:,.0f}{spy_eq} | Vol: {d['total_volume']:,.0f}\n"
        f"- Key Strikes: {rungs}\n"
    )

def _get_auth_headers(method: str, path: str) -> dict:
    key_id = os.getenv("KALSHI_API_KEY_ID")
    key_path = config.BASE_DIR / "kalshi" / "tradingview.txt"
    
    if not key_id or not key_path.exists():
        logger.error("Kalshi API keys missing. Ensure KALSHI_API_KEY_ID is in .env and kalshi/tradingview.txt exists.")
        return {}

    try:
        with open(key_path, "rb") as key_file:
            private_key = serialization.load_pem_private_key(
                key_file.read(),
                password=None,
            )
            
        timestamp = str(int(time.time() * 1000))
        msg_string = timestamp + method + path
        
        signature = private_key.sign(
            msg_string.encode('utf-8'),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH
            ),
            hashes.SHA256()
        )
        
        return {
            "KALSHI-ACCESS-KEY": key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode('utf-8'),
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "Content-Type": "application/json"
        }
    except Exception as e:
        logger.error(f"Failed to generate Kalshi RSA signature: {e}")
        return {}

def fetch_prediction_market(query: str) -> str:
    """Queries production Kalshi active markets matching `query` and returns implied probabilities (read-only)."""
    logger.info(f"Kalshi search query: {query}")
    q_low = str(query or "").lower()
    # Direct fast-path for SPX / SPY / NDX / QQQ intraday ladders (0DTE context)
    for idx_kw, idx_sym in (("spx", "SPX"), ("spy", "SPY"), ("s&p", "SPX"), ("ndx", "NDX"), ("qqq", "QQQ"), ("nasdaq", "NDX")):
        if re.search(rf"\b{re.escape(idx_kw)}\b", q_low) or (idx_kw == "s&p" and "s&p" in q_low):
            blk = format_index_odds_block(idx_sym)
            if blk:
                return blk

    try:
        # Step 1: Check targeted live series first (KXFED, KXCPI, KXGDP, etc.) — avoids 2035-2037 tail clutter
        series_hits: list[str] = []
        for kw, s_tup in _SERIES_BY_TOPIC.items():
            if kw in q_low:
                for ser in s_tup:
                    if ser not in series_hits:
                        series_hits.append(ser)

        results: list[str] = []
        for ser in series_hits[:2]:
            ms = _kalshi_get(f"/markets?series_ticker={ser}&status=open&limit=100").get("markets") or []
            # Prefer nearest expiry & highest-volume strikes near 10%..90%
            scored = []
            for m in ms:
                prob = _mid_prob_pct(m)
                if prob is None:
                    continue
                vol = _vol_num(m)
                ct = str(m.get("close_time") or "9999")
                scored.append((ct[:10], -vol, abs(prob - 50.0), m, prob, vol))
            scored.sort(key=lambda x: (x[0], x[1], x[2]))
            for _, _, _, m, prob, vol in scored[:4]:
                results.append(f"Market: {m.get('title')} | Implied Probability: {prob:.1f}% | Vol: {vol:,.0f}")

        # Step 2: General keyword scan across active production events if needed
        if not results:
            events = _kalshi_get("/events?status=open&limit=200").get("events") or []
            query_terms = [t for t in re.findall(r"[a-z0-9]+", q_low) if len(t) >= 2]
            matched = [e for e in events if any(re.search(rf"\b{re.escape(t)}\b", (e.get("title") or "").lower()) for t in query_terms)]
            for event in matched[:3]:
                ms = _kalshi_get(f"/markets?event_ticker={event.get('event_ticker')}&limit=10").get("markets") or []
                for m in sorted(ms, key=_vol_num, reverse=True)[:2]:
                    prob = _mid_prob_pct(m)
                    if prob is None:
                        continue
                    results.append(f"Market: {m.get('title', event.get('title'))} | Implied Probability: {prob:.1f}% | Vol: {_vol_num(m):,.0f}")

        if not results:
            return f"No active Kalshi production markets found matching '{query}'."
        return "KALSHI PREDICTION MARKETS (production, read-only):\n" + "\n".join(results[:8])
    except Exception as e:
        logger.error(f"Kalshi API exception: {e}")
        return f"Error querying Kalshi: {str(e)}"


def get_llm_summarized_macro_odds() -> str:
    """Fetches near-term production Kalshi macro odds (Fed, CPI, SPX) and summarizes concisely."""
    logger.info("Fetching production Kalshi macro prediction markets...")
    try:
        results: list[str] = []
        for ser in ("KXFED", "KXCPI", "KXGDP"):
            ms = _kalshi_get(f"/markets?series_ticker={ser}&status=open&limit=80").get("markets") or []
            scored = []
            for m in ms:
                prob = _mid_prob_pct(m)
                if prob is None or prob <= 2.0 or prob >= 98.0:
                    continue
                scored.append((str(m.get("close_time") or "9999")[:10], -_vol_num(m), m, prob))
            scored.sort(key=lambda x: (x[0], x[1]))
            for _, _, m, prob in scored[:2]:
                results.append(f"- {m.get('title')} (Implied Probability: {prob:.1f}%, Vol: {_vol_num(m):,.0f})")

        spx_blk = format_index_odds_block("SPX")
        if spx_blk:
            results.append(spx_blk.strip())
        if not results:
            return ""
        raw_odds = "\n".join(results)
        # Skip burning a slow local LLM call when 4-6 clean bullets are already compact & exact.
        return "Kalshi Macro & Index Implied Odds (Production, Read-Only):\n" + raw_odds
    except Exception as e:
        logger.warning(f"Failed to fetch Kalshi macro odds: {e}")
        return ""

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    print(get_llm_summarized_macro_odds())
