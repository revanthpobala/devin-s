import pytest

from src.tracking import notification_center as nc
from src.tracking.notifier_rules import closed_positions, position_events, setup_events, trust_event
from src.tracking.trust_report import build_trust_report, summarize, wilson


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "db_path", lambda: tmp_path / "n.db")
    return nc


def _pos(**kw):
    base = {"side": "LONG", "entry_price": 100.0, "stop": 95.0, "target": 110.0, "opened_at": "2026-10-13T10:00"}
    base.update(kw)
    return base


def _kinds(evs):
    return sorted(e["kind"] for e in evs)


def test_long_position_rules():
    assert _kinds(position_events("AAA", _pos(), 102.0)) == []
    assert _kinds(position_events("AAA", _pos(), 96.0)) == ["NEAR_STOP"]
    assert _kinds(position_events("AAA", _pos(), 94.9)) == ["STOP_BREACH"]
    assert _kinds(position_events("AAA", _pos(), 110.0)) == ["TARGET_HIT"]


def test_short_position_rules():
    s = _pos(side="SHORT", entry_price=100.0, stop=105.0, target=90.0)
    assert _kinds(position_events("AAA", s, 105.0)) == ["STOP_BREACH"]
    assert _kinds(position_events("AAA", s, 89.0)) == ["TARGET_HIT"]
    assert _kinds(position_events("AAA", s, 99.0)) == []


def test_missing_levels_and_price_are_reported_not_ignored():
    assert _kinds(position_events("AAA", _pos(stop=None, target=None), 100.0)) == ["NO_LEVELS"]
    assert _kinds(position_events("AAA", _pos(), None)) == []


def test_keys_are_stable_per_position():
    a = position_events("AAA", _pos(), 94.0)[0]["key"]
    assert a == position_events("AAA", _pos(), 90.0)[0]["key"]
    assert a != position_events("AAA", _pos(opened_at="2026-10-14T10:00"), 94.0)[0]["key"]


def test_closed_positions():
    assert closed_positions(["A", "B"], ["B", "C"]) == ["A"]


def test_only_take_now_notifies():
    opps = [{"ticker": "x", "opportunity_state": "ARMED"}, {"ticker": "y", "opportunity_state": "TAKE_NOW", "live_rr": 2.4}]
    ev = setup_events(opps, "2026-10-13")
    assert [e["ticker"] for e in ev] == ["Y"] and ev[0]["key"] == "TAKE_NOW:Y:2026-10-13"


def test_store_dedupes_and_marks_read(store):
    assert store.add("STOP_BREACH", "CRITICAL", "t", ticker="a", dedupe_key="k1")
    assert not store.add("STOP_BREACH", "CRITICAL", "t again", ticker="a", dedupe_key="k1")
    assert store.add("NEAR_STOP", "WARN", "w", dedupe_key="k2")
    assert store.unread_count()["total"] == 2 and store.unread_count()["CRITICAL"] == 1
    assert store.mark_read() == 2 and store.unread_count()["total"] == 0
    assert len(store.list_recent()) == 2


def test_heartbeat_age(store):
    assert store.heartbeat_age_s() is None
    store.heartbeat()
    assert store.heartbeat_age_s() < 5


def test_wilson_bounds():
    lo, hi = wilson(13, 35)
    assert 22 < lo < 37.1 < hi < 54


def test_few_trades_make_no_claim_and_top_winners_are_shown():
    r = [6.0, 3.0] + [-1.0] * 10
    s = summarize(r)
    assert "no claim" in s["verdict"] and s["mean_ex_top2"] == -1.0 and s["n"] == 12


def test_enough_trades_negative_interval():
    s = summarize([-1.0, -0.9, -1.1] * 12)
    assert "negative" in s["verdict"]


def test_trust_report_splits_groups_and_pending():
    row = lambda i, gate, r, taken=0, v="STALK": {"id": i, "ticker": f"T{i}", "verdict": v, "gate_status": gate, "taken": taken, "r_net": r}
    rep = build_trust_report([
        row(1, "PASS", 2.0), row(2, "PASS", -1.0, taken=1), row(3, "PASS", None), row(4, "REJECTED_BY_GATE", -1.0),
        row(5, "PASS", 1.0, v="WATCH"),
        row(6, "PASS", 1.5, v="ENTER (Limit @ Floor)"),
        row(7, "PASS", 0.5, v="ARMED"),
        row(8, "REJECTED_BY_GATE", -1.0, v="CASH_SKIP"),
    ])
    assert rep["gated"]["n"] == 4 and rep["rejected"]["n"] == 2 and rep["taken"]["n"] == 1
    assert rep["pending_gated"] == 1 and rep["taken_total"] == 1
    assert trust_event(rep, "2026-10-13")["key"] == "TRUST:2026-10-13"


def test_forward_log_dedupes_same_day_polls_and_scores_short_and_neg_ev(tmp_path, monkeypatch):
    import pandas as pd
    from src.tracking import execution_validator as ev, forward_log as fl

    f_path = tmp_path / "fwd_test.json"
    s_path = tmp_path / "fwd_score.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl, "get_scorecard_path", lambda: s_path)
    monkeypatch.setattr(ev, "prefetch_bars_batch", lambda *a, **k: None)

    fl.record_forward_observation("RUNAWAY_AT_MARKET", "EL", {"date": "2026-11-10", "spot": 100.0, "stop": 95.0, "target_1": 110.0})
    fl.record_forward_observation("RUNAWAY_AT_MARKET", "EL", {"date": "2026-11-10", "spot": 100.0, "stop": 95.0, "target_1": 110.0})
    assert fl.get_rule_forward_stats("RUNAWAY_AT_MARKET")["observations"] == 1

    fl.record_forward_observation("INDEX_SWING_UNMEASURED", "IWM", {"signal_date": "2026-11-10", "side": "SHORT", "entry": 200.0, "stop": 205.0, "target_1": 190.0})
    df_iwm = pd.DataFrame(
        [{"open": 200.0, "high": 201.0, "low": 199.0, "close": 200.0},
         {"open": 200.0, "high": 201.0, "low": 189.0, "close": 191.0}],
        index=["2026-11-10", "2026-11-12"],
    )
    monkeypatch.setattr(ev, "get_bars_since_date", lambda sym, dt, allow_network=False: df_iwm if sym == "IWM" else None)
    monkeypatch.setitem(ev._BARS_CACHE, "IWM", (9e9, df_iwm))
    sc = fl.score_forward_lanes(write_output=False)
    assert sc["lanes"]["INDEX_SWING_UNMEASURED"]["scored_n"] == 1
    assert sc["lanes"]["INDEX_SWING_UNMEASURED"]["avg_r"] == 2.0


def test_forward_log_preserves_corrupt_ledger_instead_of_truncating(tmp_path, monkeypatch):
    """A partial/concurrent read must never be treated as an empty ledger."""
    from src.tracking import forward_log as fl

    f_path = tmp_path / "fwd_corrupt.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    f_path.write_text('{"COIL": [{"ticker": "AA', encoding="utf-8")
    before = f_path.read_text(encoding="utf-8")
    fl.record_forward_observation("COIL", "MSFT", {"price": 2.0})
    assert f_path.read_text(encoding="utf-8") == before


def test_forward_log_concurrent_writes_keep_every_observation(tmp_path, monkeypatch):
    import json
    import threading

    from src.tracking import forward_log as fl

    f_path = tmp_path / "fwd_concurrent.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)

    def _write(i):
        fl.record_forward_observation("COIL", f"T{i}", {"price": i, "date": "2026-11-30"})

    threads = [threading.Thread(target=_write, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    data = json.loads(f_path.read_text(encoding="utf-8"))
    assert len({o["ticker"] for o in data["COIL"]}) == 20


def test_forward_log_condor_scores_actual_credit_not_fabricated_r(tmp_path, monkeypatch):
    """A condor's R must come from credit/max_loss, not a flat +0.5/-1.0 guess."""
    import pandas as pd

    from src.tracking import execution_validator as ev, forward_log as fl

    f_path = tmp_path / "fwd_condor.json"
    s_path = tmp_path / "fwd_condor_score.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl, "get_scorecard_path", lambda: s_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(ev, "prefetch_bars_batch", lambda *a, **k: None)

    fl.record_forward_observation("INDEX_SWING_CONDOR", "SPY", {
        "date": "2026-11-30",
        "option": {
            "put_long_strike": 724.0, "put_short_strike": 727.0,
            "call_short_strike": 735.0, "call_long_strike": 738.0,
            "mid_credit": 0.66, "max_loss": 234.0,
        },
    })
    fl.record_forward_observation("INDEX_0DTE_CONDOR", "SPY", {
        "date": "2026-11-30",
        "horizon": "0DTE",
        "option": {
            "put_long_strike": 724.0, "put_short_strike": 727.0,
            "call_short_strike": 735.0, "call_long_strike": 738.0,
            "mid_credit": 0.66, "max_loss": 234.0,
        },
    })
    df = pd.DataFrame(
        [{"open": 731.0, "high": 733.0, "low": 730.0, "close": 731.0},
         {"open": 731.0, "high": 734.0, "low": 729.0, "close": 732.0}],
        index=["2026-11-30", "2026-12-01"],
    )
    monkeypatch.setattr(ev, "get_bars_since_date", lambda sym, dt, allow_network=False: df if sym == "SPY" else None)
    monkeypatch.setitem(ev._BARS_CACHE, "SPY", (9e9, df))

    sc = fl.score_forward_lanes(write_output=False)
    assert sc["lanes"]["INDEX_SWING_CONDOR"]["scored_n"] == 1
    assert sc["lanes"]["INDEX_SWING_CONDOR"]["avg_r"] == 0.28  # 0.66 credit * 100 / 234 max loss
    # INDEX_0DTE_CONDOR skips the held-to-close fallback (counts only condor_live audit rows).
    assert sc["lanes"]["INDEX_0DTE_CONDOR"]["scored_n"] == 0


def test_flow_0dte_scores_on_5m_bars(tmp_path, monkeypatch):
    """The 0DTE card is graded on 5m closes/targets, not daily bars."""
    from src.tracking import candle_service as cs, execution_validator as ev, forward_log as fl

    f_path = tmp_path / "fwd_0dte.json"
    s_path = tmp_path / "fwd_0dte_score.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl, "get_scorecard_path", lambda: s_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(ev, "prefetch_bars_batch", lambda *a, **k: None)
    fl._M5_BARS_CACHE.clear()

    fl.record_forward_observation("OPTIONS_FLOW_0DTE", "SPY", {
        "date": "2026-11-30", "time_et": "13:41:00", "side": "CALL",
        "verdict": "TAKE_CALLS", "entry_px": 100.0, "stop_px": 99.0, "target_px": 102.0,
    })
    fl.record_forward_observation("OPTIONS_FLOW_0DTE", "QQQ", {
        "date": "2026-11-30", "time_et": "10:00:00", "side": "PUT",
        "verdict": "TAKE_PUTS", "entry_px": 100.0, "stop_px": 101.0, "target_px": 98.0,
    })

    call_bars = [
        {"date": "2026-11-30", "ts": "2026-11-30 13:45", "open": 100, "high": 101, "low": 99.8, "close": 100.5},
        {"date": "2026-11-30", "ts": "2026-11-30 13:50", "open": 100.5, "high": 102.2, "low": 100.4, "close": 102.0},
        {"date": "2026-11-30", "ts": "2026-11-30 15:40", "open": 102, "high": 102.5, "low": 101.8, "close": 102.2},
    ]
    put_bars = [
        {"date": "2026-11-30", "ts": "2026-11-30 10:05", "open": 100, "high": 100.6, "low": 99.9, "close": 100.4},
        {"date": "2026-11-30", "ts": "2026-11-30 10:10", "open": 100.4, "high": 101.2, "low": 100.3, "close": 101.1},
        {"date": "2026-11-30", "ts": "2026-11-30 15:40", "open": 101.1, "high": 101.3, "low": 100.8, "close": 101.0},
    ]
    monkeypatch.setattr(cs, "get_m5_candles", lambda sym, lookback_bars=400: call_bars if sym == "SPY" else put_bars)

    sc = fl.score_forward_lanes(write_output=False)
    lane = sc["lanes"]["OPTIONS_FLOW_0DTE"]
    assert lane["scored_n"] == 2
    assert lane["avg_r"] == 0.5  # CALL +2.0R target, PUT -1.0R stop


def test_score_forward_lanes_read_only_does_not_sanitize(tmp_path, monkeypatch):
    from src.tracking import forward_log as fl

    f_path = tmp_path / "fwd_ro.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(
        fl, "sanitize_forward_log_ledger",
        lambda: (_ for _ in ()).throw(AssertionError("read-only scoring must not write")),
    )
    out = fl.score_forward_lanes(write_output=False)
    assert "lanes" in out


def test_score_forward_lanes_preserves_good_lane_stats_when_ledger_resets(tmp_path, monkeypatch):
    import json

    import pandas as pd

    from src.tracking import execution_validator as ev, forward_log as fl

    f_path = tmp_path / "fwd_reset.json"
    s_path = tmp_path / "fwd_reset_score.json"
    monkeypatch.setattr(fl, "get_forward_log_path", lambda: f_path)
    monkeypatch.setattr(fl, "get_scorecard_path", lambda: s_path)
    monkeypatch.setattr(fl.config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(ev, "prefetch_bars_batch", lambda *a, **k: None)

    good = {"scored_at": "2026-11-27T20:50:40", "lanes": {"COIL": {
        "observations": 687, "scored_n": 403, "wins": 183, "losses": 220,
        "win_rate_pct": 45.4, "avg_r": -0.313, "profit_factor": 0.4,
        "status": "MEASURED_NEGATIVE",
    }}, "gex_validation": {}}
    s_path.write_text(json.dumps(good), encoding="utf-8")

    fl.record_forward_observation("COIL", "AAPL", {"price": 100.0, "date": "2026-11-30"})
    df = pd.DataFrame(
        [{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5},
         {"open": 100.5, "high": 101.0, "low": 100.0, "close": 100.8}],
        index=["2026-11-30", "2026-12-01"],
    )
    monkeypatch.setattr(ev, "get_bars_since_date", lambda sym, dt, allow_network=False: df if sym == "AAPL" else None)
    monkeypatch.setitem(ev._BARS_CACHE, "AAPL", (9e9, df))

    out = fl.score_forward_lanes(write_output=True)
    data = json.loads(s_path.read_text(encoding="utf-8"))
    coil = data["lanes"]["COIL"]
    assert out["lanes"]["COIL"]["scored_n"] == 403
    assert coil["scored_n"] == 403
    assert coil["stale_from"] == "2026-11-27T20:50:40"
    assert coil["current_ledger"]["scored_n"] == 0


def test_notifications_api(store, monkeypatch):
    from fastapi.testclient import TestClient
    from src.ui.routes import notifications

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(notifications.router)
    c = TestClient(app)
    store.add("OPS", "CRITICAL", "UI is down", dedupe_key="x")
    d = c.get("/api/notifications").json()
    assert d["unread"]["CRITICAL"] == 1 and d["notifier"]["alive"] is False
    store.heartbeat()
    assert c.get("/api/notifications/unread").json()["notifier"]["alive"] is True
    assert c.post("/api/notifications/read", json={}).json()["unread"]["total"] == 0


def test_second_notifier_instance_cannot_start():
    import run_notifier

    test_port = 47659
    first = run_notifier.acquire_single_instance(port=test_port)
    try:
        assert first is not None
        assert run_notifier.acquire_single_instance(port=test_port) is None
    finally:
        if first:
            first.close()


def test_watch_alerts_keep_levels_drop_noise():
    from src.tracking.notifier_rules import watch_alert_events

    rows = [
        {"id": 1, "ticker": "AAA", "date": "2026-10-13", "trigger_type": "LEVEL_BREAKOUT", "message": "m", "spot_price": 50.0},
        {"id": 2, "ticker": "AAA", "date": "2026-10-13", "trigger_type": "THESIS_EXPIRED", "message": "m", "spot_price": 1},
        {"id": 3, "ticker": "AAA", "date": "2026-10-13", "trigger_type": "MOVING", "message": "m", "spot_price": 1},
    ]
    evs = watch_alert_events(rows)
    assert [e["kind"] for e in evs] == ["LEVEL_BREAKOUT"]
    assert evs[0]["title"] == "CHECK AAA: broke a level @ $50.00"


def test_portfolio_events_thresholds():
    from src.tracking.notifier_rules import portfolio_events

    pos = [
        {"symbol": "BIG", "asset_type": "EQUITY", "market_value": 30000, "day_pct": -10.2},
        {"symbol": "MID", "asset_type": "EQUITY", "market_value": 30000, "day_pct": -5.5},
        {"symbol": "DUST", "asset_type": "EQUITY", "market_value": 400, "day_pct": -20.0},
        {"symbol": "FINE", "asset_type": "EQUITY", "market_value": 30000, "day_pct": -1.4},
        {"symbol": "OPT", "underlying": "XYZ", "asset_type": "OPTION", "market_value": 5000, "day_pct": -40.0},
        {"symbol": "UNK", "asset_type": "EQUITY", "market_value": 30000, "day_pct": None},
    ]
    by = {e["ticker"]: e["severity"] for e in portfolio_events(pos, -3.4, "2026-10-13", 180000)}
    assert by == {None: "WARN", "BIG": "CRITICAL", "MID": "WARN", "XYZ": "WARN"}


def test_take_now_blocked_near_earnings_and_flagged_when_unknown():
    opps = [{"ticker": "AAA", "opportunity_state": "TAKE_NOW"}, {"ticker": "BBB", "opportunity_state": "TAKE_NOW"},
            {"ticker": "CCC", "opportunity_state": "TAKE_NOW"}, {"ticker": "DDD", "opportunity_state": "ARMED"}]
    evs = {e["ticker"]: e for e in setup_events(opps, "2026-10-13", {"AAA": 3, "BBB": 30, "CCC": None})}
    assert evs["AAA"]["kind"] == "EARNINGS_BLOCK" and evs["AAA"]["severity"] == "INFO"
    assert evs["BBB"]["kind"] == "TAKE_NOW" and "unknown" not in evs["BBB"]["body"]
    assert "Earnings date unknown" in evs["CCC"]["body"]
    assert "DDD" not in evs


def test_digest_waits_for_risk_and_reports_limits():
    from src.tracking.notifier_rules import digest_event

    opps = [{"opportunity_state": "TAKE_NOW"}, {"opportunity_state": "ARMED"}, {"opportunity_state": "ARMED"}]
    assert digest_event("2026-10-13", opps, {"loading": True}, True) is None
    risk = {"book": 1, "open_risk_pct": 2.0, "risk_cap_pct": 5.0, "tracked": 3, "position_cap": 10, "beta_weighted_pct": 80.0,
            "regime_dial": {"multiplier": 0.5, "why": "x"}, "flags": ["GOOGL is 36.0% of the book"]}
    ev = digest_event("2026-10-13", opps, risk, False)
    assert ev["severity"] == "WARN" and "1 take-now, 2 armed" in ev["title"]
    assert "NOT running" in ev["body"] and "GOOGL is 36.0%" in ev["body"]
    assert "push" not in ev


def test_action_sheet_lists_orders_and_positions():
    from src.tracking.notifier_rules import digest_event, position_line

    risk = {"book": 100000, "open_risk_pct": 1.0, "risk_cap_pct": 5.0, "tracked": 1, "position_cap": 10, "beta_weighted_pct": 60.0,
            "regime_dial": {"multiplier": 1.0, "why": "SPY trend up"}, "flags": []}
    orders = [{"ticker": "AAA", "type": "limit buy", "entry": 50.0, "stop": 48.0, "target": 55.0, "rr": 2.5, "size_mult": 1.0,
               "shares": 250, "risk": 500.0},
              {"ticker": "BBB", "type": "buy now", "entry": 20.0, "stop": 19.0, "target": 21.4, "rr": 1.4, "size_mult": 0.5,
               "shares": 250, "risk": 250.0}]
    pos = [position_line("UBER", {"entry_price": 65.86, "stop": 64.53, "target": 68.53}, 66.52, 3),
           position_line("XYZ", {"entry_price": 10.0, "stop": 9.0}, 8.9)]
    ev = digest_event("2026-11-02", [], risk, True, orders, ["[CCC] RSI2 open at or below 40.00 · stop 38.00"], pos)
    body = ev["body"].split("\n")
    assert ev["push"] == "ENTRY" and "Action sheet: 3 orders" in ev["title"]
    assert "ORDERS (2, new risk $750, open risk after 1.8%)" in body
    assert "[AAA] BUY limit 50.00 x 250 · stop 48.00 · T1 55.00 · R:R 2.50 · full size · risk $500" in body
    assert "half size" in body[3] and body[3].startswith("[BBB] BUY now ~20.00")
    assert "[UBER] 66.52 · stop 64.53 (3.0% away) · +0.50R · T1 68.53 · earnings in 3d" in body
    assert "STOP BREACHED" in body[-2] and "no T1" in body[-2]


def test_position_line_be_locked_and_short():
    from src.tracking.notifier_rules import position_line

    # 1. Break-even locked long (stop > entry) must NOT report "no live price or no stop"
    be_long = {"side": "LONG", "entry_price": 350.42, "stop": 350.57, "target": 351.83, "initial_stop": 348.50}
    line = position_line("AAPL", be_long, 350.83)
    assert "no live price" not in line
    assert "no stop" not in line
    assert "[AAPL] 350.83 · stop 350.57" in line
    assert "+0.21R" in line

    # 2. Short position (stop > entry) must NOT report "no live price or no stop"
    short_pos = {"side": "SHORT", "entry_price": 100.0, "stop": 105.0, "target": 90.0, "initial_stop": 105.0}
    line_short = position_line("TSLA", short_pos, 98.0)
    assert "no live price" not in line_short
    assert "no stop" not in line_short
    assert "[TSLA] 98.00 · stop 105.00" in line_short
    assert "+0.40R" in line_short

    # 3. Fallback to rec['last_price'] when price argument is None
    rec_with_lp = {"side": "LONG", "entry_price": 100.0, "stop": 95.0, "target": 110.0, "last_price": 102.5}
    line_fallback = position_line("MSFT", rec_with_lp, None)
    assert "[MSFT] 102.50 · stop 95.00" in line_fallback
    assert "+0.50R" in line_fallback

    # 4. Genuinely missing price reports "no live price"
    rec_no_lp = {"side": "LONG", "entry_price": 100.0, "stop": 95.0, "target": 110.0}
    line_no_px = position_line("NVDA", rec_no_lp, None)
    assert line_no_px == "[NVDA] no live price: cannot be risk-checked"

    # 5. Missing stop reports "no stop"
    rec_no_stop = {"side": "LONG", "entry_price": 100.0, "target": 110.0}
    line_no_stop = position_line("NVDA", rec_no_stop, 105.0)
    assert line_no_stop == "[NVDA] no stop: cannot be risk-checked"


def test_funnel_and_readiness_separate_fills_from_misses():
    from src.tracking.trust_report import delegation_readiness, pipeline_funnel
    live = [
        {"gate_status": "PASS", "scored_at": "x", "fill_price": 10, "r_net": 1.0, "exit_reason": "TARGET_1"},
        {"gate_status": "PASS", "scored_at": "x", "fill_price": 10, "r_net": -1.0, "exit_reason": "STOP_BREACHED"},
        {"gate_status": "PASS", "scored_at": "x", "fill_price": None, "r_net": None, "exit_reason": "NOT_FILLED"},
        {"gate_status": "REJECTED_BY_GATE", "scored_at": "x", "fill_price": 10, "r_net": 2.0, "exit_reason": "TARGET_1"},
    ]
    f = pipeline_funnel(live)
    assert f["fill_rate_pct"] == 66.7 and f["unfilled_by_reason"] == {"NOT_FILLED": 1}
    assert f["gate"] == {"PASS": 3, "REJECTED_BY_GATE": 1} and f["filled_by_exit"]["TARGET_1"]["n"] == 1
    assert delegation_readiness({"n": 3})["ready"] is False


def test_info_alerts_collapse_into_one_group_but_warns_stay_single():
    from src.tracking.notifier_rules import watch_alert_events
    rows = [{"id": i, "ticker": f"T{i}", "date": "2026-10-14", "trigger_type": "ZONE_APPROACH", "message": f"[T{i}] near", "spot_price": 10}
            for i in range(5)]
    rows.append({"id": 9, "ticker": "AMZN", "date": "2026-10-14", "trigger_type": "ZONE_TOUCH", "message": "[AMZN] touch, R:R at market 3.0", "spot_price": 247})
    ev = watch_alert_events(rows)
    assert len(ev) == 2
    grp = [e for e in ev if e["ticker"] is None][0]
    assert grp["title"].startswith("WAIT 5 names") and grp["body"].count("[T") == 5
    assert [e for e in ev if e["ticker"] == "AMZN"][0]["severity"] == "WARN"


def test_list_after_returns_only_newer(store):
    nc.add("K", "WARN", "a", "", "AAA", "k1")
    first = nc.max_id()
    nc.add("K", "WARN", "b", "", "BBB", "k2")
    assert [n["title"] for n in nc.list_after(first)] == ["b"]
    assert nc.list_after(nc.max_id()) == []


def test_watch_alerts_carry_a_verdict():
    from src.tracking.notifier_rules import watch_alert_events

    rows = [
        {"id": 1, "trigger_type": "ZONE_TOUCH", "ticker": "MMSI", "date": "d", "spot_price": 87.69,
         "message": "[MMSI] Touch #1. R:R at market 18.49 to T1 $111 (floor 2.0: meets)."},
        {"id": 2, "trigger_type": "ZONE_TOUCH_LOW_RR", "ticker": "LLY", "date": "d", "spot_price": 1204.0,
         "message": "[LLY] Touch #1. R:R at market 0.86 (floor 2.0: below)."},
        {"id": 3, "trigger_type": "LEVEL_HIGH_20D", "ticker": "PSX", "date": "d", "spot_price": 292.9, "message": "[PSX] high"},
    ]
    ev = {e["ticker"]: e for e in watch_alert_events(rows)}
    assert "LLY" not in ev
    assert ev["MMSI"]["title"].startswith("ACT MMSI") and ev["MMSI"]["body"].startswith("ACT:") and "R:R 18.49" in ev["MMSI"]["body"]
    assert "PSX" not in ev


def test_spread_alerts_on_net_loss_not_per_leg():
    from src.tracking.notifier_rules import portfolio_events

    rows = [{"symbol": "NDXP 2026-10-14 CALL spread", "underlying": "NDXP", "asset_type": "SPREAD", "market_value": 500.0, "day_pct": -60.0}]
    ev = portfolio_events(rows, None, "2026-10-14", 190000.0)
    assert ev and ev[0]["severity"] == "CRITICAL" and ev[0]["title"].startswith("EXIT? NDXP")
    rows[0]["day_pct"] = 2.0
    assert portfolio_events(rows, None, "2026-10-14", 190000.0) == []


def test_backend_stale_code_detection(tmp_path, monkeypatch):
    import time
    from src import config
    from src.tracking import backend_control as bc
    (tmp_path / "src").mkdir()
    f = tmp_path / "src" / "a.py"
    f.write_text("x=1")
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    assert bc.code_is_newer(time.time() - 10) is True
    assert bc.code_is_newer(time.time() + 10) is False
    assert bc.code_is_newer(None) is False


def test_stop_family_collapses_to_most_severe_per_ticker_day():
    from src.tracking.notifier_rules import watch_alert_events
    def row(i, t, kind, d="d1"):
        return {"id": i, "ticker": t, "date": d, "trigger_type": kind, "message": "m", "spot_price": 10.0}
    rows = [row(1, "PANW", "TESTING_SUPPORT"), row(2, "PANW", "LEVEL_STOP"), row(3, "PANW", "STOP_BREACHED"),
            row(4, "SCHW", "TESTING_SUPPORT"), row(5, "SCHW", "LEVEL_STOP"), row(6, "PANW", "TESTING_SUPPORT", "d2"),
            row(7, "PANW", "TAKE_NOW")]
    ev = {(e["ticker"], e["kind"]): e for e in watch_alert_events(rows)}
    assert set(ev) == {("PANW", "STOP_BREACHED"), ("SCHW", "LEVEL_STOP"), ("PANW", "TESTING_SUPPORT")}
    assert ev[("PANW", "STOP_BREACHED")]["group"] == "WA:STOP:PANW:d1"


def test_ranked_notification_upgrades_in_place_and_ignores_weaker(store):
    from run_notifier import _emit
    def ev(kind, rank):
        return {"kind": kind, "severity": "WARN", "ticker": "PANW", "key": f"WA:{kind}:PANW:d", "title": kind, "group": "WA:STOP:PANW:d", "rank": rank}
    _emit(ev("TESTING_SUPPORT", 1))
    _emit(ev("STOP_BREACHED", 3))
    _emit(ev("LEVEL_STOP", 2))
    _emit(ev("TESTING_SUPPORT", 1))
    assert [n["kind"] for n in nc.list_recent()] == ["STOP_BREACHED"]


def test_equity_day_pct_distrusts_a_live_quote_that_contradicts_the_broker():
    from run_notifier import _equity_day_pct

    assert _equity_day_pct(-8.2, -1.79) == -1.79
    assert _equity_day_pct(-1.8, -1.79) == -1.8
    assert _equity_day_pct(None, -1.79) == -1.79
    assert _equity_day_pct(-3.0, None) == -3.0


def test_notifications_list_paginates_and_caches(tmp_path, monkeypatch):
    from src.tracking import notification_center as nc
    from src.ui.routes import notifications as routes

    monkeypatch.setattr(nc, "db_path", lambda: tmp_path / "n.db")
    routes._LIST_CACHE.clear()
    for i in range(25):
        nc.add("K", "INFO", f"t{i}", dedupe_key=f"k{i}")
    p1 = routes.list_notifications(limit=10)
    assert len(p1["items"]) == 10 and p1["has_more"]
    p2 = routes.list_notifications(limit=10, before_id=p1["items"][-1]["id"])
    assert len(p2["items"]) == 10 and p2["items"][0]["id"] < p1["items"][-1]["id"]
    p3 = routes.list_notifications(limit=10, before_id=p2["items"][-1]["id"])
    assert len(p3["items"]) == 5 and not p3["has_more"]


def test_notification_delete(tmp_path, monkeypatch):
    from src.tracking import notification_center as nc

    monkeypatch.setattr(nc, "db_path", lambda: tmp_path / "d.db")
    nc.add("K", "INFO", "a", dedupe_key="a")
    nc.add("K", "INFO", "b", dedupe_key="b")
    first = nc.list_recent()[-1]["id"]
    assert nc.delete([first]) == 1 and len(nc.list_recent()) == 1


def test_zone_touch_acts_only_in_zone_at_green_rr():
    from src.tracking.notifier_rules import watch_alert_events

    def row(i, t, msg):
        return {"id": i, "trigger_type": "ZONE_TOUCH", "ticker": t, "date": "d", "spot_price": 10.0, "message": msg}
    rows = [row(1, "IN", "[IN] Touch #1 of tracked zone $9.50-$10.50 (named d) at $10.00. R:R at market 3.1 -> IN BUY 100 LIMIT 10.5"),
            row(2, "NEAR", "[NEAR] Touch #1 of tracked zone $10.50-$11.00 (named d) at $10.00. R:R at market 9.0"),
            row(3, "YEL", "[YEL] Touch #1 of tracked zone $9.50-$10.50 (named d) at $10.00. R:R at market 1.7")]
    ev = {e["ticker"]: e for e in watch_alert_events(rows)}
    assert ev["IN"]["title"].startswith("ACT IN") and ev["IN"]["push"] == "ENTRY" and "IN BUY 100 LIMIT 10.5" in ev["IN"]["body"]
    assert ev["NEAR"]["title"].startswith("CHECK NEAR") and ev["NEAR"]["severity"] == "INFO" and "push" not in ev["NEAR"]
    assert ev["YEL"]["title"].startswith("CHECK YEL")


def _touch(i, tk, tail="", at="10.00", named="2026-12-07", date="2026-12-08"):
    return {"id": i, "trigger_type": "ZONE_TOUCH", "ticker": tk, "date": date, "spot_price": float(at),
            "message": f"[{tk}] Touch #3 of tracked zone $9.90-$10.10 (named {named}) at ${at}; stop $9.50 (5.0% away). "
                       f"R:R at market 3.20 to T1 $12.00 (floor 1.0: meets). {tail}"}


def test_no_ticket_zone_touches_never_notify():
    from src.tracking.notifier_rules import watch_alert_events
    for tail in ("| X: no ticket, levels failed the gate", "| X: no ticket, plan of d superseded by research of e",
                 "| X: plan voided (VOID_TARGET: 132.44 at or above target 132.00)"):
        assert watch_alert_events([_touch(1, "X", tail)]) == []


def test_ticketed_touch_still_notifies_and_acts():
    from src.tracking.notifier_rules import watch_alert_events
    ev = watch_alert_events([_touch(1, "WIN", "-> BUY 10 sh limit $10.00 stop $9.50")])
    assert len(ev) == 1 and ev[0]["title"].startswith("ACT WIN") and ev[0]["push"] == "ENTRY"


def test_stale_plan_check_touch_is_dropped_but_stale_act_is_kept():
    from src.tracking.notifier_rules import watch_alert_events
    stale = dict(named="2026-11-17")                       # 21 days before the alert
    assert watch_alert_events([_touch(1, "OLD", at="10.30", **stale)]) == []     # out of zone => only a CHECK
    assert len(watch_alert_events([_touch(2, "NEW", at="10.30", named="2026-12-04")])) == 1
    act = watch_alert_events([_touch(3, "ACTV", "-> BUY 10 sh limit $10.00 stop $9.50", **stale)])
    assert len(act) == 1 and act[0]["title"].startswith("ACT ACTV")


def test_check_digest_is_titled_check_and_real_act_is_not_buried():
    from src.tracking.notifier_rules import watch_alert_events
    rows = [_touch(i, t, at="10.30") for i, t in enumerate("ABCDE")]          # five CHECKs
    rows.append(_touch(9, "WIN", "-> BUY 10 sh limit $10.00 stop $9.50"))      # one real ACT
    ev = watch_alert_events(rows)
    win = next(e for e in ev if e.get("ticker") == "WIN")
    assert win["title"].startswith("ACT WIN") and win["push"] == "ENTRY"
    digest = [e for e in ev if e.get("ticker") is None]
    assert len(digest) == 1 and digest[0]["title"].startswith("CHECK 5 names") and "buy limit" not in digest[0]["title"]


def test_noise_is_silent_and_stops_on_unheld_names_become_cancels():
    from src.tracking.notifier_rules import watch_alert_events

    def row(i, t, kind):
        return {"id": i, "trigger_type": kind, "ticker": t, "date": "d", "spot_price": 10.0, "message": "m"}
    rows = [row(1, "A", "LEVEL_HIGH_20D"), row(2, "B", "TARGET_HIT_NO_FILL"), row(3, "C", "ZONE_REBOUND"),
            row(4, "D", "STOP_BREACHED"), row(5, "E", "STOP_BREACHED"), row(6, "F", "TARGET_1_REACHED"), row(7, "G", "TARGET_1_REACHED")]
    ev = {e["ticker"]: e for e in watch_alert_events(rows, held={"E", "G"})}
    assert set(ev) == {"D", "E", "G"}
    assert ev["D"]["title"].startswith("CANCEL D") and ev["D"]["severity"] == "INFO" and "push" not in ev["D"]
    assert ev["E"]["title"].startswith("EXIT E") and ev["E"]["push"] == "RISK"
    assert ev["G"]["push"] == "RISK"


def test_rsi2_order_lives_until_the_next_open():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.tracking.notifier_rules import rsi2_events

    et = ZoneInfo("America/New_York")
    rows = [{"ticker": "afrm", "date": "2026-10-23", "entry_high": 65.79, "stop": 62.5, "target_1": 77.0,
             "lane_prior_win": 64.0, "lane_prior_ev": 0.075}]
    ev = rsi2_events(rows, datetime(2026, 10, 24, 18, 0, tzinfo=et))
    assert len(ev) == 1 and ev[0]["kind"] == "ORDER" and ev[0]["push"] == "ENTRY"
    assert ev[0]["title"] == "BUY AFRM at the 2026-10-26 open, only if it opens at or below $65.79"
    assert "MARKET-ON-OPEN 2026-10-26" in ev[0]["body"] and "risk at the ceiling $329" in ev[0]["body"]
    assert rsi2_events(rows, datetime(2026, 10, 26, 9, 30, tzinfo=et)) == []


def test_rsi2_order_flags_earnings_inside_hold():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.tracking.notifier_rules import rsi2_events

    et = ZoneInfo("America/New_York")
    row = {"ticker": "AMZN", "date": "2026-10-23", "entry_high": 247.03, "stop": 234.67, "target_1": 274.65}
    ev = rsi2_events([{**row, "next_earnings": "2026-10-29"}], datetime(2026, 10, 24, 18, 0, tzinfo=et))[0]
    assert ev["title"].startswith("EARNINGS IN HOLD") and "ends 2026-11-06" in ev["body"]
    ev = rsi2_events([{**row, "next_earnings": "2026-11-09"}], datetime(2026, 10, 24, 18, 0, tzinfo=et))[0]
    assert ev["title"].startswith("BUY") and "Earnings" not in ev["body"]


def test_check_positions_fallback_and_market_hours(monkeypatch, tmp_path):
    import run_notifier
    from src.tracking import notification_center as nc

    monkeypatch.setattr(nc, "db_path", lambda: tmp_path / "notifications.db")
    emitted = []
    monkeypatch.setattr(run_notifier, "_emit", lambda ev: emitted.append(ev))

    # Mock open positions with last_price
    test_positions = {
        "AAPL": {"ticker": "AAPL", "side": "LONG", "entry_price": 350.42, "stop": 350.57, "target": 351.83, "last_price": 350.83}
    }
    monkeypatch.setattr("src.tracking.position_state.list_open", lambda: test_positions)

    # 1. Batch returns None. rec['last_price'] is unvalidated and must not arm stops/targets;
    # the miss counter increments and NO_PRICE fires at the third consecutive miss.
    monkeypatch.setattr("src.clients.price_client.get_current_prices_batch", lambda syms, context="execution": {})
    monkeypatch.setattr("src.clients.quote_router.quote_router.is_market_hours", lambda: True)
    monkeypatch.setattr("src.clients.quote_router.quote_router.get_price", lambda sym, context="execution": None)

    nc.set_meta("noprice:AAPL", "2")  # was at 2 misses previously
    run_notifier.check_positions()

    assert nc.get_meta("noprice:AAPL") == "3"
    assert any(e["kind"] == "NO_PRICE" for e in emitted)

    # 2. Outside market hours: even if price is completely missing, NO_PRICE must NOT fire
    test_positions_no_lp = {
        "AAPL": {"ticker": "AAPL", "side": "LONG", "entry_price": 350.42, "stop": 350.57, "target": 351.83}
    }
    monkeypatch.setattr("src.tracking.position_state.list_open", lambda: test_positions_no_lp)
    monkeypatch.setattr("src.clients.quote_router.quote_router.is_market_hours", lambda: False)

    emitted.clear()
    nc.set_meta("noprice:AAPL", "5")
    run_notifier.check_positions()
    assert nc.get_meta("noprice:AAPL") == "0"
    assert not any(e["kind"] == "NO_PRICE" for e in emitted)

