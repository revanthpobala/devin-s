"""Batched daily bars from Alpaca (raw prices, one request per 100 symbols) with a short in-memory cache.

Fallback chain per batch: Schwab per-symbol (small batches) -> Alpaca chunked bulk -> yfinance chunked bulk.
The yfinance leg exists because the Alpaca batch path has no per-symbol fallback: when data.alpaca.markets is
unreachable from the host network (2026-12-04: ConnectTimeout all session, sweep ran with_bars=0) the whole
universe comes back empty even though single-symbol paths (Schwab, yfinance) are fine."""

from __future__ import annotations

import logging
import os
import time
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List

import requests

logger = logging.getLogger(__name__)

CHUNK = 100
TTL_SECONDS = 600
_CACHE: Dict[str, tuple] = {}
_ALPACA_DOWN_UNTIL: float = 0.0


def _in_pytest() -> bool:
    """Network fallbacks stay silent under pytest unless a test opts in by monkeypatching this."""
    return bool(os.getenv("PYTEST_CURRENT_TEST"))


def _creds():
    key = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
    secret = os.getenv("ALPACA_SECRET_KEY")
    url = (os.getenv("ALPACA_DATA_URL") or "https://data.alpaca.markets").strip().rstrip("/")
    return key, secret, url.replace("paper-api.", "data.").replace("//api.", "//data.")


def fetch_daily(tickers: Iterable[str], days: int = 60) -> Dict[str, List[Dict[str, Any]]]:
    """{ticker: [{date, open, high, low, close, volume}]}. Schwab primary for small batches; fast-circuit Alpaca."""
    global _ALPACA_DOWN_UNTIL
    names = sorted({str(t).upper() for t in tickers if t})
    now = time.time()
    start = (date.today() - timedelta(days=days)).isoformat()
    out = {t: _CACHE[t][1] for t in names
           if t in _CACHE and now - _CACHE[t][0] < TTL_SECONDS and _CACHE[t][2] <= start}
    todo = [t for t in names if t not in out]
    if not todo:
        return out
    if len(todo) <= 20 and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from src.tracking.candle_service import _schwab_daily_candles

            for sym in list(todo):
                bars = [b for b in _schwab_daily_candles(sym, days) if b.get("date", "") >= start]
                if bars:
                    _CACHE[sym] = (now, bars, start)
                    out[sym] = bars
            todo = [t for t in todo if t not in out]
        except Exception as e_sc:
            logger.debug(f"[bars_store] Schwab daily bars skipped: {e_sc}")
    key, secret, url = _creds()
    if todo and key and secret and now >= _ALPACA_DOWN_UNTIL:
        _pull(todo, start, key, secret, url, out, now)
    todo = [t for t in todo if t not in out]
    if todo and not _in_pytest():
        try:
            _yf_pull(todo, start, out, now)
        except Exception as e:
            logger.warning(f"[bars_store] yfinance fallback failed: {type(e).__name__}")
    return out


def _yf_download_chunk(symbols: List[str], start: str):
    """Seam for tests: one batched yfinance download of exactly the symbols given (already in yfinance
    dash form), raw unadjusted bars."""
    import yfinance as yf

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    return yf.download(list(symbols), start=start, group_by="ticker", auto_adjust=False,
                       progress=False, threads=True, timeout=20)


def _yf_pull(todo: List[str], start: str, out: Dict[str, List[Dict[str, Any]]], now: float) -> None:
    """yfinance chunked fallback once the Alpaca bulk path is down or credless. Same contract as the Alpaca
    leg: symbols with no data stay absent; bars are raw (unadjusted) like the Alpaca `adjustment=raw` pull."""
    failures = 0
    for i in range(0, len(todo), CHUNK):
        chunk = todo[i:i + CHUNK]
        yfchunk = [s.replace("/", "-").replace(".", "-") for s in chunk]
        try:
            raw = _yf_download_chunk(yfchunk, start)
        except Exception as e:
            failures += 1
            logger.warning(f"[bars_store] yfinance batch failed: {type(e).__name__}")
            if failures >= 2:
                break
            continue
        failures = 0
        for sym, yfsym in zip(chunk, yfchunk):
            try:
                d = raw[yfsym] if len(chunk) > 1 else raw
                if "Close" not in getattr(d, "columns", []):
                    continue
                d = d.dropna(subset=["Close"])
            except (KeyError, TypeError):
                continue
            if not len(d):
                continue
            cols = {str(c).lower(): c for c in d.columns}
            if not all(k in cols for k in ("open", "high", "low", "close")):
                continue
            vol = d[cols["volume"]] if "volume" in cols else [0] * len(d)
            bars = [{"date": str(idx)[:10], "open": float(o), "high": float(h), "low": float(l),
                     "close": float(c), "volume": float(v) if v == v else 0}
                    for idx, o, h, l, c, v in zip(d.index, d[cols["open"]], d[cols["high"]],
                                                  d[cols["low"]], d[cols["close"]], vol)
                    if str(idx)[:10] >= start]
            if bars:
                _CACHE[sym] = (now, bars, start)
                out[sym] = bars


def _pull(todo, start, key, secret, url, out, now) -> None:
    global _ALPACA_DOWN_UNTIL
    for i in range(0, len(todo), CHUNK):
        params = {"symbols": ",".join(todo[i:i + CHUNK]), "timeframe": "1Day", "start": start, "limit": 10000,
                  "adjustment": "raw", "feed": os.getenv("ALPACA_BARS_FEED", "sip")}
        got: Dict[str, List[Dict[str, Any]]] = {}
        try:
            while True:
                r = requests.get(f"{url}/v2/stocks/bars", params=params, timeout=(3.0, 12.0),
                                 headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
                if r.status_code != 200:
                    logger.warning(f"[bars_store] Alpaca {r.status_code}: {r.text[:120]}")
                    got = {}
                    break
                body = r.json()
                for sym, bars in (body.get("bars") or {}).items():
                    got.setdefault(sym, []).extend(
                        {"date": b["t"][:10], "open": b["o"], "high": b["h"], "low": b["l"], "close": b["c"],
                         "volume": b.get("v", 0)} for b in bars)
                if not body.get("next_page_token"):
                    break
                params["page_token"] = body["next_page_token"]
        except Exception as e:
            _ALPACA_DOWN_UNTIL = time.time() + 600.0
            logger.warning(f"[bars_store] Alpaca unreachable (circuit open 10m): {type(e).__name__}")
            break
        for sym, bars in got.items():
            _CACHE[sym] = (now, bars, start)
            out[sym] = bars
