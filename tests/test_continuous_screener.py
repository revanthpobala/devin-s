"""
tests/test_continuous_screener.py

Unit tests for the Continuous Schwab 1000 & Tastytrade Screener Daemon.
Verifies background lifecycle, Tastytrade volatility enrichment, 24/7 cloud price alert registration,
and API status endpoints.
"""

from unittest.mock import MagicMock, patch
import pytest

from src.screener.continuous_screener_daemon import (
    ContinuousScreenerDaemon,
    get_continuous_screener_status,
    pause_continuous_screener,
    resume_continuous_screener,
    start_continuous_screener_daemon,
    stop_continuous_screener_daemon,
    toggle_continuous_screener_pause,
    trigger_continuous_scan_now,
)


def test_continuous_screener_default_auto_alerts_disabled():
    """Verify Tastytrade cloud alerts are disabled by default on screener passes (only set after deep research)."""
    daemon = ContinuousScreenerDaemon()
    assert daemon.auto_alerts is False


def test_continuous_screener_initialization_and_status():
    daemon = ContinuousScreenerDaemon(poll_interval=300, top_n=5, auto_alerts=True)
    assert daemon.poll_interval == 300
    assert daemon.top_n == 5
    assert daemon.auto_alerts is True
    assert daemon.running is True

    status = daemon.get_status()
    assert status["running"] is True
    assert status["is_scanning"] is False
    assert status["poll_interval"] == 300
    assert status["scan_count"] == 0
    assert "market_hours" in status


def test_enrich_with_tastytrade_metrics_and_alerts():
    daemon = ContinuousScreenerDaemon(poll_interval=300, top_n=5, auto_alerts=True)

    long_picks = [
        {
            "symbol": "LYB",
            "side": "LONG",
            "price": 62.5,
            "support_level": 61.5,
            "target_level": 69.0,
            "priority_score": 75.0,
            "priority_tier": "HIGH_PRIORITY",
            "pb_funnel": True,
        }
    ]
    short_picks = [
        {
            "symbol": "XYZ",
            "side": "SHORT",
            "price": 100.0,
            "ceiling_level": 105.0,
            "target_level": 90.0,
            "priority_score": 70.0,
            "priority_tier": "HIGH_PRIORITY",
            "pb_funnel": True,
        },
        {
            "symbol": "WEAK",
            "side": "SHORT",
            "price": 50.0,
            "ceiling_level": 55.0,
            "target_level": 40.0,
            "priority_score": 40.0,
            "priority_tier": "MONITOR",
            "pb_funnel": False,
        },
    ]

    mock_metrics = [
        {
            "symbol": "LYB",
            "tos-implied-volatility-index-rank": "0.15",
            "implied-volatility-percentile": "0.10",
            "historical-volatility-30-day": "25.5",
            "iv-hv-30-day-difference": "5.0",
            "liquidity-rating": 4,
            "borrow-rate": "0.0",
            "lendability": "Easy To Borrow",
            "beta": "0.85",
        },
        {
            "symbol": "XYZ",
            "tos-implied-volatility-index-rank": "0.80",
            "implied-volatility-percentile": "0.75",
            "historical-volatility-30-day": "40.0",
            "iv-hv-30-day-difference": "-2.0",
            "liquidity-rating": 3,
            "borrow-rate": "1.5",
            "lendability": "Locate Required",
            "beta": "1.2",
        },
    ]

    with patch("src.screener.continuous_screener_daemon.TastytradeClient") as mock_tt_cls:
        mock_tt = MagicMock()
        mock_tt.get_auth_headers.return_value = {"Authorization": "Bearer fake"}
        mock_tt.get_market_metrics.return_value = mock_metrics
        mock_tt.create_quote_alert.return_value = {"alert-external-id": "test-alert-1"}
        mock_tt_cls.return_value = mock_tt

        alerts_created = daemon.enrich_with_tastytrade(long_picks, short_picks)

        # Cloud alerts follow the same gate as autonomous dispatch: PB funnel for longs, conviction for shorts.
        # So LYB gets 2 alerts (support + target), XYZ gets 2 alerts (ceiling + target), WEAK gets none.
        assert alerts_created == 4
        assert mock_tt.create_quote_alert.call_count == 4

        # Verify LYB enrichment
        lyb_tt = long_picks[0].get("tastytrade")
        assert lyb_tt is not None
        assert lyb_tt["connected"] is True
        assert lyb_tt["iv_rank"] == 15.0
        assert lyb_tt["iv_percentile"] == 10.0
        assert lyb_tt["hv30"] == 25.5
        assert lyb_tt["liquidity_rating"] == 4
        assert lyb_tt["lendability"] == "Easy To Borrow"
        assert long_picks[0]["tastytrade_alert_active"] is True

        # Verify XYZ enrichment (metrics attached; alerts registered for high-priority short)
        xyz_tt = short_picks[0].get("tastytrade")
        assert xyz_tt is not None
        assert xyz_tt["iv_rank"] == 80.0
        assert xyz_tt["borrow_rate"] == 1.5
        assert short_picks[0]["tastytrade_alert_active"] is True

        # Verify WEAK short (unqualified -> no alerts)
        assert short_picks[1].get("tastytrade_alert_active") is None


def test_enrich_with_tastytrade_idempotent_dedup():
    """A second enrichment pass must NOT create duplicate cloud alerts."""
    daemon = ContinuousScreenerDaemon(poll_interval=300, top_n=5, auto_alerts=True)

    picks = [
        {
            "symbol": "LYB",
            "side": "LONG",
            "price": 62.5,
            "support_level": 61.5,
            "target_level": 69.0,
            "priority_score": 75.0,
            "priority_tier": "HIGH_PRIORITY",
            "pb_funnel": True,
        }
    ]

    mock_metrics = [
        {
            "symbol": "LYB",
            "tos-implied-volatility-index-rank": "0.15",
            "implied-volatility-percentile": "0.10",
            "historical-volatility-30-day": "25.5",
            "iv-hv-30-day-difference": "5.0",
            "liquidity-rating": 4,
            "borrow-rate": "0.0",
            "lendability": "Easy To Borrow",
            "beta": "0.85",
        }
    ]

    # First pass: no existing alerts -> both alerts created
    with patch("src.screener.continuous_screener_daemon.TastytradeClient") as mock_tt_cls:
        mock_tt = MagicMock()
        mock_tt.get_auth_headers.return_value = {"Authorization": "Bearer fake"}
        mock_tt.get_market_metrics.return_value = mock_metrics
        mock_tt.get_quote_alerts.return_value = []
        mock_tt.create_quote_alert.return_value = {"alert-external-id": "a1"}
        mock_tt_cls.return_value = mock_tt

        created_first = daemon.enrich_with_tastytrade(list(picks), [])
        assert created_first == 2
        assert mock_tt.create_quote_alert.call_count == 2
        assert picks[0]["tastytrade_alert_active"] is True

    # Second pass: cloud already holds both alerts -> zero new creations
    with patch("src.screener.continuous_screener_daemon.TastytradeClient") as mock_tt_cls:
        mock_tt = MagicMock()
        mock_tt.get_auth_headers.return_value = {"Authorization": "Bearer fake"}
        mock_tt.get_market_metrics.return_value = mock_metrics
        mock_tt.get_quote_alerts.return_value = [
            {"symbol": "LYB", "operator": "<", "threshold": 61.5},
            {"symbol": "LYB", "operator": ">", "threshold": 69.0},
        ]
        mock_tt.create_quote_alert.return_value = None
        mock_tt_cls.return_value = mock_tt

        created_second = daemon.enrich_with_tastytrade(list(picks), [])
        assert created_second == 0
        assert mock_tt.create_quote_alert.call_count == 0
        # Still marked active because the alerts exist on the cloud.
        assert picks[0]["tastytrade_alert_active"] is True


def test_enrich_with_tastytrade_failure_not_marked_active():
    """If create_quote_alert returns None (failure), tastytrade_alert_active must be False."""
    daemon = ContinuousScreenerDaemon(poll_interval=300, top_n=5, auto_alerts=True)

    picks = [
        {
            "symbol": "BAD",
            "side": "LONG",
            "price": 10.0,
            "support_level": 9.5,
            "target_level": 12.0,
            "priority_score": 80.0,
            "priority_tier": "HIGH_PRIORITY",
            "pb_funnel": True,
        }
    ]

    with patch("src.screener.continuous_screener_daemon.TastytradeClient") as mock_tt_cls:
        mock_tt = MagicMock()
        mock_tt.get_auth_headers.return_value = {"Authorization": "Bearer fake"}
        mock_tt.get_market_metrics.return_value = []
        mock_tt.get_quote_alerts.return_value = []
        mock_tt.create_quote_alert.return_value = None  # simulated API failure
        mock_tt_cls.return_value = mock_tt

        created = daemon.enrich_with_tastytrade(picks, [])
        assert created == 0
        assert picks[0]["tastytrade_alert_active"] is False


def test_continuous_screener_run_scan_cycle():
    daemon = ContinuousScreenerDaemon(poll_interval=300, top_n=2, auto_alerts=False)

    fake_long = [
        {"symbol": "AAPL", "price": 220.0, "support_level": 218.0, "target_level": 230.0, "priority_score": 60.0}
    ]
    fake_short = []

    with patch("src.screener.schwab_pre_move_scan.check_market_tide", return_value={"is_bullish": True, "available": True, "trend_str": "BULLISH (TIDE ON)"}), \
         patch("src.screener.schwab_pre_move_scan.run_schwab_pre_move_scan", return_value={"long": fake_long, "short": fake_short}), \
         patch("src.screener.schwab_pre_move_scan.save_survivors_manifest") as mock_save_long, \
         patch("src.screener.schwab_pre_move_scan.save_short_manifest") as mock_save_short, \
         patch.object(daemon, "enrich_with_tastytrade", return_value=0), \
         patch("src.screener.continuous_screener_daemon.get_schwab_client", return_value=MagicMock()), \
         patch("src.tracking.schwab_portfolio_manager.sync_schwab_positions"):

        res = daemon.run_scan_cycle()

        assert res["success"] is True
        assert res["long_count"] == 1
        assert res["short_count"] == 0
        assert mock_save_long.called
        assert not mock_save_short.called

        status = daemon.get_status()
        assert status["scan_count"] == 1
        assert status["long_count"] == 1
        assert status["short_count"] == 0
        assert status["last_scan_time"] is not None


def test_continuous_screener_module_lifecycle():
    stop_continuous_screener_daemon()

    with patch("src.screener.continuous_screener_daemon.ContinuousScreenerDaemon.run_scan_cycle") as mock_cycle:
        daemon = start_continuous_screener_daemon(poll_interval=600)
        assert daemon is not None
        assert daemon.is_alive()

        status = get_continuous_screener_status()
        assert status["running"] is True

        triggered = trigger_continuous_scan_now()
        assert triggered is True

        stop_continuous_screener_daemon()
        assert daemon.running is False


def test_evaluate_and_dispatch_deep_research():
    daemon = ContinuousScreenerDaemon(poll_interval=300, auto_deep_research=True, max_concurrent_slots=2)
    daemon.max_auto_deep_per_day = 2

    candidates = [
        # PB set, highest proxy R:R -> dispatched first
        {"symbol": "LYB", "side": "LONG", "price": 62.5, "pb_funnel": True, "proxy_rr": 3.5,
         "priority_score": 75.0, "priority_tier": "HIGH_PRIORITY"},
        # No PB -> refused regardless of legacy score (every no-PB band measures stable negative)
        {"symbol": "NOPB", "side": "LONG", "price": 50.0, "pb_funnel": False, "proxy_rr": 9.0,
         "priority_score": 95.0, "priority_tier": "HIGH_PRIORITY"},
        # PB set, lower proxy R:R -> dispatched second
        {"symbol": "MBGL", "side": "LONG", "price": 30.0, "pb_funnel": True, "proxy_rr": 3.1,
         "priority_score": 40.0, "priority_tier": "MONITOR"},
        # PB set but exceeds cap of 2
        {"symbol": "EXCEED", "side": "LONG", "price": 80.0, "pb_funnel": True, "proxy_rr": 3.05,
         "priority_score": 71.0, "priority_tier": "HIGH_PRIORITY"},
        # PB unmeasured (None) -> refused, never promoted to a measured half
        {"symbol": "UNMEASURED", "side": "LONG", "price": 40.0, "pb_funnel": None, "proxy_rr": 5.0,
         "priority_score": 90.0, "priority_tier": "HIGH_PRIORITY"},
        # Weak short candidate lacking conviction -> refused
        {"symbol": "SHORT_WEAK", "side": "SHORT", "price": 40.0, "proxy_rr": 1.5,
         "priority_score": 40.0, "priority_tier": "MONITOR"},
    ]

    with patch.object(daemon, "dispatch_candidate_research", return_value=True) as mock_dispatch, \
         patch.object(daemon, "_is_job_active_in_db", return_value=False), \
         patch.object(daemon, "get_active_research_count", return_value=0), \
         patch("src.tracking.alert_db.queue_for_research"):

        dispatched = daemon.evaluate_and_dispatch_deep_research(candidates, "2029-01-01")

        # Must dispatch top 2 by (pb_funnel, proxy_rr): LYB (3.5) then MBGL (3.1)
        assert len(dispatched) == 2
        assert "LYB" in dispatched
        assert "MBGL" in dispatched
        assert "EXCEED" not in dispatched
        assert "NOPB" not in dispatched
        assert "UNMEASURED" not in dispatched
        assert "SHORT_WEAK" not in dispatched
        assert mock_dispatch.call_count == 2

        # Second call on same day should dispatch 0 because cap (2) is reached
        second_run = daemon.evaluate_and_dispatch_deep_research(candidates, "2029-01-01")
        assert len(second_run) == 0

        # Verify deduplication if candidate already in set
        status = daemon.get_status()
        assert status["auto_deep_count_today"] == 2
        assert "LYB" in status["auto_deep_dispatched_today"]


def test_evaluate_and_dispatch_deep_research_with_qualifying_short():
    """Verify that a qualified short candidate can be dispatched."""
    daemon = ContinuousScreenerDaemon(poll_interval=300, auto_deep_research=True, max_concurrent_slots=2)
    daemon.max_auto_deep_per_day = 2

    candidates = [
        {"symbol": "LYB", "side": "LONG", "price": 62.5, "pb_funnel": True, "proxy_rr": 3.5,
         "priority_score": 75.0, "priority_tier": "HIGH_PRIORITY"},
        {"symbol": "SHORT_PRIME", "side": "SHORT", "price": 40.0, "proxy_rr": 4.0, "short_rr": 4.0,
         "priority_score": 85.0, "priority_tier": "HIGH_PRIORITY"},
        {"symbol": "SHORT_WEAK", "side": "SHORT", "price": 40.0, "proxy_rr": 1.5,
         "priority_score": 40.0, "priority_tier": "MONITOR"},
    ]

    with patch.object(daemon, "dispatch_candidate_research", return_value=True) as mock_dispatch, \
         patch.object(daemon, "_is_job_active_in_db", return_value=False), \
         patch.object(daemon, "get_active_research_count", return_value=0), \
         patch("src.tracking.alert_db.queue_for_research"):

        dispatched = daemon.evaluate_and_dispatch_deep_research(candidates, "2029-01-02")

        assert len(dispatched) == 2
        assert "LYB" in dispatched
        assert "SHORT_PRIME" in dispatched
        assert "SHORT_WEAK" not in dispatched
        assert mock_dispatch.call_count == 2


def test_ranked_dispatch_sends_top_name_full_rest_mid():
    """F3: the ranked head of the selected list gets the FULL pipeline; the rest stay MID."""
    daemon = ContinuousScreenerDaemon(poll_interval=300, auto_deep_research=True, max_concurrent_slots=2)
    daemon.max_auto_deep_per_day = 2

    candidates = [
        {"symbol": "LYB", "side": "LONG", "price": 62.5, "pb_funnel": True, "proxy_rr": 3.5,
         "priority_score": 75.0, "priority_tier": "HIGH_PRIORITY"},
        {"symbol": "MBGL", "side": "LONG", "price": 30.0, "pb_funnel": True, "proxy_rr": 3.1,
         "priority_score": 40.0, "priority_tier": "MONITOR"},
    ]

    with patch.object(daemon, "dispatch_candidate_research", return_value=True) as mock_dispatch, \
         patch.object(daemon, "_is_job_active_in_db", return_value=False), \
         patch.object(daemon, "get_active_research_count", return_value=0), \
         patch("src.tracking.alert_db.queue_for_research"):

        daemon.evaluate_and_dispatch_deep_research(candidates, "2029-01-03")

    tiers_by_sym = {
        call.args[0]: call.kwargs.get("tier") for call in mock_dispatch.call_args_list
    }
    assert tiers_by_sym.get("LYB") == "FULL"
    assert tiers_by_sym.get("MBGL") == "MID"


def test_dispatch_candidate_research_passes_tier_to_research_request():
    """The tier parameter reaches ResearchRequest verbatim (invalid values degrade to MID)."""
    daemon = ContinuousScreenerDaemon(poll_interval=300)

    captured = {}

    def _fake_trigger(req):
        captured["tier"] = req.tier
        return {"status": "started"}

    with patch("src.ui.routes.research.trigger_research", side_effect=_fake_trigger):
        daemon.dispatch_candidate_research("LYB", "2029-01-04", tier="FULL")
        assert captured["tier"] == "FULL"

        daemon.dispatch_candidate_research("LYB", "2029-01-04", tier="bogus")
        assert captured["tier"] == "MID"

        daemon.dispatch_candidate_research("LYB", "2029-01-04")
        assert captured["tier"] == "MID"


def test_dispatch_gate_is_scoped_to_the_screener_intake():
    """PB was measured on Schwab daily bars. It must gate the screener intake ONLY.

    Any other intake keeps its own gate -- transferring PB to it would present an unmeasured
    threshold as a measurement. Screener candidates must still fail closed on a missing pb_funnel.
    """
    from src.screener.schwab_pre_move_scan import _dispatch_eligible

    # Screener intake: PB decides for longs, conviction decides for shorts.
    assert _dispatch_eligible({"side": "LONG", "pb_funnel": True}) == (True, "SCREENER_PB")
    assert _dispatch_eligible({"side": "LONG", "pb_funnel": False})[0] is False
    assert _dispatch_eligible({"side": "LONG", "pb_funnel": None})[0] is False
    assert _dispatch_eligible({"side": "LONG"})[0] is False, "absent pb_funnel must fail closed"
    assert _dispatch_eligible({"side": "SHORT", "pb_funnel": True})[0] is False
    assert _dispatch_eligible({"side": "SHORT", "priority_tier": "HIGH_PRIORITY"}) == (True, "SCREENER_SHORT_HIGH_PRIORITY")
    assert _dispatch_eligible({"side": "SHORT", "priority_score": 75.0}) == (True, "SCREENER_SHORT_MONITOR")
    assert _dispatch_eligible({"side": "SHORT", "priority_tier": "MONITOR", "priority_score": 40.0})[0] is False

    # Other intakes: never scored on PB, regardless of what pb_funnel says.
    ok, basis = _dispatch_eligible({"intake": "OTHER_SCANNER", "pb_funnel": None})
    assert ok is True and basis == "OTHER_SCANNER_INGEST_SCORE"
    assert _dispatch_eligible({"intake": "OTHER_SCANNER", "pb_funnel": False})[0] is True


def test_autonomous_pipeline_gate_refuses_without_pb():
    """The pipeline gate refuses weak/unqualified candidates, while non-PB longs and UNMEASURED movers
    can reach local/mid research (PB requirement is strictly for entry pushes).
    """
    from src.screener.schwab_pre_move_scan import run_autonomous_screener_pipeline

    for cand in (
        {"symbol": "WEAK_LONG", "side": "LONG", "pb_funnel": False, "priority_score": 40.0, "priority_tier": "MONITOR"},
        {"symbol": "SHORT_WEAK", "side": "SHORT", "proxy_rr": 1.5, "priority_score": 40.0, "priority_tier": "MONITOR"},
    ):
        res = run_autonomous_screener_pipeline([cand], auto_max=1, run_deep=True, date_str="2029-01-01")
        assert res == {"count": 0, "researched": []}, f"{cand['symbol']} should be refused"


def test_autonomous_pipeline_dispatches_qualifying_short():
    """Qualified short candidate (HIGH_PRIORITY or score >= 60) clears dispatch gate."""
    from src.screener.schwab_pre_move_scan import _dispatch_eligible

    ok, basis = _dispatch_eligible({"side": "SHORT", "priority_tier": "HIGH_PRIORITY", "priority_score": 75.0})
    assert ok is True and basis == "SCREENER_SHORT_HIGH_PRIORITY"

    ok_score, basis_score = _dispatch_eligible({"side": "SHORT", "priority_tier": "MONITOR", "priority_score": 65.0})
    assert ok_score is True and basis_score == "SCREENER_SHORT_MONITOR"

    refused, r_basis = _dispatch_eligible({"side": "SHORT", "priority_tier": "MONITOR", "priority_score": 45.0})
    assert refused is False and r_basis == "SCREENER_SHORT_MONITOR"


def test_survivors_manifest_preserves_pb_funnel_and_proxy_rr(tmp_path):
    """The manifest is an explicit projection, so it silently drops any key it does not name.

    pb_funnel and proxy_rr are the dispatch gate and the sort tiebreak. If the projection drops
    them, routes/screener.py sorts on long_rr instead of proxy_rr and the UI PB badge never
    renders -- with no error anywhere. Lock the projection down.
    """
    import json
    from src.screener.schwab_pre_move_scan import save_survivors_manifest

    cand = {
        "symbol": "ACME", "side": "LONG", "price": 100.0, "atr_pct": 2.0,
        "squeeze_on": True, "nr7": False, "relative_strength_20d": 1.5,
        "support_level": 98.0, "long_rr": 2.5, "pb_funnel": True, "proxy_rr": 3.42,
        "priority_score": 80.0, "priority_tier": "HIGH_PRIORITY",
    }
    no_pb = dict(cand, symbol="NOPB", pb_funnel=False, proxy_rr=1.1)
    unmeasured = dict(cand, symbol="UNMEASURED", pb_funnel=None, proxy_rr=None)

    with patch("src.screener.schwab_pre_move_scan.config.BASE_DIR", tmp_path):
        out = save_survivors_manifest([cand, no_pb, unmeasured], "2029-01-01")

    rows = {r["symbol"]: r for r in json.loads(out.read_text(encoding="utf-8"))}

    assert rows["ACME"]["pb_funnel"] is True
    assert rows["ACME"]["proxy_rr"] == 3.42
    assert rows["NOPB"]["pb_funnel"] is False
    assert rows["NOPB"]["proxy_rr"] == 1.1
    # Unmeasured must survive as None, not be defaulted to False/0.0.
    assert rows["UNMEASURED"]["pb_funnel"] is None
    assert rows["UNMEASURED"]["proxy_rr"] is None


def test_screener_feature_payload_and_pipeline_sequence(tmp_path):
    from src.screener.schwab_pre_move_scan import (
        create_screener_feature_payload,
        run_autonomous_screener_pipeline,
    )

    cand = {
        "symbol": "ACME",
        "side": "LONG",
        "price": 100.0,
        "ema20": 98.5,
        "sma50": 95.0,
        "sma200": 90.0,
        "support_level": 97.0,
        "entry_level": 99.0,
        "stop_level": 96.0,
        "target_level": 110.0,
        "priority_score": 80.0,
        "priority_tier": "HIGH_PRIORITY",
        "pb_funnel": True,
        "weinstein_stage": 1,
        "long_rr": 2.5,
        "ext_200_pct": 11.1,
        "is_extreme_reversal": True,
        "squeeze_on": True,
        "nr7": True,
    }

    # 1. Verify the typed payload carries explicit provenance + observed levels, and does NOT
    #    fabricate any Pine indicator fields (no fake Action Code / POC / VAH / VAL).
    payload = create_screener_feature_payload("ACME", cand, rt_quote={"price": 100.0})
    assert payload["ticker"] == "ACME"
    assert payload["datawindow_source"] == "SCHWAB_SCAN"
    assert payload["side"] == "LONG"
    assert payload["setup_family"] == "STAGE1_BASING"
    assert payload["price"] == 100.0
    assert payload["stop_level"] == 96.0
    assert payload["target_level"] == 110.0
    # Unavailable Pine fields are None — never fabricated.
    assert payload["poc"] is None
    assert payload["vah"] is None
    assert payload["val"] is None
    assert payload["action_long_code"] is None

    # 2. Verify the deterministic filter NEVER treats the payload as a Data Window PASS:
    #    it has no real indicator fields, so it CUTs as bad_data (no fabricated PASS lane).
    from src.logic.data_window_filter import triage_ticker

    triage = triage_ticker("ACME", payload, fetch_news=False)
    assert triage.get("triage") != "PASS"
    assert triage.get("pursue") is False

    # 3. Verify pipeline execution sequence:
    # If local research rejects the setup, Playwright scraping is NEVER called!
    with patch("subprocess.run") as mock_subproc, \
         patch("src.clients.schwab_client.get_realtime_quote", return_value={"price": 100.0}), \
         patch("src.clients.news_client.get_ticker_news", return_value={"raw_news": "ok"}), \
         patch("src.screener.schwab_pre_move_scan._register_slot", return_value="mock_job_slot"), \
         patch("src.screener.schwab_pre_move_scan.config.BASE_DIR", tmp_path):

        def mock_exists(self):
            # reports do not exist yet (no completed deep research)
            if "reports" in str(self):
                return False
            if "_chart.png" in str(self) or "_chart_zoom.png" in str(self):
                return False
            # thesis exists after local research
            if "_thesis.json" in str(self):
                return True
            return False

        with patch("pathlib.Path.exists", autospec=True, side_effect=mock_exists), \
             patch("pathlib.Path.read_text", return_value='{"send_for_deep_research": false, "triage": "CUT"}'):

            run_autonomous_screener_pipeline([cand], auto_max=1, run_deep=True, date_str="2029-01-01")

            # Check commands executed by subprocess.run
            called_cmds = [call.args[0] for call in mock_subproc.call_args_list]

            # Local research MUST be called
            assert any("run_local_research.py" in str(cmd) for cmd in called_cmds)

            # Playwright scraping MUST NOT be called because local research was not satisfied!
            assert not any("run_swing_research.py" in str(cmd) for cmd in called_cmds)
            # Deep research MUST NOT be called
            assert not any("run_deep_research.py" in str(cmd) for cmd in called_cmds)

        # Test approved setup: local research emits PASS and send_for_deep_research=True
        mock_subproc.reset_mock()
        with patch("pathlib.Path.exists", autospec=True, side_effect=mock_exists), \
             patch("pathlib.Path.read_text", return_value='{"send_for_deep_research": true, "triage": "PASS"}'):

            run_autonomous_screener_pipeline([cand], auto_max=1, run_deep=True, date_str="2029-01-01")

            called_cmds = [call.args[0] for call in mock_subproc.call_args_list]

            # 1. Local research called first
            assert any("run_local_research.py" in str(cmd) for cmd in called_cmds)
            # 2. Playwright scraping called ONLY AFTER local research is satisfied
            assert any("run_swing_research.py" in str(cmd) for cmd in called_cmds)
            # 3. Deep research dispatched in slot
            assert any("run_deep_research.py" in str(cmd) for cmd in called_cmds)
            # 4. Watch alerts synced
            assert any("run_watch_alerts.py" in str(cmd) for cmd in called_cmds)


def test_continuous_screener_pause_and_resume():
    """Verify pausing, resuming, and toggling pause state on daemon instance."""
    daemon = ContinuousScreenerDaemon(poll_interval=300)
    assert daemon.paused is False
    assert daemon.get_status()["paused"] is False

    # Pause
    daemon.pause()
    assert daemon.paused is True
    assert daemon.get_status()["paused"] is True
    assert "Paused" in daemon.get_status()["last_status"]

    # Resume
    daemon.resume()
    assert daemon.paused is False
    assert daemon.get_status()["paused"] is False

    # Toggle pause
    now_paused = daemon.toggle_pause()
    assert now_paused is True
    assert daemon.paused is True

    now_paused = daemon.toggle_pause()
    assert now_paused is False
    assert daemon.paused is False


def test_continuous_screener_pause_endpoints():
    """Verify FastAPI screener pause endpoints."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.ui.routes.screener import router as screener_router

    app = FastAPI()
    app.include_router(screener_router)
    client = TestClient(app)

    # Test toggle-pause endpoint
    res = client.post("/api/screener/toggle-pause")
    assert res.status_code == 200
    assert "paused" in res.json()

    # Test pause endpoint
    res_p = client.post("/api/screener/pause")
    assert res_p.status_code == 200
    assert res_p.json().get("paused") is True

    # Test resume endpoint
    res_r = client.post("/api/screener/resume")
    assert res_r.status_code == 200
    assert res_r.json().get("paused") is False





def test_scan_returns_picks_without_autonomous_flags(monkeypatch):
    from src.screener import schwab_pre_move_scan as sc

    pick = {"symbol": "QCOM", "price": 150.0, "lane": "BASING", "priority_score": 80.0, "weinstein_stage": 2}
    monkeypatch.setattr(sc, "get_schwab_client", lambda: object())
    monkeypatch.setattr(sc, "check_market_tide", lambda c: {"spy_20d_return": 0.0, "trend_str": "UP", "last_px": 500.0})
    monkeypatch.setattr(sc, "load_biotech_exclusion_set", lambda: set())
    monkeypatch.setattr(sc, "load_schwab_1000_tickers", lambda: ["QCOM"])
    monkeypatch.setattr(sc, "fetch_all_quotes_batch", lambda c, t: {"QCOM": {}})
    monkeypatch.setattr(sc, "stage1_fast_filter", lambda *a, **k: [pick])
    monkeypatch.setattr(sc, "run_stage2_technical_scan", lambda *a, **k: [pick])
    monkeypatch.setattr(sc, "stage1_short_filter", lambda *a, **k: [])
    monkeypatch.setattr(sc, "run_stage2_short_scan", lambda *a, **k: [])
    monkeypatch.setattr(sc, "save_survivors_manifest", lambda *a, **k: None)
    monkeypatch.setattr(sc, "save_short_manifest", lambda *a, **k: None)
    monkeypatch.setattr(sc, "save_scan_funnel", lambda *a, **k: None)
    monkeypatch.setattr(sc, "save_all_survivors_snapshot", lambda *a, **k: None)
    monkeypatch.setattr("src.screener.continuous_screener_daemon.enrich_candidates_with_tastytrade", lambda *a, **k: None)
    res = sc.run_schwab_pre_move_scan(top_n=5, side="both", target_date="2026-10-16", autonomous=False, auto_scrape=False)
    assert [p["symbol"] for p in res["long"]] == ["QCOM"] and res["short"] == []


def test_all_survivors_snapshot_merge_and_rsi2_zero(tmp_path, monkeypatch):
    import json
    from src.screener import schwab_pre_move_scan as sc

    monkeypatch.setattr(sc.config, "BASE_DIR", tmp_path)
    long_row = {
        "symbol": "AAPL", "side": "LONG", "lane": "BASING", "price": 200.0,
        "pattern": "Hammer", "rsi2": 0.0, "relative_strength_20d": 2.5, "long_rr": 2.4,
    }
    short_row = {
        "symbol": "XYZ", "side": "SHORT", "lane": "SHORT_EXHAUSTION", "price": 90.0,
        "pattern": "Shooting Star", "rel_20d_vs_spy": 8.0, "short_rr": 2.1,
    }
    p1 = sc.save_all_survivors_snapshot([long_row], [], "2026-12-20")
    first = json.loads(p1.read_text(encoding="utf-8"))
    assert len(first) == 1 and first[0]["rsi2"] == 0.0
    first_seen = first[0]["first_seen_at"]

    # Short-only pass with duplicate symbol must keep AAPL and dedupe XYZ.
    sc.save_all_survivors_snapshot([], [short_row, short_row], "2026-12-20")
    merged = json.loads(p1.read_text(encoding="utf-8"))
    assert [(r["symbol"], r["side"]) for r in merged] == [("AAPL", "LONG"), ("XYZ", "SHORT")]
    assert merged[0]["first_seen_at"] == first_seen
    assert merged[1]["rel_20d_vs_spy"] == 8.0 and merged[1]["long_rr"] is None

    # Re-check rsi2=0.0 isn't swallowed by `or 50.0`, and reject_out records granular reasons.
    reasons = []
    assert sc.evaluate_technical_coiling([{"close": 10}] * 10, 0.0, reject_out=reasons) is None
    assert reasons == ["short_history"]

    bars = [
        {"open": 100.0 - i * 0.2, "high": 101.0 - i * 0.2, "low": 99.0 - i * 0.2, "close": 100.0 - i * 0.2, "volume": 1_000_000}
        for i in range(60)
    ]
    monkeypatch.setattr(sc, "detect_candlestick_pattern_talib", lambda *a, **k: "None")
    monkeypatch.setattr(
        "src.screener.pine_screener_engine.evaluate_pine_screener_model",
        lambda df, side="LONG": {"weinstein_stage": 4, "priority_score": 10.0, "rev_zone_long": 0.0, "rsi2": 0.0, "is_extreme_reversal": False},
    )
    res_rev = sc.evaluate_technical_coiling(bars, -0.05, lane="REVERSAL")
    assert res_rev is not None and res_rev["rsi2"] == 0.0
    assert res_rev["bar_close"] == round(bars[-1]["close"], 2)

    # Biotech exclusion must fire in both Stage-1 filters and record biotech_exclusion.
    q_bio = {
        "MRNA": {"quote": {"lastPrice": 40.0, "52WeekHigh": 80.0, "52WeekLow": 30.0, "totalVolume": 2_000_000, "netPercentChange": -1.0}, "fundamental": {"avg10DaysVolume": 2_000_000}},
    }
    f_l = {"rejections": {}, "stage1_passed": {}}
    f_s = {"rejections": {}, "stage1_passed": {}}
    assert sc.stage1_fast_filter(q_bio, {"MRNA"}, funnel_tracker=f_l) == []
    assert f_l["rejections"]["biotech_exclusion"] == 1
    assert sc.stage1_short_filter(q_bio, {"MRNA"}, funnel_tracker=f_s) == []
    assert f_s["rejections"]["biotech_exclusion"] == 1


def test_should_use_local_judge_respects_idle_and_flags(monkeypatch):
    from src.clients import llm_client as lc

    monkeypatch.delenv("DEEP_RESEARCH_CLOUD", raising=False)
    monkeypatch.delenv("FORCE_LOCAL_JUDGE", raising=False)
    monkeypatch.delenv("FORCE_LOCAL_WRITER", raising=False)
    monkeypatch.delenv("LOCAL_JUDGE_WHEN_IDLE", raising=False)

    monkeypatch.setattr(lc, "_local_slots_idle", lambda: True)
    assert lc.should_use_local_judge() is True
    assert lc.should_use_local_judge(force_remote=True) is False

    monkeypatch.setattr(lc, "_local_slots_idle", lambda: False)
    assert lc.should_use_local_judge() is False

    monkeypatch.setenv("FORCE_LOCAL_JUDGE", "1")
    assert lc.should_use_local_judge() is True

    monkeypatch.setenv("DEEP_RESEARCH_CLOUD", "1")
    assert lc.should_use_local_judge() is False


def test_axon_fixes_plan_outcome_whipsaw_and_watch_clear(tmp_path, monkeypatch):
    import sqlite3
    from datetime import date
    from src.tracking import plan_outcome as po, watch_manager as wm
    from src.logic import postmortem as pm

    # 1. plan_outcome marks a stopped-out SHORT as STOPPED_OUT (not ABOVE_ZONE_RUNNING / stays armed).
    plan = {"entry_zone_low": 360.41, "entry_zone_high": 384.43, "tactical_stop": 395.77, "target_1": 289.69, "target_2": 271.7}
    lvl_res = [{"kind": "STOP", "level": 395.77, "outcome": po.OUT_STOPPED, "first_cross": "2026-12-08"}]
    j = po.judge_at_market(plan, 440.89, side="SHORT", level_results=lvl_res)
    assert j["position"] == "STOPPED_OUT" and j["outcome"] == "STOPPED_OUT" and "no longer armed" in j["verdict"]

    # 2. _whipsaw_same_side_block flags >=2 consecutive STOP_BREACHED on the same side.
    db = tmp_path / "research_watch.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE suggestions (id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, date TEXT, exit_reason TEXT)")
    conn.executemany(
        "INSERT INTO suggestions (ticker, side, date, exit_reason) VALUES (?, ?, ?, ?)",
        [
            ("AXON", "SHORT", "2026-11-19", "STOP_BREACHED"),
            ("AXON", "SHORT", "2026-11-20", "STOP_BREACHED"),
            ("AXON", "SHORT", "2026-11-24", "STOP_BREACHED"),
            ("AXON", "SHORT", "2026-11-27", "NOT_FILLED"),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(pm.config, "research_watch_db_path", lambda: db)
    blk = pm._whipsaw_same_side_block("AXON", today=date(2026, 12, 1))
    assert "WHIPSAW_SAME_SIDE (AXON): 3 consecutive SHORT STOP_BREACHED" in blk

    # 2b. 20+ recent LONG exits must not mask SHORT stopouts (per-side LIMIT 10).
    conn = sqlite3.connect(str(db))
    conn.executemany(
        "INSERT INTO suggestions (ticker, side, date, exit_reason) VALUES (?, ?, ?, ?)",
        [("AXON", "LONG", f"2026-11-{d:02d}", "TARGET_HIT") for d in range(1, 26)],
    )
    conn.commit()
    conn.close()
    assert "3 consecutive SHORT STOP_BREACHED" in pm._whipsaw_same_side_block("AXON", today=date(2026, 12, 1))

    # 3. Verify copilot_context SHORT stop check branch is present and side-aware.
    from pathlib import Path
    src = Path(wm.__file__).resolve().parents[1] / "ui" / "services" / "copilot_context.py"
    txt = src.read_text(encoding="utf-8")
    assert "is_short_plan = plan_side == \"SHORT\"" in txt
    assert "((live_spot >= stop_p) if is_short_plan else (live_spot <= stop_p))" in txt
