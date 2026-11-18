"""Dedicated live-data feed for Deep Research: own bounded pool, link-aware, disk-cached with a stale fallback.

A report must never wait on the screener's quote traffic or hang on a dead link. `quote_text` returns a fresh quote
when the link is up, else the last good one labelled STALE; `warm` pre-fetches for a batch so a run starts hot.
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

FRESH_S = 300.0
STALE_MAX_S = 24 * 3600.0
TIMEOUT_S = 12.0
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="dr_feed")


def _path(ticker: str):
    d = config.BASE_DIR / "data" / "dr_feed"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{ticker.upper().replace('/', '_').replace(':', '_')}.json"


def _read(ticker: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(_path(ticker).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _fetch(ticker: str) -> Optional[str]:
    from src.clients import options_client

    fut = _pool.submit(options_client.get_realtime_quote, ticker)
    try:
        return fut.result(timeout=TIMEOUT_S) or None
    except Exception as e:
        logger.warning("[%s] research feed quote failed: %r", ticker, e)
        return None


def quote_text(ticker: str) -> str:
    """Fresh quote text, else the last good one prefixed with its age, else ''."""
    from src.clients import net_health

    now = time.time()
    cached = _read(ticker)
    if cached and now - cached["ts"] < FRESH_S:
        return cached["text"]
    text = _fetch(ticker) if net_health.link_up() else None
    if text:
        _path(ticker).write_text(json.dumps({"ts": now, "text": text}), encoding="utf-8")
        return text
    if cached and now - cached["ts"] < STALE_MAX_S:
        at = datetime.fromtimestamp(cached["ts"], ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M ET")
        return f"[STALE quote from {at}; live feed unavailable]\n{cached['text']}"
    return ""


def warm(tickers: List[str]) -> Dict[str, str]:
    """Fetch quotes for a batch through the feed's own pool. Returns ticker -> 'fresh' | 'stale' | 'missing'."""
    out: Dict[str, str] = {}
    for t in tickers:
        text = quote_text(t)
        out[t] = "missing" if not text else ("stale" if text.startswith("[STALE") else "fresh")
    return out


def status() -> Dict[str, Any]:
    from src.clients import net_health
    from src.clients.macro_client import get_vix

    now = time.time()
    ages = {}
    for p in _path("x").parent.glob("*.json"):
        try:
            ages[p.stem] = round(now - json.loads(p.read_text(encoding="utf-8"))["ts"])
        except (OSError, ValueError, KeyError):
            continue
    return {"link_up": net_health.link_up(), "vix": get_vix(), "cached_quotes": len(ages),
            "oldest_s": max(ages.values()) if ages else None, "fresh_s": FRESH_S, "stale_max_s": STALE_MAX_S}
