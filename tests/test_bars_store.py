"""bars_store yfinance fallback: engages when the Alpaca bulk path is down or credless, converts
symbols dot<->dash, keeps the same {ticker: [bars]} contract, and caches."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from src.tracking import bars_store


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setattr(bars_store, "_CACHE", {})
    monkeypatch.setattr(bars_store, "_ALPACA_DOWN_UNTIL", 0.0)
    # No Alpaca creds in the test environment: the bulk leg never runs.
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    # These tests are exactly about the fallback, so the pytest guard is disabled for them. (Deleting
    # PYTEST_CURRENT_TEST does not work: pytest re-sets it at the start of the call phase, after fixtures.)
    monkeypatch.setattr(bars_store, "_in_pytest", lambda: False)
    # Schwab must stay silent too: these tests exercise the yfinance leg, never the network. bars_store
    # imports the symbol lazily per call, so patching the module attribute is effective.
    import src.tracking.candle_service as candle_service
    monkeypatch.setattr(candle_service, "_schwab_daily_candles", lambda sym, days: [])
    yield


def _frame(tickers, n=30, flat=False):
    idx = pd.bdate_range(end=date.today().isoformat(), periods=n)
    idx = [d.strftime("%Y-%m-%d") for d in idx]
    base = {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 1e6}
    if flat or len(tickers) == 1:
        return pd.DataFrame({k: [v] * n for k, v in base.items()}, index=idx)
    frames = {t: pd.DataFrame({k: [v] * n for k, v in base.items()}, index=idx) for t in tickers}
    return pd.concat(frames, axis=1)


def test_fallback_engages_when_alpaca_credless(monkeypatch):
    monkeypatch.setattr(bars_store, "_yf_download_chunk", lambda syms, start: _frame(syms))
    out = bars_store.fetch_daily(["AAPL", "MSFT"], days=30)
    assert set(out) == {"AAPL", "MSFT"}
    bar = out["AAPL"][-1]
    assert set(bar) == {"date", "open", "high", "low", "close", "volume"}
    assert bar["close"] == 100.5 and bar["high"] == 101.0


def test_dot_symbols_roundtrip(monkeypatch):
    seen = {}

    def spy(syms, start):
        seen["syms"] = list(syms)
        return _frame(syms)

    monkeypatch.setattr(bars_store, "_yf_download_chunk", spy)
    out = bars_store.fetch_daily(["BRK.B"], days=30)
    assert seen["syms"] == ["BRK-B"]
    assert "BRK.B" in out and out["BRK.B"]


def test_single_symbol_flat_frame(monkeypatch):
    monkeypatch.setattr(bars_store, "_yf_download_chunk", lambda syms, start: _frame(syms, flat=True))
    out = bars_store.fetch_daily(["QQQ"], days=30)
    # 30 business days spans ~42 calendar days, so the oldest bars fall outside the 30-calendar-day window.
    assert len(out["QQQ"]) >= 20
    assert out["QQQ"][-1]["close"] == 100.5


def test_cache_avoids_second_download(monkeypatch):
    calls = []

    def spy(syms, start):
        calls.append(list(syms))
        return _frame(syms)

    monkeypatch.setattr(bars_store, "_yf_download_chunk", spy)
    bars_store.fetch_daily(["AAPL"], days=30)
    bars_store.fetch_daily(["AAPL"], days=30)
    assert len(calls) == 1


def test_symbol_missing_columns_stays_absent(monkeypatch):
    def broken(syms, start):
        idx = pd.bdate_range(end=date.today().isoformat(), periods=5)
        idx = [d.strftime("%Y-%m-%d") for d in idx]
        return pd.concat({s: pd.DataFrame({"Close": [1.0] * 5}, index=idx) for s in syms}, axis=1)

    monkeypatch.setattr(bars_store, "_yf_download_chunk", broken)
    out = bars_store.fetch_daily(["AAPL"], days=30)
    assert "AAPL" not in out


def test_old_bars_filtered_by_start(monkeypatch):
    monkeypatch.setattr(bars_store, "_yf_download_chunk", lambda syms, start: _frame(syms, n=40))
    out = bars_store.fetch_daily(["AAPL"], days=20)
    start = (date.today() - timedelta(days=20)).isoformat()
    assert all(b["date"] >= start for b in out["AAPL"])
