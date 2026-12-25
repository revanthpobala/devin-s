"""Schwab quotes must say where the price came from, so yesterday's close or a zero-size mark cannot trigger."""
import time

from src.clients import schwab_client as sc
from src.clients.quote_router import QuoteData, QuoteRouter, _schwab_provenance


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _fetch(monkeypatch, quote, regular=None, extended=None):
    body = {"SPXC": {"quote": quote, "regular": regular or {}, "extended": extended or {}}}
    client = type("C", (), {"get_quotes": lambda self, chunk: _Resp(body)})()
    monkeypatch.setattr(sc, "get_schwab_client", lambda force_new=False: client)
    monkeypatch.setattr("src.clients.net_health.link_up", lambda: True)
    monkeypatch.setattr(sc, "_SCHWAB_429_COOLDOWN_UNTIL", 0.0)
    sc._QUOTE_CACHE.clear()
    return sc.get_realtime_quotes_batch(["SPXC"])["SPXC"]


def test_mark_carries_times_sizes_and_source(monkeypatch):
    now_ms = int(time.time() * 1000)
    q = _fetch(monkeypatch, {"mark": 140.6, "lastPrice": 140.5, "bidPrice": 140.55, "askPrice": 140.65,
                             "bidSize": 3, "askSize": 5, "quoteTime": now_ms, "tradeTime": now_ms - 5000})
    assert (q["price_source"], q["last_price"], q["bid_size"], q["ask_size"]) == ("mark", 140.6, 3, 5)
    assert q["quote_time"] == now_ms and q["trade_time"] == now_ms - 5000


def test_prev_close_fallback_is_labelled_and_never_triggers(monkeypatch):
    q = _fetch(monkeypatch, {"closePrice": 140.62, "quoteTime": int(time.time() * 1000)})
    assert q["price_source"] == "prev_close"
    prov = _schwab_provenance(q)
    assert prov["price_basis"] == "stale_trade"
    r = QuoteRouter()
    assert not r.quote_triggerable(QuoteData(symbol="SPXC", last_price=q["last_price"], **prov))


def test_regular_last_uses_the_regular_trade_time(monkeypatch):
    q = _fetch(monkeypatch, {"quoteTime": 1}, regular={"regularMarketLastPrice": 140.1, "regularMarketTradeTime": 99})
    assert q["price_source"] == "regular_last" and q["trade_time"] == 99


def test_extended_last_beats_prev_close_and_uses_extended_book_and_time(monkeypatch):
    q = _fetch(
        monkeypatch,
        {"closePrice": 140.0, "quoteTime": 1, "bidPrice": 139.9, "askPrice": 140.1},
        extended={"lastPrice": 141.2, "tradeTime": 55, "bidPrice": 141.1, "askPrice": 141.3,
                  "bidSize": 2, "askSize": 3},
    )
    assert q["price_source"] == "ext_last" and q["trade_time"] == 55
    assert (q["bid"], q["ask"], q["bid_size"], q["ask_size"]) == (141.1, 141.3, 2, 3)
    assert q["is_extended_hours"] is True


def test_zero_size_mark_is_not_a_price_and_sized_mark_is():
    now_ms = int(time.time() * 1000)
    base = {"price_source": "mark", "quote_time": now_ms}
    assert _schwab_provenance({**base, "bid_size": 0, "ask_size": 4})["price_basis"] == "wide_mid"
    assert _schwab_provenance({**base, "bid_size": 2, "ask_size": 4})["price_basis"] == "mark"
    assert _schwab_provenance(base)["price_basis"] == "mark"


def test_last_price_is_a_trade_stamped_with_trade_time_and_index_has_its_own_basis():
    t0 = 1_796_700_000_000
    sq = {"price_source": "last", "quote_time": t0, "trade_time": t0 + 4000}
    assert _schwab_provenance(sq) == {"price_time": t0 / 1000 + 4, "price_basis": "trade"}
    assert _schwab_provenance({"price_source": "mark", "quote_time": t0}, index=True) == {
        "price_time": t0 / 1000, "price_basis": "index_value"}


def test_cached_stale_quote_during_cooldown_is_display_only():
    prov = _schwab_provenance({"price_source": "mark", "quote_time": int(time.time() * 1000), "stale": True})
    assert prov["price_basis"] == "stale_trade"
