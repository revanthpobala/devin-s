"""Tests for NYSE holiday/early-close calendar checks across all modules and Tastytrade auth status."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from src.utils import market_calendar as mc

ET = mc.ET
MT = ZoneInfo("America/Denver")


@pytest.mark.parametrize("holiday", ["2026-12-25", "2027-01-01"])
def test_holidays_closed_across_all_modules(monkeypatch, holiday):
    from src.clients import quote_router as qr
    from src.data import darkpool as dp, etf_flow_engine as efe
    from src.logic import index_trade_engine as ite
    from src.tracking import backend_tasks as bt, execution_validator as ev, market_stress as ms, universe_sweep as us

    dt_et = datetime.fromisoformat(f"{holiday}T11:00:00").replace(tzinfo=ET)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt_et.astimezone(tz) if tz else dt_et.replace(tzinfo=None)

    monkeypatch.setattr(efe, "datetime", _FakeDT)
    monkeypatch.setattr(ev, "datetime", _FakeDT)

    # etf_flow_engine
    assert efe._rth_now() is False
    assert efe._market_open_now() is False

    # index_trade_engine
    assert ite._is_rth(dt_et) is False
    tg = ite.timing_gate(dt_et)
    assert tg["code"] == "CLOSED" and tg["allowed"] is False

    # darkpool
    assert dp._is_regular_session(dt_et.timestamp()) is False
    wins = dp._session_windows(dt_et)
    assert all(holiday not in w[0] for w in wins)

    # quote_router
    assert qr._outside_rth(dt_et.timestamp()) is True

    # market_stress
    assert ms.intraday_due(dt_et, None) is False

    # backend_tasks & execution_validator roll back to prior trading day
    expected_prior = "2026-12-24" if holiday == "2026-12-25" else "2026-12-31"
    assert bt.last_session(dt_et) == expected_prior
    assert ev._get_last_closed_session_date() == expected_prior

    # universe_sweep leaves bars untouched on holidays
    sample = {"AAPL": [{"date": expected_prior, "close": 100.0}, {"date": holiday, "close": 100.0}]}
    assert us.completed(sample, now_et=dt_et) == sample


def test_early_close_2026_12_24_across_all_modules(monkeypatch):
    from src.clients import quote_router as qr
    from src.data import darkpool as dp, etf_flow_engine as efe
    from src.logic import index_trade_engine as ite, order_ticket as ot
    from src.tracking import auto_triage_daemon as atd, backend_tasks as bt, execution_validator as ev, market_stress as ms, universe_sweep as us

    dt_open = datetime(2026, 12, 24, 12, 30, tzinfo=ET)
    dt_closed = datetime(2026, 12, 24, 13, 15, tzinfo=ET)
    dt_after_close_win = datetime(2026, 12, 24, 13, 35, tzinfo=ET)

    class _FakeDT(datetime):
        cur = dt_open
        @classmethod
        def now(cls, tz=None):
            return cls.cur.astimezone(tz) if tz else cls.cur.replace(tzinfo=None)

    monkeypatch.setattr(efe, "datetime", _FakeDT)
    monkeypatch.setattr(ev, "datetime", _FakeDT)

    # 12:30 ET on 2026-12-24: regular session open
    _FakeDT.cur = dt_open
    assert efe._rth_now() is True
    assert efe._market_open_now() is True
    assert ite._is_rth(dt_open) is True
    assert ite.timing_gate(dt_open)["allowed"] is True
    assert dp._is_regular_session(dt_open.timestamp()) is True
    assert qr._outside_rth(dt_open.timestamp()) is False
    assert ms.intraday_due(dt_open, None) is True
    assert bt.last_session(dt_open) == "2026-12-23"
    assert ev._get_last_closed_session_date() == "2026-12-23"
    bars = {"AAPL": [{"date": "2026-12-23", "close": 100.0}, {"date": "2026-12-24", "close": 101.0}]}
    assert [b["date"] for b in us.completed(bars, now_et=dt_open)["AAPL"]] == ["2026-12-23"]

    # 13:15 ET on 2026-12-24: regular session closed (early close at 13:00 ET)
    _FakeDT.cur = dt_closed
    assert efe._rth_now() is False
    assert efe._market_open_now() is True  # settle window until 13:30 ET
    assert ite._is_rth(dt_closed) is False
    assert ite.timing_gate(dt_closed)["code"] == "CLOSED"
    assert dp._is_regular_session(dt_closed.timestamp()) is False
    assert qr._outside_rth(dt_closed.timestamp()) is True
    assert ms.intraday_due(dt_closed, None) is False
    assert bt.last_session(dt_closed) == "2026-12-24"
    assert ev._get_last_closed_session_date() == "2026-12-24"
    assert [b["date"] for b in us.completed(bars, now_et=dt_closed)["AAPL"]] == ["2026-12-23", "2026-12-24"]

    # darkpool window for 2026-12-24 ends at 13:00 ET
    wins = dp._session_windows(dt_closed)
    assert wins[0][1].startswith("2026-12-24T13:00")

    # 13:35 ET on 2026-12-24: etf_flow settle window closed
    _FakeDT.cur = dt_after_close_win
    assert efe._market_open_now() is False

    # Holiday-aware session counting / advancing skips 2026-12-25 and 2027-01-01
    assert ot._add_sessions(date(2026, 12, 24), 1) == date(2026, 12, 28)
    assert ot._add_sessions(date(2026, 12, 31), 1) == date(2027, 1, 4)
    assert atd._sessions_between(date(2026, 12, 24), date(2026, 12, 28)) == 1
    assert atd._sessions_between(date(2026, 12, 31), date(2027, 1, 4)) == 1


def test_option_quote_log_notifier_and_orchestrator_holidays_and_early_close(monkeypatch):
    import run_notifier as rn
    from src.tracking import option_quote_log as oql

    # option_quote_log.capture returns 0 on holidays and marks after_close at 13:05 ET on 2026-12-24
    calls = []
    sug = [{"id": 1, "ticker": "SPY", "expiry": "2027-01-15", "strike": 500.0, "option_type": "C"}]
    monkeypatch.setattr(oql, "live_suggestions", lambda d: calls.append(("sug", d)) or [])
    oql.capture(datetime(2026, 12, 24, 13, 5, tzinfo=ET), suggestions=[])
    assert mc.is_rth_et(datetime(2026, 12, 24, 13, 5, tzinfo=ET)) is False
    assert mc.is_rth_et(datetime(2026, 12, 25, 11, 0, tzinfo=ET)) is False
    assert mc.is_rth_et(datetime(2027, 1, 1, 11, 0, tzinfo=ET)) is False
    assert mc.is_trading_day(date(2026, 12, 25)) is False
    assert mc.is_trading_day(date(2027, 1, 1)) is False

    # run_notifier.check_movers / check_agent / check_digest exit early on 2026-12-25 & 2027-01-01
    class _FakeDT(datetime):
        cur = datetime(2026, 12, 25, 11, 0, tzinfo=ET)
        @classmethod
        def now(cls, tz=None):
            return cls.cur.astimezone(tz) if tz else cls.cur.replace(tzinfo=None)

    meta = {}
    monkeypatch.setattr(rn.nc, "get_meta", lambda k: meta.get(k))
    monkeypatch.setattr(rn.nc, "set_meta", lambda k, v: meta.__setitem__(k, v))
    monkeypatch.setattr(rn, "datetime", _FakeDT)
    for hol in (datetime(2026, 12, 25, 11, 0, tzinfo=ET), datetime(2027, 1, 1, 11, 0, tzinfo=ET)):
        _FakeDT.cur = hol
        rn.nc.set_meta("movers_at", "0")
        rn.check_movers(hol.strftime("%Y-%m-%d"))
        assert rn.nc.get_meta("movers_at") == "0"
        rn.nc.set_meta("agent_at", "0")
        rn.check_agent(hol.strftime("%Y-%m-%d"))
        assert rn.nc.get_meta("agent_at") == "0"
        rn.check_digest(hol.strftime("%Y-%m-%d"))

    # After 13:00 ET on 2026-12-24, check_movers also exits early
    _FakeDT.cur = datetime(2026, 12, 24, 13, 15, tzinfo=ET)
    rn.nc.set_meta("movers_at", "0")
    rn.check_movers("2026-12-24")
    assert rn.nc.get_meta("movers_at") == "0"


def test_tasty_auth_false_on_grant_deactivated(tmp_path, monkeypatch):
    import json
    import time
    from src.clients import tastytrade_client as tc
    from src.ui.routes import status as st_route

    tok = tmp_path / "tastytrade_token.json"
    tok.write_text(json.dumps({
        "access_token": "expired",
        "refresh_token": "revoked",
        "created_at": time.time() - 3600,
        "expires_in": 900,
    }), encoding="utf-8")
    monkeypatch.setattr(tc, "TOKEN_PATH", str(tok))
    monkeypatch.setattr(tc, "ENV_PATH", str(tmp_path / ".env"))

    class _FakeResp:
        status_code = 400
        text = '{"error":"invalid_grant","error_description":"Grant deactivated"}'

    monkeypatch.setattr(tc.requests, "post", lambda *a, **kw: _FakeResp())
    count, auth_ok, err = st_route._probe_tastytrade()
    assert count == 0
    assert auth_ok is False
    assert "invalid_grant" in (err or "")
    assert "Grant deactivated" in (err or "")


def test_etf_flow_disk_cache_recomputes_is_rth_on_holiday(tmp_path, monkeypatch):
    import json
    from src.data import etf_flow_engine as efe

    cache = tmp_path / "etf_matrix.json"
    cache.write_text(json.dumps({"timestamp": "2026-12-24T12:55:00-05:00", "is_rth": True, "etfs": {"SPY": {}}}), encoding="utf-8")
    monkeypatch.setattr(efe, "DISK_CACHE_PATH", cache)
    monkeypatch.setattr(efe, "_pytest_sandboxed", lambda: False)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 12, 25, 11, 0, tzinfo=ET)
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)

    monkeypatch.setattr(efe, "datetime", _FakeDT)
    loaded = efe._load_disk_cache()
    assert loaded is not None and loaded["is_rth"] is False


def test_tasty_invalid_grant_recovers_from_replaced_token_file(tmp_path, monkeypatch, caplog):
    import json
    import logging
    import time
    from src.clients import tastytrade_client as tc

    tok = tmp_path / "tastytrade_token.json"
    env = tmp_path / ".env"
    tok.write_text(json.dumps({
        "access_token": "old_acc",
        "refresh_token": "OLD_TOK_SECRET",
        "created_at": time.time() - 3600,
        "expires_in": 900,
    }), encoding="utf-8")
    env.write_text("", encoding="utf-8")
    monkeypatch.setattr(tc, "TOKEN_PATH", str(tok))
    monkeypatch.setattr(tc, "ENV_PATH", str(env))

    cl = tc.TastytradeClient()
    assert cl._load_tokens() is True
    # External re-auth replaces token file while client stays running
    tok.write_text(json.dumps({
        "access_token": "old_acc",
        "refresh_token": "NEW_FILE_TOK_SECRET",
        "created_at": time.time() - 3600,
        "expires_in": 900,
    }), encoding="utf-8")

    seen = []

    class _Resp:
        def __init__(self, code, text):
            self.status_code = code
            self.text = text
        def json(self):
            return json.loads(self.text)

    def _fake_post(url, json=None, headers=None, timeout=15):
        rt = json["refresh_token"]
        seen.append(rt)
        if rt == "OLD_TOK_SECRET":
            return _Resp(400, '{"error":"invalid_grant","error_description":"Grant deactivated"}')
        if rt == "NEW_FILE_TOK_SECRET":
            return _Resp(200, '{"access_token":"fresh_acc","expires_in":900}')
        return _Resp(400, '{"error":"invalid_grant"}')

    monkeypatch.setattr(tc.requests, "post", _fake_post)
    with caplog.at_level(logging.INFO):
        assert cl.refresh_access_token() is True
    assert seen == ["OLD_TOK_SECRET", "NEW_FILE_TOK_SECRET"]
    assert cl.last_auth_ok is True and cl.last_auth_error is None
    assert cl.refresh_token == "NEW_FILE_TOK_SECRET"
    assert json.loads(tok.read_text(encoding="utf-8"))["access_token"] == "fresh_acc"
    assert "OLD_TOK_SECRET" not in caplog.text and "NEW_FILE_TOK_SECRET" not in caplog.text


def test_tasty_invalid_grant_recovers_from_env_only_and_saves_file(tmp_path, monkeypatch, caplog):
    import json
    import logging
    import time
    from src.clients import tastytrade_client as tc

    tok = tmp_path / "tastytrade_token.json"
    env = tmp_path / ".env"
    tok.write_text(json.dumps({
        "access_token": "old_acc",
        "refresh_token": "STALE_TOK_SECRET",
        "created_at": time.time() - 3600,
        "expires_in": 900,
    }), encoding="utf-8")
    env.write_text("TASTY_TRADE_REFRESH_TOKEN=NEW_ENV_TOK_SECRET\n", encoding="utf-8")
    monkeypatch.setattr(tc, "TOKEN_PATH", str(tok))
    monkeypatch.setattr(tc, "ENV_PATH", str(env))

    cl = tc.TastytradeClient()
    assert cl._load_tokens() is True
    seen = []

    class _Resp:
        def __init__(self, code, text):
            self.status_code = code
            self.text = text
        def json(self):
            return json.loads(self.text)

    def _fake_post(url, json=None, headers=None, timeout=15):
        rt = json["refresh_token"]
        seen.append(rt)
        if rt == "STALE_TOK_SECRET":
            return _Resp(400, '{"error":"invalid_grant","error_description":"Grant deactivated"}')
        if rt == "NEW_ENV_TOK_SECRET":
            return _Resp(200, '{"access_token":"env_fresh_acc","expires_in":900}')
        return _Resp(400, '{"error":"invalid_grant"}')

    monkeypatch.setattr(tc.requests, "post", _fake_post)
    with caplog.at_level(logging.INFO):
        assert cl.refresh_access_token() is True
    assert seen == ["STALE_TOK_SECRET", "NEW_ENV_TOK_SECRET"]
    saved = json.loads(tok.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "NEW_ENV_TOK_SECRET"
    assert saved["access_token"] == "env_fresh_acc"
    assert cl.last_auth_ok is True and cl.last_auth_error is None
    assert "STALE_TOK_SECRET" not in caplog.text and "NEW_ENV_TOK_SECRET" not in caplog.text
