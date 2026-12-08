"""
src/clients/quote_router.py

Workload-Segregated Multi-Provider Quote Router.

Architecture:
  1. INTRADAY EXECUTION CHANNEL:
     - Powered EXCLUSIVELY by Schwab API & Schwab WebSocket.
     - Authoritative broker quotes and live NBBO for open positions, 0DTE triage,
       intrabar tripwires, trailing stops, and execution fills.
  2. SURVEILLANCE & WATCHLIST CHANNEL:
     - Split among Yahoo Direct Chart REST, Alpaca, and Tastytrade.
     - High-speed concurrent fetching (<400ms for 50 tickers) completely offloaded
       from Schwab to protect broker rate limits.
  3. BROAD MARKET INDEX CHANNEL:
     - Direct to Yahoo Chart REST (^VIX, ^SPX, ^NDX, ^RUT) with 15s shared caching.
     - Completely avoids Schwab 404s and Alpaca rejections.
  4. RESEARCH & DOSSIER CHANNEL:
     - Synthesizes spot quotes, 52w range, and day stats for LLM tools and research
       from secondary feeds without consuming Schwab execution quotas.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# pyrefly: ignore [missing-import]
import requests
from dotenv import load_dotenv

load_dotenv()

from src import config
from src.clients import net_health

net_health.install_dns_cache()
_YAHOO_SESSION = net_health.new_session()
_ALPACA_SESSION = net_health.new_session()
_CONNECT_S, _READ_S = 7.0, 10.0

logger = logging.getLogger(__name__)


def _epoch_seconds(v: Any) -> float:
    """Normalize epoch seconds/ms; anything unparseable is unknown (0)."""
    try:
        x = float(v or 0)
    except (TypeError, ValueError):
        return 0.0
    return x / 1000.0 if x > 1e11 else x


def _schwab_provenance(sq: dict, index: bool = False) -> Dict[str, Any]:
    """Map a Schwab quote dict to price_time/price_basis. Only a real print or a sized mark is a live price."""
    qt, tt = _epoch_seconds(sq.get("quote_time")), _epoch_seconds(sq.get("trade_time"))
    src = sq.get("price_source") or "mark"
    if sq.get("stale") or src == "prev_close":
        return {"price_time": 0.0 if src == "prev_close" else max(qt, tt), "price_basis": "stale_trade"}
    if src in ("last", "regular_last", "ext_last"):
        return {"price_time": tt or qt, "price_basis": "trade"}
    if index:
        return {"price_time": max(qt, tt), "price_basis": "index_value"}
    zero_book = any(sq.get(k) is not None and not sq.get(k) for k in ("bid_size", "ask_size"))
    return {"price_time": max(qt, tt), "price_basis": "wide_mid" if zero_book else "mark"}


def _iso_epoch_seconds(v: Any) -> float:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp() if v else 0.0
    except (TypeError, ValueError):
        return 0.0


def _outside_rth(epoch_s: float) -> bool:
    """True when an epoch timestamp falls outside 09:30-16:00 ET weekdays."""
    if not epoch_s:
        return False
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromtimestamp(epoch_s, timezone.utc).astimezone(ZoneInfo("America/New_York"))
        return dt.weekday() >= 5 or (dt.hour, dt.minute) < (9, 30) or (dt.hour, dt.minute) >= (16, 0)
    except Exception:
        return False


# Broad market index tickers that must route to Yahoo REST (^ prefix)
INDEX_SYMBOLS: Set[str] = {"VIX", "SPX", "NDX", "RUT", "DJI", "COMP", "TNX"}


@dataclass
class QuoteData:
    symbol: str
    last_price: float
    bid: float = 0.0
    ask: float = 0.0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: int = 0
    net_change: float = 0.0
    net_percent_change: float = 0.0
    source: str = "UNKNOWN"
    timestamp: float = field(default_factory=time.time)
    # Epoch seconds of the print/candle/quote that produced last_price; timestamp is only the fetch time.
    price_time: float = 0.0
    price_basis: str = ""
    is_extended_hours: bool = False
    iv_rank: Optional[float] = None
    iv_percentile: Optional[float] = None
    hv30: Optional[float] = None
    expected_earnings: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "last_price": self.last_price,
            "bid": self.bid,
            "ask": self.ask,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "net_change": self.net_change,
            "net_percent_change": self.net_percent_change,
            "source": self.source,
            "timestamp": self.timestamp,
            "price_time": self.price_time,
            "price_basis": self.price_basis,
            "is_extended_hours": self.is_extended_hours,
            "iv_rank": self.iv_rank,
            "iv_percentile": self.iv_percentile,
            "hv30": self.hv30,
            "expected_earnings": self.expected_earnings,
        }


class CircuitBreaker:
    """Tracks provider health and enforces cool-downs on failure."""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 120.0):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._failures: int = 0
        self._cooldown_until: float = 0.0
        self.probe_window_s = 5.0
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        """Open breaker admits ONE probe after the cooldown; the rest wait for its result, not 8 timeouts at once."""
        with self._lock:
            now = time.time()
            if now < self._cooldown_until:
                return False
            if self._failures >= self.failure_threshold:
                self._cooldown_until = now + self.probe_window_s
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._cooldown_until = 0.0

    def record_failure(self, reason: str = "") -> None:
        with self._lock:
            self._failures += 1
            if self._failures == self.failure_threshold:
                self._cooldown_until = time.time() + self.cooldown_seconds
                logger.warning(
                    f"CircuitBreaker tripped for {self.cooldown_seconds:.0f}s: {reason} "
                    f"(failures: {self._failures})"
                )
            elif self._failures > self.failure_threshold:
                self._cooldown_until = time.time() + self.cooldown_seconds
                logger.debug(
                    f"CircuitBreaker still tripped for {self.cooldown_seconds:.0f}s: {reason} "
                    f"(failures: {self._failures})"
                )

    def force_cooldown(self, seconds: float, reason: str = "") -> None:
        with self._lock:
            self._failures = self.failure_threshold
            self._cooldown_until = time.time() + seconds
            logger.warning(f"CircuitBreaker forced cooldown for {seconds:.0f}s: {reason}")


class QuoteRouter:
    """Centralized, workload-segregated quote routing engine."""

    def __init__(self):
        # In-memory TTL caches: key -> (timestamp, QuoteData)
        self._cache_execution: Dict[str, Tuple[float, QuoteData]] = {}
        self._cache_surveillance: Dict[str, Tuple[float, QuoteData]] = {}
        self._cache_index: Dict[str, Tuple[float, QuoteData]] = {}
        self._cache_lock = threading.Lock()

        # TTL configurations (seconds)
        self.ttl_execution = 3.0       # Intraday execution (tight 3s)
        self.ttl_surveillance = 30.0   # Watchlist stalking (relaxed from 10s to 30s)
        self.ttl_index = 30.0          # Broad indices like VIX/SPX (30s)
        self.ttl_offhours = 300.0      # When market closed (5m)

        # Circuit breakers (resilient thresholds against transient Wi-Fi drops)
        self.schwab_breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=120.0)
        self.yahoo_breaker = CircuitBreaker(failure_threshold=5, cooldown_seconds=60.0)
        self.alpaca_breaker = CircuitBreaker(failure_threshold=5, cooldown_seconds=60.0)
        self.tastytrade_breaker = CircuitBreaker(failure_threshold=5, cooldown_seconds=60.0)

        # Single-flight locks to coalesce concurrent requests for the exact same ticker
        self._inflight_locks: Dict[str, threading.Lock] = {}
        self._inflight_meta_lock = threading.Lock()

        # Thread pool for non-Schwab parallel surveillance
        self._surveillance_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="surveillance_quotes"
        )
        # Separate pool for slow/unbounded providers (yfinance, Tastytrade) so a hang cannot starve Yahoo workers
        self._slow_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="quote_slow"
        )
        self._neg_cache: Dict[str, float] = {}
        self.ttl_negative = 20.0       # Skip symbols that failed every provider
        self.stale_max = 180.0         # Serve last good surveillance quote this long when providers fail
        self.trigger_max_spread_pct = 0.5  # Triggering on a wider midpoint is noise, not a market price
        self.slow_timeout = 3.0

    def is_market_hours(self) -> bool:
        """Check if current Mountain Time is within configured market hours (Monday-Friday)."""
        from zoneinfo import ZoneInfo
        now_mt = datetime.now(ZoneInfo("America/Denver"))
        if now_mt.weekday() >= 5:  # Weekend
            return False
        start = now_mt.replace(
            hour=getattr(config, "MARKET_OPEN_HOUR", 7),
            minute=getattr(config, "MARKET_OPEN_MINUTE", 15),
            second=0, microsecond=0,
        )
        end = now_mt.replace(
            hour=getattr(config, "MARKET_CLOSE_HOUR", 14),
            minute=getattr(config, "MARKET_CLOSE_MINUTE", 30),
            second=0, microsecond=0,
        )
        return start <= now_mt <= end

    @property
    def effective_surveillance_ttl(self) -> float:
        """Dynamic surveillance TTL: 300s offhours, 90s when research active, 30s market hours."""
        if not self.is_market_hours():
            return self.ttl_offhours
        try:
            from src.tracking.research_gate import is_research_active
            if is_research_active():
                return 90.0
        except Exception:
            pass
        return self.ttl_surveillance

    # -------------------------------------------------------------------------
    # Helper Utilities
    # -------------------------------------------------------------------------
    def _clean_symbol(self, symbol: str) -> str:
        s = str(symbol or "").strip().upper()
        if s.startswith("^"):
            s = s[1:]
        if s in ("BRK/B", "BRK.B", "BRK-B"):
            return "BRK.B"
        if s in ("BRK/A", "BRK.A", "BRK-A"):
            return "BRK.A"
        return s.replace("/", ".").replace("-", ".")

    def _format_for_yahoo(self, symbol: str, is_index: bool = False) -> str:
        clean = self._clean_symbol(symbol)
        if is_index or self._is_index(clean):
            return f"^{clean}"
        return clean.replace(".", "-")

    def _format_for_schwab(self, symbol: str) -> str:
        from src.clients import schwab_client as _sc
        fn = getattr(_sc, "to_schwab_symbol", None)
        if fn:
            return fn(symbol)
        s = str(symbol or "").strip().upper().lstrip("^")
        return s.replace(".", "/")

    def _format_for_dxlink(self, symbol: str) -> str:
        s = str(symbol or "").strip().upper()
        if s.startswith("^") or s.startswith("$"):
            s = s[1:]
        if s.endswith(".X"):
            s = s[:-2]
        if s in ("BRK.B", "BRK/B", "BRK-B"):
            return "BRK/B"
        if s in ("BRK.A", "BRK/A", "BRK-A"):
            return "BRK/A"
        return s.replace(".", "/")

    def _format_for_alpaca(self, symbol: str) -> str:
        s = str(symbol or "").strip().upper()
        if s.startswith("^"):
            s = s[1:]
        if s.endswith("-USD") or s.endswith("/USD") or s.startswith("BTC") or s.startswith("ETH"):
            return s
        return self._clean_symbol(symbol)

    def _is_index(self, symbol: str) -> bool:
        s = self._clean_symbol(symbol)
        return s in INDEX_SYMBOLS

    def _schwab_quotes(self, syms: List[str]) -> Dict[str, QuoteData]:
        """Schwab batch for non-index equities/ETFs. Returns {clean_sym: QuoteData}; empty on any failure."""
        if not syms or not self.schwab_breaker.is_available():
            return {}
        # Broad market index symbols must never route to Schwab quotes API
        equities = [s for s in syms if not self._is_index(s)]
        if not equities:
            return {}
        try:
            from src.clients.schwab_client import get_realtime_quotes_batch

            m = {self._format_for_schwab(s): s for s in equities}
            out: Dict[str, QuoteData] = {}
            for k, sq in get_realtime_quotes_batch(list(m.keys())).items():
                s = m.get(k) or m.get(str(k).replace("/", "."))
                if s and sq and float(sq.get("last_price") or 0) > 0:
                    out[s] = QuoteData(
                        symbol=s,
                        last_price=float(sq["last_price"]),
                        bid=float(sq.get("bid") or 0.0),
                        ask=float(sq.get("ask") or 0.0),
                        open=float(sq.get("open") or 0.0),
                        high=float(sq.get("high") or 0.0),
                        low=float(sq.get("low") or 0.0),
                        close=float(sq.get("close") or 0.0),
                        volume=int(sq.get("volume") or 0),
                        net_change=float(sq.get("net_change") or 0.0),
                        net_percent_change=float(sq.get("net_percent_change") or 0.0),
                        source="SCHWAB",
                        timestamp=time.time(),
                        **_schwab_provenance(sq),
                        is_extended_hours=bool(sq.get("is_extended_hours", False)),
                    )
            return out
        except Exception as e:
            logger.warning(f"Schwab quotes for {equities} failed: {e!r}")
            return {}

    def _call_bounded(self, fn: Callable, *args: Any, timeout: Optional[float] = None) -> Any:
        """Run a provider call with a hard deadline; None on timeout/error (worker thread may finish later)."""
        fut = self._slow_executor.submit(fn, *args)
        try:
            return fut.result(timeout=timeout or self.slow_timeout)
        except Exception as e:
            fut.cancel()
            logger.debug(f"Bounded call {getattr(fn, '__name__', fn)}{args} failed/timed out: {e!r}")
            return None

    def _first_triggerable(self, sym: str, now: float, with_yfinance: bool = False) -> Tuple[Optional[QuoteData], Optional[QuoteData]]:
        """Walk TT -> Alpaca -> Yahoo; return (first triggerable quote, best non-fresh fallback).

        The fallback prefers a valid-but-stale quote (e.g. Friday's close) over an invalid one."""
        display_qd = None
        for fetcher in (self._fetch_tastytrade_quote, self._fetch_alpaca_snapshot_single, self._fetch_yahoo_direct):
            try:
                cand = fetcher(sym)
            except Exception:
                cand = None
            if cand and self.quote_triggerable(cand, now=now):
                return cand, display_qd
            if cand and (display_qd is None or (not self.quote_valid(display_qd) and self.quote_valid(cand))):
                display_qd = cand
        if with_yfinance and display_qd is None:
            display_qd = self._call_bounded(self._fetch_yfinance_fast, sym)
        return None, display_qd

    def _keep_best(self, bucket: Dict[str, QuoteData], sym: str, qd: QuoteData) -> None:
        cur = bucket.get(sym)
        if cur is None or (not self.quote_valid(cur) and self.quote_valid(qd)):
            bucket[sym] = qd

    def _stale_surveillance(self, sym: str) -> Optional[QuoteData]:
        """Last good surveillance quote within stale_max, tagged STALE; None if too old."""
        with self._cache_lock:
            cached = self._cache_surveillance.get(sym)
        if cached and time.time() - cached[0] < self.stale_max:
            qd = cached[1]
            if not str(qd.source).endswith("_STALE"):
                qd = QuoteData(**{**qd.to_dict(), "source": f"{qd.source}_STALE"})
            return qd
        return None

    def _get_ticker_lock(self, symbol: str) -> threading.Lock:
        with self._inflight_meta_lock:
            if symbol not in self._inflight_locks:
                self._inflight_locks[symbol] = threading.Lock()
            return self._inflight_locks[symbol]

    # =========================================================================
    # 1. INTRADAY EXECUTION CHANNEL (SCHWAB API & WS EXCLUSIVELY)
    # =========================================================================
    def get_live_execution_quote(self, symbol: str) -> Optional[QuoteData]:
        """
        Authoritative broker quote for live intraday trading and active positions.
        Powered EXCLUSIVELY by Schwab API / WebSocket.
        """
        clean_sym = self._clean_symbol(symbol)
        if not clean_sym:
            return None

        # Route indices to IndexChannel automatically
        if self._is_index(clean_sym):
            return self.get_index_quote(clean_sym)

        now = time.time()
        # 1. Fast-path in-memory cache check
        with self._cache_lock:
            cached = self._cache_execution.get(clean_sym)
            if cached and (now - cached[0] < self.ttl_execution):
                return cached[1]

        # 2. Coalesce concurrent requests for the same symbol
        ticker_lock = self._get_ticker_lock(f"exec_{clean_sym}")
        with ticker_lock:
            # Re-check cache inside lock
            with self._cache_lock:
                cached = self._cache_execution.get(clean_sym)
                if cached and (now - cached[0] < self.ttl_execution):
                    return cached[1]

            # Check if screener is actively running on Schwab
            try:
                from src.tracking.screener_gate import is_screener_busy
                screener_active = is_screener_busy()
            except Exception:
                screener_active = False

            # 3. Call Schwab API (if available and screener is not active)
            if self.schwab_breaker.is_available() and not screener_active:
                try:
                    from src.clients.schwab_client import get_realtime_quote as schwab_get_rt
                    schwab_sym = self._format_for_schwab(clean_sym)
                    sq = schwab_get_rt(schwab_sym)
                    if sq and sq.get("last_price") and float(sq["last_price"]) > 0:
                        qd = QuoteData(
                            symbol=clean_sym,
                            last_price=float(sq["last_price"]),
                            bid=float(sq.get("bid") or 0.0),
                            ask=float(sq.get("ask") or 0.0),
                            open=float(sq.get("open") or 0.0),
                            high=float(sq.get("high") or 0.0),
                            low=float(sq.get("low") or 0.0),
                            close=float(sq.get("close") or 0.0),
                            volume=int(sq.get("volume") or 0),
                            net_change=float(sq.get("net_change") or 0.0),
                            net_percent_change=float(sq.get("net_percent_change") or 0.0),
                            source="SCHWAB",
                            timestamp=now,
                            **_schwab_provenance(sq),
                            is_extended_hours=bool(sq.get("is_extended_hours", False)),
                        )
                        with self._cache_lock:
                            self._cache_execution[clean_sym] = (now, qd)
                        self.schwab_breaker.record_success()
                        return qd
                except Exception as e:
                    logger.warning(f"[ExecutionChannel:{clean_sym}] Schwab live quote failed: {e}")
                    if "401" in str(e) or "invalid_grant" in str(e):
                        self.schwab_breaker.force_cooldown(180.0, "Schwab 401 Unauthorized")
                    else:
                        self.schwab_breaker.record_failure(str(e))

            # 4. Fallback: If Schwab is down or screener is active, follow hierarchy: TT -> Alpaca -> Yahoo -> yfinance
            if screener_active:
                logger.debug(f"[ExecutionChannel:{clean_sym}] Screener active on Schwab; intelligently routing quote to Tastytrade.")
            else:
                logger.warning(f"[ExecutionChannel:{clean_sym}] Schwab unavailable! Engaging backup hierarchy (TT -> Alpaca -> Yahoo -> yfinance).")
            backup_quote, fallback_qd = self._first_triggerable(clean_sym, now, with_yfinance=True)
            if not backup_quote and self.quote_valid(fallback_qd):
                backup_quote = fallback_qd  # nothing fresh (weekend/halt): last valid print beats no price
            if backup_quote:
                backup_quote.source = f"{backup_quote.source}_EMERGENCY_FALLBACK"
                with self._cache_lock:
                    self._cache_execution[clean_sym] = (now, backup_quote)
                return backup_quote

            # Safety net: return cached execution quote within stale_max or stale surveillance quote
            with self._cache_lock:
                cached_exec = self._cache_execution.get(clean_sym)
            if cached_exec and (now - cached_exec[0] < self.stale_max):
                qd = cached_exec[1]
                if not str(qd.source).endswith("_STALE"):
                    qd = QuoteData(**{**qd.to_dict(), "source": f"{qd.source}_STALE"})
                return qd
            return self._stale_surveillance(clean_sym)

        return None

    def get_live_execution_quotes_batch(self, symbols: List[str]) -> Dict[str, QuoteData]:
        """Fetch live execution quotes for multiple open positions from Schwab."""
        results: Dict[str, QuoteData] = {}
        if not symbols:
            return results

        clean_syms = [self._clean_symbol(s) for s in symbols if s]
        equities = [s for s in clean_syms if not self._is_index(s)]
        indices = [s for s in clean_syms if self._is_index(s)]

        # Fetch indices via IndexChannel
        for idx in indices:
            iq = self.get_index_quote(idx)
            if iq:
                results[idx] = iq

        if not equities:
            return results

        now = time.time()
        to_fetch = []
        with self._cache_lock:
            for s in equities:
                cached = self._cache_execution.get(s)
                if cached and (now - cached[0] < self.ttl_execution):
                    results[s] = cached[1]
                else:
                    to_fetch.append(s)

        if not to_fetch:
            return results

        # Check if screener is actively running on Schwab
        try:
            from src.tracking.screener_gate import is_screener_busy
            screener_active = is_screener_busy()
        except Exception:
            screener_active = False

        # Schwab Batch Fetch (only when screener is not active)
        if self.schwab_breaker.is_available() and not screener_active:
            try:
                from src.clients.schwab_client import get_realtime_quotes_batch as schwab_batch

                schwab_sym_map = {self._format_for_schwab(s): s for s in to_fetch}
                sq_batch = schwab_batch(list(schwab_sym_map.keys()))
                with self._cache_lock:
                    for schwab_sym, sq in sq_batch.items():
                        orig_s = schwab_sym_map.get(schwab_sym, schwab_sym)
                        if sq and sq.get("last_price") and float(sq["last_price"]) > 0:
                            qd = QuoteData(
                                symbol=orig_s,
                                last_price=float(sq["last_price"]),
                                bid=float(sq.get("bid") or 0.0),
                                ask=float(sq.get("ask") or 0.0),
                                open=float(sq.get("open") or 0.0),
                                high=float(sq.get("high") or 0.0),
                                low=float(sq.get("low") or 0.0),
                                close=float(sq.get("close") or 0.0),
                                volume=int(sq.get("volume") or 0),
                                net_change=float(sq.get("net_change") or 0.0),
                                net_percent_change=float(sq.get("net_percent_change") or 0.0),
                                source="SCHWAB",
                                timestamp=now,
                                **_schwab_provenance(sq),
                                is_extended_hours=bool(sq.get("is_extended_hours", False)),
                            )
                            self._cache_execution[orig_s] = (now, qd)
                            results[orig_s] = qd
                            if schwab_sym != orig_s:
                                self._cache_execution[schwab_sym] = (now, qd)
                                results[schwab_sym] = qd
                self.schwab_breaker.record_success()
            except Exception as e:
                logger.warning(f"[ExecutionChannel] Schwab batch failed: {e}")
                self.schwab_breaker.record_failure(str(e))

        # Check missing equities - follow hierarchy: Tastytrade -> Alpaca -> Yahoo -> yfinance
        missing = [s for s in to_fetch if s not in results]
        if missing:
            logger.warning(f"[ExecutionChannel] {len(missing)} missing from Schwab; pulling backup hierarchy (TT -> Alpaca -> Yahoo -> yfinance).")
            # 1. Tastytrade DXLink batch
            tt_quotes = self._tastytrade_quotes_batch(missing)
            for s, qd in tt_quotes.items():
                qd.source = f"{qd.source}_EMERGENCY_FALLBACK"
                results[s] = qd
            still_missing = [s for s in missing if s not in results]

            # 2. Alpaca snapshots batch
            if still_missing and self.alpaca_breaker.is_available():
                alp_quotes = self._fetch_alpaca_snapshots_batch(still_missing)
                for s, qd in alp_quotes.items():
                    qd.source = f"{qd.source}_EMERGENCY_FALLBACK"
                    results[s] = qd
                still_missing = [s for s in still_missing if s not in results]

            # 3. Yahoo Direct REST batch
            if still_missing:
                yahoo_quotes = self._fetch_yahoo_direct_batch(still_missing)
                for s, qd in yahoo_quotes.items():
                    qd.source = f"{qd.source}_EMERGENCY_FALLBACK"
                    results[s] = qd
                still_missing = [s for s in still_missing if s not in results]

            # 4. yfinance fast_info
            if still_missing:
                for s in still_missing[:10]:
                    q_yf = self._call_bounded(self._fetch_yfinance_fast, s)
                    if q_yf:
                        q_yf.source = f"{q_yf.source}_EMERGENCY_FALLBACK"
                        results[s] = q_yf
                still_missing = [s for s in still_missing if s not in results]

            # 5. Safety net: fallback to surveillance batch and cached quotes within stale_max
            if still_missing:
                wl_quotes = self.get_watchlist_quotes_batch(still_missing)
                for s, qd in wl_quotes.items():
                    if qd and qd.last_price > 0:
                        results[s] = qd
                still_missing = [s for s in still_missing if s not in results]

            if still_missing:
                for s in still_missing:
                    with self._cache_lock:
                        cached_exec = self._cache_execution.get(s)
                    if cached_exec and (now - cached_exec[0] < self.stale_max):
                        qd = cached_exec[1]
                        if not str(qd.source).endswith("_STALE"):
                            qd = QuoteData(**{**qd.to_dict(), "source": f"{qd.source}_STALE"})
                        results[s] = qd
                    else:
                        st = self._stale_surveillance(s)
                        if st:
                            results[s] = st

            with self._cache_lock:
                for s in missing:
                    if s in results:
                        self._cache_execution[s] = (now, results[s])

        return results

    # =========================================================================
    # 2. BROAD MARKET INDEX CHANNEL (SCHWAB -> TASTYTRADE DXLINK -> YAHOO)
    # =========================================================================
    def get_index_quote(self, symbol: str, prefer_schwab: bool = True,
                        include_invalid: bool = False) -> Optional[QuoteData]:
        """
        Fetch broad market indices (VIX, SPX, NDX, RUT, etc.).
        Hierarchy: Schwab ($SPX/$NDX/$VIX) -> Tastytrade DXLink (SPX/NDX/VIX) -> Yahoo Direct REST -> yfinance.
        Shared 30s cache across all threads.
        """
        clean_sym = self._clean_symbol(symbol)
        now = time.time()

        display_qd = None
        with self._cache_lock:
            cached = self._cache_index.get(clean_sym)
            if cached and (now - cached[0] < self.ttl_index):
                if self.quote_valid(cached[1]):
                    return cached[1]
                display_qd = cached[1]

        ticker_lock = self._get_ticker_lock(f"idx_{clean_sym}")
        with ticker_lock:
            with self._cache_lock:
                cached = self._cache_index.get(clean_sym)
                if cached and (now - cached[0] < self.ttl_index):
                    if self.quote_valid(cached[1]):
                        return cached[1]
                    display_qd = display_qd or cached[1]

            # 1. Schwab live index quote ($SPX / $NDX / $VIX) unless caller skipped it or screener holds Schwab
            if prefer_schwab and self.schwab_breaker.is_available():
                try:
                    from src.tracking.screener_gate import is_screener_busy
                    screener_active = is_screener_busy()
                except Exception:
                    screener_active = False

                if not screener_active:
                    try:
                        from src.clients.schwab_client import get_realtime_quote as schwab_get_rt
                        sq = schwab_get_rt(clean_sym)
                        if sq and sq.get("last_price") and float(sq["last_price"]) > 0:
                            qd = QuoteData(
                                symbol=clean_sym,
                                last_price=float(sq["last_price"]),
                                bid=float(sq.get("bid") or 0.0),
                                ask=float(sq.get("ask") or 0.0),
                                open=float(sq.get("open") or 0.0),
                                high=float(sq.get("high") or 0.0),
                                low=float(sq.get("low") or 0.0),
                                close=float(sq.get("close") or 0.0),
                                volume=int(sq.get("volume") or 0),
                                net_change=float(sq.get("net_change") or 0.0),
                                net_percent_change=float(sq.get("net_percent_change") or 0.0),
                                source="SCHWAB",
                                timestamp=now,
                                **_schwab_provenance(sq, index=True),
                                is_extended_hours=bool(sq.get("is_extended_hours", False)),
                            )
                            if self.quote_triggerable(qd, now=now):
                                with self._cache_lock:
                                    self._cache_index[clean_sym] = (now, qd)
                                self.schwab_breaker.record_success()
                                return qd
                            display_qd = display_qd or qd
                    except Exception as e:
                        logger.debug(f"[IndexChannel:{clean_sym}] Schwab index quote failed: {e}")

            # 2. Tastytrade DXLink live index quote (SPX / NDX / VIX), then Yahoo. An invalid
            # first-provider value is display-only and must not block a fresh fallback.
            for fetcher in (
                lambda s: self._fetch_tastytrade_quote(s) if self.tastytrade_breaker.is_available() else None,
                lambda s: self._fetch_yahoo_direct(s, is_index=True),
            ):
                try:
                    candidate = fetcher(clean_sym)
                except Exception:
                    candidate = None
                if candidate and self.quote_triggerable(candidate, now=now):
                    with self._cache_lock:
                        self._cache_index[clean_sym] = (now, candidate)
                    return candidate
                if candidate and (display_qd is None or (not self.quote_valid(display_qd) and self.quote_valid(candidate))):
                    display_qd = candidate

            if display_qd is None or not self.quote_valid(display_qd):
                qd_yf = self._fetch_yfinance_fast(f"^{clean_sym}")
                if qd_yf:
                    display_qd = qd_yf

            if self.quote_valid(display_qd):
                with self._cache_lock:
                    self._cache_index[clean_sym] = (now, display_qd)
                return display_qd

        return display_qd if include_invalid else None

    # =========================================================================
    # 3. SURVEILLANCE & WATCHLIST CHANNEL (SPLIT ACROSS NON-SCHWAB)
    # =========================================================================
    def get_watchlist_quote(self, symbol: str, prefer_schwab: bool = False,
                            include_invalid: bool = False) -> Optional[QuoteData]:
        """Fetch a surveillance quote. Invalid/stale quotes are omitted unless include_invalid=True."""
        clean_sym = self._clean_symbol(symbol)
        if not clean_sym:
            return None

        if self._is_index(clean_sym):
            q_idx = self.get_index_quote(clean_sym, include_invalid=include_invalid)
            if include_invalid:
                return q_idx
            return q_idx if self.quote_valid(q_idx) else None

        now = time.time()
        ttl = self.effective_surveillance_ttl
        display_qd = None
        with self._cache_lock:
            cached = self._cache_surveillance.get(clean_sym)
            if cached and (now - cached[0] < ttl):
                if self.quote_valid(cached[1]):
                    return cached[1]
                display_qd = cached[1]

        with self._cache_lock:
            neg_hit = now - self._neg_cache.get(clean_sym, 0.0) < self.ttl_negative
        if neg_hit:
            if include_invalid:
                return display_qd or self._stale_surveillance(clean_sym)
            return None

        # This is a 23-hour market. A stale cached quote remains useful for display, but it must
        # not suppress fresh overnight provider checks or arm a level.
        if display_qd is None and not self.is_market_hours():
            display_qd = self._stale_surveillance(clean_sym)

        # Primary Broker Real-Time Route (Schwab) for high precision when prefer_schwab=True
        if prefer_schwab:
            try:
                from src.tracking.screener_gate import is_screener_busy
                from src.tracking.research_gate import is_research_active
                screener_busy = is_screener_busy() or is_research_active()
            except Exception:
                screener_busy = False

            if not screener_busy and self.schwab_breaker.is_available():
                try:
                    from src.clients.schwab_client import get_realtime_quote as schwab_get_rt
                    schwab_sym = self._format_for_schwab(clean_sym)
                    sq = schwab_get_rt(schwab_sym)
                    if sq and sq.get("last_price") and float(sq["last_price"]) > 0:
                        qd = QuoteData(
                            symbol=clean_sym,
                            last_price=float(sq["last_price"]),
                            bid=float(sq.get("bid") or 0.0),
                            ask=float(sq.get("ask") or 0.0),
                            open=float(sq.get("open") or 0.0),
                            high=float(sq.get("high") or 0.0),
                            low=float(sq.get("low") or 0.0),
                            close=float(sq.get("close") or 0.0),
                            volume=int(sq.get("volume") or 0),
                            net_change=float(sq.get("net_change") or 0.0),
                            net_percent_change=float(sq.get("net_percent_change") or 0.0),
                            source="SCHWAB",
                            timestamp=now,
                            **_schwab_provenance(sq),
                            is_extended_hours=bool(sq.get("is_extended_hours", False)),
                        )
                        if self.quote_triggerable(qd, now=now):
                            with self._cache_lock:
                                self._cache_surveillance[clean_sym] = (now, qd)
                                self._neg_cache.pop(clean_sym, None)
                            return qd
                        display_qd = qd
                except Exception as e_schwab:
                    logger.debug(f"[WatchlistQuote:{clean_sym}] Schwab direct quote skipped/failed: {e_schwab}")

        # Secondary / Surveillance hierarchy: Tastytrade -> Alpaca -> Yahoo -> yfinance.
        # A stale or wide first-provider quote is kept for display, but must not stop fallback
        # providers from supplying a fresh triggerable price.
        qd, first_display = self._first_triggerable(clean_sym, now, with_yfinance=True)
        if display_qd is None or (first_display and not self.quote_valid(display_qd) and self.quote_valid(first_display)):
            display_qd = first_display or display_qd
        usable = qd or (display_qd if self.quote_valid(display_qd) else None)
        with self._cache_lock:
            if usable:
                self._cache_surveillance[clean_sym] = (now, usable)
                self._neg_cache.pop(clean_sym, None)
            else:
                self._neg_cache[clean_sym] = now
        if include_invalid:
            return usable or display_qd or self._stale_surveillance(clean_sym)
        return usable

    def get_watchlist_quotes_batch(self, symbols: List[str], prefer_schwab: bool = False,
                                   include_invalid: bool = False) -> Dict[str, QuoteData]:
        """
        High-throughput batch quotes for watchlist stalking (10–100 tickers).
        Runs via concurrent Yahoo Direct REST workers, Alpaca snapshots, and Tastytrade.
        ZERO impact on Schwab connection unless prefer_schwab=True.
        Invalid/stale quotes are omitted unless include_invalid=True for a display-aware caller.
        """
        results: Dict[str, QuoteData] = {}
        display_candidates: Dict[str, QuoteData] = {}
        if not symbols:
            return results

        clean_syms = list(dict.fromkeys(self._clean_symbol(s) for s in symbols if s))
        now = time.time()
        ttl = self.effective_surveillance_ttl
        to_fetch: List[str] = []

        with self._cache_lock:
            for s in clean_syms:
                cache = self._cache_index if self._is_index(s) else self._cache_surveillance
                cache_ttl = self.ttl_index if self._is_index(s) else ttl
                cached = cache.get(s)
                if cached and (now - cached[0] < cache_ttl) and self.quote_valid(cached[1]):
                    results[s] = cached[1]
                else:
                    to_fetch.append(s)

        if not to_fetch:
            return results

        # This is a 23-hour surveillance market: overnight prints are valid, but stale cache entries
        # are only display fallbacks. Never let them suppress a fresh provider lookup.

        # 0. Schwab API batch for equities/ETFs (only when prefer_schwab=True)
        if prefer_schwab:
            try:
                from src.tracking.screener_gate import is_screener_busy
                from src.tracking.research_gate import is_research_active
                screener_active = is_screener_busy() or is_research_active()
            except Exception:
                screener_active = False

            schwab_syms = [s for s in to_fetch if not self._is_index(s)]
            if schwab_syms and not screener_active and self.schwab_breaker.is_available():
                schwab_quotes = self._schwab_quotes(schwab_syms)
                with self._cache_lock:
                    for s, qd in schwab_quotes.items():
                        if self.quote_triggerable(qd, now=now):
                            self._cache_surveillance[s] = (now, qd)
                            results[s] = qd
                        else:
                            self._keep_best(display_candidates, s, qd)
                to_fetch = [s for s in to_fetch if s not in results]

            if not to_fetch:
                return results

        # 1. Tastytrade DXLink: secondary high-speed batch
        tt_syms = [x for x in to_fetch if not self._is_index(x)]
        if tt_syms and self.tastytrade_breaker.is_available():
            tt_quotes = self._tastytrade_quotes_batch(tt_syms)
            with self._cache_lock:
                for s_, qd in tt_quotes.items():
                    if self.quote_triggerable(qd, now=now):
                        self._cache_surveillance[s_] = (now, qd)
                        results[s_] = qd
                    else:
                        self._keep_best(display_candidates, s_, qd)
            to_fetch = [x for x in to_fetch if x not in results]
            if not to_fetch:
                return results

        if not to_fetch:
            return results

        # 2. Alpaca snapshots batch (secondary provider)
        alpaca_key = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
        alpaca_secret = os.getenv("ALPACA_SECRET_KEY")
        if alpaca_key and alpaca_secret and self.alpaca_breaker.is_available():
            alpaca_syms = [s for s in to_fetch if not self._is_index(s)]
            if alpaca_syms:
                alp_quotes = self._fetch_alpaca_snapshots_batch(alpaca_syms)
                with self._cache_lock:
                    for s, qd in alp_quotes.items():
                        if self.quote_triggerable(qd, now=now):
                            self._cache_surveillance[s] = (now, qd)
                            results[s] = qd
                        else:
                            self._keep_best(display_candidates, s, qd)
                to_fetch = [s for s in to_fetch if s not in results]

        if not to_fetch:
            return results

        # 3. Yahoo Direct REST (strictly last-resort fallback)
        # Cap concurrent Yahoo requests to avoid overwhelming network or hitting rate limits
        if self.yahoo_breaker.is_available():
            idx_syms = [s for s in to_fetch if self._is_index(s)]
            eq_missing = [s for s in to_fetch if not self._is_index(s)]
            yahoo_targets = idx_syms + eq_missing[:25]
            if yahoo_targets:
                yahoo_quotes = self._fetch_yahoo_direct_batch(yahoo_targets)
                with self._cache_lock:
                    for s, qd in yahoo_quotes.items():
                        if self.quote_triggerable(qd, now=now):
                            if self._is_index(s):
                                self._cache_index[s] = (now, qd)
                            else:
                                self._cache_surveillance[s] = (now, qd)
                            results[s] = qd
                        else:
                            self._keep_best(display_candidates, s, qd)
                to_fetch = [s for s in to_fetch if s not in results]

        # 4. No fresh quote anywhere: fall back to a valid-but-stale one (last close is a fine display price;
        # callers that arm levels still gate on quote_triggerable). Invalid quotes (synthetic wide mids, zero
        # books) are only exposed on request, and never cached.
        for s in list(to_fetch):
            if s in results:
                continue
            qd = display_candidates.get(s)
            if qd is not None and self.quote_valid(qd):
                results[s] = qd
                with self._cache_lock:
                    (self._cache_index if self._is_index(s) else self._cache_surveillance)[s] = (now, qd)
            elif include_invalid:
                qd = qd or (None if self._is_index(s) else self._stale_surveillance(s))
                if qd is not None:
                    results[s] = qd

        # Map back to whatever symbol representation the caller provided (e.g. BRK.B or BRK/B)
        for s in symbols:
            clean = self._clean_symbol(s)
            if clean in results and s not in results:
                results[s] = results[clean]

        return results

    # =========================================================================
    # 4. UNIFIED CONVENIENCE API (BACKWARD COMPATIBLE)
    # =========================================================================
    def get_quote(self, symbol: str, context: str = "execution") -> Optional[QuoteData]:
        """
        Unified QuoteData lookup across execution, index, and surveillance channels.
        Returns QuoteData with last_price, net_change, net_percent_change, volume, etc.
        """
        if not symbol:
            return None

        clean_sym = self._clean_symbol(symbol)
        if self._is_index(clean_sym):
            return self.get_index_quote(clean_sym)

        if context.lower() in ("intraday", "execution", "live", "trade"):
            q = self.get_live_execution_quote(clean_sym)
            if q and q.last_price > 0:
                return q

        return self.get_watchlist_quote(clean_sym)

    def get_price(self, symbol: str, context: str = "surveillance") -> Optional[float]:
        """
        Fast float price lookup.
        context="intraday" -> Schwab Execution Channel
        context="surveillance" (default) -> Non-Schwab Split Channel
        """
        if not symbol:
            return None

        clean_sym = self._clean_symbol(symbol)
        if self._is_index(clean_sym):
            q = self.get_index_quote(clean_sym)
            return q.last_price if q else None

        if context.lower() in ("intraday", "execution", "live", "trade"):
            q = self.get_live_execution_quote(clean_sym)
        else:
            q = self.get_watchlist_quote(clean_sym)

        return q.last_price if q else None

    def get_prices_batch(self, symbols: List[str], context: str = "surveillance") -> Dict[str, float]:
        """Batch float prices lookup."""
        if not symbols:
            return {}

        if context.lower() in ("intraday", "execution", "live", "trade"):
            quotes = self.get_live_execution_quotes_batch(symbols)
        else:
            quotes = self.get_watchlist_quotes_batch(symbols)

        return {s: q.last_price for s, q in quotes.items() if q and q.last_price > 0}

    @staticmethod
    def _quote_consistent(q: QuoteData) -> bool:
        """A last price outside the day's own high-low is a stale or mislabelled field (e.g. yesterday's close
        served as last). Extended-hours prints legitimately trade outside the regular range."""
        if q.is_extended_hours or _outside_rth(q.price_time) or not (q.low > 0 and q.high >= q.low):
            return True
        return q.low * 0.998 <= q.last_price <= q.high * 1.002

    def quote_triggerable(self, q: Optional[QuoteData], now: Optional[float] = None) -> bool:
        """Whether a quote may arm/trigger a level: a valid quote that is also fresh.

        Hours-old DXLink trades are real but stale; wide after-hours midpoints are not prices at all.
        """
        if not self.quote_valid(q) or q.price_basis == "stale_trade" or not q.price_time:
            return False
        return -30.0 <= (now or time.time()) - float(q.price_time) <= self.stale_max

    def quote_valid(self, q: Optional[QuoteData]) -> bool:
        """A genuine print/candle or a tight two-sided book, of any age (last close is a fine display price).

        Rejects synthetic wide/one-sided midpoints, zero-size books and unknown provenance. Age is a separate
        question answered by quote_triggerable().
        """
        if not q or q.last_price <= 0 or not self._quote_consistent(q):
            return False
        if q.price_basis not in ("trade", "stale_trade", "candle", "post_market", "regular_market", "quote_mid", "mark", "index_value"):
            return False
        if q.price_basis in ("quote_mid", "mark"):
            if not (q.bid > 0 and q.ask >= q.bid):
                return False
            mid = (q.bid + q.ask) / 2.0
            if mid <= 0 or (q.ask - q.bid) / mid * 100.0 > self.trigger_max_spread_pct:
                return False
            if not (q.bid * 0.995 <= q.last_price <= q.ask * 1.005):
                return False
        return True

    def format_quote_text(self, symbol: str) -> Optional[str]:
        """Format a comprehensive quote block for LLM prompts and deep research context."""
        clean_sym = self._clean_symbol(symbol)
        # A research or LLM quote is a decision input, not surveillance: take the broker quote first. The
        # surveillance route yields to the screener and falls to the lower-fidelity feeds.
        q = None
        for fetch in (self.get_live_execution_quote, self.get_watchlist_quote):
            cand = fetch(clean_sym)
            if cand and cand.last_price > 0 and self._quote_consistent(cand):
                q = cand
                break
            if cand and cand.last_price > 0:
                logger.warning(f"[{clean_sym}] {cand.source} quote {cand.last_price} outside its own day range "
                               f"{cand.low}-{cand.high}; discarded")
        if not q:
            return None

        day_range = f"{q.low:.2f} - {q.high:.2f}" if (q.low > 0 and q.high > 0) else "n/a"
        bid_ask = f"{q.bid:.2f} / {q.ask:.2f}" if (q.bid > 0 and q.ask > 0) else "n/a"
        vol_str = f"{q.volume:,}" if q.volume > 0 else "n/a"

        ext_tag = " (EXTENDED HOURS / AFTER HOURS)" if q.is_extended_hours else ""
        lines = [
            f"REAL-TIME QUOTE for {clean_sym} (source: {q.source}{ext_tag}):",
            f"- Last: {q.last_price:.2f}",
            f"- Bid/Ask: {bid_ask}",
            f"- Net Change: {q.net_change:+.2f} ({q.net_percent_change:+.2f}%)",
            f"- Day Range: {day_range}",
            f"- Open: {q.open:.2f}" if q.open > 0 else "- Open: n/a",
            f"- Previous Close: {q.close:.2f}" if q.close > 0 else "- Previous Close: n/a",
            f"- Volume: {vol_str}",
        ]

        # Enrich with Tastytrade IV Rank & 30d HV if available (works for equities, ETFs, and SPX/NDX/VIX)
        if q.iv_rank is None:
            tt_metrics = self.enrich_with_tastytrade_metrics([clean_sym])
            if clean_sym in tt_metrics:
                m = tt_metrics[clean_sym]
                q.iv_rank = m.get("iv_rank")
                q.iv_percentile = m.get("iv_percentile")
                q.hv30 = m.get("hv30")

        if q.iv_rank is not None or q.hv30 is not None:
            vol_parts = []
            if q.iv_rank is not None:
                vol_parts.append(f"IV Rank: {q.iv_rank:.1f}%")
            if q.iv_percentile is not None:
                vol_parts.append(f"IV Pct: {q.iv_percentile:.1f}%")
            if q.hv30 is not None:
                vol_parts.append(f"30d HV: {q.hv30:.1f}%")
            if vol_parts:
                lines.append(f"- Volatility Metrics (Tastytrade): {', '.join(vol_parts)}")

        return "\n".join(lines)

    # =========================================================================
    # LOW-LEVEL PROVIDER ADAPTERS (NON-SCHWAB)
    # =========================================================================
    def _fetch_yahoo_direct(self, symbol: str, is_index: bool = False) -> Optional[QuoteData]:
        """Direct query to Yahoo Finance v8 chart REST endpoint (~180–220ms, no API keys)."""
        if not self.yahoo_breaker.is_available():
            return None
        clean = self._clean_symbol(symbol)
        yahoo_sym = self._format_for_yahoo(symbol, is_index=is_index)

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        }
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sym}?interval=1m&range=1d&includePrePost=true"

        try:
            r = _YAHOO_SESSION.get(url, headers=headers, timeout=(_CONNECT_S, _READ_S))
            if r.status_code == 429 or r.status_code >= 500:
                self.yahoo_breaker.record_failure(f"HTTP {r.status_code}")
            elif r.status_code == 200:
                self.yahoo_breaker.record_success()
                data = r.json()
                res = data.get("chart", {}).get("result", [{}])[0]
                meta = res.get("meta", {})
                
                # Check extended hours / post market or latest intraday candle close
                post_px = meta.get("postMarketPrice")
                reg_px = meta.get("regularMarketPrice")
                latest_close = None
                latest_close_time = 0.0
                try:
                    closes = res.get("indicators", {}).get("quote", [{}])[0].get("close") or []
                    times = res.get("timestamp") or []
                    for ts, c in reversed(list(zip(times, closes))):
                        if c is not None and float(c) > 0:
                            latest_close = float(c)
                            latest_close_time = float(ts or 0.0)
                            break
                except Exception:
                    pass

                price = post_px or latest_close or reg_px
                if post_px:
                    price_time = _epoch_seconds(meta.get("postMarketTime") or latest_close_time or meta.get("regularMarketTime") or 0.0)
                    price_basis = "post_market"
                elif latest_close:
                    price_time = _epoch_seconds(latest_close_time)
                    price_basis = "candle"
                else:
                    price_time = _epoch_seconds(meta.get("regularMarketTime") or 0.0)
                    price_basis = "regular_market"
                is_ext = bool(post_px or (latest_close and reg_px and abs(latest_close - float(reg_px)) > 0.01))
                if price is not None and float(price) > 0:
                    px = float(price)
                    prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or px)
                    net_chg = round(px - prev_close, 2)
                    net_pct = round((net_chg / prev_close) * 100, 2) if prev_close > 0 else 0.0

                    return QuoteData(
                        symbol=clean,
                        last_price=px,
                        open=float(meta.get("regularMarketDayOpen") or 0.0),
                        high=float(meta.get("regularMarketDayHigh") or 0.0),
                        low=float(meta.get("regularMarketDayLow") or 0.0),
                        close=prev_close,
                        volume=int(meta.get("regularMarketVolume") or 0),
                        net_change=net_chg,
                        net_percent_change=net_pct,
                        source="YAHOO_DIRECT",
                        timestamp=time.time(),
                        price_time=price_time,
                        price_basis=price_basis,
                        is_extended_hours=is_ext,
                    )
        except Exception as e:
            logger.debug(f"Yahoo Direct query failed for {symbol}: {e}")
            self.yahoo_breaker.record_failure(str(e))

        return None

    def _fetch_yahoo_direct_batch(self, symbols: List[str]) -> Dict[str, QuoteData]:
        """Fetch multiple symbols concurrently via Yahoo Direct REST."""
        results: Dict[str, QuoteData] = {}
        if not symbols:
            return results

        futures = {
            self._surveillance_executor.submit(self._fetch_yahoo_direct, sym): sym
            for sym in symbols
        }
        try:
            for fut in concurrent.futures.as_completed(futures, timeout=10.0):
                sym = futures[fut]
                try:
                    qd = fut.result()
                    if qd and qd.last_price > 0:
                        results[sym] = qd
                except Exception as e:
                    logger.debug(f"Yahoo concurrent worker error for {sym}: {e}")
        except concurrent.futures.TimeoutError:
            for f, sym in futures.items():
                if f.done() and not f.cancelled():
                    try:
                        qd = f.result()
                        if qd and qd.last_price > 0:
                            results[sym] = qd
                    except Exception:
                        pass
                else:
                    f.cancel()
            logger.warning(f"Yahoo batch deadline hit: {len(results)}/{len(symbols)} returned")

        return results

    def _fetch_alpaca_snapshot_single(self, symbol: str) -> Optional[QuoteData]:
        """Single symbol via the snapshot endpoint (sanity-checked against bid/ask)."""
        if self._is_index(symbol) or not self.alpaca_breaker.is_available():
            return None
        return self._fetch_alpaca_snapshots_batch([symbol]).get(self._clean_symbol(symbol))

    def _fetch_alpaca_snapshots_batch(self, symbols: List[str]) -> Dict[str, QuoteData]:
        """Fetch multiple symbols in a single request from Alpaca snapshots."""
        results: Dict[str, QuoteData] = {}
        alpaca_key = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
        alpaca_secret = os.getenv("ALPACA_SECRET_KEY")
        if not alpaca_key or not alpaca_secret or not symbols:
            return results

        clean_syms = list(dict.fromkeys(self._format_for_alpaca(s) for s in symbols if not self._is_index(s)))
        if not clean_syms:
            return results

        base_url = "https://data.alpaca.markets/v2"
        headers = {"APCA-API-KEY-ID": alpaca_key, "APCA-API-SECRET-KEY": alpaca_secret}

        # Chunk into slices of 50
        for i in range(0, len(clean_syms), 50):
            if not self.alpaca_breaker.is_available():
                logger.debug("Alpaca circuit breaker unavailable; aborting remaining snapshot chunks.")
                break
            chunk = clean_syms[i : i + 50]
            syms_param = ",".join(chunk)
            url = f"{base_url}/stocks/snapshots?symbols={syms_param}"
            try:
                r = _ALPACA_SESSION.get(url, headers=headers, timeout=(_CONNECT_S, _READ_S))
                if r.status_code == 429 or r.status_code >= 500:
                    self.alpaca_breaker.record_failure(f"HTTP {r.status_code}")
                    if not self.alpaca_breaker.is_available():
                        break
                elif r.status_code == 200:
                    self.alpaca_breaker.record_success()
                    data = r.json()
                    for sym, snap in data.items():
                        trade = snap.get("latestTrade") or {}
                        quote = snap.get("latestQuote") or {}
                        daily = snap.get("dailyBar") or {}
                        prev = snap.get("prevDailyBar") or {}

                        trade_px = float(trade.get("p") or 0.0)
                        bp, ap = float(quote.get("bp") or 0.0), float(quote.get("ap") or 0.0)
                        bs, asksz = float(quote.get("bs") or 0.0), float(quote.get("as") or 0.0)
                        trade_ts = _iso_epoch_seconds(trade.get("t"))
                        valid_book = bp > 0 and ap >= bp
                        mid = (bp + ap) / 2.0 if valid_book else 0.0
                        tight_book = bool(
                            valid_book and mid > 0 and bs > 0 and asksz > 0
                            and (ap - bp) / mid * 100.0 <= self.trigger_max_spread_pct
                        )
                        now = time.time()
                        fresh_trade = trade_px > 0 and trade_ts and now - trade_ts <= self.stale_max
                        if fresh_trade:
                            px, price_time, basis = trade_px, trade_ts, "trade"
                        elif tight_book:
                            px, price_time, basis = mid, now, "quote_mid"
                        elif trade_px > 0:
                            px, price_time, basis = trade_px, trade_ts, "stale_trade"
                        elif valid_book:
                            px, price_time, basis = mid, 0.0, "wide_mid"
                        else:
                            px, price_time, basis = float(quote.get("ap") or quote.get("bp") or 0.0), 0.0, "quote_one_sided"
                        if px and float(px) > 0:
                            px = float(px)
                            close_p = float(prev.get("c") or px)
                            net_c = round(px - close_p, 2)
                            net_p = round((net_c / close_p) * 100, 2) if close_p > 0 else 0.0

                            clean_sym = self._clean_symbol(sym)
                            qd = QuoteData(
                                symbol=clean_sym,
                                last_price=px,
                                bid=bp,
                                ask=ap,
                                open=float(daily.get("o") or 0.0),
                                high=float(daily.get("h") or 0.0),
                                low=float(daily.get("l") or 0.0),
                                close=close_p,
                                volume=int(daily.get("v") or 0),
                                net_change=net_c,
                                net_percent_change=net_p,
                                source="ALPACA",
                                timestamp=now,
                                price_time=float(price_time or 0.0),
                                price_basis=basis,
                                is_extended_hours=_outside_rth(float(price_time or 0.0) or now),
                            )
                            results[clean_sym] = qd
                            if sym != clean_sym:
                                results[sym] = qd
            except Exception as e:
                logger.debug(f"Alpaca snapshot chunk failed: {e}")
                self.alpaca_breaker.record_failure(str(e))
                if not self.alpaca_breaker.is_available():
                    break
                continue

        return results

    def _fetch_yfinance_fast(self, symbol: str) -> Optional[QuoteData]:
        """Last-resort fallback via yfinance fast_info."""
        try:
            # pyrefly: ignore [missing-import]
            import yfinance as yf

            t = yf.Ticker(symbol.replace(".", "-").replace("/", "-"))
            fi = t.fast_info
            px = fi.get("last_price")
            if px and float(px) > 0:
                clean = self._clean_symbol(symbol)
                prev_c = float(fi.get("previous_close") or px)
                return QuoteData(
                    symbol=clean,
                    last_price=float(px),
                    bid=float(fi.get("bid") or 0.0),
                    ask=float(fi.get("ask") or 0.0),
                    open=float(fi.get("open") or 0.0),
                    high=float(fi.get("day_high") or 0.0),
                    low=float(fi.get("day_low") or 0.0),
                    close=prev_c,
                    volume=int(fi.get("last_volume") or 0),
                    net_change=round(float(px) - prev_c, 2),
                    net_percent_change=round(((float(px) - prev_c) / prev_c) * 100, 2) if prev_c > 0 else 0.0,
                    source="YFINANCE",
                    timestamp=time.time(),
                    price_basis="regular_market",  # last price of unknown age: valid for display, never fresh
                )
        except Exception as e:
            logger.debug(f"yfinance fallback failed for {symbol}: {e}")

        return None

    def _tastytrade_quotes_batch(self, symbols: List[str]) -> Dict[str, QuoteData]:
        """One DXLink websocket for many symbols (equities, ETFs, and cash indices SPX/NDX/VIX)."""
        syms = [s for s in dict.fromkeys(symbols) if s]
        if not syms or not self.tastytrade_breaker.is_available():
            return {}
        out: Dict[str, QuoteData] = {}
        try:
            from src.clients.tastytrade_client import get_tastytrade_client
            client = get_tastytrade_client()

            # DXLink requires symbols formatted like BRK/B rather than BRK.B
            sym_map = {self._format_for_dxlink(s): s for s in syms}
            dx_syms = list(sym_map.keys())

            # Chunk into slices of max 120 symbols to keep DXLink websocket nimble
            chunk_size = 120
            for i in range(0, len(dx_syms), chunk_size):
                if not self.tastytrade_breaker.is_available():
                    break
                chunk = dx_syms[i : i + chunk_size]
                fut = self._slow_executor.submit(client.get_realtime_quotes_batch, chunk, 6.0)
                try:
                    raw = fut.result(timeout=9.0)
                except Exception as e_chunk:
                    logger.debug(f"Tastytrade chunk timeout/error: {e_chunk}")
                    self.tastytrade_breaker.record_failure(str(e_chunk))
                    break

                for dx_sym, q in (raw or {}).items():
                    orig_sym = sym_map.get(dx_sym) or sym_map.get(dx_sym.replace("/", ".")) or dx_sym
                    px = float(q.get("last_price") or q.get("price") or 0.0)
                    if px <= 0:
                        continue
                    prev = float(q.get("prev_close") or 0.0)
                    qd = QuoteData(
                        symbol=orig_sym,
                        last_price=px,
                        bid=float(q.get("bid") or 0.0),
                        ask=float(q.get("ask") or 0.0),
                        open=float(q.get("open") or 0.0),
                        high=float(q.get("high") or 0.0),
                        low=float(q.get("low") or 0.0),
                        close=prev,
                        volume=int(q.get("volume") or 0),
                        net_change=round(px - prev, 4) if prev else 0.0,
                        net_percent_change=round((px - prev) / prev * 100.0, 4) if prev else 0.0,
                        source="TASTYTRADE",
                        timestamp=time.time(),
                        price_time=float(q.get("price_time") or 0.0),
                        price_basis=str(q.get("price_basis") or ""),
                        is_extended_hours=bool(q.get("is_extended_hours", False)),
                    )
                    out[orig_sym] = qd
                    if dx_sym != orig_sym:
                        out[dx_sym] = qd

            if out:
                self.tastytrade_breaker.record_success()
            if time.time() - getattr(self, "_tt_log_at", 0.0) > 60.0:
                self._tt_log_at = time.time()
                logger.info(f"Tastytrade DXLink batch: {len(out)}/{len(syms)} symbols quoted")
        except Exception as e:
            logger.debug(f"Tastytrade batch quote failed for {syms[:5]}: {e}")
            self.tastytrade_breaker.record_failure(str(e))
        return out

    def _fetch_tastytrade_quote(self, symbol: str) -> Optional[QuoteData]:
        return self._tastytrade_quotes_batch([symbol]).get(symbol)

    def enrich_with_tastytrade_metrics(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Fetch Tastytrade institutional volatility metrics (IV Rank, IV Pct, HV30)."""
        if not symbols or not self.tastytrade_breaker.is_available():
            return {}
        try:
            from src.clients.tastytrade_client import get_tastytrade_client
            client = get_tastytrade_client()
            items = client.get_market_metrics(symbols)
            results = {}
            for it in items:
                sym = it.get("symbol")
                if not sym:
                    continue
                ivr = it.get("implied-volatility-index-rank")
                ivp = it.get("implied-volatility-percentile")
                hv = it.get("historical-volatility-30-day")

                def _to_flt(val):
                    try:
                        return float(val) if val is not None else None
                    except (ValueError, TypeError):
                        return None

                ivr_f = _to_flt(ivr)
                ivp_f = _to_flt(ivp)
                hv_f = _to_flt(hv)
                results[sym] = {
                    "iv_rank": round(ivr_f * 100, 1) if ivr_f is not None and ivr_f <= 1.0 else (round(ivr_f, 1) if ivr_f else None),
                    "iv_percentile": round(ivp_f * 100, 1) if ivp_f is not None and ivp_f <= 1.0 else (round(ivp_f, 1) if ivp_f else None),
                    "hv30": round(hv_f * 100, 1) if hv_f is not None and hv_f <= 1.0 else (round(hv_f, 1) if hv_f else None),
                }
            self.tastytrade_breaker.record_success()
            return results
        except Exception as e:
            logger.debug(f"Tastytrade market metrics fetch failed: {e}")
            self.tastytrade_breaker.record_failure(str(e))
            return {}


# Global singleton instance
quote_router = QuoteRouter()


def get_quote_router() -> QuoteRouter:
    return quote_router
