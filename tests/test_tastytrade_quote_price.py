"""A DXLink Summary event alone (prevDayClosePrice) must never be reported as the live price."""
import json
import sys
import time
import types

from src.clients.tastytrade_client import TastytradeClient


class _FakeWS:
    def __init__(self, feed):
        self._msgs = [{"type": "AUTH_STATE", "state": "AUTHORIZED"}, {"type": "CHANNEL_OPENED"},
                      {"type": "FEED_DATA", "data": feed}]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, _):
        pass

    async def recv(self):
        if self._msgs:
            return json.dumps(self._msgs.pop(0))
        raise TimeoutError


def _quotes(monkeypatch, feed):
    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=lambda *a, **k: _FakeWS(feed)))
    client = TastytradeClient.__new__(TastytradeClient)
    import threading
    client._lock = threading.Lock()
    monkeypatch.setattr(client, "_get_quote_token", lambda: {"dxlink-url": "wss://x", "token": "t"}, raising=False)
    return client.get_realtime_quotes_batch(["AMZN"], timeout=0.5)


def test_summary_only_is_not_a_price(monkeypatch):
    feed = ["Summary", ["AMZN", 250.69, 264.78, 271.49, 263.94]]
    assert "AMZN" not in _quotes(monkeypatch, feed)


def test_trade_price_wins_over_prev_close(monkeypatch):
    feed = ["Summary", ["AMZN", 250.69, 264.78, 271.49, 263.94], "Trade", ["AMZN", int(time.time() * 1000), 268.71, 62758355, False]]
    q = _quotes(monkeypatch, feed)["AMZN"]
    assert q["last_price"] == 268.71 and q["prev_close"] == 250.69
    assert q["price_basis"] == "trade" and q["price_time"] > 0


def test_nan_quote_does_not_short_circuit_before_trade(monkeypatch):
    """Cash indices (NDX/VIX) emit Quote(NaN, NaN) on DXLink before Trade arrives; _done() must keep waiting."""
    class _TwoFrameWS(_FakeWS):
        def __init__(self):
            self._msgs = [
                {"type": "AUTH_STATE", "state": "AUTHORIZED"},
                {"type": "CHANNEL_OPENED"},
                {"type": "FEED_DATA", "data": ["Quote", ["NDX", "NaN", "NaN", "NaN", "NaN"], "Summary", ["NDX", 27065.4, 27200.0, 27500.0, 27100.0]]},
                {"type": "FEED_DATA", "data": ["Trade", ["NDX", int(time.time() * 1000), 27450.5, 0, False]]},
            ]

    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=lambda *a, **k: _TwoFrameWS()))
    client = TastytradeClient.__new__(TastytradeClient)
    import threading
    client._lock = threading.Lock()
    monkeypatch.setattr(client, "_get_quote_token", lambda: {"dxlink-url": "wss://x", "token": "t"}, raising=False)
    q = client.get_realtime_quotes_batch(["NDX"], timeout=1.0)["NDX"]
    assert q["last_price"] == 27450.5 and q["prev_close"] == 27065.4


def test_stale_trade_stays_tagged_stale_and_wide_mid_is_not_live(monkeypatch):
    old_ms = int((time.time() - 3600) * 1000)
    feed = [
        "Quote", ["AMZN", 132.0, 7.0, 139.0, 4.0],
        "Trade", ["AMZN", old_ms, 135.69, 10, True],
    ]
    q = _quotes(monkeypatch, feed)["AMZN"]
    assert q["price_basis"] == "stale_trade" and q["price_time"] == old_ms / 1000.0


def test_tight_two_sided_book_is_a_fresh_mid_when_no_print_exists(monkeypatch):
    feed = ["Quote", ["AMZN", 135.60, 7.0, 135.80, 4.0]]
    q = _quotes(monkeypatch, feed)["AMZN"]
    assert q["price_basis"] == "quote_mid" and q["last_price"] == 135.7 and q["price_time"] > 0
