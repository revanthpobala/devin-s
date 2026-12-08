import threading
import time
from datetime import datetime, timezone

from src.clients.quote_router import QuoteData, QuoteRouter


def _router():
    r = QuoteRouter()
    r.schwab_breaker.force_cooldown(60, "test")
    r._fetch_alpaca_snapshot_single = lambda s: None
    r._schwab_quotes = lambda syms: {}
    r._schwab_quote = lambda s: None
    r._fetch_tastytrade_quote = lambda s: None
    return r


def test_hanging_yfinance_is_bounded_and_negative_cached():
    r = _router()
    r._fetch_yahoo_direct = lambda s, is_index=False: None
    r._fetch_yfinance_fast = lambda s: threading.Event().wait(10)
    r.slow_timeout = 0.3
    t = time.time()
    assert r.get_watchlist_quote("ZZZZ") is None
    assert time.time() - t < 2
    t = time.time()
    assert r.get_watchlist_quote("ZZZZ") is None
    assert time.time() - t < 0.1


def test_stale_quote_served_when_providers_fail(monkeypatch):
    # Pin the research gate: effective_surveillance_ttl reads the cross-process gate file, so a
    # research job running on this machine would raise the TTL to 90s and make the 60s-old seed
    # below look fresh. This test is about the stale path, not about machine state.
    monkeypatch.setattr("src.tracking.research_gate.is_research_active", lambda: False, raising=False)
    r = _router()
    r.is_market_hours = lambda: True
    r._fetch_yahoo_direct = lambda s, is_index=False: None
    r._fetch_yfinance_fast = lambda s: None
    r._cache_surveillance["AAPL"] = (time.time() - 60, QuoteData(symbol="AAPL", last_price=200.0, source="YAHOO_DIRECT"))
    assert r.get_watchlist_quote("AAPL") is None
    q = r.get_watchlist_quote("AAPL", include_invalid=True)
    assert q and q.last_price == 200.0 and q.source.endswith("_STALE")


def test_yahoo_breaker_skips_calls_when_open():
    r = QuoteRouter()
    r.yahoo_breaker.force_cooldown(60, "test")
    assert r._fetch_yahoo_direct("AAPL") is None


def test_alpaca_unknown_time_print_does_not_override_tight_mid(monkeypatch):
    from src.clients import quote_router

    r = QuoteRouter()
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")

    class Resp:
        status_code = 200

        def json(self):
            return {"AAPL": {"latestTrade": {"p": 361.26}, "latestQuote": {"bp": 342.8, "bs": 2, "ap": 343.0, "as": 3},
                             "dailyBar": {}, "prevDailyBar": {"c": 341.27}}}

    monkeypatch.setattr(quote_router._ALPACA_SESSION, "get", lambda *a, **k: Resp())
    q = r._fetch_alpaca_snapshot_single("AAPL")
    assert q and abs(q.last_price - 342.9) < 0.01


def test_trigger_quotes_reject_stale_impossible_and_wide_mid():
    r = QuoteRouter()
    now = time.time()
    fresh = QuoteData(symbol="SPXC", last_price=140.6, low=140.1, high=145.8,
                      price_time=now, price_basis="trade")
    assert r.quote_triggerable(fresh, now=now)
    rth_now = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc).timestamp()  # Monday 15:00 ET
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=135.69, low=140.1, high=145.8,
                                             price_time=rth_now, price_basis="trade"), now=rth_now)
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=140.6, low=140.1, high=145.8,
                                             price_time=now - 3600, price_basis="stale_trade"), now=now)
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=135.5, bid=132.0, ask=139.0,
                                             price_time=now, price_basis="quote_mid"), now=now)
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=140.6, price_basis="trade"), now=now)
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=140.6, price_time=now, price_basis=""), now=now)
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=140.6, price_time=now, price_basis="stale_trade"), now=now)


def test_stale_tastytrade_quote_does_not_block_fresh_yahoo_fallback(monkeypatch):
    r = QuoteRouter()
    now = time.time()
    stale_tt = QuoteData(symbol="SPXC", last_price=140.62, low=140.1, high=145.8,
                         source="TASTYTRADE", price_time=now - 3600, price_basis="stale_trade")
    fresh_yahoo = QuoteData(symbol="SPXC", last_price=140.61, low=140.1, high=145.8,
                            source="YAHOO_DIRECT", price_time=now, price_basis="candle")
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.setattr(r, "_tastytrade_quotes_batch", lambda syms: {"SPXC": stale_tt})
    monkeypatch.setattr(r, "_fetch_yahoo_direct_batch", lambda syms: {"SPXC": fresh_yahoo})
    out = r.get_watchlist_quotes_batch(["SPXC"])
    assert out["SPXC"].source == "YAHOO_DIRECT" and r.quote_triggerable(out["SPXC"], now=now)


def test_stale_index_quote_does_not_block_fresh_fallback(monkeypatch):
    r = QuoteRouter()
    now = time.time()
    stale_tt = QuoteData(symbol="SPX", last_price=7000.0, source="TASTYTRADE",
                         price_time=now - 3600, price_basis="stale_trade")
    fresh_yahoo = QuoteData(symbol="SPX", last_price=7001.0, source="YAHOO_DIRECT",
                            price_time=now, price_basis="candle")
    monkeypatch.setattr(r, "_fetch_tastytrade_quote", lambda sym: stale_tt)
    monkeypatch.setattr(r, "_fetch_yahoo_direct", lambda sym, is_index=False: fresh_yahoo)
    q = r.get_index_quote("SPX", prefer_schwab=False)
    assert q and q.source == "YAHOO_DIRECT"


def test_execution_fallback_skips_wide_book_for_fresh_provider(monkeypatch):
    r = QuoteRouter()
    r.schwab_breaker.force_cooldown(60, "test")
    now = time.time()
    wide = QuoteData(symbol="SPXC", last_price=144.355, bid=135.01, ask=153.7, source="TASTYTRADE",
                     price_time=0.0, price_basis="wide_mid")
    fresh = QuoteData(symbol="SPXC", last_price=140.6, source="YAHOO_DIRECT", price_time=now, price_basis="candle")
    monkeypatch.setattr(r, "_fetch_tastytrade_quote", lambda s: wide)
    monkeypatch.setattr(r, "_fetch_alpaca_snapshot_single", lambda s: None)
    monkeypatch.setattr(r, "_fetch_yahoo_direct", lambda s, is_index=False: fresh)
    q = r.get_live_execution_quote("SPXC")
    assert q and q.last_price == 140.6 and q.source.startswith("YAHOO_DIRECT")


def test_weekend_stale_but_real_close_is_still_served_but_never_triggers(monkeypatch):
    r = QuoteRouter()
    old = QuoteData(symbol="SPXC", last_price=140.62, low=140.1, high=145.8, source="YAHOO_DIRECT",
                    price_time=time.time() - 3 * 86400, price_basis="regular_market")
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.setattr(r, "_tastytrade_quotes_batch", lambda syms: {})
    monkeypatch.setattr(r, "_fetch_yahoo_direct_batch", lambda syms: {"SPXC": old})
    q = r.get_watchlist_quotes_batch(["SPXC"])["SPXC"]
    assert q.last_price == 140.62 and not r.quote_triggerable(q)


def test_invalid_batch_quote_is_hidden_unless_explicitly_requested(monkeypatch):
    r = QuoteRouter()
    wide_tt = QuoteData(symbol="SPXC", last_price=144.355, bid=135.01, ask=153.7,
                        source="TASTYTRADE", price_time=0.0, price_basis="wide_mid")
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.setattr(r, "_tastytrade_quotes_batch", lambda syms: {"SPXC": wide_tt})
    monkeypatch.setattr(r, "_fetch_yahoo_direct_batch", lambda syms: {})
    assert "SPXC" not in r.get_watchlist_quotes_batch(["SPXC"])
    assert "SPXC" in r.get_watchlist_quotes_batch(["SPXC"], include_invalid=True)


def test_alpaca_zero_size_book_is_not_a_fresh_mid(monkeypatch):
    class Resp:
        status_code = 200
        def json(self):
            return {"SPXC": {
                "latestTrade": {},
                "latestQuote": {"bp": 135.5, "bs": 0, "ap": 135.6, "as": 0},
                "dailyBar": {}, "prevDailyBar": {},
            }}

    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setattr("src.clients.quote_router._ALPACA_SESSION.get", lambda *a, **k: Resp())
    r = QuoteRouter()
    q = r._fetch_alpaca_snapshots_batch(["SPXC"])["SPXC"]
    assert q.price_basis == "wide_mid" and not r.quote_triggerable(q)


def test_tastytrade_batch_is_first_source_and_maps_change(monkeypatch):
    import src.clients.tastytrade_client as tt

    class Fake:
        def get_realtime_quotes_batch(self, syms, timeout=6.0):
            return {s: {"last_price": 110.0, "bid": 109.9, "ask": 110.1, "prev_close": 100.0,
                        "price_time": time.time(), "price_basis": "quote_mid"} for s in syms}

    monkeypatch.setattr(tt, "get_tastytrade_client", lambda: Fake())
    r = _router()
    r._fetch_alpaca_snapshots_batch = lambda syms: (_ for _ in ()).throw(AssertionError("alpaca not needed"))
    out = r.get_watchlist_quotes_batch(["AAA", "BBB"])
    assert out["AAA"].source == "TASTYTRADE" and out["AAA"].net_percent_change == 10.0
    assert set(out) == {"AAA", "BBB"}
