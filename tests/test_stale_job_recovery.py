import os
import sys
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock
import pytest

from src.ui.state import get_db, init_db
from src.ui.services.research_queue import (
    is_research_process_alive,
    reconcile_stale_running_jobs,
    get_active_local_research_count,
    _detect_stage_detail,
)


def test_stage_detector_ignores_dual_report_startup_banner():
    line = "[CRDO] Starting Agentic Deep Research Phase for 1 tickers (Dual Report Mode: Proprietary + Independent)..."
    assert _detect_stage_detail(line) is None


def test_stage_detector_distinguishes_sequential_model_b_launch():
    line = "[CRDO] Pass 2 — launching Model B sequentially on Local GPU (max tool batches: 3)..."
    assert _detect_stage_detail(line) == "Pass 2-IND — Independent"


def test_is_research_process_alive_rejects_non_research_process():
    """Verify that is_research_process_alive returns False when PID is not a python research script."""
    # Current process is pytest, not run_swing_research or run_deep_research
    my_pid = os.getpid()
    assert is_research_process_alive(my_pid, "COO", "job_fake_123") is False
    assert is_research_process_alive(-1, "COO") is False
    assert is_research_process_alive(None, "COO") is False


def test_is_research_process_alive_matches_research_process():
    """Verify that is_research_process_alive returns True when proc matches python research script."""
    mock_proc = MagicMock()
    mock_proc.name.return_value = "python.exe"
    mock_proc.cmdline.return_value = ["python", "run_swing_research.py", "2026-11-05", "--ticker", "COO"]

    with patch("psutil.pid_exists", return_value=True), patch("psutil.Process", return_value=mock_proc):
        assert is_research_process_alive(12345, "COO", "auto-COO-123") is True
        # Mismatched ticker
        assert is_research_process_alive(12345, "AAPL", "auto-AAPL-123") is False


def test_reconcile_stale_running_jobs_reaps_ghost_jobs(tmp_path, monkeypatch):
    """Verify that an abandoned/ghost job (like the 5k-minute COO run) is marked FAILED and frees slots."""
    db_file = tmp_path / "test_recovery.db"
    monkeypatch.setenv("STOCK_DB_PATH", str(db_file))
    init_db()

    ghost_jid = "auto-COO-ghost-test"
    old_time = (datetime.now(timezone.utc) - timedelta(minutes=5000)).isoformat()

    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            INSERT INTO active_research_jobs
            (job_id, ticker, mode, stage, status, started_at, target_date, tier, stage_detail, pid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ghost_jid, "COO", "local_only", "SCRAPING", "RUNNING", old_time, "2026-11-05", "MID", "Scraping TradingView", 99999))
        conn.commit()

    # Slot count should be 0 because PID 99999 is dead
    assert get_active_local_research_count() == 0

    # Run reconcile
    reconcile_stale_running_jobs()

    # Check status transitioned to FAILED
    with get_db() as conn:
        c = conn.cursor()
        row = c.execute("SELECT status, stage, error_message, completed_at FROM active_research_jobs WHERE job_id = ?", (ghost_jid,)).fetchone()
        assert row is not None
        assert row["status"] == "FAILED"
        assert row["stage"] == "ERROR"
        assert "Process terminated" in row["error_message"]
        assert row["completed_at"] is not None

