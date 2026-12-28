from datetime import datetime, timedelta
from unittest.mock import patch

from src.tracking import position_state


def test_open_and_load_position(tmp_path):
    fake_positions = tmp_path / "positions.json"

    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Verify initial empty state
        state = position_state.load_state()
        assert state == {}

        # Open position
        rec = position_state.open_position(
            "AAPL", side="LONG", strategy="Intraday", entry_price=150.0, stop=145.0, target=160.0
        )

        assert rec["ticker"] == "AAPL"
        assert rec["side"] == "LONG"
        assert rec["entry_price"] == 150.0

        # Verify saved state
        state_after = position_state.load_state()
        assert "AAPL" in state_after
        assert state_after["AAPL"]["target"] == 160.0


def test_close_position(tmp_path):
    fake_positions = tmp_path / "positions.json"

    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        position_state.open_position("TSLA", side="SHORT", strategy="Swing", entry_price=200.0)
        assert "TSLA" in position_state.load_state()

        closed = position_state.close_position("TSLA")
        assert closed is not None
        assert closed["ticker"] == "TSLA"
        assert "TSLA" not in position_state.load_state()


def test_quantity_aware_scale_position(tmp_path):
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Open 200 shares
        rec = position_state.open_position(
            "MSFT", side="LONG", strategy="Intraday", entry_price=400.0, stop=390.0, target=420.0,
            quantity=200.0,
        )
        assert rec["quantity"] == 200.0
        assert rec["remaining_quantity"] == 200.0

        # Scale 50% at 410.0
        scaled = position_state.scale_position("MSFT", scale_pct=0.5, fill_price=410.0)
        assert scaled is not None
        assert scaled["scaled_at_t1"] is True
        assert scaled["remaining_quantity"] == 100.0
        # 100 shs * ($410 - $400) = $1,000 realized
        assert scaled["realized_pnl"] == 1000.0
        assert scaled["stop"] == 400.05  # BE + 0.05


def test_eod_flatten_force_closes_today_intraday(tmp_path):
    """Regression: the RTH-close backstop must flatten intraday positions opened TODAY.

    The default force=False path filters through is_old (opened_at not today), which
    excludes exactly the positions the EOD flatten exists for. Orchestrator calls it
    with force=True; this pins that behavior."""
    fake_positions = tmp_path / "positions.json"

    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        position_state.open_position(
            "NVDA", side="LONG", strategy="Intraday", entry_price=100.0, stop=95.0, target=110.0
        )
        assert "NVDA" in position_state.load_state()

        # force=True (orchestrator RTH-close call site) must flatten today's intraday trade
        closed = position_state.flatten_eod_intraday_positions(force=True)
        assert [c["ticker"] for c in closed] == ["NVDA"]
        assert closed[0]["exit_reason"] == "EOD Flatten"
        assert "NVDA" not in position_state.load_state()


def test_eod_flatten_no_force_skips_today_intraday(tmp_path):
    """force=False keeps the documented 'older than today' semantics: a fresh intraday
    position is NOT flattened, but an old one is."""
    fake_positions = tmp_path / "positions.json"

    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Opened today — must survive a non-forced flatten
        position_state.open_position(
            "AMD", side="LONG", strategy="Intraday", entry_price=50.0, stop=48.0, target=55.0
        )
        # Opened yesterday — must be flattened
        yesterday = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
        state = position_state.load_state()
        state["AMD"]["opened_at"] = yesterday
        position_state._save_state(state)

        closed = position_state.flatten_eod_intraday_positions(force=False)
        assert [c["ticker"] for c in closed] == ["AMD"]


def test_close_position_uses_plan_risk_including_partial_scale(tmp_path):
    """Matches Dec 28 COST live case: alert 1057.91, stop 1056.75 (plan_risk=1.16), fill 1056.96."""
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        position_state.open_position(
            "COST",
            side="LONG",
            strategy="Intraday",
            entry_price=1056.96,
            stop=1056.75,
            target=1059.75,
            alert_price=1057.91,
            quantity=240.0,
            plan_risk=1.16,
        )
        position_state.scale_position("COST", scale_pct=0.5, fill_price=1058.2768)
        closed = position_state.close_position("COST", exit_price=1056.99)
        assert closed is not None
        # Total PnL = (1058.2768-1056.96)*120 + (1056.99-1056.96)*120 = 158.02 + 3.60 = 161.62
        expected_r = round(closed["net_pnl"] / (240.0 * 1 * 1.16), 4)
        assert closed["exit_r"] == expected_r
        assert 0.57 < closed["exit_r"] < 0.59


def test_position_monitor_passes_plan_risk_and_uses_it_in_tick(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from unittest.mock import MagicMock
    from src.tracking.position_monitor import PositionManager, PositionMonitor
    import src.clients.schwab_client as schwab_client

    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 12, 28, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.setattr(schwab_client, "calculate_intraday_atr", lambda ticker: 1.0)
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now), \
         patch("src.tracking.position_monitor.get_current_price", return_value=1056.96):
        mgr = PositionManager(poll_interval=10)
        mgr._ensure_monitor = MagicMock()
        mgr._handle_alert({
            "symbol": "COST",
            "strategy": "Intraday",
            "action": "ENTER_CALLS",
            "side": "LONG",
            "grade": "A",
            "score": 90,
            "entry_px": 1057.91,
            "entry_stop": 1056.75,
            "entry_t1": 1059.75,
        })
        rec = position_state.load_state()["COST"]
        assert abs(rec["plan_risk"] - 1.16) < 1e-6

        # Gain of +0.50 beats fill-stop (0.21) but is below plan_risk (1.16) -> must NOT lock BE yet
        mon = PositionMonitor("COST", poll_interval=1)
        mon._eval_playbook = MagicMock(return_value="Hold")
        with patch("src.tracking.position_monitor.get_current_price", return_value=1057.46):
            mon._tick()
        assert position_state.load_state()["COST"]["be_locked"] is False

        # Gain of +1.17 (strictly clearing 1.16 plan_risk without float rounding ambiguity) -> scales 50% and locks BE+
        with patch("src.tracking.position_monitor.get_current_price", return_value=1058.13):
            mon._tick()
        after = position_state.load_state()["COST"]
        assert after["be_locked"] is True and after["scaled_at_t1"] is True

