from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.clients import earnings_client as ec
from src.logic import level_validation as lv
from src.logic import prefetch_facts as pf
from src.ui.routes.research import _clear_completed_earnings_binary

ET = ZoneInfo("America/New_York")


def test_is_same_day_earnings_done_respects_bto_amc_and_hard_signals():
    d = date(2026, 12, 1)
    # AMC (MRVL / CRDO): active before 16:30 ET, cleared at/after 16:30 ET
    assert not ec.is_same_day_earnings_done(d, time_of_day="AMC", now_et=datetime(2026, 12, 1, 15, 32, tzinfo=ET))
    assert not ec.is_same_day_earnings_done(d, time_of_day="AMC", now_et=datetime(2026, 12, 1, 16, 29, tzinfo=ET))
    assert ec.is_same_day_earnings_done(d, time_of_day="AMC", now_et=datetime(2026, 12, 1, 16, 30, tzinfo=ET))
    # BTO: active pre-open, cleared right at 09:30 ET
    assert not ec.is_same_day_earnings_done(d, time_of_day="BTO", now_et=datetime(2026, 12, 1, 9, 29, tzinfo=ET))
    assert ec.is_same_day_earnings_done(d, time_of_day="BTO", now_et=datetime(2026, 12, 1, 9, 30, tzinfo=ET))
    # Hard signals clear immediately even before clock cutoff (e.g., 16:05 ET AMC 8-K 2.02 or DW EPS)
    early = datetime(2026, 12, 1, 16, 5, tzinfo=ET)
    assert ec.is_same_day_earnings_done(d, time_of_day="AMC", sec_events=["2026-12-01: SEC 8-K items 2.02"], now_et=early)
    assert ec.is_same_day_earnings_done(
        d, time_of_day="AMC",
        dw={"_earnings_reaction_events": [{"date": "2026-12-01", "eps_reported": 1.36}]},
        now_et=early,
    )
    # Past date always cleared; future date never cleared
    assert ec.is_same_day_earnings_done(date(2026, 11, 30), now_et=datetime(2026, 12, 1, 8, 0, tzinfo=ET))
    assert not ec.is_same_day_earnings_done(date(2026, 12, 2), now_et=datetime(2026, 12, 1, 21, 0, tzinfo=ET))


def test_format_blocks_clear_post_print_and_keep_pre_print():
    cache_mrvl = {"MRVL": {"date": "2026-12-01", "source": "tastytrade", "time_of_day": "AMC", "fetched": datetime.now().isoformat()}}
    pre = datetime(2026, 12, 1, 15, 32, tzinfo=ET)
    post = datetime(2026, 12, 1, 21, 30, tzinfo=ET)

    with patch.object(ec, "_cache_read", return_value=cache_mrvl), \
         patch.object(pf, "_recent_sec_material_events", return_value=[]), \
         patch.object(pf, "_catalyst_ledger_events", return_value=[]):
        # Before MRVL AMC print (15:32 ET): binary stays active
        fb_pre = ec.format_earnings_fact_block("MRVL", dw={"_earnings_reaction_events": []}, now_et=pre)
        assert "FAIL (<3d)" in fb_pre and "2026-12-01 AMC" in fb_pre

        # After print (21:30 ET): binary is gone in both fact block and earnings packet
        fb_post = ec.format_earnings_fact_block("MRVL", dw={"_earnings_reaction_events": []}, now_et=post)
        assert "ALREADY REPORTED today (2026-12-01 AMC)" in fb_post
        assert "FAIL (<3d)" not in fb_post

        pkt = pf.build_earnings_packet("MRVL", spot=105.0, dw={}, now_et=post)
        assert pkt["report_date"] is None and pkt["in_window"] is False and pkt["reported_today"] == "2026-12-01"
        assert "ALREADY REPORTED today" in pf.format_earnings_packet(pkt)


def test_bto_clears_earnings_days_for_after_open():
    cache_bto = {"XYZ": {"date": "2026-12-01", "source": "tastytrade", "time_of_day": "BTO", "fetched": datetime.now().isoformat()}}
    with patch.object(ec, "_cache_read", return_value=cache_bto), \
         patch.object(ec, "get_next_earnings_days", return_value=0):
        assert lv.earnings_days_for("XYZ", "2026-12-01", {}, now_et=datetime(2026, 12, 1, 8, 30, tzinfo=ET)) == 0
        assert lv.earnings_days_for("XYZ", "2026-12-01", {}, now_et=datetime(2026, 12, 1, 9, 45, tzinfo=ET)) is None


def test_clear_completed_earnings_binary_on_frozen_mrvl_report():
    def _sample():
        return {
            "veto": "EVENT_RISK",
            "veto_fact": "Next earnings 2026-12-01, 0 trading days away — Q3 FY27 report lands after today's close.",
            "decision": {"code": "AVOID", "why": ["Event risk: Next earnings 2026-12-01"]},
            "earnings": {"date": "2026-12-01", "days": 0, "stance": "EXIT_BEFORE", "rationale": "after today's close"},
            "catalysts": [
                {"date": "2026-12-01", "event": "Q3 FY27 earnings after the close"},
                {"date": "2026-12-04", "event": "NFP jobs report"},
            ],
            "ex_earnings": {"verdict": "ARMED", "read": "absent the print the repair holds",
                            "levels": {"entry_low": {"name": "PINE_ZONE_LOW", "price": 145.0},
                                       "stop": {"name": "PINE_STOP", "price": 140.0},
                                       "target_1": {"name": "PINE_TARGET", "price": 160.0}},
                            "rr_at_entry": 2.5},
        }

    with patch.object(ec, "cached_earnings_time_of_day", return_value="AMC"):
        # At 15:32 ET (before AMC print): keep binary intact
        r_pre = _sample()
        _clear_completed_earnings_binary("MRVL", r_pre, now_et=datetime(2026, 12, 1, 15, 32, tzinfo=ET))
        assert r_pre["veto"] == "EVENT_RISK" and r_pre["earnings"]["date"] == "2026-12-01" and len(r_pre["catalysts"]) == 2

        # At 16:35 ET (after AMC print): clear binary veto, date, days, stance, and completed earnings catalyst
        r_post = _sample()
        _clear_completed_earnings_binary("MRVL", r_post, now_et=datetime(2026, 12, 1, 16, 35, tzinfo=ET))
        assert r_post["veto"] == "NONE"
        assert r_post["earnings"]["date"] is None
        assert r_post["earnings"]["days"] is None
        assert r_post["earnings"]["stance"] == "NONE"
        assert r_post["earnings"]["reported_date"] == "2026-12-01"
        assert [c["date"] for c in r_post["catalysts"]] == ["2026-12-04"]
        # the counterfactual no-earnings lane becomes the operative lane once the print is done
        assert r_post["ex_earnings"]["now_active"] is True
        assert "now_active" not in r_pre["ex_earnings"]

        # Non-earnings EVENT_RISK veto (e.g. IQV Investor Day) must survive the clearing
        r_other = _sample()
        r_other["veto_fact"] = "Investor Day scheduled for 2026-12-01 — same-day binary re-rating event."
        _clear_completed_earnings_binary("MRVL", r_other, now_et=datetime(2026, 12, 1, 16, 35, tzinfo=ET))
        assert r_other["veto"] == "EVENT_RISK"  # veto is not earnings-attributed — left intact
        assert r_other["earnings"]["date"] is None  # but the completed earnings binary itself still clears


def test_network_miss_preserves_valid_cache_instead_of_clobbering():
    # Legacy entry without time_of_day (pre-print, so needs_tod_refresh fires) +
    # all network sources failing must NOT erase the known earnings date.
    legacy = {"ABC": {"date": "2026-12-01", "source": "tastytrade", "fetched": datetime.now().isoformat()}}
    pre = datetime(2026, 12, 1, 10, 0, tzinfo=ET)
    written = {}
    with patch.object(ec, "_cache_read", return_value=legacy), \
         patch.object(ec, "_cache_write", side_effect=lambda sym, entry: written.update(entry)), \
         patch.object(ec, "_tasty_earnings", side_effect=Exception("api down")), \
         patch.object(ec, "_yf_dates", side_effect=Exception("api down")), \
         patch.object(ec, "_grounded_date", side_effect=Exception("api down")):
        d, src, tod, rep = ec._resolve_next_earnings_info("ABC", now_et=pre)
        assert d == date(2026, 12, 1) and rep is None  # binary date survives the outage
        assert written.get("date") == "2026-12-01"     # not clobbered to a negative-cache None
        # restored, not re-verified: only one negative-TTL window of validity, not another 12h
        age = (datetime.now() - datetime.fromisoformat(written["fetched"])).total_seconds()
        assert ec._CACHE_TTL_S - ec._NEG_TTL_S - 5 <= age < ec._CACHE_TTL_S

        # Same restore path post-print: restored same-day date still clears via clock
        post = datetime(2026, 12, 1, 17, 0, tzinfo=ET)
        d2, src2, tod2, rep2 = ec._resolve_next_earnings_info("ABC", now_et=post)
        assert d2 is None and rep2 == date(2026, 12, 1)

        # Genuinely unknown ticker (no cache) still writes the negative entry
        written.clear()
        d3, *_ = ec._resolve_next_earnings_info("ZZZ", now_et=pre)
        assert d3 is None and written.get("date") is None


def test_alert_evaluator_respects_bto_amc_same_day_print():
    from src.tracking import alert_evaluator as ae

    def _run(tod: str, now_et: datetime):
        metric = [{"symbol": "MRVL", "earnings": {"expected-report-date": "2026-12-01", "time-of-day": tod}}]
        with patch.object(ae, "TastytradeClient") as mock_tt, \
             patch.object(ae, "get_eastern_now", return_value=now_et), \
             patch.object(ae, "search_web", return_value=[]), \
             patch.object(ae, "fetch_options_chain_tool", return_value=""):
            mock_tt.return_value.get_market_metrics.return_value = metric
            return ae.build_live_market_context("MRVL")["earnings_proximity"]

    pre_amc = _run("AMC", datetime(2026, 12, 1, 15, 32, tzinfo=ET))
    assert pre_amc["is_imminent"] is True and pre_amc["days_remaining"] == 0 and "(AMC)" in pre_amc["report_date"]

    post_amc = _run("AMC", datetime(2026, 12, 1, 16, 35, tzinfo=ET))
    assert post_amc["is_imminent"] is False and post_amc["days_remaining"] is None and "ALREADY REPORTED today" in post_amc["earnings_gate"]

    post_bto = _run("BTO", datetime(2026, 12, 1, 9, 45, tzinfo=ET))
    assert post_bto["is_imminent"] is False and post_bto["days_remaining"] is None and "ALREADY REPORTED today" in post_bto["earnings_gate"]

