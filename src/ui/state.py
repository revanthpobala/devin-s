"""
Shared in-memory state, bounded ring buffers, SQLite helpers, and process registries.
Built with strict memory bounding (maxlen=2000) to prevent any memory leakage.
"""

from __future__ import annotations

import collections
import logging
import os
import sqlite3
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from src import config

logger = logging.getLogger("ui_server")

# Paths
WEB_DIR = config.BASE_DIR / "web"
LOGS_DIR = config.BASE_DIR / "data" / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
POSITIONS_FILE = config.BASE_DIR / "data" / "positions.json"

# Concurrency limits
MAX_CONCURRENT_RESEARCH = 2

# Bounded ring-buffer for server logs (prevents RAM leaks over long runtimes)
LOG_BUFFER: collections.deque[str] = collections.deque(maxlen=2000)
_LOG_LOCK = threading.Lock()

# Process & worker thread tracking
ACTIVE_RESEARCH_WORKERS: Dict[str, threading.Thread] = {}
ACTIVE_RESEARCH_SUBPROCS: Dict[str, subprocess.Popen] = {}
TRACKER_PROCESS: Optional[subprocess.Popen] = None

_QUEUE_DISPATCH_LOCK = threading.Lock()

# Scan & research telemetry
_SCHWAB_SCAN_STATE: Dict[str, Any] = {
    "running": False,
    "started_at": None,
    "completed_at": None,
    "error": None,
    "side": None,
}

RESEARCH_STATE: Dict[str, Any] = {
    "active": False,
    "ticker": None,
    "mode": None,
    "started_at": None,
    "log_file": None,
}


def append_log(msg: str):
    """Thread-safe append of a log line into the bounded ring buffer."""
    ts = datetime.now().strftime("%H:%M:%S")
    formatted = f"[{ts}] {msg}"
    with _LOG_LOCK:
        LOG_BUFFER.append(formatted)
    logger.info(msg)


def db_path() -> "Path":
    """Path of the cockpit's shared SQLite database.

    STOCK_DB_PATH overrides it. That override exists so tests never open the live database --
    without it any test touching get_db() writes into data/research_watch.db and leaves debris
    behind, because the default is the real trading data.
    """
    override = os.getenv("STOCK_DB_PATH")
    return Path(override) if override else (config.research_watch_db_path())


_INITIALIZED_DBS: set[str] = set()
_INIT_LOCK = threading.Lock()


def get_db():
    """Context manager for thread-safe SQLite connection with dictionary rows."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    if str(path) not in _INITIALIZED_DBS:
        with _INIT_LOCK:
            if str(path) not in _INITIALIZED_DBS:
                try:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='active_research_jobs' LIMIT 1"
                    ).fetchone()
                    if not has_table:
                        init_db(existing_conn=conn)
                    _INITIALIZED_DBS.add(str(path))
                except Exception:
                    pass
    return conn


def init_db(existing_conn: Optional[sqlite3.Connection] = None):
    """Ensure active_research_jobs and necessary tables exist in SQLite database."""
    def _execute_init(conn):
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS active_research_jobs (
                job_id TEXT PRIMARY KEY,
                ticker TEXT NOT NULL,
                mode TEXT NOT NULL,
                pid INTEGER,
                stage TEXT NOT NULL,
                status TEXT NOT NULL, -- 'QUEUED', 'RUNNING', 'COMPLETED', 'FAILED', 'KILLED'
                started_at TEXT NOT NULL,
                completed_at TEXT,
                log_file TEXT,
                error_message TEXT,
                target_date TEXT,
                stage_detail TEXT,
                tier TEXT DEFAULT 'MID'
            )
        """)
        for col in ("target_date", "stage_detail", "tier"):
            try:
                c.execute(f"ALTER TABLE active_research_jobs ADD COLUMN {col} TEXT")
            except Exception:
                pass
        try:
            c.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_per_ticker
                ON active_research_jobs(ticker)
                WHERE status IN ('RUNNING', 'QUEUED')
            """)
        except Exception:
            pass
        c.execute("""
            CREATE TABLE IF NOT EXISTS copilot_turn_meta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                ticker TEXT,
                provider TEXT,
                model TEXT,
                latency_ms REAL,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                tools TEXT,
                path TEXT,
                created_at TEXT NOT NULL
            );
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS copilot_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.commit()

    if existing_conn is not None:
        _execute_init(existing_conn)
    else:
        # Avoid recursion: create a direct connection if existing_conn not passed
        path = db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        direct_conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10.0)
        direct_conn.row_factory = sqlite3.Row
        try:
            _execute_init(direct_conn)
        finally:
            direct_conn.close()

    try:
        from src.tracking.watch_manager import init_watch_db
        init_watch_db()
    except Exception as e:
        logger.debug(f"Could not run init_watch_db: {e}")
