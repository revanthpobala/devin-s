"""
System status, hardware telemetry, process monitoring, log buffers, and ticker discovery.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("status")

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from src import config
from src.tracking.watch_manager import placeholder_rows_sql
from src.ui.services.daemon_manager import find_running_tracker_pid
from src.ui.state import (
    ACTIVE_RESEARCH_SUBPROCS,
    ACTIVE_RESEARCH_WORKERS,
    LOG_BUFFER,
    LOGS_DIR,
    POSITIONS_FILE,
    RESEARCH_STATE,
    get_db,
)

router = APIRouter(tags=["status"])

_COMPANY_NAMES_MAP: Optional[Dict[str, str]] = None


def get_company_names_dict() -> Dict[str, str]:
    global _COMPANY_NAMES_MAP
    if _COMPANY_NAMES_MAP is not None:
        return _COMPANY_NAMES_MAP
    cache_file = config.BASE_DIR / "web" / "static" / "data" / "company_names.json"
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                _COMPANY_NAMES_MAP = json.load(f)
                return _COMPANY_NAMES_MAP
        except Exception:
            pass
    _COMPANY_NAMES_MAP = {}
    return _COMPANY_NAMES_MAP


def _get_live_vix() -> Optional[float]:
    """Fetch live VIX spot price with fast caching."""
    try:
        from src.clients.price_client import get_current_price
        p = get_current_price("^VIX")
        if not p or p <= 0:
            p = get_current_price("VIX")
        if p and p > 0:
            return round(p, 2)
    except Exception as e:
        logger.warning(f"Error fetching live VIX: {e}")
    return None


def _get_gpu_stats() -> List[Dict[str, Any]]:
    """Query nvidia-smi for real-time VRAM usage and temperature."""
    try:
        cmd = [
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,memory.used,memory.free,temperature.gpu,utilization.gpu",
            "--format=csv,noheader,nounits"
        ]
        out = subprocess.check_output(cmd, encoding="utf-8", timeout=2.0)
        gpus = []
        for line in out.strip().split("\n"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 7:
                total = float(parts[2])
                used = float(parts[3])
                pct = round((used / total) * 100, 1) if total > 0 else 0
                gpus.append({
                    "index": int(parts[0]),
                    "name": parts[1],
                    "total_mb": total,
                    "used_mb": used,
                    "free_mb": float(parts[4]),
                    "pct_used": pct,
                    "temp_c": int(parts[5]),
                    "util_pct": int(parts[6]),
                })
        return gpus
    except Exception:
        return []


def _get_active_processes() -> List[Dict[str, Any]]:
    """Return live python background processes related to trading."""
    import psutil
    active = []
    try:
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                name = (proc.info.get('name') or '').lower()
                if not ('python' in name or 'powershell' in name):
                    continue
                cmdline = proc.cmdline()
                if not cmdline:
                    continue
                cmd_str = " ".join(cmdline)
                if any(x in cmd_str for x in ("run_ui.py", "run_deep_research.py", "run_swing_research.py", "main.py", "run_watch_alerts.py", "continuous_screener_daemon.py")):
                    active.append({
                        "pid": proc.pid,
                        "name": proc.info['name'],
                        "cmd": cmd_str,
                        "cpu": proc.cpu_percent(),
                        "mem": round(proc.memory_percent(), 1),
                        "uptime": int(datetime.now().timestamp() - proc.create_time())
                    })
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    return active


_PROBE_CACHE: Dict[str, Any] = {}
_PROBE_REFRESHING: set = set()


def _cached_probe(key: str, ttl_s: float, fn):
    """Slow probes (psutil, GPU, network) are reused for ttl_s; the cheap DB/file counts stay live."""
    hit = _PROBE_CACHE.get(key)
    now_ts = time.time()
    if hit is not None and now_ts - hit[0] < ttl_s:
        return hit[1]
    if hit is None:
        val = fn()
        _PROBE_CACHE[key] = (now_ts, val)
        return val
    if key not in _PROBE_REFRESHING:
        _PROBE_REFRESHING.add(key)

        def _refresh():
            try:
                _PROBE_CACHE[key] = (time.time(), fn())
            finally:
                _PROBE_REFRESHING.discard(key)

        threading.Thread(target=_refresh, daemon=True).start()
    return hit[1]


def _probe_llm_online() -> bool:
    try:
        import requests
        r = requests.get("http://127.0.0.1:8000/health", timeout=1.5)
        return r.status_code == 200
    except Exception:
        return False


def _probe_llm_status() -> str:
    """'online' | 'starting' (llama-server alive, still loading) | 'offline'."""
    try:
        from src.clients.llm_client import local_llm_status
        return local_llm_status(timeout=1.5)
    except Exception:
        return "online" if _probe_llm_online() else "offline"


def _probe_tastytrade():
    try:
        from src.clients.tastytrade_client import TastytradeClient
        cl = TastytradeClient()
        alerts = cl.get_quote_alerts()
        return len(alerts), cl.last_auth_ok is True, cl.last_auth_error
    except Exception as e:
        return 0, False, str(e)[:160]


def _probe_schwab_status():
    try:
        from src.clients.schwab_client import get_schwab_token_status
        return get_schwab_token_status()
    except Exception:
        return None


HEALTH_SNAPSHOT = config.BASE_DIR / "data" / "health_snapshot.json"
HEALTH_MAX_AGE_S = 30.0


def collect_slow_probes() -> Dict[str, Any]:
    """Every probe that shells out or hits the network. Run by run_health_worker.py, not by requests."""
    tasty_count, tasty_auth, tasty_error = _probe_tastytrade()
    return {
        "llm_online": _probe_llm_online(),
        "llm_status": _probe_llm_status(),
        "tracker_pid": find_running_tracker_pid(),
        "gpu_stats": _get_gpu_stats(),
        "active_procs": _get_active_processes(),
        "vix_price": _get_live_vix(),
        "tasty_count": tasty_count,
        "tasty_auth": tasty_auth,
        "tasty_error": tasty_error,
        "schwab_status": _probe_schwab_status(),
    }


def _slow_probes() -> Dict[str, Any]:
    """Worker snapshot when fresh; in-process cached probes only if the worker is not running."""
    try:
        snap = json.loads(HEALTH_SNAPSHOT.read_text(encoding="utf-8"))
        if time.time() - snap["ts"] < HEALTH_MAX_AGE_S:
            return snap["probes"]
    except Exception:
        pass
    tasty_count, tasty_auth, tasty_error = _cached_probe("tasty", 15.0, _probe_tastytrade)
    return {
        "llm_online": _cached_probe("llm", 10.0, _probe_llm_online),
        "llm_status": _cached_probe("llm_status", 10.0, _probe_llm_status),
        "tracker_pid": _cached_probe("tracker_pid", 3.0, find_running_tracker_pid),
        "gpu_stats": _cached_probe("gpu", 5.0, _get_gpu_stats),
        "active_procs": _cached_probe("procs", 5.0, _get_active_processes),
        "vix_price": _cached_probe("vix", 15.0, _get_live_vix),
        "tasty_count": tasty_count,
        "tasty_auth": tasty_auth,
        "tasty_error": tasty_error,
        "schwab_status": _cached_probe("schwab", 15.0, _probe_schwab_status),
    }


@router.get("/api/status")
def get_system_status():
    """System heartbeat, market hours, GPU VRAM, active tasks, LLM health, orchestrator status, and active counts."""
    from src.ui.state import TRACKER_PROCESS
    from src.utils.market_calendar import market_phase_et

    now_et = datetime.now(ZoneInfo("America/New_York"))
    now_mt = datetime.now(ZoneInfo("America/Denver"))
    mp = market_phase_et(now_et)
    market_phase = mp["market_phase"]
    market_open = mp["market_open"]
    if market_phase == "WEEKEND_CLOSED":
        market_status_text = "🔴 MARKET CLOSED (Weekend)"
    elif market_phase == "HOLIDAY_CLOSED":
        market_status_text = "🔴 MARKET CLOSED (Holiday)"
    elif market_phase == "REGULAR_OPEN":
        suffix = " · Early Close 1:00 PM ET" if mp["early_close"] else ""
        market_status_text = f"🟢 REGULAR MARKET OPEN ({now_mt.strftime('%I:%M %p')} MT / {now_et.strftime('%I:%M %p')} ET{suffix})"
    elif market_phase == "AFTER_HOURS":
        market_status_text = f"🟡 AFTER-HOURS ({now_mt.strftime('%I:%M %p')} MT / {now_et.strftime('%I:%M %p')} ET)"
    elif market_phase == "PRE_MARKET":
        market_status_text = f"🟠 PRE-MARKET ({now_mt.strftime('%I:%M %p')} MT / {now_et.strftime('%I:%M %p')} ET)"
    else:
        market_status_text = f"🔴 MARKET CLOSED ({now_mt.strftime('%I:%M %p')} MT)"

    slow = _slow_probes()
    llm_online = slow["llm_online"]
    llm_status = slow.get("llm_status") or ("online" if llm_online else "offline")
    tracker_pid = slow["tracker_pid"]
    gpu_stats = slow["gpu_stats"]
    active_procs = slow["active_procs"]
    vix_price = slow["vix_price"]

    watch_count = 0
    try:
        with get_db() as conn:
            watch_count = conn.cursor().execute("""
                SELECT COUNT(*) FROM watch_targets 
                WHERE status IN ('STALKING', 'IN_ZONE', 'IN_TRADE', 'WATCH', 'COILED_TRIGGER')
            """).fetchone()[0]
    except Exception:
        pass

    tasty_count, tasty_auth = slow["tasty_count"], slow["tasty_auth"]
    tasty_error = slow.get("tasty_error")

    open_pos_count = 0
    if POSITIONS_FILE.exists():
        try:
            with open(POSITIONS_FILE, "r", encoding="utf-8") as f:
                pos_data = json.load(f)
                pos_dict = pos_data.get("positions", pos_data) if isinstance(pos_data, dict) else {}
                open_pos_count = sum(
                    1 for sym, p in pos_dict.items()
                    if isinstance(p, dict)
                    and not p.get("closed_at")
                    and str(p.get("raw_alert", {}).get("subject", "")).lower() != "alert: screener"
                )
        except Exception:
            pass

    if tracker_pid is None and TRACKER_PROCESS is not None and TRACKER_PROCESS.poll() is None:
        tracker_pid = TRACKER_PROCESS.pid
    tracker_running = tracker_pid is not None

    schwab_status = slow["schwab_status"]

    from src.tracking.screener_gate import get_screener_gate_status
    from src.tracking.leader_dip import last_run_status as leader_dip_status
    screener_gate = get_screener_gate_status()
    leader_dip = leader_dip_status()

    return {
        "time_mt": now_mt.strftime("%Y-%m-%d %I:%M:%S %p MT"),
        "time_et": now_et.strftime("%Y-%m-%d %I:%M:%S %p ET"),
        "market_open": market_open,
        "market_phase": market_phase,
        "market_status_text": market_status_text,
        "llm_online": llm_online,
        "llm_status": llm_status,
        "tasty_auth": tasty_auth,
        "tasty_error": tasty_error,
        "schwab_status": schwab_status,
        "screener_gate": screener_gate,
        "leader_dip": leader_dip,
        "tracker_running": tracker_running,
        "tracker_pid": tracker_pid,
        "tasty_alert_count": tasty_count,
        "watch_target_count": watch_count,
        "open_position_count": open_pos_count,
        "research_state": RESEARCH_STATE,
        "vix_price": vix_price,
        "gpu_stats": gpu_stats,
        "gpus": gpu_stats,
        "active_processes": active_procs,
    }


@router.get("/api/schwab/status")
def get_schwab_status_endpoint():
    """Returns metadata and expiration time for Schwab OAuth token + screener gate status."""
    from src.clients.schwab_client import get_schwab_token_status
    from src.tracking.screener_gate import get_screener_gate_status
    data = get_schwab_token_status()
    data["screener_gate"] = get_screener_gate_status()
    return data


class KillProcessRequest(BaseModel):
    pid: int


@router.post("/api/processes/kill")
def kill_process(req: KillProcessRequest):
    """Terminate our background processes only by PID."""
    import psutil
    allowed_pids = {
        p["pid"]
        for p in _get_active_processes()
        if not any(protected in p.get("cmd", "") for protected in ("run_ui.py", "main.py"))
    }
    if req.pid not in allowed_pids:
        raise HTTPException(status_code=403, detail=f"PID {req.pid} is not an allowed background process to terminate")
    try:
        p = psutil.Process(req.pid)
        for child in p.children(recursive=True):
            child.kill()
        p.kill()
        return {"status": "killed", "pid": req.pid}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/orchestrator/start")
def start_orchestrator_endpoint():
    """Start the Email Alert Ingestor (main.py --loop) in a background process."""
    from src.ui.services.daemon_manager import start_orchestrator
    return start_orchestrator()


@router.post("/api/orchestrator/stop")
def stop_orchestrator_endpoint():
    """Stop the Email Alert Ingestor cleanly."""
    from src.ui.services.daemon_manager import stop_orchestrator
    return stop_orchestrator()


@router.get("/api/tickers")
def get_all_tickers_endpoint():
    """Returns all discoverable tickers across reports, watchlist, triage, and SPX constituents."""
    tickers = set()

    # 1. Reports
    rep_dir = config.BASE_DIR / "reports"
    if rep_dir.exists():
        for d in os.listdir(rep_dir):
            day_path = rep_dir / d
            if day_path.is_dir():
                for f in os.listdir(day_path):
                    if f.endswith("_summary.md") or f.endswith("_arbitration.md"):
                        sym = f.split("_")[0].upper()
                        if sym.isalnum():
                            tickers.add(sym)

    # 2. SQLite Watchlist
    try:
        with get_db() as conn:
            # The universe placeholder rows are counted by the SPX walk further down; counting them
            # here too is what made the coverage Gaps card report the entire Schwab 1000 as never
            # researched, so only rows with a real thesis count as "studied". Same predicate the
            # watchlist read and the migration use.
            rows = conn.cursor().execute(
                f"SELECT DISTINCT ticker FROM watch_targets "
                f"WHERE NOT ({placeholder_rows_sql(active_only=True)})"
            ).fetchall()
            for r in rows:
                if r["ticker"]:
                    tickers.add(r["ticker"].upper())
    except Exception:
        pass

    # 3. Triage folders
    triage_dir = config.BASE_DIR / "data" / "triage"
    if triage_dir.exists():
        for d in os.listdir(triage_dir):
            for sub in ("_DEEP_RESEARCH", "force"):
                sp = triage_dir / d / sub
                if sp.exists() and sp.is_dir():
                    for t in os.listdir(sp):
                        if t.isalnum():
                            tickers.add(t.upper())

    # 4. SPX constituents
    spx_file = config.BASE_DIR / "EveryDay" / "SPX-constituents.csv"
    if spx_file.exists():
        try:
            with open(spx_file, "r", encoding="utf-8") as f:
                reader = csv.reader(f)
                for row in reader:
                    if row and row[0].isalnum() and len(row[0]) <= 5:
                        tickers.add(row[0].strip().upper())
        except Exception:
            pass

    tickers.update(["SPY", "QQQ", "IWM", "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "WMT", "AMD", "UBER", "PLTR", "CRWD", "COIN", "AVGO", "COST", "NFLX", "PYPL"])
    return {"tickers": sorted(list(tickers))}


@router.get("/api/company-names")
def get_company_names_endpoint():
    """Return dictionary of ticker -> Company Full Name for tooltips."""
    return get_company_names_dict()


@router.get("/api/logs")
def get_logs(channel: str = "all", job_id: Optional[str] = None):
    """Fetch live log buffer by channel or specific research job log with reconciled job state."""
    if job_id:
        safe_job_id = Path(job_id.strip()).name
        if safe_job_id.endswith(".log"):
            safe_job_id = safe_job_id[:-4]
        if not re.match(r'^[a-zA-Z0-9_\-]+$', safe_job_id):
            raise HTTPException(status_code=400, detail="Invalid job_id format")

        # Return reconciled job row so log view and job list never disagree
        job_row = None
        with get_db() as conn:
            c = conn.cursor()
            row = c.execute("SELECT * FROM active_research_jobs WHERE job_id = ?", (safe_job_id,)).fetchone()
            if not row:
                row = c.execute(
                    "SELECT * FROM active_research_jobs WHERE UPPER(ticker) = ? ORDER BY started_at DESC LIMIT 1",
                    (safe_job_id.upper(),),
                ).fetchone()
            if row:
                job_row = dict(row)

        target_id = job_row["job_id"] if job_row else safe_job_id
        log_file = (LOGS_DIR / f"{target_id}.log").resolve()
        if job_row and job_row.get("log_file"):
            p_custom = Path(job_row["log_file"]).resolve()
            if p_custom.exists():
                log_file = p_custom
        elif not log_file.exists() and job_row and job_row.get("ticker"):
            ticker = job_row["ticker"]
            for cand in sorted(LOGS_DIR.glob(f"job_*_{ticker}.log"), reverse=True):
                if cand.exists():
                    log_file = cand.resolve()
                    break

        if not (str(log_file).startswith(str(LOGS_DIR.resolve())) or str(log_file).startswith(str(config.BASE_DIR.resolve()))):
            raise HTTPException(status_code=403, detail="Path traversal blocked")
        logs: list[str] = []
        if log_file.exists():
            try:
                logs = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-600:]
            except Exception:
                pass

                # Liveness reconciliation matching /api/jobs logic
                thread = ACTIVE_RESEARCH_WORKERS.get(job_id)
                subproc = ACTIVE_RESEARCH_SUBPROCS.get(job_id)
                is_alive = (
                    (thread is not None and thread.is_alive())
                    or (subproc is not None and subproc.poll() is None)
                    or (job_row["status"] != "RUNNING")
                )
                if job_row["status"] == "RUNNING" and not is_alive:
                    from src.ui.services.research_queue import find_live_research_pid, is_research_process_alive
                    pid = job_row.get("pid")
                    if not is_research_process_alive(pid, job_row.get("ticker", ""), job_id):
                        live_pid = find_live_research_pid(job_row.get("ticker", ""), job_id)
                        if live_pid:
                            is_alive = True
                            job_row["pid"] = live_pid
                        else:
                            # 1. Check if report files already exist -> COMPLETED
                            t_date = job_row.get("target_date") or datetime.now().strftime("%Y-%m-%d")
                            ticker_sym = job_row.get("ticker", "")
                            rep_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_summary.md"
                            arb_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_arbitration.md"
                            if rep_file.exists() or arb_file.exists():
                                is_alive = False
                                job_row["status"] = "COMPLETED"
                                job_row["stage"] = "DONE"
                                c.execute(
                                    "UPDATE active_research_jobs SET status='COMPLETED', stage='DONE', completed_at=? WHERE job_id=?",
                                    (datetime.now(timezone.utc).isoformat(), job_id),
                                )
                                conn.commit()
                            elif job_row.get("stage") not in ("SCRAPING", "STARTING"):
                                # 2. Check heartbeat: only mark FAILED after stale heartbeat, NOT during brief transitions
                                log_file_p = Path(job_row.get("log_file") or (LOGS_DIR / f"{job_id}.log"))
                                is_recent = False
                                if log_file_p.exists():
                                    elapsed = (datetime.now(timezone.utc) - datetime.fromtimestamp(log_file_p.stat().st_mtime, tz=timezone.utc)).total_seconds()
                                    if elapsed < 180:
                                        is_recent = True
                                elif job_row.get("started_at"):
                                    try:
                                        st_dt = datetime.fromisoformat(job_row["started_at"])
                                        if st_dt.tzinfo is None:
                                            st_dt = st_dt.replace(tzinfo=timezone.utc)
                                        if (datetime.now(timezone.utc) - st_dt).total_seconds() < 180:
                                            is_recent = True
                                    except Exception:
                                        pass

                                if not is_recent:
                                    job_row["status"] = "FAILED"
                                    job_row["stage"] = "ERROR"
                                    job_row["error_message"] = job_row.get("error_message") or "Process terminated before generating report"
                                    c.execute(
                                        "UPDATE active_research_jobs SET status='FAILED', stage='ERROR', error_message=COALESCE(error_message, ?) WHERE job_id=?",
                                        ("Process terminated before generating report", job_id),
                                    )
                                    conn.commit()
                job_row["is_alive"] = is_alive

        return {"logs": logs, "lines": logs, "channel": f"job:{job_id}", "job": job_row}

    with get_db() as conn:
        c = conn.cursor()
        jobs = c.execute("SELECT * FROM active_research_jobs ORDER BY started_at DESC LIMIT 15").fetchall()
        jobs_list = [dict(j) for j in jobs]
    return {"logs": list(LOG_BUFFER), "lines": list(LOG_BUFFER), "state": RESEARCH_STATE, "jobs": jobs_list, "channel": channel}


def _read_gemini_grounding_costs() -> Dict[str, Any]:
    """Read local Gemini grounding usage tracker + active cost-saving flags."""
    usage_file = config.BASE_DIR / "data" / "gemini_grounding_usage.json"
    now_month = datetime.now(timezone.utc).strftime("%Y-%m")
    raw: Dict[str, Any] = {}
    if usage_file.exists():
        try:
            raw = json.loads(usage_file.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
    same_month = raw.get("month") == now_month
    try:
        count = int(raw.get("count", 0)) if same_month else 0
    except (TypeError, ValueError):
        count = 0
    try:
        cap = int(os.getenv("GEMINI_GROUNDING_MONTHLY_CAP", "5000"))
    except (TypeError, ValueError):
        cap = 5000
    def _env_on(name: str) -> bool:
        return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")
    disabled = _env_on("DISABLE_PAID_GROUNDING")
    hybrid = _env_on("GROUNDED_HYBRID_MODE")
    batch = _env_on("GROUNDED_PACK_BATCH")
    mode = "free-only" if disabled else ("hybrid" if hybrid else ("batch" if batch else "full"))
    return {
        "month": now_month,
        "count": count,
        "monthly_cap": cap,
        "est_floor_usd": round(count * 0.014, 2),
        "spending_cap_exceeded": bool(same_month and raw.get("spending_cap_exceeded")),
        "model": os.getenv("GEMINI_GROUNDING_MODEL", "gemini-flash-lite-latest"),
        "mode": mode,
        "hybrid_mode": hybrid,
        "batch_mode": batch,
        "disabled": disabled,
        "billing_url": "https://aistudio.google.com/billing",
    }


def _probe_openrouter_costs() -> Dict[str, Any]:
    """Fetch OpenRouter credit balance & monthly key usage (never returns or logs any key)."""
    key = (
        os.getenv("OPENROUTER_KEY")
        or os.getenv("OPENROUTER_API_KEY")
        or os.getenv("CHAT_OPEN_ROUTER_API_KEY")
        or os.getenv("CHAT_OPENROUTER_API_KEY")
        or ""
    ).strip()
    out: Dict[str, Any] = {
        "configured": bool(key),
        "total_credits": None,
        "total_usage": None,
        "remaining_usd": None,
        "usage_monthly": None,
        "key_limit": None,
        "key_limit_remaining": None,
        "error": None,
        "activity_url": "https://openrouter.ai/activity",
        "credits_url": "https://openrouter.ai/credits",
    }
    if not key:
        return out
    import requests
    headers = {"Authorization": f"Bearer {key}"}
    try:
        rc = requests.get("https://openrouter.ai/api/v1/credits", headers=headers, timeout=4.0)
        if rc.status_code == 200:
            data = (rc.json() or {}).get("data") or {}
            tc = data.get("total_credits")
            tu = data.get("total_usage")
            if isinstance(tc, (int, float)) and isinstance(tu, (int, float)):
                out["total_credits"] = round(float(tc), 4)
                out["total_usage"] = round(float(tu), 4)
                out["remaining_usd"] = round(float(tc) - float(tu), 2)
        elif rc.status_code in (401, 403):
            out["error"] = f"HTTP {rc.status_code} (check key permissions)"
        else:
            out["error"] = f"credits HTTP {rc.status_code}"
    except Exception as e:
        out["error"] = type(e).__name__
    try:
        rk = requests.get("https://openrouter.ai/api/v1/key", headers=headers, timeout=4.0)
        if rk.status_code == 200:
            kd = (rk.json() or {}).get("data") or {}
            if isinstance(kd.get("usage_monthly"), (int, float)):
                out["usage_monthly"] = round(float(kd["usage_monthly"]), 2)
            if isinstance(kd.get("limit"), (int, float)):
                out["key_limit"] = round(float(kd["limit"]), 2)
            if isinstance(kd.get("limit_remaining"), (int, float)):
                out["key_limit_remaining"] = round(float(kd["limit_remaining"]), 2)
    except Exception:
        pass
    return out


@router.get("/api/costs")
def get_api_costs(refresh: bool = False):
    """Read-only API cost & quota snapshot for the Settings modal."""
    if refresh:
        _PROBE_CACHE.pop("openrouter_costs", None)
    openrouter = _cached_probe("openrouter_costs", 300.0, _probe_openrouter_costs)
    return {
        "gemini": _read_gemini_grounding_costs(),
        "openrouter": openrouter,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


@router.get("/api/logs/raw/{job_id}")
def get_raw_job_log(job_id: str):
    """Serve the full raw log file for a research job (plain text, opens in new tab)."""
    from src.ui.routes.research import get_job_raw_log_endpoint
    return get_job_raw_log_endpoint(job_id=job_id)
