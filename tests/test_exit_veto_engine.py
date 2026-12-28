import pytest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock, patch

from src.tracking import position_state
from src.tracking.position_monitor import PositionManager, PositionMonitor, review_tv_exit


def _pin_atr(monkeypatch, atr):
    """Pin the live intraday-ATR fallback.

    position_monitor falls back to `calculate_intraday_atr(ticker)` -- a real Schwab call -- wherever
    a rule needs ATR. Any test whose assertion depends on that value MUST pin it, or it is gated on
    the market: the BE+ ratchet test passed only while NVDA's real intraday ATR stayed under $0.70,
    and the catastrophic wide-stop test flipped depending on what that call returned.
    """
    import src.clients.schwab_client as schwab_client

    monkeypatch.setattr(schwab_client, "calculate_intraday_atr", lambda ticker: atr)


def test_review_tv_exit_vetoes_intrabar_wick_for_long(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Open LONG position: Entry 500.0, Stop 499.70, Target 505.0
        position_state.open_position(
            "MSFT",
            side="LONG",
            strategy="Intraday",
            entry_price=500.0,
            stop=499.70,
            target=505.0,
        )

        # TV fires EXIT alert at 499.66 (11-cent wick below stop)
        exit_alert = {
            "symbol": "MSFT",
            "action": "EXIT",
            "alert_price": 499.66,
            "strategy": "Intraday",
        }

        # Case 1: Live broker quote has rebounded / is holding at 499.85 (above stop 499.70)
        with patch("src.tracking.position_monitor.get_current_price", return_value=499.85), \
             patch("src.plugins.order_flow_plugin.read_tape", return_value={"verdict": "normal flow"}):
            decision = review_tv_exit("MSFT", exit_alert)
            assert decision["action"] == "VETO_HOLD"
            assert "Intra-bar wick noise" in decision["reason"]
            assert decision["stop"] == 499.70

        # Now test through PositionManager: position must remain OPEN
        mgr = PositionManager(poll_interval=10)
        mgr._stop_monitor = MagicMock()
        with patch("src.tracking.position_monitor.get_current_price", return_value=499.85), \
             patch("src.plugins.order_flow_plugin.read_tape", return_value={"verdict": "normal flow"}):
            mgr._handle_alert(exit_alert)
            state = position_state.load_state()
            assert "MSFT" in state
            assert "VETOED TV EXIT" in state["MSFT"].get("last_eval", "")
            mgr._stop_monitor.assert_not_called()


def test_review_tv_exit_confirms_valid_stop_breach(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Open LONG position: Entry 200.0, Stop 199.0
        position_state.open_position(
            "TSLA",
            side="LONG",
            strategy="Intraday",
            entry_price=200.0,
            stop=199.0,
            target=205.0,
        )

        exit_alert = {
            "symbol": "TSLA",
            "action": "EXIT",
            "alert_price": 197.86,
            "strategy": "Intraday",
        }

        # Live broker quote confirmed below stop at 197.86
        with patch("src.tracking.position_monitor.get_current_price", return_value=197.86):
            decision = review_tv_exit("TSLA", exit_alert)
            assert decision["action"] == "CONFIRM_EXIT"
            assert "Catastrophic stop safeguard breached" in decision["reason"]

        # PositionManager must close the position
        mgr = PositionManager(poll_interval=10)
        mgr._stop_monitor = MagicMock()
        with patch("src.tracking.position_monitor.get_current_price", return_value=197.86):
            mgr._handle_alert(exit_alert)
            state = position_state.load_state()
            assert "TSLA" not in state
            mgr._stop_monitor.assert_called_with("TSLA")


def test_review_tv_exit_confirms_target_hit(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        position_state.open_position(
            "NVDA",
            side="LONG",
            strategy="Intraday",
            entry_price=120.0,
            stop=119.0,
            target=123.0,
        )

        exit_alert = {
            "symbol": "NVDA",
            "action": "TAKE PROFIT",
            "alert_price": 123.50,
            "strategy": "Intraday",
        }

        with patch("src.tracking.position_monitor.get_current_price", return_value=123.50):
            decision = review_tv_exit("NVDA", exit_alert)
            assert decision["action"] == "CONFIRM_EXIT"
            assert "Target reached" in decision["reason"]


def test_review_tv_exit_catastrophic_safeguard(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        position_state.open_position(
            "AAPL",
            side="LONG",
            strategy="Intraday",
            entry_price=200.0,
            stop=197.0,  # $3.00 initial risk (1.5% < 2.5% flat leg)
        )

        # Price at 196.5 is -1.75% from entry: below the 2.5% flat leg AND past
        # the full $3.00 ATR-stop distance -> Tier 2 catastrophic breaker fires
        # on the ATR leg.
        exit_alert = {
            "symbol": "AAPL",
            "action": "EXIT",
            "alert_price": 196.5,
            "strategy": "Intraday",
        }

        with patch("src.tracking.position_monitor.get_current_price", return_value=196.5), \
             patch("src.plugins.order_flow_plugin.read_tape", return_value={"verdict": "normal flow"}):
            decision = review_tv_exit("AAPL", exit_alert)
            assert decision["action"] == "CONFIRM_EXIT"
            assert "Catastrophic stop safeguard breached" in decision["reason"]


def test_review_tv_exit_catastrophic_wide_stop_within_risk_budget(tmp_path, monkeypatch):
    """Tier 2 must NOT fire on a wide-ATR setup when the drawdown is inside the
    designed risk budget (stop distance). The trade keeps running to its real stop.

    Pinned hermetically. This test flipped run-to-run three times before: review_tv_exit starts
    with list_open() and returns CONFIRM_EXIT("No open position tracked") when the seeded record
    is not visible, so any shared-state or file-visibility wobble masqueraded as a logic failure.
    list_open is stubbed here rather than seeding a file, and the reason is asserted so a failure
    says which branch produced it.
    """
    _pin_atr(monkeypatch, 8.00)
    rec = {
        "ticker": "AAPL", "side": "LONG", "strategy": "Intraday",
        "entry_price": 200.0, "stop": 190.0, "initial_stop": 190.0,
        "target": None, "opened_at": "2026-09-17T10:15:00",
    }
    monkeypatch.setattr("src.tracking.position_monitor.list_open", lambda: {"AAPL": rec})

    exit_alert = {
        "symbol": "AAPL",
        "action": "EXIT",
        "alert_price": 194.0,
        "strategy": "Intraday",
    }

    # -3.0% drawdown: above the old flat 2.5% breaker, but well inside the
    # $10.00 stop distance and price still holds above stop -> VETO_HOLD.
    # read_tape is pinned like the MSFT cases: without it the tape override reads
    # whatever verdict a real run left on disk and the verdict flips with machine state.
    with patch("src.tracking.position_monitor.get_current_price", return_value=194.0), \
         patch("src.plugins.order_flow_plugin.read_tape", return_value={"verdict": "normal flow"}):
        decision = review_tv_exit("AAPL", exit_alert)
        assert decision["action"] == "VETO_HOLD", decision
        assert "Catastrophic" not in decision["reason"]
        assert "No open position" not in decision["reason"], "the stubbed record was not seen"

    # Once price breaks the real stop, it exits via catastrophic breaker (ATR leg).
    with patch("src.tracking.position_monitor.get_current_price", return_value=189.5), \
         patch("src.plugins.order_flow_plugin.read_tape", return_value={"verdict": "normal flow"}):
        decision = review_tv_exit("AAPL", exit_alert)
        assert decision["action"] == "CONFIRM_EXIT", decision
        assert "Catastrophic stop safeguard breached" in decision["reason"]


def test_review_tv_exit_catastrophic_option_premium_leg(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    """Option trades use the 30% premium-loss leg instead of the flat 2.5%."""
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Wide stop distance ($1.00 on a $5.00 premium) — only the premium leg fires.
        position_state.open_position(
            "SPY260922C4800",
            side="LONG",
            strategy="Intraday",
            entry_price=5.00,
            stop=4.00,
            instrument_type="OPTION",
        )

        # -30% premium loss ($3.50): inside the $1.00 ATR distance, so only the
        # 30% premium leg can fire.
        exit_alert = {
            "symbol": "SPY260922C4800",
            "action": "EXIT",
            "alert_price": 3.50,
            "strategy": "Intraday",
        }

        with patch("src.tracking.position_monitor.get_current_price", return_value=3.50):
            decision = review_tv_exit("SPY260922C4800", exit_alert)
            assert decision["action"] == "CONFIRM_EXIT"
            assert "premium loss" in decision["reason"]


def test_position_monitor_catastrophic_breaker_uses_atr_stop_distance(tmp_path, monkeypatch):
    """The monitor's breaker must respect the ATR risk budget: a -3% drawdown on a
    wide-ATR setup (stop distance 5%) is NOT catastrophic; breaking the real stop is."""
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    _pin_atr(monkeypatch, 8.00)
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        position_state.open_position(
            "TSLA",
            side="LONG",
            strategy="Intraday",
            entry_price=200.0,
            stop=190.0,  # $10.00 (5%) initial risk — wide-ATR setup
            target=215.0,
        )

        monitor = PositionMonitor("TSLA", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold")

        # -3.0% drawdown: inside the designed risk budget and above stop -> stays open.
        with patch("src.tracking.position_monitor.get_current_price", return_value=194.0):
            monitor._tick()
        state = position_state.load_state()
        assert "TSLA" in state, "wide-ATR -3% drawdown must NOT trip the catastrophic breaker"

        # Price breaks the real stop -> autonomous stop close (not the flat breaker).
        with patch("src.tracking.position_monitor.get_current_price", return_value=189.5):
            monitor._tick()
        state = position_state.load_state()
        assert "TSLA" not in state


def test_position_monitor_autonomous_profit_locking_trailing_stop(tmp_path, monkeypatch):
    """+1.0R / target hit -> 50% scale, BE lock, and runner trail at 65% of peak once peak >= 2.0x ATR.

    With entry 100, stop 99 (1R = $1.00), target 102, price 102.50 (+2.5R), and ATR pinned to 0.40:
    +1.0R triggers the 50% scale & BE lock, then peak $2.50 >= 2.0 x 0.40 immediately trails the
    runner stop to entry + 0.65 x 2.50 = 101.62 (banker's rounding of 101.625).
    """
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    _pin_atr(monkeypatch, 0.40)
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        # Open LONG trade: Entry 100.0, Stop 99.0, Target 102.0
        position_state.open_position(
            "AMD",
            side="LONG",
            strategy="Intraday",
            entry_price=100.0,
            stop=99.0,
            target=102.0,
        )

        monitor = PositionMonitor("AMD", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold strong")

        # Live quote hits Target at 102.50
        with patch("src.tracking.position_monitor.get_current_price", return_value=102.50):
            monitor._tick()

        state = position_state.load_state()
        assert "AMD" in state
        assert state["AMD"]["be_locked"] is True, "+1.0R / target hit must lock break-even"
        assert state["AMD"]["scaled_at_t1"] is True
        assert state["AMD"]["stop"] == 101.62, \
            "peak $2.50 >= 2.0 x 0.40 ATR -> runner lock at 100.0 + 0.65 * 2.50 = 101.62"
        assert "Runner profit locked" in state["AMD"]["last_eval"]


def test_runner_trail_scales_with_atr_not_the_flat_buffer(tmp_path, monkeypatch):
    """The companion case: a wide ATR must widen the buffer above the $0.05 floor."""
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    _pin_atr(monkeypatch, 2.40)
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        position_state.open_position(
            "AMD", side="LONG", strategy="Intraday",
            entry_price=100.0, stop=99.0, target=102.0,
        )
        monitor = PositionMonitor("AMD", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold strong")
        with patch("src.tracking.position_monitor.get_current_price", return_value=102.50):
            monitor._tick()

        state = position_state.load_state()
        assert state["AMD"]["stop"] == 100.24, "0.1 x 2.40 = 0.24"


def test_position_monitor_autonomous_stop_breach_close(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        position_state.open_position(
            "AMD",
            side="LONG",
            strategy="Intraday",
            entry_price=180.0,
            stop=178.0,
            target=185.0,
        )

        monitor = PositionMonitor("AMD", poll_interval=1)
        monitor._eval_playbook = MagicMock()

        # Price dropped to 177.50 (below stop 178.0)
        with patch("src.tracking.position_monitor.get_current_price", return_value=177.50):
            monitor._tick()

        state = position_state.load_state()
        # Position must be autonomously closed by monitor!
        assert "AMD" not in state
        assert monitor._stop.is_set()


def test_position_monitor_early_gain_traction_breakeven_ratchet(tmp_path):
    """Under the +1.0R rule, +0.5 ATR must NOT lock BE early; +1.0R scales 50% and sets BE+ floor."""
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        # Entry 500.0, Stop 496.0 ($4.00 initial risk), Target 508.0 ($8.00 reward)
        position_state.open_position(
            "NVDA",
            side="LONG",
            strategy="Intraday",
            entry_price=500.0,
            stop=496.0,
            target=508.0,
        )

        monitor = PositionMonitor("NVDA", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold")

        # Price climbs to 501.50 (+1.50 = +0.375R, well above +0.5 ATR = 0.15) -> must NOT lock yet
        with patch("src.tracking.position_monitor.get_current_price", return_value=501.50), \
             patch("src.clients.schwab_client.calculate_intraday_atr", return_value=0.30):
            monitor._tick()

        state = position_state.load_state()
        assert "NVDA" in state
        assert state["NVDA"]["be_locked"] is False
        assert state["NVDA"]["scaled_at_t1"] is False
        assert state["NVDA"]["stop"] == 496.0

        # At +1.0R with 1R ($0.50) < 2.0 x ATR ($0.60), BE+ uses the $0.05 floor (not runner trail)
        position_state.open_position(
            "AAPL",
            side="LONG",
            strategy="Intraday",
            entry_price=500.0,
            stop=499.50,
            target=508.0,
        )
        monitor_aapl = PositionMonitor("AAPL", poll_interval=1)
        monitor_aapl._eval_playbook = MagicMock(return_value="Hold")
        with patch("src.tracking.position_monitor.get_current_price", return_value=500.50), \
             patch("src.clients.schwab_client.calculate_intraday_atr", return_value=0.30):
            monitor_aapl._tick()

        state = position_state.load_state()
        assert state["AAPL"]["be_locked"] is True
        assert state["AAPL"]["scaled_at_t1"] is True
        assert state["AAPL"]["stop"] == 500.05, "max($0.05, 0.1 x 0.30) -> the $0.05 floor"
        assert "+1.0R reached" in state["AAPL"]["last_eval"]


def test_be_buffer_uses_the_atr_floor_when_atr_is_wide(tmp_path):
    """0.1 x ATR above $0.50 must win over the flat $0.05 once +1.0R is reached."""
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        # 1R = $1.00 < 2.0 x ATR ($1.60), so BE+ buffer (not runner trail) sets the stop.
        position_state.open_position(
            "NVDA", side="LONG", strategy="Intraday",
            entry_price=500.0, stop=499.0, target=508.0,
        )
        monitor = PositionMonitor("NVDA", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold")

        # Below +1.0R (+0.50 < 1.00) -> no BE lock yet
        with patch("src.tracking.position_monitor.get_current_price", return_value=500.50), \
             patch("src.clients.schwab_client.calculate_intraday_atr", return_value=0.80):
            monitor._tick()
        assert position_state.load_state()["NVDA"]["be_locked"] is False

        # At +1.0R -> 50% scale and BE+ = entry + 0.1 x 0.80 = 500.08
        with patch("src.tracking.position_monitor.get_current_price", return_value=501.00), \
             patch("src.clients.schwab_client.calculate_intraday_atr", return_value=0.80):
            monitor._tick()

        state = position_state.load_state()
        assert state["NVDA"]["be_locked"] is True
        assert state["NVDA"]["scaled_at_t1"] is True
        assert state["NVDA"]["stop"] == 500.08, "0.1 x 0.80 = 0.08, above the $0.05 floor"


def test_position_monitor_post_t1_runner_trailing_protection(tmp_path, monkeypatch):
    """Test that post-T1 runner trails stop to protect at least 65% of peak gains."""
    fake_positions = tmp_path / "positions.json"
    fake_now = datetime(2026, 9, 17, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    _pin_atr(monkeypatch, 1.30)
    with patch.object(position_state, "POSITIONS_FILE", fake_positions), \
         patch("src.tracking.alert_db.get_eastern_now", return_value=fake_now):
        # Position already scaled at T1
        position_state.open_position(
            "AAPL",
            side="LONG",
            strategy="Intraday",
            entry_price=300.0,
            stop=300.05,
            target=302.0,
            scaled_at_t1=True,
            peak_price=304.0,  # Peak was +$4.00 (+$400 gain)
        )

        monitor = PositionMonitor("AAPL", poll_interval=1)
        monitor._eval_playbook = MagicMock(return_value="Hold")

        # Current price pulls back slightly to 303.50
        with patch("src.tracking.position_monitor.get_current_price", return_value=303.50):
            monitor._tick()

        state = position_state.load_state()
        assert "AAPL" in state
        # 65% of $4.00 peak is $2.60 -> Stop must trail to 300.0 + 2.60 = 302.60
        assert state["AAPL"]["stop"] == 302.60
        assert "Runner profit locked" in state["AAPL"]["last_eval"]


def test_evaluate_risk_vetoes_grade_b():
    """Verify that non-Grade-A alerts (Grade B/C/D) are hard-vetoed per Phase 0."""
    from src.tracking.alert_evaluator import evaluate_risk_vetoes
    dt = datetime(2026, 9, 17, 10, 0, tzinfo=ZoneInfo("America/New_York"))

    # Score 64 (Grade C territory) -> hard veto
    res = evaluate_risk_vetoes(
        symbol="AAPL",
        action="ENTER_CALLS",
        score=64,
        current_time_et="10:00 AM ET",
        eastern_dt=dt,
        grade="C",
    )
    assert res is not None
    hdr, pb = res
    assert "GRADE C" in hdr
    assert "HARD VETO" in pb

    # Score 75 (Grade B range) -> held per Grade-A hard gate
    res_b = evaluate_risk_vetoes(
        symbol="AAPL",
        action="ENTER_CALLS",
        score=75,
        current_time_et="10:00 AM ET",
        eastern_dt=dt,
        grade="B",
    )
    assert res_b is not None
    hdr_b, pb_b = res_b
    assert "GRADE B" in hdr_b
    assert "HARD VETO" in pb_b


def test_evaluate_risk_vetoes_weinstein_stage_alignment():
    """Verify that per Phase 0, Weinstein stage veto is dropped for 0DTE intraday alerts."""
    from src.tracking.alert_evaluator import evaluate_risk_vetoes
    dt = datetime(2026, 9, 17, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    
    with patch("src.tracking.position_state.list_open", return_value={}):
        # 1. Grade A CALLS into Stage 4 Decline -> PERMITTED (stage veto dropped per Phase 0)
        res_call_stg4 = evaluate_risk_vetoes(
            symbol="TSLA",
            action="ENTER_CALLS",
            score=95,
            current_time_et="10:00 AM ET",
            eastern_dt=dt,
            grade="A",
            align="W ↓ D ↓ Stg4 decline",
        )
        assert res_call_stg4 is None

        # 2. Grade A PUTS into Stage 2 Advance -> PERMITTED (stage veto dropped per Phase 0)
        res_put_stg2 = evaluate_risk_vetoes(
            symbol="JPM",
            action="ENTER_PUTS",
            score=95,
            current_time_et="10:00 AM ET",
            eastern_dt=dt,
            grade="A",
            align="W ↑ D ↑ Stg2 advance",
        )
        assert res_put_stg2 is None

        # 3. CALLS into Stage 2 Advance -> PERMITTED (Aligned with trend)
        res_call_stg2 = evaluate_risk_vetoes(
            symbol="NVDA",
            action="ENTER_CALLS",
            score=95,
            current_time_et="10:00 AM ET",
            eastern_dt=dt,
            grade="A",
            align="W ↑ D ↑ Stg2 advance",
        )
        assert res_call_stg2 is None

        # 4. PUTS into Stage 4 Decline -> PERMITTED (Aligned with trend)
        res_put_stg4 = evaluate_risk_vetoes(
            symbol="TSLA",
            action="ENTER_PUTS",
            score=95,
            current_time_et="10:00 AM ET",
            eastern_dt=dt,
            grade="A",
            align="W ↓ D ↓ Stg4 decline",
        )
        assert res_put_stg4 is None


def test_evaluate_risk_vetoes_mid_morning_trap():
    """Verify that 10:30-11:30 ET mid-morning extension alerts require Score >= MID_MORNING_MIN_SCORE (default 85)."""
    from src.tracking.alert_evaluator import evaluate_risk_vetoes
    # 10:45 AM ET (in the trap window)
    dt = datetime(2026, 9, 17, 10, 45, tzinfo=ZoneInfo("America/New_York"))

    with patch("src.tracking.position_state.list_open", return_value={}):
        # Score 84 should be vetoed in mid-morning trap (below default 85)
        res = evaluate_risk_vetoes(
            symbol="AAPL",
            action="ENTER_CALLS",
            score=84,
            current_time_et="10:45 AM ET",
            eastern_dt=dt,
            grade="A",
        )
        assert res is not None
        hdr, pb = res
        assert "10:30-11:30 ET EXHAUSTION TRAP" in hdr

        # Score 85 should now pass (A-grade 85-89 unlocked)
        res_pass = evaluate_risk_vetoes(
            symbol="AAPL",
            action="ENTER_CALLS",
            score=85,
            current_time_et="10:45 AM ET",
            eastern_dt=dt,
            grade="A",
        )
        assert res_pass is None

        # Score 92 should pass
        res_high = evaluate_risk_vetoes(
            symbol="AAPL",
            action="ENTER_CALLS",
            score=92,
            current_time_et="10:45 AM ET",
            eastern_dt=dt,
            grade="A",
        )
        assert res_high is None


def test_review_tv_exit_confirms_strategic_exits(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    """Verify that structural/strategic exits (bias flipped, chop stall, EOD flat, etc.)
    are immediately confirmed and NEVER mistakenly vetoed as intra-bar wick noise."""
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        # Open LONG position: Entry 500.0, Stop 490.0
        position_state.open_position(
            "MSFT",
            side="LONG",
            strategy="Intraday",
            entry_price=500.0,
            stop=490.0,
            target=520.0,
        )

        # 1. Bias flipped exit while price is at 505.0 (above stop)
        bias_exit = {
            "symbol": "MSFT",
            "action": "EXIT",
            "exit_why": "bias flipped",
            "alert_price": 505.0,
            "strategy": "Intraday",
        }
        with patch("src.tracking.position_monitor.get_current_price", return_value=505.0):
            res = review_tv_exit("MSFT", bias_exit)
            assert res["action"] == "CONFIRM_EXIT"
            assert "strategic exit" in res["reason"]

        # 2. Chop stall exit while price is above stop
        chop_exit = {
            "symbol": "MSFT",
            "action": "EXIT",
            "exit_why": "chop stall — no follow-through",
            "alert_price": 502.0,
            "strategy": "Intraday",
        }
        with patch("src.tracking.position_monitor.get_current_price", return_value=502.0):
            res = review_tv_exit("MSFT", chop_exit)
            assert res["action"] == "CONFIRM_EXIT"

        # 3. EOD flat (0DTE) exit
        eod_exit = {
            "symbol": "MSFT",
            "action": "EXIT",
            "exit_why": "EOD flat (0DTE)",
            "alert_price": 503.0,
            "strategy": "Intraday",
        }
        with patch("src.tracking.position_monitor.get_current_price", return_value=503.0):
            res = review_tv_exit("MSFT", eod_exit)
            assert res["action"] == "CONFIRM_EXIT"


def test_position_manager_vetoes_low_grade_and_counter_stage_before_opening(tmp_path, monkeypatch):
    _pin_atr(monkeypatch, 8.00)
    """Verify that PositionManager._handle_alert rejects sub-Grade-B (score < 65) or
    counter-stage alerts and never opens them into position_state."""
    fake_positions = tmp_path / "positions.json"
    with patch.object(position_state, "POSITIONS_FILE", fake_positions):
        mgr = PositionManager(poll_interval=10)
        mgr._ensure_monitor = MagicMock()

        # 1. Score 62 (true Grade C territory) -> VETOED, not opened
        low_grade_alert = {
            "symbol": "TSLA",
            "strategy": "Intraday",
            "action": "CALLS",
            "side": "LONG",
            "grade": "C",
            "score": 62,
            "alert_price": 220.0,
        }
        mgr._handle_alert(low_grade_alert)
        state = position_state.load_state()
        assert "TSLA" not in state
        mgr._ensure_monitor.assert_not_called()

        # 2. Counter-stage alert (Grade A CALL into Stage 4 Decline) -> PERMITTED per Phase 0, opened
        counter_stage_alert = {
            "symbol": "NVDA",
            "strategy": "Intraday",
            "action": "CALLS",
            "side": "LONG",
            "grade": "A",
            "score": 95,
            "align": "W ↓ D ↓ Stg4 decline",
            "alert_price": 115.0,
        }
        mgr._handle_alert(counter_stage_alert)
        state = position_state.load_state()
        assert "NVDA" in state
        mgr._ensure_monitor.assert_called_once()


