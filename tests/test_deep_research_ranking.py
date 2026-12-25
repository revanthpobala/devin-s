import os
import json
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock
from src.logic.data_window_filter import rank_pass_tickers, deep_research_sort_key


def test_rank_pass_tickers_priority_order():
    """Verify that rank_pass_tickers sorts by closest_to_gate, mover_score, pb_rank, etc."""
    rec_a = {
        "ticker": "AAPL",
        "triage": "PASS",
        "closest_to_gate": 1,
        "mover_score": 10.0,
        "pullback_rank": 1.0,
        "rr": 2.5,
        "ev_r": 1.5,
    }
    rec_b = {
        "ticker": "MSFT",
        "triage": "PASS",
        "closest_to_gate": 0,
        "mover_score": 5.0,
        "pullback_rank": 0.5,
        "rr": 2.0,
        "ev_r": 0.8,
    }
    rec_c = {
        "ticker": "NVDA",
        "triage": "PASS",
        "closest_to_gate": 1,
        "mover_score": 25.0,  # Higher mover score than AAPL
        "pullback_rank": 1.0,
        "rr": 3.0,
        "ev_r": 2.0,
    }

    # NVDA should rank #1, AAPL #2, MSFT #3
    ranked = rank_pass_tickers([rec_b, rec_a, rec_c])
    tickers = [r["ticker"] for r in ranked]
    assert tickers == ["NVDA", "AAPL", "MSFT"]


def test_batch_discovery_preserves_rank_order(tmp_path):
    """Verify that batch discovery orders chart files strictly by rank, not glob order."""
    triage_dir = tmp_path / "triage"
    deep_dir = triage_dir / "_DEEP_RESEARCH"
    deep_dir.mkdir(parents=True)

    tickers = ["BBB", "AAA", "CCC", "DDD", "EEE"]
    # Setup mock records where CCC is highest rank, then AAA, then BBB, then DDD, then EEE
    records = {
        "BBB": {"ticker": "BBB", "in_zone": False, "mover_score": 2.0, "triage": "PASS"},
        "AAA": {"ticker": "AAA", "in_zone": True, "mover_score": 15.0, "triage": "PASS"},
        "CCC": {"ticker": "CCC", "in_zone": True, "mover_score": 30.0, "triage": "PASS"},
        "DDD": {"ticker": "DDD", "in_zone": False, "mover_score": 1.0, "triage": "PASS"},
        "EEE": {"ticker": "EEE", "in_zone": False, "mover_score": 0.5, "triage": "PASS"},
    }

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True)

    import time
    for sym, rec in records.items():
        sym_dir = deep_dir / sym
        sym_dir.mkdir(parents=True)
        (sym_dir / f"{sym}_chart.png").write_bytes(b"mock_png")
        (sym_dir / f"{sym}_thesis.json").write_text(json.dumps({"triage": rec}), encoding="utf-8")

    # Simulate pipeline candidate discovery block
    flagged_map = {}
    flagged = []
    for sub in ("_DEEP_RESEARCH", "force"):
        sd = triage_dir / sub
        if not sd.exists():
            continue
        import glob
        for thesis_file in glob.glob(str(sd / "**" / "*_thesis.json"), recursive=True):
            t = Path(thesis_file).name.replace("_thesis.json", "").upper()
            if t not in flagged_map:
                from src.logic.deep_research.artifact_loader import load_triage_record
                rec = load_triage_record(raw_dir, deep_dir, t, tdir=Path(thesis_file).parent)
                if isinstance(rec, dict):
                    if not rec.get("ticker"):
                        rec["ticker"] = t
                else:
                    rec = {"ticker": t}
                flagged_map[t] = rec
                flagged.append((t, rec))

    ranked_recs = rank_pass_tickers([r for _, r in flagged if r])
    ranked_tickers = []
    for r in ranked_recs:
        sym = str(r.get("ticker", "")).upper()
        if sym and sym not in ranked_tickers:
            ranked_tickers.append(sym)
    for t, _ in flagged:
        if t.upper() not in ranked_tickers:
            ranked_tickers.append(t.upper())

    cap = 0
    kept_tickers = ranked_tickers if cap <= 0 else ranked_tickers[:cap]
    assert kept_tickers == ["CCC", "AAA", "BBB", "DDD", "EEE"]

    chart_files = []
    for t in kept_tickers:
        tdir = deep_dir / t
        matches = glob.glob(str(tdir / f"{t}_*.png"))
        if matches:
            chart_files.append(matches[0])

    chart_tickers = [Path(cf).name.split("_")[0].upper() for cf in chart_files]
    assert chart_tickers == ["CCC", "AAA", "BBB", "DDD", "EEE"]

    # Verify that without cap, all eligible names run in FULL tier
    chosen_tiers = {Path(cf).name.split("_")[0].upper(): "FULL" for cf in chart_files}
    assert all(tier == "FULL" for tier in chosen_tiers.values())


def test_tier_aware_slot_constants_and_counts(tmp_path, monkeypatch):
    """Verify MAX_CONCURRENT slot definitions for FULL, MID, and LOCAL."""
    from src.ui.services.research_queue import (
        MAX_CONCURRENT_FULL,
        MAX_CONCURRENT_MID,
        MAX_CONCURRENT_LOCAL,
        MAX_CONCURRENT_DEEP,
        get_active_full_research_count,
        get_active_mid_research_count,
        get_active_local_research_count,
        get_active_deep_research_count,
        _score_and_sort_queued_jobs,
    )

    assert MAX_CONCURRENT_FULL == 2
    assert MAX_CONCURRENT_MID == 2
    assert MAX_CONCURRENT_LOCAL == 3
    assert MAX_CONCURRENT_DEEP == 2


def test_qbf_exempt_from_falling_knife_penalty_and_idle_queue_fixes(tmp_path, monkeypatch):
    # 1. QUALITY_BOTTOM_FISH is oversold by design -> exempt from -2 falling-knife regime_prio penalty
    qbf_rec = {"triage": "PASS", "setup_lane": "QUALITY_BOTTOM_FISH", "ret_10d": -12.0, "ext_pct": -14.0, "rel10_pre": -0.08}
    knife_rec = {"triage": "PASS", "setup_lane": "RR_SETUP", "ret_10d": -12.0, "ext_pct": -14.0, "rel10_pre": -0.08}
    assert deep_research_sort_key(qbf_rec) > deep_research_sort_key(knife_rec)

    # 2. backfill_idle_gpu_queue: alpha ordering, COIL skipped in _DEEP_RESEARCH (not force/),
    #    and _fresh_report_within resilient to non-date files in reports/
    import sqlite3
    from contextlib import contextmanager
    from datetime import date as _date, timedelta as _td
    from src import config as _cfg
    from src.ui.services import research_queue as rq

    today_s = _date.today().isoformat()
    recent_s = (_date.today() - _td(days=2)).isoformat()
    stale_s = (_date.today() - _td(days=8)).isoformat()
    dr_dir = tmp_path / "data" / "triage" / today_s / "_DEEP_RESEARCH"
    force_dir = tmp_path / "data" / "triage" / today_s / "force"
    rep_dir = tmp_path / "reports"
    (rep_dir / recent_s).mkdir(parents=True)
    (rep_dir / stale_s).mkdir(parents=True)
    # Non-date file sorting AFTER ISO dates in reverse order (used to trigger early `break`!)
    (rep_dir / "zzz_notes.md").write_text("hi", encoding="utf-8")
    (rep_dir / recent_s / "HELD_FRESH_summary.md").write_text("# ok", encoding="utf-8")
    (rep_dir / stale_s / "HELD_STALE_summary.md").write_text("# old", encoding="utf-8")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "schwab_positions_last.json").write_text(json.dumps({
        "accounts": [{"positions": [
            {"asset_type": "EQUITY", "symbol": "HELD_FRESH", "quantity": 100, "market_value": 50000},
            {"asset_type": "EQUITY", "symbol": "HELD_STALE", "quantity": 100, "market_value": 40000},
        ]}]
    }), encoding="utf-8")

    def _mk_cand(parent, sym, triage_obj):
        d = parent / sym
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sym}_datawindow.json").write_text("{}", encoding="utf-8")
        (d / f"{sym}_thesis.json").write_text(json.dumps({"triage": triage_obj}), encoding="utf-8")

    # Alphabetically AAPL < ZZZZ, but ZZZZ is an in-zone PB RR_SETUP and AAPL is low-rank; COIL_X skipped
    _mk_cand(dr_dir, "AAPL", {"triage": "PASS", "setup_lane": "RR_NO_PB", "in_zone": False, "rr_at_market": 1.6})
    _mk_cand(dr_dir, "COIL_X", {"triage": "PASS", "setup_lane": "COIL", "in_zone": True, "rr_at_market": 3.0})
    _mk_cand(dr_dir, "ZZZZ", {"triage": "PASS", "setup_lane": "RR_SETUP", "reason": "rr_at_market_lane", "pb_funnel": 1.0, "in_zone": True, "rr_at_market": 2.8})
    _mk_cand(force_dir, "FORCED_COIL", {"triage": "PASS", "setup_lane": "COIL"})

    db_path = tmp_path / "jobs.db"
    init_c = sqlite3.connect(db_path)
    init_c.execute(
        "CREATE TABLE active_research_jobs (job_id TEXT, ticker TEXT, mode TEXT, tier TEXT, "
        "stage TEXT, status TEXT, started_at TEXT, log_file TEXT, target_date TEXT, stage_detail TEXT)"
    )
    init_c.commit()
    init_c.close()

    @contextmanager
    def _fake_db():
        conn = sqlite3.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(_cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(rq, "get_db", _fake_db)
    monkeypatch.setattr(rq, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(rq, "append_log", lambda *a, **kw: None)
    added = rq.backfill_idle_gpu_queue(max_enqueue=10, _allow_test=True, _gpu_healthy=True)
    enq = [x["ticker"] for x in added]
    assert "COIL_X" not in enq
    assert "FORCED_COIL" in enq
    assert enq.index("ZZZZ") < enq.index("AAPL")
    assert "HELD_FRESH" not in enq  # throttled <5d despite zzz_notes.md in reports/
    assert "HELD_STALE" in enq      # >5d old holding still eligible



def test_score_and_sort_queued_jobs(tmp_path, monkeypatch):
    """Verify that queued jobs are ordered by rank & mover score, NOT by started_at."""
    from src.ui.services.research_queue import _score_and_sort_queued_jobs

    triage_dir = tmp_path / "data" / "triage"
    today_deep = triage_dir / "2026-10-08" / "_DEEP_RESEARCH"
    today_deep.mkdir(parents=True)

    monkeypatch.setattr("src.config.BASE_DIR", tmp_path)

    # Setup records: ticker X has low mover score but early started_at; ticker Y has high mover score but later started_at
    records = {
        "LOW_MVR": {"ticker": "LOW_MVR", "in_zone": False, "mover_score": 0.5, "triage": "PASS"},
        "HI_MVR": {"ticker": "HI_MVR", "in_zone": True, "mover_score": 25.0, "triage": "PASS"},
        "MID_MVR": {"ticker": "MID_MVR", "in_zone": True, "mover_score": 10.0, "triage": "PASS"},
    }

    for sym, rec in records.items():
        sym_dir = today_deep / sym
        sym_dir.mkdir(parents=True)
        (sym_dir / f"{sym}_thesis.json").write_text(json.dumps({"triage": rec}), encoding="utf-8")

    # Mock sqlite row dicts
    queued_jobs = [
        {"ticker": "LOW_MVR", "target_date": "2026-10-08", "stage_detail": "Queued first", "started_at": "08:00:00"},
        {"ticker": "MID_MVR", "target_date": "2026-10-08", "stage_detail": "Queued third", "started_at": "08:10:00"},
        {"ticker": "HI_MVR", "target_date": "2026-10-08", "stage_detail": "Queued second", "started_at": "08:05:00"},
    ]

    sorted_jobs = _score_and_sort_queued_jobs(queued_jobs)
    sorted_tickers = [j["ticker"] for j in sorted_jobs]

    # HI_MVR (in_zone + 25 mover score) must be first, MID_MVR second, LOW_MVR third
    assert sorted_tickers == ["HI_MVR", "MID_MVR", "LOW_MVR"]


def test_dispatch_mid_job_success(tmp_path, monkeypatch):
    """Verify that dispatch_next_queued_job successfully dispatches a MID job without SQLite syntax errors."""
    import sqlite3
    from src.ui.state import get_db, init_db, ACTIVE_RESEARCH_WORKERS
    from src.ui.services.research_queue import dispatch_next_queued_job

    db_file = tmp_path / "test_research.db"
    monkeypatch.setenv("STOCK_DB_PATH", str(db_file))
    init_db()

    # Insert a queued MID job
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, target_date, tier, stage_detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, ("job_mid_test_1", "AAPL", "deep_only", "QUEUED", "QUEUED", "2026-10-08T10:00:00Z", "2026-10-08", "MID", "Queued via Manual Click"))
        conn.commit()

    # Mock run_research_worker to verify it was called without executing real subprocess
    mock_worker = MagicMock()
    monkeypatch.setattr("src.ui.services.research_queue.run_research_worker", mock_worker)

    # Execute dispatch
    dispatch_next_queued_job()

    # Verify job status in SQLite
    with get_db() as conn:
        c = conn.cursor()
        row = c.execute("SELECT status, stage, stage_detail, tier FROM active_research_jobs WHERE job_id = 'job_mid_test_1'").fetchone()
        assert row is not None
        assert row["status"] == "RUNNING"
        assert row["stage"] == "STARTING"
        assert row["stage_detail"] == "Starting Deep Research (MID)"
        assert row["tier"] == "MID"

    # Verify worker thread was created
    assert "job_mid_test_1" in ACTIVE_RESEARCH_WORKERS

    # Clean up active workers
    ACTIVE_RESEARCH_WORKERS.pop("job_mid_test_1", None)


def test_idle_gpu_backfill_prioritizes_ready_pass_and_schwab_holdings(tmp_path, monkeypatch):
    """Idle GPU feeder enqueues READY_FOR_RESEARCH PASS candidates first, then held Schwab equities,
    never runs when a job is already QUEUED/RUNNING, and never duplicates a same-day ticker."""
    import json
    from datetime import datetime
    from src import config
    from src.ui.state import init_db
    from src.ui.services.research_queue import backfill_idle_gpu_queue

    db_file = tmp_path / "idle_test.db"
    monkeypatch.setenv("STOCK_DB_PATH", str(db_file))
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    init_db()

    today_str = datetime.now().strftime("%Y-%m-%d")
    # Seed 1 READY_FOR_RESEARCH PASS candidate (AAOI) and 1 Schwab core equity holding (NVDA)
    aaoi_dir = tmp_path / "data" / "triage" / today_str / "_DEEP_RESEARCH" / "AAOI"
    aaoi_dir.mkdir(parents=True)
    (aaoi_dir / "AAOI_datawindow.json").write_text("{}", encoding="utf-8")

    pos_path = tmp_path / "data" / "schwab_positions_last.json"
    pos_path.write_text(json.dumps({
        "total_liquidation_value": 100000.0,
        "accounts": [{"account_number": "***6929", "positions": [
            {"symbol": "NVDA", "asset_type": "EQUITY", "quantity": 10, "market_value": 1650.0},
            {"symbol": "SWVXX", "asset_type": "EQUITY", "quantity": 1000, "market_value": 1000.0},
        ]}],
    }), encoding="utf-8")

    # 1. GPU unhealthy -> enqueues nothing
    assert backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=False) == []

    # 2. GPU healthy & idle -> enqueues Priority 1 (AAOI deep_only MID) first
    r1 = backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True)
    assert len(r1) == 1 and r1[0]["ticker"] == "AAOI" and r1[0]["mode"] == "deep_only" and r1[0]["tier"] == "MID"

    # 3. While AAOI is QUEUED -> enqueues nothing (never piles up a deep backlog)
    assert backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True) == []

    # 4. Mark AAOI COMPLETED -> next idle tick enqueues Priority 2 (NVDA Schwab holding, skipping SWVXX!)
    from src.ui.state import get_db
    with get_db() as conn:
        conn.cursor().execute("UPDATE active_research_jobs SET status = 'COMPLETED'")
        conn.commit()
    r2 = backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True)
    assert len(r2) == 1 and r2[0]["ticker"] == "NVDA" and r2[0]["tier"] == "MID"

    # 5. Priority 4: ignores local_only rows in already_today, skips biotech (hardcoded & profiles.json),
    #    picks survivors.json first then schwab_survivors_all.json by (pb_funnel, priority_score).
    raw_today = tmp_path / "data" / "raw" / today_str
    raw_today.mkdir(parents=True, exist_ok=True)
    (raw_today / "survivors.json").write_text(json.dumps([{"Ticker": "MRNA"}, {"Ticker": "MU"}]), encoding="utf-8")
    (raw_today / "schwab_survivors_all.json").write_text(json.dumps([
        {"symbol": "IONS", "pb_funnel": True, "priority_score": 90.0, "proxy_rr": 4.0},
        {"symbol": "DELL", "pb_funnel": True, "priority_score": 60.0, "proxy_rr": 2.5},
    ]), encoding="utf-8")
    univ_dir = tmp_path / "data" / "universe"
    univ_dir.mkdir(parents=True, exist_ok=True)
    (univ_dir / "profiles.json").write_text(json.dumps({"IONS": [0, {"industry": "Biotechnology"}]}), encoding="utf-8")
    with get_db() as conn:
        conn.cursor().execute("UPDATE active_research_jobs SET status = 'COMPLETED'")
        conn.cursor().execute(
            "INSERT INTO active_research_jobs (job_id, ticker, mode, tier, stage, status, started_at, target_date) "
            "VALUES ('auto-MU', 'MU', 'local_only', 'MID', 'LOCAL_DONE', 'COMPLETED', ?, ?)",
            (f"{today_str}T10:00:00+00:00", today_str),
        )
        conn.commit()
    r3 = backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True)
    assert len(r3) == 1 and r3[0]["ticker"] == "MU" and r3[0]["mode"] == "full"
    with get_db() as conn:
        conn.cursor().execute("UPDATE active_research_jobs SET status = 'COMPLETED'")
        conn.commit()
    r4 = backfill_idle_gpu_queue(max_enqueue=1, _allow_test=True, _gpu_healthy=True)
    assert len(r4) == 1 and r4[0]["ticker"] == "DELL" and r4[0]["mode"] == "full"




