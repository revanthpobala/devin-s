"""
Research Queue Manager & Sequential Worker Pipeline.
Manages concurrency slots (MAX=2), FIFO queueing, and live process inspection.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

from src import config
from src.tracking.alert_db import update_research_status
from src.ui.state import (
    ACTIVE_RESEARCH_SUBPROCS,
    ACTIVE_RESEARCH_WORKERS,
    LOGS_DIR,
    MAX_CONCURRENT_RESEARCH,
    _QUEUE_DISPATCH_LOCK,
    append_log,
    get_db,
    init_db,
)

logger = logging.getLogger("ui_server")


def is_research_process_alive(pid: Optional[int], ticker: str = "", job_id: Optional[str] = None) -> bool:
    """Accurately verify if a given PID is genuinely an active research/scrape process.
    Guards against OS PID recycling (e.g., svchost inheriting a dead research PID on Windows).
    """
    if not pid or not isinstance(pid, int) or pid <= 0:
        return False
    import psutil
    try:
        if not psutil.pid_exists(pid):
            return False
        proc = psutil.Process(pid)
        name = (proc.name() or "").lower()
        if not ("python" in name or "powershell" in name):
            return False
        cmdline = proc.cmdline()
        if not cmdline:
            return False
        cmd_str = " ".join(cmdline).upper()
        if not any(k in cmd_str for k in ("RUN_DEEP_RESEARCH.PY", "RUN_SWING_RESEARCH.PY", "RUN_LOCAL_RESEARCH.PY")):
            return False
        if job_id and job_id.upper() in cmd_str:
            return True
        if ticker:
            t_upper = ticker.strip().upper()
            if f"--TICKER {t_upper}" in cmd_str or f"-T {t_upper}" in cmd_str or f" {t_upper} " in cmd_str or cmd_str.endswith(f" {t_upper}"):
                return True
            return False
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    except Exception:
        return False


def find_live_research_pid(ticker: str, job_id: Optional[str] = None) -> Optional[int]:
    """Fast scan of python processes only to see if a research or scrape process is actively running."""
    try:
        import psutil
    except ImportError:
        return None
    t_upper = ticker.strip().upper()
    try:
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                name = (proc.info.get('name') or '').lower()
                if not ('python' in name or 'powershell' in name):
                    continue
                cmdline = proc.cmdline()
                if not cmdline:
                    continue
                cmd_str = " ".join(cmdline).upper()
                if "RUN_DEEP_RESEARCH.PY" in cmd_str or "RUN_SWING_RESEARCH.PY" in cmd_str or "RUN_LOCAL_RESEARCH.PY" in cmd_str:
                    if job_id and job_id.upper() in cmd_str:
                        return proc.pid
                    if f"--TICKER {t_upper}" in cmd_str or f"-T {t_upper}" in cmd_str or f" {t_upper} " in cmd_str or cmd_str.endswith(f" {t_upper}"):
                        return proc.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    return None


def _watch_orphaned_job(jid: str, ticker_sym: str, pid: int, t_date: str):
    """Monitor an alive process that was orphaned by UI restart until completion."""
    import psutil
    import time
    start_time = time.monotonic()
    MAX_ORPHAN_WAIT_SEC = 3600  # 1 hour max watch for orphaned process
    try:
        proc = psutil.Process(pid)
        while proc.is_running() and is_research_process_alive(pid, ticker_sym, jid):
            if time.monotonic() - start_time > MAX_ORPHAN_WAIT_SEC:
                logger.warning(f"⚠️ [Queue Recovery] Orphaned job {jid} ({ticker_sym}, PID {pid}) exceeded max watch time. Killing.")
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            time.sleep(5)
    except (psutil.NoSuchProcess, Exception):
        pass

    rep_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_summary.md"
    arb_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_arbitration.md"
    new_status = "COMPLETED" if (rep_file.exists() or arb_file.exists()) else "FAILED"
    new_err = None if new_status == "COMPLETED" else "Process exited without generating reports"
    try:
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE active_research_jobs SET status = ?, stage = CASE WHEN ? = 'COMPLETED' THEN 'DONE' ELSE 'ERROR' END, completed_at = ?, error_message = ? WHERE job_id = ?",
                (new_status, new_status, datetime.now(timezone.utc).isoformat(), new_err, jid),
            )
            conn.commit()
        logger.info(f"⚡ [Queue Recovery] Orphaned job {jid} ({ticker_sym}) resolved to {new_status}.")
    except Exception as e:
        logger.warning(f"Failed updating orphaned job {jid}: {e}")
    dispatch_next_queued_job()


def rehydrate_active_jobs():
    """Check running jobs in DB on startup. Re-attach to alive jobs instead of killing them."""
    import psutil
    init_db()
    try:
        with get_db() as conn:
            c = conn.cursor()
            running = c.execute("SELECT job_id, ticker, pid, target_date, started_at, log_file FROM active_research_jobs WHERE status = 'RUNNING'").fetchall()
            for r in running:
                r_dict = dict(r)
                pid = r_dict.get("pid")
                jid = r_dict.get("job_id")
                ticker_sym = r_dict.get("ticker", "")
                t_date = r_dict.get("target_date") or datetime.now().strftime("%Y-%m-%d")

                is_alive = False
                effective_pid = None
                if is_research_process_alive(pid, ticker_sym, jid):
                    is_alive = True
                    effective_pid = pid
                else:
                    live_pid = find_live_research_pid(ticker_sym, jid)
                    if live_pid:
                        is_alive = True
                        effective_pid = live_pid
                        c.execute("UPDATE active_research_jobs SET pid = ? WHERE job_id = ?", (live_pid, jid))

                if is_alive and effective_pid:
                    # Spawn watchdog thread to re-attach and await process exit
                    logger.info(f"⚡ [Queue Recovery] Re-attaching to running research job {jid} for {ticker_sym} (PID {effective_pid}).")
                    watcher = threading.Thread(
                        target=_watch_orphaned_job,
                        args=(jid, ticker_sym, effective_pid, t_date),
                        daemon=True,
                    )
                    watcher.start()
                else:
                    rep_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_summary.md"
                    arb_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_arbitration.md"
                    if rep_file.exists() or arb_file.exists():
                        new_status = "COMPLETED"
                        new_err = None
                    else:
                        # Check heartbeat: only mark FAILED after stale heartbeat, NOT on server restart
                        stale_seconds = int(os.getenv("RESEARCH_HEARTBEAT_TIMEOUT_S", "600"))
                        log_file_p = Path(r_dict["log_file"]) if r_dict.get("log_file") else None
                        last_active = None
                        if log_file_p and log_file_p.exists():
                            last_active = datetime.fromtimestamp(log_file_p.stat().st_mtime, tz=timezone.utc)
                        elif r_dict.get("started_at"):
                            try:
                                last_active = datetime.fromisoformat(r_dict["started_at"])
                                if last_active.tzinfo is None:
                                    last_active = last_active.replace(tzinfo=timezone.utc)
                            except Exception:
                                pass

                        is_stale = True
                        if last_active:
                            elapsed = (datetime.now(timezone.utc) - last_active).total_seconds()
                            if elapsed < stale_seconds:
                                is_stale = False

                        if is_stale:
                            new_status = "FAILED"
                            new_err = f"Job failed: process exited and heartbeat stale (> {stale_seconds}s)"
                            c.execute(
                                "UPDATE active_research_jobs SET status = ?, stage = 'ERROR', completed_at = ?, error_message = ? WHERE job_id = ?",
                                (new_status, datetime.now(timezone.utc).isoformat(), new_err, jid),
                            )
                        else:
                            logger.info(f"⚡ [Queue Recovery] Preserving RUNNING state for job {jid} ({ticker_sym}) — heartbeat is not stale.")
            conn.commit()
    except Exception as e:
        logger.warning(f"Error rehydrating jobs from DB: {e}")


MAX_CONCURRENT_FULL = int(os.getenv("MAX_CONCURRENT_FULL", "2"))
MAX_CONCURRENT_MID = int(os.getenv("MAX_CONCURRENT_MID", "2"))
MAX_CONCURRENT_CLOUD = int(os.getenv("MAX_CONCURRENT_CLOUD", "3"))
MAX_CONCURRENT_LOCAL = int(os.getenv("MAX_CONCURRENT_LOCAL", "3"))
LLM_SLOTS = int(os.getenv("LLM_LOCAL_CONCURRENCY", "4"))
DEEP_SLOTS_PER_JOB = int(os.getenv("DEEP_SLOTS_PER_JOB", "2"))


def is_cloud_chat_enabled() -> bool:
    """Checks whether Copilot Chat is routed to OpenRouter in the cloud."""
    chat_key = (
        os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("OPENROUTER_KEY")
    )
    return bool(chat_key and chat_key.strip().lower() not in ("none", "false", "0"))


def chat_reserve_count() -> int:
    """Zero slots reserved for chat: all 3 GPU slots serve research (2 Deep + 1 Local, or 3 Local when Deep is empty)."""
    return 0


CHAT_RESERVE = 0


def local_slot_cap(has_queued_deep: bool = False, queued_deep_count: int = 0) -> int:
    """1 Deep ticker uses 2 concurrent GPU slots (Model A || Model B, Bull || Bear) + 1 Local slot = 3 slots;
    when no Deep ticker is running or queued, all 3 slots run Local Research."""
    from src.data.tv_scraper import signed_in_profiles
    active_deep = get_active_deep_research_count()
    will_have_deep = 1 if (active_deep >= 1 or has_queued_deep or int(queued_deep_count or 0) > 0) else 0
    deep_gpu_used = min(LLM_SLOTS - 1, max(active_deep, will_have_deep) * DEEP_SLOTS_PER_JOB) if LLM_SLOTS >= 2 else active_deep
    idle = LLM_SLOTS - chat_reserve_count() - deep_gpu_used
    profiles_count = len(signed_in_profiles()) if signed_in_profiles() else LLM_SLOTS
    return max(0, min(idle, profiles_count, MAX_CONCURRENT_LOCAL))


# Up to 2 Deep Research tickers concurrently (2 x 2 = 4 GPU slots matching llama-server --parallel 4).
MAX_CONCURRENT_DEEP = int(os.getenv("MAX_CONCURRENT_DEEP", "2"))


def get_active_full_research_count() -> int:
    """Accurately count active FULL deep research jobs."""
    try:
        import psutil
    except ImportError:
        psutil = None
    count = 0
    with get_db() as conn:
        c = conn.cursor()
        try:
            running_rows = c.execute(
                "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
            ).fetchall()
        except Exception:
            try:
                c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
                conn.commit()
                running_rows = c.execute(
                    "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
                ).fetchall()
            except Exception:
                running_rows = []
        for r in running_rows:
            tier_val = str((r["tier"] if "tier" in r.keys() else "FULL") or "FULL").upper()
            if tier_val != "FULL":
                continue
            jid = r["job_id"]
            thread = ACTIVE_RESEARCH_WORKERS.get(jid)
            if thread is not None and thread.is_alive():
                count += 1
            elif jid in ACTIVE_RESEARCH_SUBPROCS and ACTIVE_RESEARCH_SUBPROCS[jid].poll() is None:
                count += 1
            elif is_research_process_alive(r["pid"], r["ticker"], jid):
                count += 1
            elif find_live_research_pid(r["ticker"], jid):
                count += 1
    return count


def get_active_mid_research_count() -> int:
    """Accurately count active MID deep research jobs."""
    try:
        import psutil
    except ImportError:
        psutil = None
    count = 0
    with get_db() as conn:
        c = conn.cursor()
        try:
            running_rows = c.execute(
                "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
            ).fetchall()
        except Exception:
            try:
                c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
                conn.commit()
                running_rows = c.execute(
                    "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
                ).fetchall()
            except Exception:
                running_rows = []
        for r in running_rows:
            tier_val = str((r["tier"] if "tier" in r.keys() else "FULL") or "FULL").upper()
            if tier_val not in ("MID", "LITE"):
                continue
            jid = r["job_id"]
            thread = ACTIVE_RESEARCH_WORKERS.get(jid)
            if thread is not None and thread.is_alive():
                count += 1
            elif jid in ACTIVE_RESEARCH_SUBPROCS and ACTIVE_RESEARCH_SUBPROCS[jid].poll() is None:
                count += 1
            elif is_research_process_alive(r["pid"], r["ticker"], jid):
                count += 1
            elif find_live_research_pid(r["ticker"], jid):
                count += 1
    return count


def get_active_cloud_research_count() -> int:
    """Accurately count active CLOUD deep research jobs (external inference, no GPU slot)."""
    try:
        import psutil
    except ImportError:
        psutil = None
    count = 0
    with get_db() as conn:
        c = conn.cursor()
        try:
            running_rows = c.execute(
                "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
            ).fetchall()
        except Exception:
            try:
                c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
                conn.commit()
                running_rows = c.execute(
                    "SELECT job_id, ticker, pid, tier FROM active_research_jobs WHERE status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')"
                ).fetchall()
            except Exception:
                running_rows = []
        for r in running_rows:
            tier_val = str((r["tier"] if "tier" in r.keys() else "MID") or "MID").upper()
            if tier_val != "CLOUD":
                continue
            jid = r["job_id"]
            thread = ACTIVE_RESEARCH_WORKERS.get(jid)
            if thread is not None and thread.is_alive():
                count += 1
            elif jid in ACTIVE_RESEARCH_SUBPROCS and ACTIVE_RESEARCH_SUBPROCS[jid].poll() is None:
                count += 1
            elif is_research_process_alive(r["pid"], r["ticker"], jid):
                count += 1
            elif find_live_research_pid(r["ticker"], jid):
                count += 1
    return count


def get_active_deep_research_count() -> int:
    """Accurately count total active local deep research jobs across FULL and MID slots."""
    return get_active_full_research_count() + get_active_mid_research_count()


def get_active_local_research_count() -> int:
    """Accurately count active LOCAL triage jobs."""
    count = 0
    with get_db() as conn:
        c = conn.cursor()
        running_rows = c.execute(
            "SELECT job_id, ticker, pid FROM active_research_jobs WHERE status = 'RUNNING' AND mode = 'local_only'"
        ).fetchall()
        for r in running_rows:
            jid = r["job_id"]
            thread = ACTIVE_RESEARCH_WORKERS.get(jid)
            if thread is not None and thread.is_alive():
                count += 1
            elif jid in ACTIVE_RESEARCH_SUBPROCS and ACTIVE_RESEARCH_SUBPROCS[jid].poll() is None:
                count += 1
            elif is_research_process_alive(r["pid"], r["ticker"], jid):
                count += 1
            elif find_live_research_pid(r["ticker"], jid):
                count += 1
    return count


def get_active_research_count() -> int:
    """Accurately count total active research jobs across threads and processes."""
    return get_active_deep_research_count() + get_active_local_research_count()


def _score_and_sort_queued_jobs(queued_rows: list) -> list:
    """Sort queued jobs by deterministic priority rank and live move score (NOT started_at).
    
    Uses deep_research_sort_key:
    (is_pass, closest_to_gate, mover_score, pb_rank, rr_mkt, is_rev_buy, is_rsi2, ev_r, ext_pct, conviction)
    """
    if not queued_rows or len(queued_rows) <= 1:
        return list(queued_rows)

    from src.logic.data_window_filter import deep_research_sort_key
    from src.logic.deep_research.artifact_loader import load_triage_record

    raw_dir = config.BASE_DIR / "data" / "raw"
    triage_dir = config.BASE_DIR / "data" / "triage"

    scored_jobs = []
    for job in queued_rows:
        tkr = str(job["ticker"]).upper().strip()
        t_date = job["target_date"] or datetime.now().strftime("%Y-%m-%d")
        deep_dir = triage_dir / t_date / "_DEEP_RESEARCH"
        t_parent = deep_dir / tkr

        rec = load_triage_record(raw_dir / t_date, deep_dir, tkr, tdir=t_parent)
        if not isinstance(rec, dict) or not rec:
            rec = {"ticker": tkr}
        else:
            rec = dict(rec)
            if not rec.get("ticker"):
                rec["ticker"] = tkr

        reason = str(job["stage_detail"] or "")
        if "MOVER" in reason or "Live mover" in reason or "TOUCH" in reason:
            rec["closest_to_gate"] = 1
            if not rec.get("mover_score"):
                rec["mover_score"] = 5.0

        key = deep_research_sort_key(rec)
        scored_jobs.append((key, job))

    try:
        from src.tracking.catalyst_ledger import held_book

        held = set(held_book()["equity"])
    except Exception:
        held = set()
    scored_jobs.sort(
        key=lambda x: (
            str(x[1]["stage_detail"] or "").startswith("Measured Lane Check"),
            str(x[1]["ticker"]).upper() in held,
            x[0],
        ),
        reverse=True,
    )
    return [job for _, job in scored_jobs]


_WATCHDOG_THREAD: Optional[threading.Thread] = None
_WATCHDOG_STOP = threading.Event()


def reconcile_stale_running_jobs():
    """Periodically check RUNNING jobs in SQLite to auto-reap dead/orphaned jobs and free up concurrency slots."""
    try:
        with get_db() as conn:
            c = conn.cursor()
            running = c.execute(
                "SELECT job_id, ticker, pid, target_date, started_at, log_file, stage, mode FROM active_research_jobs WHERE status = 'RUNNING'"
            ).fetchall()
            for r in running:
                jid = r["job_id"]
                ticker_sym = r["ticker"]
                pid = r["pid"]
                t_date = r["target_date"] or datetime.now().strftime("%Y-%m-%d")

                # 1. In-memory thread or subprocess actively running in current process
                thread = ACTIVE_RESEARCH_WORKERS.get(jid)
                subproc = ACTIVE_RESEARCH_SUBPROCS.get(jid)
                if thread is not None and thread.is_alive():
                    continue
                if subproc is not None and subproc.poll() is None:
                    continue

                # 2. Check if genuine OS research process is alive
                live_proc = is_research_process_alive(pid, ticker_sym, jid)
                if not live_proc:
                    found_pid = find_live_research_pid(ticker_sym, jid)
                    if found_pid:
                        live_proc = True
                        c.execute("UPDATE active_research_jobs SET pid = ? WHERE job_id = ?", (found_pid, jid))
                        conn.commit()

                if live_proc:
                    # Guard against runaway execution (local triage > 45m, deep > 120m)
                    mode = r["mode"] or "full"
                    max_runtime = 2700 if mode == "local_only" else 7200
                    started_str = r["started_at"]
                    if started_str:
                        try:
                            s_dt = datetime.fromisoformat(started_str)
                            if s_dt.tzinfo is None:
                                s_dt = s_dt.replace(tzinfo=timezone.utc)
                            runtime_sec = (datetime.now(timezone.utc) - s_dt).total_seconds()
                            if runtime_sec > max_runtime:
                                log_p = Path(r["log_file"]) if r["log_file"] else (LOGS_DIR / f"{jid}.log")
                                last_mod = log_p.stat().st_mtime if log_p.exists() else 0
                                if (datetime.now().timestamp() - last_mod) > 600:
                                    logger.warning(f"⏱️ [Queue Watchdog] Terminating runaway job {jid} ({ticker_sym}) running for {int(runtime_sec // 60)}m.")
                                    target_p = pid if is_research_process_alive(pid, ticker_sym, jid) else find_live_research_pid(ticker_sym, jid)
                                    if target_p:
                                        try:
                                            psutil.Process(target_p).kill()
                                        except Exception:
                                            pass
                                    c.execute(
                                        "UPDATE active_research_jobs SET status = 'FAILED', stage = 'ERROR', error_message = ?, completed_at = ? WHERE job_id = ?",
                                        (f"Job timed out: exceeded maximum execution limit ({int(runtime_sec // 60)}m)", datetime.now(timezone.utc).isoformat(), jid)
                                    )
                                    conn.commit()
                        except Exception:
                            pass
                    continue

                # 3. Process is NOT alive in memory and NOT alive in OS:
                # Allow a grace period for newly started jobs AND inter-phase transitions (Scrape -> Triage -> Deep)
                log_fp = Path(r["log_file"]) if r["log_file"] else None
                if log_fp and log_fp.exists():
                    try:
                        if (time.time() - log_fp.stat().st_mtime) < 90:
                            continue
                    except Exception:
                        pass
                started_str = r["started_at"]
                if started_str:
                    try:
                        s_dt = datetime.fromisoformat(started_str)
                        if s_dt.tzinfo is None:
                            s_dt = s_dt.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc) - s_dt).total_seconds() < 120 and r["stage"] in ("STARTING", "SCRAPING", "LOCAL_TRIAGE", "DEEP_RESEARCH"):
                            continue
                    except Exception:
                        pass

                # Dead process -> reconcile to COMPLETED or FAILED
                rep_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_summary.md"
                arb_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_arbitration.md"
                if rep_file.exists() or arb_file.exists():
                    new_status = "COMPLETED"
                    new_stage = "DONE"
                    err_msg = None
                else:
                    new_status = "FAILED"
                    new_stage = "ERROR"
                    err_msg = "Process terminated before generating report"

                c.execute(
                    "UPDATE active_research_jobs SET status = ?, stage = ?, error_message = ?, completed_at = ? WHERE job_id = ?",
                    (new_status, new_stage, err_msg, datetime.now(timezone.utc).isoformat(), jid)
                )
                conn.commit()
                logger.info(f"🧹 [Queue Watchdog] Reconciled dead job {jid} ({ticker_sym}) -> {new_status}.")
    except Exception as e:
        logger.debug(f"Queue watchdog reconciliation error: {e}")


_LAST_IDLE_BACKFILL_TS: float = 0.0
_IDLE_BACKFILL_COOLDOWN_SEC: float = 30.0


def _local_gpu_healthy() -> bool:
    """Read-only check that local llama-cpp-server is online (boot is managed externally)."""
    if os.getenv("AUTO_GPU_BACKFILL", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        from src.clients.llm_client import local_llm_status
        return local_llm_status(timeout=1.5) == "online"
    except Exception:
        base_u = (os.getenv("LOCAL_LLM_API_URL") or os.getenv("LOCAL_LLM_URL") or "http://127.0.0.1:8000").rstrip("/")
        if base_u.endswith("/v1"):
            base_u = base_u[:-3]
        try:
            import urllib.request
            with urllib.request.urlopen(f"{base_u}/health", timeout=1.5) as resp:
                return resp.status == 200
        except Exception:
            return False


def backfill_idle_gpu_queue(
    max_enqueue: int = 1,
    *,
    _allow_test: bool = False,
    _gpu_healthy: Optional[bool] = None,
) -> list[dict]:
    """When both Deep & Local queues are empty and the local GPU is idle, automatically enqueue
    1-2 highest-value tickers (tier='MID' -> 100% local GPU, $0 API cost) in priority order:
      1. Today's READY_FOR_RESEARCH PASS / force candidates in data/triage/<today>/_DEEP_RESEARCH or force
      2. Held Schwab core equities lacking today's report (e.g. NVDA, AMZN, GOOGL)
      3. Active watch_targets with stale (>3d) reports, ranked closest to entry zone first
    """
    if os.getenv("PYTEST_CURRENT_TEST") and not _allow_test:
        return []
    healthy = _local_gpu_healthy() if _gpu_healthy is None else bool(_gpu_healthy)
    if not healthy:
        return []

    from datetime import timedelta
    today_str = datetime.now().strftime("%Y-%m-%d")
    stale_cut = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    rep_today = config.BASE_DIR / "reports" / today_str
    raw_today = config.BASE_DIR / "data" / "raw" / today_str

    with get_db() as conn:
        c = conn.cursor()
        # Never backfill if anything is already QUEUED or RUNNING
        busy = c.execute(
            "SELECT COUNT(*) FROM active_research_jobs WHERE status IN ('QUEUED', 'RUNNING')"
        ).fetchone()[0]
        if busy > 0:
            return []
        already_today = {
            str(r[0] or "").upper()
            for r in c.execute(
                "SELECT ticker FROM active_research_jobs "
                "WHERE (target_date = ? OR substr(started_at, 1, 10) = ?) "
                "AND COALESCE(mode, '') NOT IN ('local_only', 'scrape_only')",
                (today_str, today_str),
            ).fetchall()
        }

    candidates: list[tuple[str, str, str]] = []  # (ticker, mode, reason)
    seen = set(already_today)

    def _has_report_today(sym: str) -> bool:
        s = sym.replace(":", "_")
        return rep_today.exists() and ((rep_today / f"{s}_arbitration.md").exists() or (rep_today / f"{s}_summary.md").exists())

    def _mode_for(sym: str) -> str:
        d = raw_today / sym
        has_dw = d.exists() and ((d / f"{sym}_datawindow.json").exists() or (d / f"{sym}_datawindow.csv").exists())
        return "deep_only" if has_dw else "full"

    def _fresh_report_within(sym: str, days: int) -> bool:
        # ponytail: date-only throttle — the price-cross refinement is deferred until the
        # measured benefit of the simpler rule is known.
        try:
            import re as _re
            from datetime import date as _date, timedelta as _td
            cutoff = (_date.today() - _td(days=days)).isoformat()
            rep_root = config.BASE_DIR / "reports"
            if not rep_root.exists():
                return False
            for d in sorted(rep_root.iterdir(), reverse=True):
                if not d.is_dir() or not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name):
                    continue
                if d.name < cutoff:
                    break
                if (d / f"{sym}_summary.md").exists():
                    return True
        except Exception:
            pass
        return False

    try:
        from src.screener.rs_core_engine import spy_regime as _spy_reg_q
        _spy_open_q = (_spy_reg_q() or {}).get("swing_gate_open")
    except Exception:
        _spy_open_q = None

    # Priority 1: Today's READY_FOR_RESEARCH PASS / force candidates already scraped on disk
    triage_dir = config.BASE_DIR / "data" / "triage" / today_str
    for sub in ("force", "_DEEP_RESEARCH"):
        sub_p = triage_dir / sub
        if sub_p.exists():
            ranked = []
            for item in sorted(sub_p.iterdir()):
                if not item.is_dir():
                    continue
                sym = item.name.upper().strip()
                if not sym or sym in seen or _has_report_today(sym):
                    continue
                has_dw = (item / f"{sym}_datawindow.json").exists() or (item / f"{sym}_datawindow.csv").exists() or _mode_for(sym) == "deep_only"
                th_f = item / f"{sym}_thesis.json"
                rec = {}
                if th_f.exists():
                    try:
                        th = json.loads(th_f.read_text(encoding="utf-8"))
                        tv = ((th.get("triage") or {}).get("triage") or "")
                        if sub != "force" and str(tv).upper() == "CUT":
                            continue
                        rec = th.get("triage") or {}
                        # COIL is measured negative (n=403, -0.31R): never burn an auto GPU slot on it.
                        if sub != "force" and str(rec.get("setup_lane") or "").upper() == "COIL":
                            continue
                    except Exception:
                        pass
                if has_dw:
                    try:
                        from src.logic.data_window_filter import deep_research_sort_key
                        key = deep_research_sort_key(rec, spy_bull=_spy_open_q)
                    except Exception:
                        key = (0,)
                    ranked.append((key, sym))
            # Alpha-first ordering (was alphabetical: AAOI..EHC starved R-Z in-zone RR_SETUPs).
            for _key, sym in sorted(ranked, key=lambda kv: kv[0], reverse=True):
                seen.add(sym)
                candidates.append((sym, "deep_only", f"Idle-GPU backfill: {sub} PASS candidate"))

    # Priority 2: Held Schwab equity positions lacking today's report (skip mutual funds / money market / index ETFs)
    pos_path = config.BASE_DIR / "data" / "schwab_positions_last.json"
    skip_syms = {"SWVXX", "SNVXX", "SNOXX", "SPAXX", "SGOV", "BIL", "SWTSX", "SPY", "QQQ", "IWM", "DIA", "SMH", "VOO", "VTI"}
    if pos_path.exists():
        try:
            pdata = json.loads(pos_path.read_text(encoding="utf-8")) or {}
            held_map: dict[str, float] = {}
            for a in (pdata.get("accounts") or []):
                for p in (a.get("positions") or []):
                    if str(p.get("asset_type") or "EQUITY").upper() != "EQUITY":
                        continue
                    s = str(p.get("symbol") or "").upper().strip()
                    mv = float(p.get("market_value") or 0.0)
                    if s and s not in skip_syms and float(p.get("quantity") or 0) > 0:
                        held_map[s] = held_map.get(s, 0.0) + mv
            for sym, _mv in sorted(held_map.items(), key=lambda kv: -kv[1]):
                if sym in seen or _has_report_today(sym) or _fresh_report_within(sym, 5):
                    continue
                seen.add(sym)
                candidates.append((sym, _mode_for(sym), "Idle-GPU backfill: Schwab core holding refresh"))
        except Exception:
            pass

    # Priority 3: Active watch_targets with stale (< stale_cut) reports, closest to entry zone first
    try:
        from src.tracking.watch_manager import _get_connection as _wm_conn, _db_lock as _wm_lock
        with _wm_lock:
            with _wm_conn() as wconn:
                wrows = wconn.cursor().execute(
                    "SELECT ticker, date, ABS(COALESCE(distance_to_entry_pct, 999.0)) AS dist "
                    "FROM watch_targets WHERE COALESCE(is_active, 1) = 1 "
                    "AND ABS(COALESCE(distance_to_entry_pct, 999.0)) <= 5.0 "
                    "AND COALESCE(status, '') NOT IN ('EXPIRED', 'TARGET_HIT', 'COMPLETED', 'SKIPPED_NO_PLAN') "
                    "AND COALESCE(date, '') < ? ORDER BY dist ASC LIMIT 40",
                    (stale_cut,),
                ).fetchall()
        for wr in wrows:
            sym = str(wr[0] or "").upper().strip()
            if not sym or sym in seen or sym in skip_syms or _has_report_today(sym):
                continue
            seen.add(sym)
            candidates.append((sym, _mode_for(sym), f"Idle-GPU backfill: stale watch target ({wr[1]})"))
    except Exception:
        pass

    # Priority 4: Unresearched non-biotech queue/screener names (survivors.json first, then schwab_survivors_all.json).
    if len(candidates) < max_enqueue:
        biotech_syms: set[str] = set()
        try:
            from src.screener.schwab_pre_move_scan import load_biotech_exclusion_set
            biotech_syms.update(s.upper() for s in load_biotech_exclusion_set())
        except Exception:
            pass
        try:
            prof_path = config.BASE_DIR / "data" / "universe" / "profiles.json"
            if prof_path.exists():
                prof_data = json.loads(prof_path.read_text(encoding="utf-8")) or {}
                for k, v in prof_data.items():
                    ind = str((v[1] if isinstance(v, list) and len(v) > 1 and isinstance(v[1], dict) else {}).get("industry") or "").lower()
                    if "biotech" in ind:
                        biotech_syms.add(str(k).replace("-", ".").upper())
        except Exception:
            pass

        def _p4_add(rows: list[dict], label: str) -> None:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or row.get("Ticker") or row.get("Symbol") or "").strip().upper()
                if (
                    not sym or sym in seen or sym in skip_syms or sym in biotech_syms
                    or _has_report_today(sym) or _fresh_report_within(sym, 5)
                ):
                    continue
                seen.add(sym)
                candidates.append((sym, _mode_for(sym), f"Idle-GPU backfill: {label}"))

        surv_path = raw_today / "survivors.json"
        if surv_path.exists():
            try:
                _p4_add(json.loads(surv_path.read_text(encoding="utf-8")) or [], "survivors.json")
            except Exception:
                pass
        all_surv_path = raw_today / "schwab_survivors_all.json"
        if all_surv_path.exists():
            try:
                all_rows = [r for r in (json.loads(all_surv_path.read_text(encoding="utf-8")) or []) if isinstance(r, dict)]
                all_rows.sort(
                    key=lambda r: (
                        bool(r.get("pb_funnel")),
                        float(r.get("priority_score") or 0.0),
                        float(r.get("proxy_rr") or r.get("long_rr") or 0.0),
                    ),
                    reverse=True,
                )
                _p4_add(all_rows, "schwab_survivors_all.json")
            except Exception:
                pass

    if not candidates:
        return []

    added: list[dict] = []
    with get_db() as conn:
        c = conn.cursor()
        try:
            c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
        except Exception:
            pass
        if c.execute("SELECT COUNT(*) FROM active_research_jobs WHERE status IN ('QUEUED', 'RUNNING')").fetchone()[0] > 0:
            return []
        for sym, mode, reason in candidates[:max_enqueue]:
            jid = f"idle-{sym}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
            log_p = str(LOGS_DIR / f"{jid}.log")
            c.execute(
                "INSERT INTO active_research_jobs (job_id, ticker, mode, tier, stage, status, started_at, log_file, target_date, stage_detail) "
                "VALUES (?, ?, ?, 'MID', 'QUEUED', 'QUEUED', ?, ?, ?, ?)",
                (jid, sym, mode, datetime.now(timezone.utc).isoformat(), log_p, today_str, reason),
            )
            added.append({"job_id": jid, "ticker": sym, "mode": mode, "tier": "MID", "reason": reason})
        conn.commit()
    if added:
        append_log(f"⚡ [Idle-GPU Backfill] Auto-queued {', '.join(x['ticker'] for x in added)} onto idle local GPU.")
    return added


def ensure_queue_watchdog():
    """Ensure a background watchdog thread is running to periodically drain the queue (and feed idle GPU)."""
    global _WATCHDOG_THREAD
    if _WATCHDOG_THREAD is not None and _WATCHDOG_THREAD.is_alive():
        return

    def _watchdog_loop():
        global _LAST_IDLE_BACKFILL_TS
        logger.info("🛡️ [Queue Watchdog] Background research queue monitor + idle-GPU feeder active.")
        while not _WATCHDOG_STOP.is_set():
            try:
                reconcile_stale_running_jobs()
                with get_db() as conn:
                    queued_count = conn.cursor().execute(
                        "SELECT COUNT(*) FROM active_research_jobs WHERE status = 'QUEUED'"
                    ).fetchone()[0]
                if queued_count > 0:
                    dispatch_next_queued_job()
                elif (time.time() - _LAST_IDLE_BACKFILL_TS) >= _IDLE_BACKFILL_COOLDOWN_SEC:
                    _LAST_IDLE_BACKFILL_TS = time.time()
                    if get_active_deep_research_count() == 0 and get_active_local_research_count() == 0:
                        added = backfill_idle_gpu_queue(max_enqueue=1)
                        if added:
                            dispatch_next_queued_job()
            except Exception as e:
                logger.debug(f"Queue watchdog error: {e}")
            _WATCHDOG_STOP.wait(timeout=10.0)

    _WATCHDOG_THREAD = threading.Thread(target=_watchdog_loop, daemon=True, name="ResearchQueueWatchdog")
    _WATCHDOG_THREAD.start()


def dispatch_next_queued_job():
    """Pick next QUEUED jobs with strict priority: Deep Research FIRST, then Local Triage if slots idle and no deep jobs queued."""
    ensure_queue_watchdog()
    with _QUEUE_DISPATCH_LOCK:
        with get_db() as conn:
            c = conn.cursor()
            try:
                c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
            except Exception:
                pass

            # 1a. Dispatch CLOUD jobs first — external inference, no local GPU slot.
            active_cloud = get_active_cloud_research_count()
            cloud_slots_available = MAX_CONCURRENT_CLOUD - active_cloud
            if cloud_slots_available > 0:
                queued_cloud = c.execute(
                    "SELECT job_id, ticker, mode, target_date, stage_detail, COALESCE(tier, 'MID') AS tier "
                    "FROM active_research_jobs WHERE status = 'QUEUED' AND mode != 'local_only' "
                    "AND UPPER(COALESCE(tier, 'MID')) = 'CLOUD'"
                ).fetchall()
                sorted_cloud = _score_and_sort_queued_jobs(queued_cloud)
                dispatched_cloud = 0
                for job in sorted_cloud:
                    if dispatched_cloud >= cloud_slots_available:
                        break
                    jid = job["job_id"]
                    tkr = job["ticker"]
                    m = job["mode"]
                    dt = job["target_date"]
                    if c.execute(
                        "SELECT 1 FROM active_research_jobs WHERE UPPER(ticker) = ? AND status = 'RUNNING' AND mode != 'local_only'",
                        (str(tkr or "").upper(),),
                    ).fetchone():
                        continue
                    c.execute(
                        "UPDATE active_research_jobs SET status = 'RUNNING', stage = 'STARTING', stage_detail = ?, started_at = ? WHERE job_id = ? AND status = 'QUEUED'",
                        ("Starting Cloud Research", datetime.now(timezone.utc).isoformat(), jid)
                    )
                    conn.commit()
                    if c.rowcount != 1:
                        continue
                    dispatched_cloud += 1

                    worker_thread = threading.Thread(
                        target=run_research_worker,
                        args=(jid, tkr, m, dt, True, "CLOUD"),
                        daemon=True
                    )
                    ACTIVE_RESEARCH_WORKERS[jid] = worker_thread
                    worker_thread.start()
                    append_log(f"☁️ [Cloud Slot] Dispatched {tkr} [CLOUD] (Job ID: {jid}).")

            # 0b. Dispatch Playwright-only scrape_only jobs independently of LLM_SLOTS (no GPU needed).
            active_scrapes = c.execute(
                "SELECT COUNT(*) FROM active_research_jobs WHERE status = 'RUNNING' AND mode = 'scrape_only'"
            ).fetchone()[0]
            if active_scrapes < 1:
                queued_scrapes = c.execute(
                    "SELECT job_id, ticker, mode, target_date, stage_detail, COALESCE(tier, 'MID') AS tier "
                    "FROM active_research_jobs WHERE status = 'QUEUED' AND mode = 'scrape_only'"
                ).fetchall()
                for job in _score_and_sort_queued_jobs(queued_scrapes):
                    jid = job["job_id"]
                    tkr = job["ticker"]
                    dt = job["target_date"]
                    if c.execute(
                        "SELECT 1 FROM active_research_jobs WHERE UPPER(ticker) = ? AND status = 'RUNNING' AND mode = 'scrape_only'",
                        (str(tkr or "").upper(),),
                    ).fetchone():
                        continue
                    c.execute(
                        "UPDATE active_research_jobs SET status = 'RUNNING', stage = 'STARTING', stage_detail = 'Starting Scrape', started_at = ? WHERE job_id = ? AND status = 'QUEUED'",
                        (datetime.now(timezone.utc).isoformat(), jid),
                    )
                    conn.commit()
                    if c.rowcount != 1:
                        continue
                    worker_thread = threading.Thread(
                        target=run_research_worker,
                        args=(jid, tkr, "scrape_only", dt, True, "MID"),
                        daemon=True,
                    )
                    ACTIVE_RESEARCH_WORKERS[jid] = worker_thread
                    worker_thread.start()
                    append_log(f"📸 [Scrape Slot] Dispatched {tkr} (Job ID: {jid}).")
                    break

            # 1. Dispatch local Deep Research queue next across open GPU slots.
            active_deep = get_active_deep_research_count()
            active_local = get_active_local_research_count()
            deep_slots_available = min(
                MAX_CONCURRENT_DEEP - active_deep,
                max(0, LLM_SLOTS - chat_reserve_count() - active_deep - active_local)
            )
            if deep_slots_available > 0:
                queued_deep = c.execute(
                    "SELECT job_id, ticker, mode, target_date, stage_detail, COALESCE(tier, 'MID') AS tier "
                    "FROM active_research_jobs WHERE status = 'QUEUED' AND mode NOT IN ('local_only', 'scrape_only') "
                    "AND UPPER(COALESCE(tier, 'MID')) != 'CLOUD'"
                ).fetchall()
                sorted_deep = _score_and_sort_queued_jobs(queued_deep)
                dispatched_deep = 0
                for job in sorted_deep:
                    if dispatched_deep >= deep_slots_available:
                        break
                    jid = job["job_id"]
                    tkr = job["ticker"]
                    m = job["mode"]
                    dt = job["target_date"]
                    t_tier = job["tier"] or "MID"
                    if c.execute(
                        "SELECT 1 FROM active_research_jobs WHERE UPPER(ticker) = ? AND status = 'RUNNING' AND mode NOT IN ('local_only', 'scrape_only')",
                        (str(tkr or "").upper(),),
                    ).fetchone():
                        continue
                    c.execute(
                        "UPDATE active_research_jobs SET status = 'RUNNING', stage = 'STARTING', stage_detail = ?, started_at = ? WHERE job_id = ? AND status = 'QUEUED'",
                        (f"Starting Deep Research ({t_tier})", datetime.now(timezone.utc).isoformat(), jid)
                    )
                    conn.commit()
                    if c.rowcount != 1:
                        continue
                    dispatched_deep += 1

                    worker_thread = threading.Thread(
                        target=run_research_worker,
                        args=(jid, tkr, m, dt, True, t_tier),
                        daemon=True
                    )
                    ACTIVE_RESEARCH_WORKERS[jid] = worker_thread
                    worker_thread.start()
                    append_log(f"🔬 [Deep Slot] Dispatched {tkr} [{t_tier}] (Job ID: {jid}).")

            # Check if there are still queued deep research jobs waiting for slots
            remaining_deep_queued = c.execute(
                "SELECT COUNT(*) FROM active_research_jobs WHERE status = 'QUEUED' AND mode NOT IN ('local_only', 'scrape_only') "
                "AND UPPER(COALESCE(tier, 'MID')) != 'CLOUD'"
            ).fetchone()[0]

            # 2. Dispatch Local Research queue SECOND: always gets unused slots (1 slot when 2 Deep are running, 3 slots when Deep is empty)
            active_deep = get_active_deep_research_count()
            active_local = get_active_local_research_count()
            cap = local_slot_cap(has_queued_deep=(remaining_deep_queued > 0), queued_deep_count=remaining_deep_queued)
            deep_gpu_used = min(LLM_SLOTS - 1, active_deep * DEEP_SLOTS_PER_JOB) if LLM_SLOTS >= 2 else active_deep
            local_slots_available = min(
                MAX_CONCURRENT_LOCAL - active_local,
                cap - active_local,
                max(0, LLM_SLOTS - chat_reserve_count() - deep_gpu_used - active_local)
            )
            if local_slots_available > 0:
                queued_local = c.execute(
                    "SELECT job_id, ticker, mode, target_date, stage_detail, tier FROM active_research_jobs WHERE status = 'QUEUED' AND mode = 'local_only'"
                ).fetchall()
                sorted_local = _score_and_sort_queued_jobs(queued_local)
                dispatched_local = 0
                for job in sorted_local:
                    if dispatched_local >= local_slots_available:
                        break
                    jid = job["job_id"]
                    tkr = job["ticker"]
                    m = job["mode"]
                    dt = job["target_date"]
                    if c.execute(
                        "SELECT 1 FROM active_research_jobs WHERE UPPER(ticker) = ? AND status = 'RUNNING' AND mode = 'local_only'",
                        (str(tkr or "").upper(),),
                    ).fetchone():
                        continue
                    c.execute(
                        "UPDATE active_research_jobs SET status = 'RUNNING', stage = 'LOCAL_TRIAGE', stage_detail = 'Starting Local Triage', started_at = ? WHERE job_id = ? AND status = 'QUEUED'",
                        (datetime.now(timezone.utc).isoformat(), jid)
                    )
                    conn.commit()
                    if c.rowcount != 1:
                        continue
                    dispatched_local += 1

                    worker_thread = threading.Thread(
                        target=run_research_worker,
                        args=(jid, tkr, m, dt, False),
                        daemon=True
                    )
                    ACTIVE_RESEARCH_WORKERS[jid] = worker_thread
                    worker_thread.start()
                    append_log(f"⚖️ [Local Queue] Dispatched local triage for {tkr} (Job ID: {jid}).")


_STAGE_MARKERS = [
    (re.compile(r"\[Debate\]|\bdebate\b|Bull.*Bear", re.I), "Debate"),
    (re.compile(r"\bPass 2-IND\b|\bindependent_gem\b|(?:launching|executing)\s+model\s+b\b", re.I), "Pass 2-IND — Independent"),
    (re.compile(r"Pass 2|pass2|Pine Gem|\bModel A\b", re.I), "Pass 2 — Pine Gem"),
    (re.compile(r"\bArbitration\b|\barbitration\b|PM.*Judge|\bPonytail\b", re.I), "Arbitration — PM Judge"),
    (re.compile(r"Watch.*sync|watch_alerts|Tastytrade.*alert", re.I), "Watch Sync"),
]


def _detect_stage_detail(line: str) -> Optional[str]:
    for pattern, label in _STAGE_MARKERS:
        if pattern.search(line):
            return label
    return None


def _requeue_no_chart_data(ticker: str, date_str: str) -> None:
    """Reset 'NO CHART DATA' alerts for ticker+date to PENDING so AutoTriageDaemon re-rates them."""
    import sqlite3
    from src.tracking import alert_db as _adb

    try:
        with sqlite3.connect(str(_adb.DB_PATH), timeout=10.0) as conn:
            conn.execute(
                "UPDATE alerts SET llm_decision = NULL, status = 'PENDING' "
                "WHERE UPPER(symbol) = ? AND date = ? AND llm_decision = 'NO CHART DATA'",
                (ticker.strip().upper(), date_str.strip()),
            )
            conn.commit()
    except sqlite3.Error as e:
        logger.debug(f"Requeue NO CHART DATA skipped for {ticker} ({date_str}): {e}")


def run_research_worker(
    job_id: str,
    ticker: str,
    mode: str,
    date: Optional[str] = None,
    force: bool = False,
    tier: str = "MID",
):
    """Worker thread running sequential research pipeline with SQLite persistence and memory-leak protection."""
    init_db()
    ticker_u = ticker.strip().upper()
    tier_u = str(tier or "MID").upper()
    if tier_u == "CLOUD" and mode in ("full", "scrape_deep"):
        # CLOUD routes every LLM call externally; never start the local-LLM triage phase,
        # even for jobs queued before the UI started forcing deep_only.
        mode = "deep_only"
    if not re.match(r"^[A-Z0-9]{1,6}(?:[./][A-Z0-9]{1,2})?$", ticker_u):
        logger.warning(f"Rejecting invalid or traversal ticker in research worker: {ticker_u}")
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE active_research_jobs SET status = 'FAILED', stage = 'ERROR', error_message = ?, completed_at = ? WHERE job_id = ?",
                (f"Invalid ticker format: {ticker_u}", datetime.now(timezone.utc).isoformat(), job_id),
            )
            conn.commit()
        dispatch_next_queued_job()
        return

    py_exe = sys.executable
    log_file_path = LOGS_DIR / f"{job_id}.log"
    recent_lines: collections.deque[str] = collections.deque(maxlen=25)

    try:
        update_research_status(ticker_u, date or datetime.now().strftime("%Y-%m-%d"), "DEEP_RUNNING")
    except Exception:
        pass

    def _log_both(msg: str):
        append_log(f"[{ticker_u}] {msg}")
        recent_lines.append(msg)
        try:
            with open(log_file_path, "a", encoding="utf-8") as lf:
                lf.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
        except Exception:
            pass

    def _set_stage_detail(detail: str):
        try:
            with get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET stage_detail = ? WHERE job_id = ?",
                    (detail, job_id),
                )
                conn.commit()
        except Exception:
            pass

    # Idle timeout: no output for this many seconds → kill (Playwright/LLM hang guard).
    # The hard cap must exceed the longest legitimate silent run. A local-GPU deep-research
    # pass ingests a ~550k-char prompt and can take 12-18 min to emit its FIRST output token,
    # while debate + two model passes + arbitration run sequentially with long generation gaps.
    IDLE_TIMEOUT_SEC = int(os.getenv("RESEARCH_IDLE_TIMEOUT_SEC", "2700"))  # 45 min hard cap

    def _run_subproc(cmd: list[str], phase_label: str, extra_env: dict | None = None) -> None:
        """Run a subprocess, stream output to log, track sub-stages, raise with tail on failure.
        Uses a reader thread + Event so we can detect hangs on Windows (no select on pipes)."""
        import time as _time
        import queue as _queue
        nonlocal current_subproc
        # Propagate the job id so child scripts can derive a stable, per-job Chrome profile
        # slot (run_swing_research.py) — prevents two concurrent scrape jobs from colliding on
        # the same user-data-dir.
        env = os.environ.copy()
        env["RESEARCH_JOB_ID"] = job_id
        env["RESEARCH_TICKER"] = ticker_u
        if str(job_id or "").startswith("idle-"):
            env["DISABLE_PAID_GROUNDING"] = "1"
        if tier_u == "FULL":
            env["DEEP_RESEARCH_VISION"] = "1"
        if force:
            env["FORCE_REDO_MODELS"] = "1"
        if extra_env:
            env.update(extra_env)
        current_subproc = subprocess.Popen(
            cmd,
            cwd=str(config.BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        ACTIVE_RESEARCH_SUBPROCS[job_id] = current_subproc
        with get_db() as conn:
            conn.cursor().execute("UPDATE active_research_jobs SET pid = ? WHERE job_id = ?", (current_subproc.pid, job_id))
            conn.commit()

        line_q: _queue.Queue = _queue.Queue()
        last_detail = None

        def _reader():
            try:
                for ln in current_subproc.stdout:
                    line_q.put(ln)
            except Exception:
                pass
            finally:
                line_q.put(None)  # sentinel

        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()

        last_output_ts = _time.monotonic()
        idle_cap = min(IDLE_TIMEOUT_SEC, 600) if phase_label.startswith(("Scrape", "Triage")) else IDLE_TIMEOUT_SEC
        while True:
            try:
                ln = line_q.get(timeout=30)
            except _queue.Empty:
                # No line for 30s — check if process is still alive and if we've hit idle timeout.
                # A healthy local-GPU inference emits one log line per completed request, so a
                # long single generation (e.g. synthesizing the final report from a ~550k-char
                # prompt) produces no lines for many minutes. The hard cap below is therefore set
                # well above the longest legitimate silent run (see IDLE_TIMEOUT_SEC).
                if current_subproc.poll() is not None:
                    break  # process exited, drain remaining
                elapsed_idle = _time.monotonic() - last_output_ts
                if elapsed_idle >= idle_cap:
                    current_subproc.kill()
                    current_subproc.wait()
                    tail = "\n".join(list(recent_lines)[-20:])
                    raise RuntimeError(
                        f"{phase_label} timed out after {idle_cap // 60} min with no output.\n"
                        f"Process killed. Last 20 lines before hang:\n{tail}"
                    )
                continue

            if ln is None:
                break  # reader thread finished (pipe closed)
            last_output_ts = _time.monotonic()
            l_str = ln.strip()
            if not l_str:
                continue
            _log_both(l_str)
            detail = _detect_stage_detail(l_str) if phase_label.startswith("Deep") else None
            if detail and detail != last_detail:
                last_detail = detail
                _set_stage_detail(detail)

        # Drain any remaining lines in the queue
        while not line_q.empty():
            ln = line_q.get_nowait()
            if ln is None:
                break
            l_str = ln.strip()
            if l_str:
                _log_both(l_str)

        current_subproc.wait()
        if current_subproc.returncode != 0:
            tail = "\n".join(list(recent_lines)[-20:])
            raise RuntimeError(
                f"{phase_label} failed with exit code {current_subproc.returncode}\n--- last 20 lines ---\n{tail}"
            )

    if not re.match(r'^[A-Z0-9.\-_/]{1,12}$', ticker_u):
        _log_both(f"❌ Invalid ticker format: {ticker_u}")
        return
    if date and date.strip() and not re.match(r'^\d{4}-\d{2}-\d{2}$', date.strip()):
        _log_both(f"❌ Invalid date format: {date}")
        return

    _log_both(f"🚀 Starting Research Job {job_id} for {ticker_u} [Mode: {mode}, Date: {date or 'auto'}, Force: {force}]")
    current_subproc = None

    try:
        # Dedicated Branch: mode == "local_only" (Fast Alert Triage Gate)
        if mode == "local_only":
            t_date = date.strip() if (date and date.strip()) else datetime.now().strftime("%Y-%m-%d")
            from src.tracking.alert_evaluator import _load_recent_datawindow
            dw_check = _load_recent_datawindow(ticker_u, t_date, max_sessions=5) is not None
            if not dw_check or force:
                with get_db() as conn:
                    conn.cursor().execute(
                        "UPDATE active_research_jobs SET stage = 'SCRAPING', status = 'RUNNING', stage_detail = 'Scraping TradingView (Local Triage)' WHERE job_id = ?",
                        (job_id,),
                    )
                    conn.commit()
                _log_both(f"📸 [1/2] Scraping TradingView Charts & Data Window (Headless)...")
                cmd = [py_exe, "run_swing_research.py", t_date, "--ticker", ticker_u, "--headless"]
                if force:
                    cmd.append("--force")
                _run_subproc(cmd, "Scrape phase")
            _requeue_no_chart_data(ticker_u, t_date)

            with get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET stage = 'LOCAL_TRIAGE', status = 'RUNNING', stage_detail = 'Running Fast Local Triage' WHERE job_id = ?",
                    (job_id,),
                )
                conn.commit()
            _log_both(f"⚖️ [2/2] Running Local Triage & Prefilter...")
            triage_cmd = [py_exe, "run_local_research.py", t_date, "--ticker", ticker_u]
            if force:
                triage_cmd.extend(["--force", ticker_u])
            _run_subproc(triage_cmd, "Triage phase")

            # Check if local research is SATISFIED (PASS + send_for_deep_research)
            th_path = config.BASE_DIR / "data" / "triage" / t_date / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_thesis.json"
            if not th_path.exists():
                th_path = config.BASE_DIR / "data" / "triage" / t_date / "force" / ticker_u / f"{ticker_u}_thesis.json"
            if not th_path.exists():
                th_path = config.BASE_DIR / "data" / "raw" / t_date / ticker_u / f"{ticker_u}_thesis.json"

            triage_pass = False
            verdict = "UNKNOWN"
            if th_path.exists():
                try:
                    th_json = json.loads(th_path.read_text(encoding="utf-8"))
                    tr = th_json.get("triage") or {}
                    verdict = tr.get("triage") if isinstance(tr, dict) else str(tr)
                    send_flag = bool(
                        th_json.get("send_for_deep_research")
                        or (isinstance(tr, dict) and tr.get("send_for_deep_research"))
                        or (isinstance(th_json.get("llm_data"), dict) and th_json["llm_data"].get("send_for_deep_research"))
                    )
                    triage_pass = (verdict in ("PASS", "WATCH")) and send_flag
                    _log_both(
                        f"FUNNEL {ticker_u} verdict={verdict} lane={tr.get('setup_lane')} side={tr.get('chosen_side')} "
                        f"chased={'chased' in (tr.get('flags') or [])} rr={tr.get('rr_at_market')} deep={send_flag}"
                    )
                except Exception as e:
                    _log_both(f"⚠️ Error parsing thesis JSON: {e}")

            if triage_pass:
                _log_both(f"🎯 [Triage Pass] {ticker_u} SATISFIED local research ({verdict})! Enqueued for Deep Research.")
                with get_db() as conn:
                    conn.cursor().execute(
                        "UPDATE active_research_jobs SET status = 'COMPLETED', stage = 'LOCAL_DONE', stage_detail = ?, completed_at = ? WHERE job_id = ?",
                        (f"{verdict} (Satisfied -> Enqueued for Deep)", datetime.now(timezone.utc).isoformat(), job_id),
                    )
                    # Automatically enqueue into Deep Research Queue
                    deep_jid = f"auto-{ticker_u}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
                    deep_log = str(LOGS_DIR / f"{deep_jid}.log")
                    conn.cursor().execute(
                        "INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, log_file, target_date, stage_detail) VALUES (?, ?, 'deep_only', 'QUEUED', 'QUEUED', ?, ?, ?, ?)",
                        (deep_jid, ticker_u, datetime.now(timezone.utc).isoformat(), deep_log, t_date, f"Promoted from Local Triage ({verdict})"),
                    )
                    conn.commit()
            else:
                _log_both(f"⏹️ [Triage Gate] {ticker_u} local verdict: {verdict}. Deep research skipped to preserve slots.")
                with get_db() as conn:
                    conn.cursor().execute(
                        "UPDATE active_research_jobs SET status = 'COMPLETED', stage = 'LOCAL_DONE', stage_detail = ?, completed_at = ? WHERE job_id = ?",
                        (f"{verdict} (Filtered Out)", datetime.now(timezone.utc).isoformat(), job_id),
                    )
                    conn.commit()

            return

        # Step 1: Scrape
        if mode in ("full", "scrape_only", "scrape_deep"):
            with get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET stage = 'SCRAPING', status = 'RUNNING', stage_detail = 'Scraping TradingView' WHERE job_id = ?",
                    (job_id,),
                )
                conn.commit()
            _log_both(f"📸 [1/3] Scraping TradingView Charts & Data Window (Headless)...")
            cmd = [py_exe, "run_swing_research.py"]
            if date and date.strip():
                cmd.append(date.strip())
            cmd.extend(["--ticker", ticker_u, "--headless"])
            if force:
                cmd.append("--force")
            _run_subproc(cmd, "Scrape phase")
            from src.tracking.alert_db import get_eastern_date_str
            _requeue_no_chart_data(ticker_u, date.strip() if (date and date.strip()) else get_eastern_date_str())

        # Step 1b: Triage pass for mode in ("full", "scrape_deep")
        proceed_to_deep = True
        if mode in ("full", "scrape_deep"):
            _log_both(f"⚖️ [1b/3] Running Local Triage...")
            triage_cmd = [py_exe, "run_local_research.py"]
            if date and date.strip():
                triage_cmd.append(date.strip())
            triage_cmd.extend(["--ticker", ticker_u])
            if force:
                triage_cmd.extend(["--force", ticker_u])
            _run_subproc(triage_cmd, "Triage phase")

            # Check triage verdict and send_for_deep_research flag only when NOT forced
            if not force:
                t_date = date.strip() if (date and date.strip()) else datetime.now().strftime("%Y-%m-%d")
                th_path = config.BASE_DIR / "data" / "triage" / t_date / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_thesis.json"
                if not th_path.exists():
                    th_path = config.BASE_DIR / "data" / "triage" / t_date / "force" / ticker_u / f"{ticker_u}_thesis.json"
                if not th_path.exists():
                    th_path = config.BASE_DIR / "data" / "raw" / t_date / ticker_u / f"{ticker_u}_thesis.json"
                triage_pass = False
                if th_path.exists():
                    try:
                        is_forced = "force" in th_path.parts
                        th_json = json.loads(th_path.read_text(encoding="utf-8"))
                        tr = th_json.get("triage") or {}
                        v = tr.get("triage") if isinstance(tr, dict) else str(tr)
                        send_flag = bool(th_json.get("send_for_deep_research") or (isinstance(tr, dict) and tr.get("send_for_deep_research")) or (isinstance(th_json.get("llm_data"), dict) and th_json["llm_data"].get("send_for_deep_research")))
                        triage_pass = is_forced or ((v in ("PASS", "WATCH")) and send_flag)
                    except Exception:
                        pass
                if not triage_pass:
                    _log_both(f"⏹️ [Triage Gate] {ticker_u} did not qualify (PASS/WATCH + send_for_deep_research). Deep research skipped to preserve slots.")
                    proceed_to_deep = False

        # Step 2: Deep Research (Model A & Model B Parallel + PM Arbitration)
        date_to_use = date.strip() if (date and date.strip()) else None
        if not date_to_use and tier_u != "CLOUD" and not force:
            from src.data.datawindow_loader import find_datawindow_paths
            for cand_p in find_datawindow_paths(ticker_u):
                if cand_p.exists():
                    for part in cand_p.parts:
                        if re.match(r"^\d{4}-\d{2}-\d{2}$", part):
                            date_to_use = part
                            break
                    if date_to_use:
                        break
        if not date_to_use:
            date_to_use = datetime.now().strftime("%Y-%m-%d")

        if proceed_to_deep and mode in ("full", "deep_only", "scrape_deep"):
            with get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET stage = 'DEEP_RESEARCH', status = 'RUNNING', stage_detail = 'Starting' WHERE job_id = ?",
                    (job_id,),
                )
                conn.commit()
            _log_both(f"🔬 [2/3] Running Agentic Deep Research [{tier_u}] (Pine Gem + Independent Gem + PM Arbitration)...")
            cmd = [py_exe, "run_deep_research.py"]
            if date_to_use:
                cmd.append(date_to_use)
            cmd.extend(["--ticker", ticker_u, "--job-id", job_id, "--tier", tier_u])
            if force:
                cmd.extend(["--force", ticker_u])
            if tier_u == "CLOUD" or (force and mode in ("full", "scrape_deep")):
                cmd.append("--skip-local")
            _run_subproc(
                cmd,
                f"Deep research phase [{tier_u}]",
                {"DEEP_RESEARCH_CLOUD": "1"} if tier_u == "CLOUD" else None,
            )

            # Verify reports exist before declaring success (unless pipeline intentionally skipped a CUT candidate)
            rep_chk_date = date_to_use or datetime.now().strftime("%Y-%m-%d")
            rep_file = config.BASE_DIR / "reports" / rep_chk_date / f"{ticker_u}_summary.md"
            arb_file = config.BASE_DIR / "reports" / rep_chk_date / f"{ticker_u}_arbitration.md"
            skipped_cut = any(
                "resolved to cut triage" in ln.lower() or "skipping models a/b (no trade)" in ln.lower()
                for ln in recent_lines
            )
            if not rep_file.exists() and not arb_file.exists() and not skipped_cut:
                raise RuntimeError(f"Deep research completed but generated no report files in reports/{rep_chk_date}/")

        # Step 3: Sync Watch Alerts in Background (Targeted to ticker)
        if proceed_to_deep and mode in ("full", "scrape_deep", "deep_only"):
            _log_both(f"🔔 [3/3] Syncing Watch Levels & Tastytrade Cloud Alerts for {ticker_u}...")

            def _bg_watch_sync(t_sym, d_sync):
                try:
                    sync_cmd = [py_exe, "run_watch_alerts.py", "--sync", "--once", "--ticker", t_sym]
                    if d_sync:
                        sync_cmd.extend(["--date", d_sync])
                    sync_p = subprocess.Popen(
                        sync_cmd,
                        cwd=str(config.BASE_DIR),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    for line in sync_p.stdout:
                        l = line.strip()
                        if l:
                            _log_both(l)
                    sync_p.wait()
                    if sync_p.returncode != 0:
                        _log_both(f"⚠️ Watch sync exited with code {sync_p.returncode} — Tastytrade alerts may not have registered.")
                except Exception as e_w:
                    _log_both(f"⚠️ Watch sync error: {e_w}")

            threading.Thread(target=_bg_watch_sync, args=(ticker_u, date_to_use), daemon=True).start()

        with get_db() as conn:
            if mode == "scrape_only":
                final_stage, final_detail = "SCRAPE_DONE", "Scrape complete"
            else:
                final_stage = "DONE" if proceed_to_deep else "LOCAL_DONE"
                final_detail = None if proceed_to_deep else "Local triage complete; deep research skipped by triage gate"
            conn.cursor().execute(
                "UPDATE active_research_jobs SET status = 'COMPLETED', stage = ?, stage_detail = ?, completed_at = ?, target_date = COALESCE(target_date, ?) WHERE job_id = ?",
                (final_stage, final_detail, datetime.now(timezone.utc).isoformat(), date_to_use, job_id)
            )
            conn.commit()

        if mode == "scrape_only":
            _log_both(f"✅ Scrape Complete for {ticker_u}!")
            return

        # Update lifecycle status in research_queue based on gate status
        is_gate_pass = False
        try:
            with get_db() as c_db:
                row = c_db.cursor().execute(
                    "SELECT gate_status FROM suggestions WHERE LOWER(ticker) = ? AND source IN ('contract', 'judge') AND date >= date('now', '-3 days') ORDER BY id DESC LIMIT 1",
                    (ticker_u.lower(),)
                ).fetchone()
                if row and row["gate_status"] == "PASS":
                    is_gate_pass = True
        except Exception:
            pass

        final_status = ("DEEP_DONE_PASS" if is_gate_pass else "DEEP_DONE_REJECT") if proceed_to_deep else "LOCAL_DONE"
        try:
            update_research_status(ticker_u, date_to_use or datetime.now().strftime("%Y-%m-%d"), final_status)
        except Exception:
            pass

        if proceed_to_deep:
            _log_both(f"✅ Deep Research Complete for {ticker_u}!")
        else:
            _log_both(f"✅ Local Triage Complete for {ticker_u} (Deep Research skipped by triage gate).")

    except Exception as e:
        tb_str = traceback.format_exc()
        _log_both(f"❌ Exception in research worker: {e}")
        _log_both(tb_str)
        try:
            update_research_status(ticker_u, date or datetime.now().strftime("%Y-%m-%d"), "DEEP_DONE_REJECT")
        except Exception:
            pass
        with get_db() as conn:
            c = conn.cursor()
            existing = c.execute("SELECT status FROM active_research_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if existing and existing["status"] in ("KILLED", "COMPLETED"):
                _log_both(f"Job {job_id} already marked {existing['status']}, skipping error overwrite.")
            else:
                c.execute(
                    "UPDATE active_research_jobs SET status = 'FAILED', stage = 'ERROR', error_message = ?, completed_at = ? WHERE job_id = ?",
                    (f"{str(e)}\n{tb_str}", datetime.now(timezone.utc).isoformat(), job_id)
                )
                conn.commit()
    finally:
        try:
            from src.utils.research_wrap_up import clear_wrap_up
            clear_wrap_up(job_id, ticker_u)
        except Exception:
            pass
        ACTIVE_RESEARCH_WORKERS.pop(job_id, None)
        ACTIVE_RESEARCH_SUBPROCS.pop(job_id, None)
        dispatch_next_queued_job()
