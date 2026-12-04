"""agent_look rows carry the levels the agent saw, so PASSed plans can be shadow-scored later."""
import json

from src.tracking import agent_trader


def test_levels_snapshot_waits():
    p = {"action": {"label": "WAIT"}, "entry_zone_high": 101.5, "tactical_stop": 97.0,
         "target_1": 112.0, "last_price": 104.0}
    snap = json.loads(agent_trader._levels_snapshot(p))
    assert snap == {"entry": 101.5, "stop": 97.0, "t1": 112.0, "label": "WAIT"}


def test_levels_snapshot_act_uses_last_price():
    p = {"action": {"label": "ACT"}, "entry_zone_high": 101.5, "tactical_stop": 97.0,
         "target_1": 112.0, "last_price": 104.0}
    assert json.loads(agent_trader._levels_snapshot(p))["entry"] == 104.0


def test_levels_snapshot_never_raises():
    assert agent_trader._levels_snapshot({}) or True


def test_insert_look_writes_levels(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_trader, "db_path", lambda: tmp_path / "agent.db")
    monkeypatch.setattr(agent_trader, "LOOK_COOLDOWN_S", 0)
    # stop above the entry -> size() is 0 -> rule-veto PASS, no LLM needed
    plans = [{"id": 1, "ticker": "XYZW", "action": {"label": "WAIT", "rr_top": 2.5},
              "entry_zone_high": 48.0, "tactical_stop": 50.0, "target_1": 55.0,
              "last_price": 51.0, "date": "2026-12-04"}]
    ev = agent_trader.propose(plans, equity=100000, earnings_days=lambda t: None,
                              ask=lambda sys_, pkt: '{}')
    import sqlite3
    rows = sqlite3.connect(str(tmp_path / "agent.db")).execute(
        "SELECT decision, levels_json FROM agent_look WHERE ticker='XYZW'").fetchall()
    assert rows and rows[0][0] == "PASS"
    snap = json.loads(rows[0][1])
    assert snap["entry"] == 48.0 and snap["stop"] == 50.0 and snap["t1"] == 55.0
