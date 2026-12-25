import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from src import config

# Setup logging
os.makedirs(config.LOGS_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (Orchestrator) %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(config.LOGS_DIR / "orchestrator.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("orchestrator")

unsloth_process = None


def _get_python_exe() -> str:
    """Return absolute path to virtualenv python executable (macOS + Windows)."""
    base = config.BASE_DIR / ".venv"
    win_py = base / "Scripts" / "python.exe"
    nix_py = base / "bin" / "python"
    if win_py.exists():
        return str(win_py)
    elif nix_py.exists():
        return str(nix_py)
    return sys.executable


def _get_llama_server_exe() -> str:
    """Return absolute path to llama-server binary (macOS + Windows)."""
    base = config.BASE_DIR / "llama-cpp-server"
    win_exe = base / "llama-server.exe"
    nix_exe = base / "llama-server"
    if win_exe.exists():
        return str(win_exe)
    elif nix_exe.exists():
        return str(nix_exe)
    return "llama-server"


def is_market_hours() -> bool:
    """Check if current Mountain Time is within configured market hours (Monday-Friday)."""
    now_mt = datetime.now(ZoneInfo("America/Denver"))
    if now_mt.weekday() >= 5:  # Saturday or Sunday
        return False
    start_time = now_mt.replace(
        hour=getattr(config, "MARKET_OPEN_HOUR", 7),
        minute=getattr(config, "MARKET_OPEN_MINUTE", 15),
        second=0,
        microsecond=0,
    )
    end_time = now_mt.replace(
        hour=getattr(config, "MARKET_CLOSE_HOUR", 20),
        minute=getattr(config, "MARKET_CLOSE_MINUTE", 0),
        second=0,
        microsecond=0,
    )
    return start_time <= now_mt <= end_time


def _ping_llm_health(timeout: float = 5.0) -> bool:
    """Return True if the local llama-server /health endpoint responds in time."""
    try:
        import requests

        r = requests.get("http://127.0.0.1:8000/health", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def _restart_llm_server():
    """Terminate + relaunch the llama_cpp server. Returns the new process or None."""
    global unsloth_process
    if unsloth_process is not None and unsloth_process.poll() is None:
        logger.warning("Watchdog: terminating wedged LLM server...")
        unsloth_process.terminate()
        try:
            unsloth_process.wait(timeout=15)
        except Exception:
            unsloth_process.kill()
    gguf_path = os.path.join(config.BASE_DIR, "models", "Qwen3.5-9B-Q8_0.gguf")
    llama_server_exe = _get_llama_server_exe()
    unsloth_process = subprocess.Popen(
        [
            llama_server_exe,
            "-m",
            gguf_path,
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "-c",
            "32768",
            "-fa",
            "on",
            "-ctk",
            "q8_0",
            "-ctv",
            "q8_0",
            "-ngl",
            "999",
            "-a",
            "gpt-4",
            "--parallel",
            "4",
            "--reasoning",
            "off",
        ],
        cwd=config.BASE_DIR,
    )
    logger.info(
        f"Watchdog: LLM server restarted (PID {unsloth_process.pid}). Waiting 15s for init..."
    )
    time.sleep(15)


def main():
    global unsloth_process
    logger.info("Starting Market Hours Orchestrator...")
    logger.info("Control window: Monday-Friday, 7:15 AM - 8:00 PM Mountain Time.")
    logger.info("LLM: llama_cpp.server on port 8000.")

    python_exe = _get_python_exe()
    tracker_process = None
    etf_flow_process = None
    external_llm_running = False
    eod_screener_date = None
    eod_screener_process = None
    morning_briefing_date = None
    leader_dip_date = None

    try:
        while True:
            active = is_market_hours()

            if active:
                import socket

                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    port_in_use = s.connect_ex(("127.0.0.1", 8000)) == 0

                if port_in_use:
                    if not external_llm_running and unsloth_process is None:
                        logger.info(
                            "LLM server is already running independently on port 8000. Using existing process."
                        )
                        external_llm_running = True
                else:
                    external_llm_running = False

                # Start LLM Server if not running and not external
                if not external_llm_running and (
                    unsloth_process is None or unsloth_process.poll() is not None
                ):
                    if unsloth_process is not None:
                        logger.warning("LLM server exited unexpectedly — restarting...")
                    else:
                        logger.info("Market is open. Starting llama_cpp API Server...")

                    gguf_path = os.path.join(config.BASE_DIR, "models", "Qwen3.5-9B-Q8_0.gguf")
                    llama_server_exe = _get_llama_server_exe()
                    # --reasoning off: Qwen3.5 via llama-server cannot emit BOTH clean JSON
                    # content AND a thinking trace. With thinking OFF we can also enforce a
                    # strict GBNF json_schema on local calls -> near-zero parse failures.
                    # -c 32768 / --parallel 4 -> 8192 tokens/slot (32768/4). The triage prompt
                    # is ~6218 tokens; the old -c 24000/--parallel 4 (6000/slot) was BELOW that,
                    # so llama-server returned HTTP 400 and tickers fell back to deterministic
                    # with no LLM screen. 8192/slot gives headroom. (Safe no-VRAM-change alt:
                    # --parallel 3 -> 8000/slot.) LLM_LOCAL_CONCURRENCY=4 is kept in sync with
                    # --parallel 4. The deterministic filter (not the LLM) owns the verdict.
                    unsloth_process = subprocess.Popen(
                        [
                            llama_server_exe,
                            "-m",
                            gguf_path,
                            "--host",
                            "127.0.0.1",
                            "--port",
                            "8000",
                            "-c",
                            "32768",
                            "-fa",
                            "on",
                            "-ctk",
                            "q8_0",
                            "-ctv",
                            "q8_0",
                            "-ngl",
                            "999",
                            "-a",
                            "gpt-4",
                            "--parallel",
                            "4",
                            "--reasoning",
                            "off",
                        ],
                        cwd=config.BASE_DIR,
                    )
                    logger.info(
                        f"LLM server started (PID {unsloth_process.pid}). Waiting 15s for initialization..."
                    )
                    time.sleep(15)

                # Watchdog: a wedged (but not crashed) llama-server returns no health
                # or hangs; restart it so triage doesn't silently fail for the rest of
                # the run. Runs every iteration while we OWN the server (not external).
                if (
                    not external_llm_running
                    and unsloth_process is not None
                    and unsloth_process.poll() is None
                ):
                    if not _ping_llm_health(timeout=5.0):
                        logger.warning("Watchdog: LLM /health unresponsive — server may be wedged.")
                        _restart_llm_server()

                # Start Email Alert Ingestor Loop if not already running
                if tracker_process is None or tracker_process.poll() is not None:
                    if tracker_process is not None:
                        logger.warning("Email Alert Ingestor exited unexpectedly — restarting...")
                    else:
                        logger.info("Market is open. Starting Email Alert Ingestor Loop...")

                    tracker_process = subprocess.Popen(
                        [python_exe, "main.py", "--loop"],
                        cwd=os.path.dirname(os.path.abspath(__file__)),
                    )
                    logger.info(f"Email Alert Ingestor started (PID {tracker_process.pid}).")

                # Start Dedicated Big 4 ETF Flow & GEX Scanner Loop if not already running
                if etf_flow_process is None or etf_flow_process.poll() is not None:
                    if etf_flow_process is not None:
                        logger.warning("ETF Flow Scanner exited unexpectedly — restarting...")
                    else:
                        logger.info("Market is open. Starting Big 4 ETF Flow Scanner (60s loop)...")

                    etf_flow_process = subprocess.Popen(
                        [python_exe, "-m", "src.data.etf_flow_engine", "--loop", "--interval", "60"],
                        cwd=config.BASE_DIR,
                    )
                    logger.info(f"ETF Flow Scanner started (PID {etf_flow_process.pid}).")

            else:
                # Outside control window (after 8:00 PM MT or weekends) — shut down services to free GPU/CPU
                if etf_flow_process is not None and etf_flow_process.poll() is None:
                    if eod_screener_process is None or eod_screener_process.poll() is not None:
                        logger.info("Control window closed. Shutting down ETF Flow Scanner...")
                        etf_flow_process.terminate()
                        etf_flow_process.wait()
                        etf_flow_process = None
                        logger.info("ETF Flow Scanner stopped.")

                if tracker_process is not None and tracker_process.poll() is None:
                    if eod_screener_process is None or eod_screener_process.poll() is not None:
                        logger.info("Control window closed (8:00 PM MT). Shutting down Email Alert Ingestor...")
                        tracker_process.terminate()
                        tracker_process.wait()
                        tracker_process = None
                        logger.info("Ingestor stopped.")

                if unsloth_process is not None and unsloth_process.poll() is None:
                    if eod_screener_process is None or eod_screener_process.poll() is not None:
                        logger.info("Shutting down LLM Server to free resources...")
                        unsloth_process.terminate()
                        unsloth_process.wait()
                        unsloth_process = None
                        logger.info("LLM server stopped.")

                # Log status occasionally
                now_mt = datetime.now(ZoneInfo("America/Denver"))
                if now_mt.minute % 15 == 0 and now_mt.second < 30:
                    logger.info("Outside market hours. Orchestrator idling...")

            # 7:45 AM MT Morning Executive Briefing Trigger (fires once per weekday morning)
            now_mt = datetime.now(ZoneInfo("America/Denver"))
            if now_mt.weekday() < 5 and ((now_mt.hour == 7 and now_mt.minute >= 45) or (7 < now_mt.hour < 15)):
                today_str = now_mt.strftime("%Y-%m-%d")
                if morning_briefing_date != today_str:
                    logger.info(f"🌅 7:45 AM MT: Triggering Morning Executive Briefing for {today_str}...")
                    try:
                        import threading
                        from src.logic.morning_briefing import generate_morning_briefing
                        morning_briefing_date = today_str
                        t = threading.Thread(
                            target=generate_morning_briefing,
                            kwargs={"target_date": today_str, "force_live_quotes": True},
                            daemon=True,
                        )
                        t.start()
                        logger.info("Morning executive briefing thread dispatched.")
                    except Exception as e_brief:
                        logger.error(f"Failed to launch morning briefing: {e_brief}")

            # 12:30 ET PAPER-only LEADER_DIP scan (once per trading day, no real orders, no LLM)
            from src.utils.market_calendar import ET as _ET, is_trading_day as _is_trading_day
            now_et = datetime.now(_ET)
            if _is_trading_day(now_et.date()) and now_et.hour == 12 and 30 <= now_et.minute < 35:
                today_et = now_et.strftime("%Y-%m-%d")
                if leader_dip_date != today_et:
                    leader_dip_date = today_et
                    try:
                        subprocess.Popen(
                            [python_exe, "-m", "src.tracking.leader_dip", "--scan"],
                            cwd=config.BASE_DIR,
                        )
                        logger.info(f"PAPER LEADER_DIP scan launched for {today_et} (12:30 ET).")
                    except Exception as e_ld:
                        logger.error(f"Failed to launch LEADER_DIP scan: {e_ld}")

            # EOD autonomous dispatch — outside market-hours gate; fires once per calendar weekday
            now_mt = datetime.now(ZoneInfo("America/Denver"))
            if now_mt.weekday() < 5 and ((now_mt.hour > 14) or (now_mt.hour == 14 and now_mt.minute >= 30)):
                today_str = now_mt.strftime("%Y-%m-%d")
                if eod_screener_date != today_str:
                    try:
                        from src.tracking.position_state import flatten_eod_intraday_positions
                        closed_intraday = flatten_eod_intraday_positions(force=True)
                        if closed_intraday:
                            logger.info(f"RTH EOD Auto-Flattened {len(closed_intraday)} intraday position(s).")
                    except Exception as e:
                        logger.warning(f"Error during RTH intraday position flattening: {e}")

                    logger.info(f"RTH Closed: Launching Nightly Intraday Stats & Autonomous Screener for {today_str}...")
                    try:
                        stats_script = config.BASE_DIR / "scripts" / "run_nightly_intraday_stats.py"
                        if stats_script.exists():
                            subprocess.Popen(
                                [python_exe, str(stats_script)],
                                cwd=config.BASE_DIR,
                            )
                            logger.info("Nightly intraday stats job launched.")
                    except Exception as e_stats:
                        logger.error(f"Failed to launch nightly intraday stats: {e_stats}")

                    try:
                        eod_screener_date = today_str
                        screener_script = config.BASE_DIR / "src" / "screener" / "schwab_pre_move_scan.py"
                        if screener_script.exists():
                            eod_screener_process = subprocess.Popen(
                                [python_exe, str(screener_script), "--autonomous", "--auto-max", "3"],
                                cwd=config.BASE_DIR,
                            )
                            logger.info(f"EOD screener launched (PID {eod_screener_process.pid}).")
                    except Exception as e_scan:
                        logger.error(f"Failed to launch EOD Schwab screener: {e_scan}")

            time.sleep(30)

    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received. Shutting down all active services...")
        if tracker_process is not None and tracker_process.poll() is None:
            tracker_process.terminate()
            tracker_process.wait()
            logger.info("Email Alert Ingestor terminated.")

        if etf_flow_process is not None and etf_flow_process.poll() is None:
            etf_flow_process.terminate()
            etf_flow_process.wait()
            logger.info("ETF Flow Scanner terminated.")

        if unsloth_process is not None and unsloth_process.poll() is None:
            unsloth_process.terminate()
            unsloth_process.wait()
            logger.info("LLM server terminated.")

        logger.info("All child processes terminated. Exiting orchestrator.")
        sys.exit(0)


if __name__ == "__main__":
    main()
