"""
Background Daemons Lifecycle & Process Supervisor.
Spins and cleanly manages all background services directly from the WebUI.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from typing import Optional

from src import config
from src.ui.state import append_log

logger = logging.getLogger("ui_server")


def find_running_tracker_pid() -> Optional[int]:
    """Inspect OS processes to see if main.py --loop or run_market_orchestrator is running."""
    import psutil
    try:
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                name = (proc.info.get('name') or '').lower()
                if not ('python' in name or 'powershell' in name):
                    continue
                cmdline = proc.cmdline()
                if not cmdline:
                    continue
                cmd_str = " ".join(cmdline).lower()
                if ("main.py" in cmd_str and "--loop" in cmd_str) or ("run_market_orchestrator.py" in cmd_str):
                    return proc.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    return None


def start_orchestrator():
    """Start the Email Alert Ingestor (main.py --loop) asynchronously."""
    from src.ui import state
    active_pid = find_running_tracker_pid()
    if active_pid is not None:
        return {"status": "already_running", "pid": active_pid}

    append_log("🚀 Starting Email Alert Ingestor (main.py --loop)...")
    cmd = [sys.executable, "main.py", "--loop"]
    state.TRACKER_PROCESS = subprocess.Popen(
        cmd,
        cwd=str(config.BASE_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def _pipe_logs(proc):
        try:
            for line in proc.stdout:
                l_str = line.strip()
                if l_str:
                    append_log(f"[Tracker] {l_str}")
        finally:
            proc.wait()
            append_log(f"⚠️ Email Alert Ingestor stopped (code {proc.returncode}).")

    threading.Thread(target=_pipe_logs, args=(state.TRACKER_PROCESS,), daemon=True).start()
    return {"status": "started", "pid": state.TRACKER_PROCESS.pid}


def _is_tracker_loop_cmdline(cmdline) -> bool:
    """True for `main.py --loop` processes (excludes `-c` snippets, `domain.py`, and `run_market_orchestrator.py`)."""
    if not cmdline:
        return False
    args_l = [str(a).lower() for a in cmdline]
    if "-c" in args_l:
        return False
    return any(os.path.basename(a) == "main.py" for a in args_l) and "--loop" in args_l


def stop_tracker_processes(timeout: float = 3.0) -> list[int]:
    """Terminate every `main.py --loop` process (including Windows venv wrapper + child)."""
    import psutil
    from src.ui import state

    stopped_pids: list[int] = []
    if state.TRACKER_PROCESS is not None and state.TRACKER_PROCESS.poll() is None:
        t_pid = state.TRACKER_PROCESS.pid
        try:
            state.TRACKER_PROCESS.terminate()
            state.TRACKER_PROCESS.wait(timeout=timeout)
        except Exception:
            try:
                state.TRACKER_PROCESS.kill()
            except Exception:
                pass
        stopped_pids.append(t_pid)
    state.TRACKER_PROCESS = None

    my_pid = os.getpid()
    procs = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.pid == my_pid:
                continue
            name = (proc.info.get("name") or "").lower()
            if "python" not in name:
                continue
            if _is_tracker_loop_cmdline(proc.cmdline()):
                proc.terminate()
                procs.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if procs:
        _, alive = psutil.wait_procs(procs, timeout=timeout)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    return list(dict.fromkeys(stopped_pids + [p.pid for p in procs]))


def stop_orchestrator():
    """Stop the Email Alert Ingestor cleanly."""
    active_pid = find_running_tracker_pid()
    if active_pid is None:
        return {"status": "not_running"}

    append_log(f"🛑 Stopping Email Alert Ingestor (PID {active_pid})...")
    stopped = stop_tracker_processes(timeout=5.0)
    if not stopped:
        # Fallback if only run_market_orchestrator.py matched find_running_tracker_pid().
        try:
            import psutil
            p = psutil.Process(active_pid)
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            pass

    append_log("✅ Email Alert Ingestor terminated.")
    return {"status": "stopped"}


def _start_backend_watchdog():
    """Relaunch the detached backend when it dies without a user stop. The 2026-11-05 incident:
    stop_process left it down all day (stopped_by_user set, pid null) and nothing relaunched it."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return

    def _watch():
        from src.tracking import backend_control as bc
        last_launch = 0.0
        while True:
            time.sleep(60)
            try:
                data = bc.read()
                if bc.alive(data) or data.get("stopped_by_user"):
                    continue
                if time.time() - last_launch < 300:
                    continue
                last_launch = time.time()
                res = bc.start_process()
                append_log(f"🧠 [Backend] down and not stopped by the user; relaunch: {res.get('status')} (PID {res.get('pid')}).")
            except Exception as e:
                logger.debug(f"backend watchdog tick failed: {e}")

    threading.Thread(target=_watch, daemon=True, name="BackendWatchdog").start()


def _in_pytest() -> bool:
    return bool("pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"))


def start_all_daemons():
    """Initialize and start all background daemons on UI server launch."""
    if _in_pytest():
        return
    # 0. Multi-Threaded Today Desk Background Service (15s cache refresh)
    try:
        from src.ui.services.today_service import start_today_service
        start_today_service()
        append_log("⚡ [Startup] Multi-Threaded Today Desk Background Service active (15s cache refresh).")
    except Exception as e_today:
        logger.warning(f"Failed to start TodayBackgroundService: {e_today}")

    # 1. Email Alert Ingestor
    try:
        pid = find_running_tracker_pid()
        if pid is not None:
            append_log(f"🟢 [Startup] Detected Email Alert Ingestor already active (PID {pid}).")
        else:
            append_log("🚀 [Startup] Dynamically auto-starting Email Alert Ingestor (main.py --loop)...")
            res = start_orchestrator()
            append_log(f"✅ [Startup] Email Alert Ingestor running (PID {res.get('pid')}).")
    except Exception as e:
        logger.error(f"Failed to auto-start Email Alert Ingestor on startup: {e}")
        append_log(f"⚠️ [Startup] Auto-start Email Alert Ingestor failed: {e}")

    # 2-4. Triage, screener and watch daemons run in the detached backend process (survives UI restarts).
    # PINE_INPROCESS_DAEMONS=1 keeps the old in-UI behaviour.
    if os.environ.get("PINE_INPROCESS_DAEMONS") == "1":
        # 2. Autonomous Alert Triage Daemon
        try:
            from src.tracking.auto_triage_daemon import start_auto_triage_daemon
            start_auto_triage_daemon(poll_interval=8, batch_size=15)
            append_log("🤖 [Startup] Autonomous Alert Triage Daemon active.")
        except Exception as e_triage:
            logger.warning(f"Failed to start AutoTriageDaemon: {e_triage}")

        # 3. Continuous Schwab 1000 & Tastytrade Screener Daemon
        try:
            from src.screener.continuous_screener_daemon import start_continuous_screener_daemon
            start_continuous_screener_daemon()
            append_log("🤖 [Startup] Continuous Schwab & Tastytrade Screener Daemon active.")
        except Exception as e_screener:
            logger.warning(f"Failed to start ContinuousScreenerDaemon: {e_screener}")

        # 4. Watchlist & Trigger Alert Daemon
        try:
            def _bg_watch_alerts():
                from run_watch_alerts import run_watch_loop
                run_watch_loop(poll_interval=60, sync_sheets=False)
            threading.Thread(target=_bg_watch_alerts, daemon=True, name="WatchAlertsDaemon").start()
            append_log("🤖 [Startup] Real-Time Watchlist Trigger Alert Daemon active (60s loop).")
        except Exception as e_watch:
            logger.warning(f"Failed to start WatchAlertsDaemon: {e_watch}")

    else:
        try:
            from src.tracking import backend_control as bc

            if bc.alive() and bc.code_is_newer(bc.read().get("started_at")):
                append_log("♻️ [Startup] Research backend is on old code; restarting it.")
                try:
                    bc.stop_process()
                finally:
                    bc.update(stopped_by_user=False)
            res = bc.start_process()
            append_log(f"🧠 [Startup] Research backend: {res.get('status')} (PID {res.get('pid')}).")
        except Exception as e_backend:
            logger.warning(f"Research backend failed to start: {e_backend}")
        _start_backend_watchdog()

    # 5. Local LLM Server Healthcheck on port 8000
    def _bg_check_llm():
        import urllib.request
        try:
            req = urllib.request.Request("http://127.0.0.1:8000/health")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                if resp.status == 200:
                    append_log("🟢 [Startup] Local LLM Server healthy on port 8000.")
        except Exception:
            append_log("⚠️ [Startup] Local LLM Server not detected on port 8000. Start via scripts\\launchers\\start_llm_server.bat if using local inference.")
    threading.Thread(target=_bg_check_llm, daemon=True, name="LLMHealthCheck").start()

    # 6. Initial Schwab Portfolio Sync in background
    def _bg_portfolio_sync():
        try:
            from src.tracking.schwab_portfolio_manager import sync_schwab_positions
            res = sync_schwab_positions()
            if res.get("success"):
                append_log(f"💼 [Startup] Synced Schwab Portfolio ({res.get('positions_count', 0)} positions, Total: ${res.get('total_liquidation_value', 0):,.2f}).")
        except Exception as e_pfsync:
            logger.debug(f"Initial Schwab portfolio sync skipped/deferred: {e_pfsync}")
    threading.Thread(target=_bg_portfolio_sync, daemon=True, name="StartupPortfolioSync").start()

    # 7. Notifier: child of this server, stops with it
    try:
        start_notifier_process()
        append_log("🔔 [Startup] Notifier started (stops with the server).")
    except Exception as e_notif:
        logger.warning(f"Notifier failed to start: {e_notif}")

    # 8. Big 4 ETF Flow & GEX Scanner (SPY, QQQ, IWM, SMH)
    try:
        start_etf_flow_process()
        append_log("🌊 [Startup] Big 4 ETF Flow & GEX Scanner started in background (logs/etf_flow.log).")
    except Exception as e_etf:
        logger.warning(f"ETF Flow Scanner failed to start: {e_etf}")


_NOTIFIER = None
_ETF_FLOW_PROC = None


def stop_etf_flow_processes():
    """Kill every etf_flow_engine loop process."""
    import psutil
    global _ETF_FLOW_PROC
    _ETF_FLOW_PROC = None
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            cmd = " ".join(proc.cmdline()).lower()
            if "python" in (proc.info.get("name") or "").lower() and "etf_flow_engine" in cmd:
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def start_etf_flow_process():
    """Launch etf_flow_engine as a child background process of this server."""
    global _ETF_FLOW_PROC
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    stop_etf_flow_processes()
    time.sleep(0.5)
    log_path = config.BASE_DIR / "logs" / "etf_flow.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    with open(log_path, "ab") as log:
        _ETF_FLOW_PROC = subprocess.Popen(
            [sys.executable, "-m", "src.data.etf_flow_engine", "--loop", "--interval", "15"],
            cwd=str(config.BASE_DIR),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )


def stop_notifier_processes():
    """Kill every run_notifier.py process (stale ones from older code included)."""
    import psutil
    global _NOTIFIER
    _NOTIFIER = None
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if "python" in (proc.info.get("name") or "").lower() and any("run_notifier.py" in a for a in proc.cmdline()):
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def start_notifier_process():
    """Launch run_notifier.py as a child of this server: replaces any stale copy, exits when this process ends."""
    global _NOTIFIER
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    stop_notifier_processes()
    time.sleep(0.5)
    log_path = config.BASE_DIR / "logs" / "notifier.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with open(log_path, "ab") as log:
        _NOTIFIER = subprocess.Popen(
            [sys.executable, "run_notifier.py", "--parent", str(os.getpid())],
            cwd=str(config.BASE_DIR),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )


def stop_all_daemons():
    """Cleanly stop background ingestor, auto-triage daemon, and continuous screener on shutdown."""
    if _in_pytest():
        return
    try:
        stop_etf_flow_processes()
    except Exception:
        pass
    try:
        stop_notifier_processes()
    except Exception:
        pass
    try:
        stop_tracker_processes(timeout=3.0)
    except Exception:
        pass

    try:
        from src.ui.services.today_service import stop_today_service
        stop_today_service()
    except Exception:
        pass

    try:
        from src.tracking.auto_triage_daemon import _daemon_instance
        if _daemon_instance:
            _daemon_instance.stop()
    except Exception:
        pass

    try:
        from src.screener.continuous_screener_daemon import stop_continuous_screener_daemon
        stop_continuous_screener_daemon()
    except Exception:
        pass
