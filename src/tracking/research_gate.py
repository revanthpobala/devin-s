"""
src/tracking/research_gate.py

Cross-process bandwidth priority gate for Deep Research & Local Research.
Coordinates network priority between resource-intensive research jobs and routine background surveillance:
  - When Deep Research or Local Research is active, routine background surveillance
    (run_notifier.py, watchlist polling, QuoteRouter) automatically throttles or serves
    cached/stale quotes (60s-120s TTL) so 100% of the network session budget is dedicated
    to research web queries, news APIs, and options chain ingestion.
  - Automatically expires busy locks (default 600s / 10m) so interrupted processes
    never permanently suppress routine surveillance.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
GATE_FILE = DATA_DIR / "research_gate.json"

_local_lock = threading.Lock()
_local_active: bool = False
_local_active_until: float = 0.0
_local_reason: str = ""


def set_research_active(
    active: bool,
    duration_seconds: float = 600.0,
    reason: str = "Deep Research in progress",
) -> None:
    """Mark deep/local research as active (or idle) across all processes."""
    global _local_active, _local_active_until, _local_reason
    now = time.time()
    until = (now + duration_seconds) if active else 0.0

    with _local_lock:
        _local_active = active
        _local_active_until = until
        _local_reason = reason if active else ""

    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "is_active": active,
            "active_until": until,
            "updated_at": now,
            "reason": reason if active else "",
            "pid": os.getpid(),
        }
        tmp_file = GATE_FILE.with_suffix(".tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        tmp_file.replace(GATE_FILE)
        if active:
            logger.info("Research gate ENGAGED: %s (duration=%.0fs)", reason, duration_seconds)
        else:
            logger.info("Research gate RELEASED.")
    except Exception as e:
        logger.debug("Failed to persist research gate state: %s", e)


def is_research_active() -> bool:
    """Return True if deep research or local research is currently active."""
    global _local_active, _local_active_until
    now = time.time()

    # Check local process memory first
    with _local_lock:
        if _local_active and now < _local_active_until:
            return True
        elif _local_active and now >= _local_active_until:
            _local_active = False

    # Check cross-process state file
    if not GATE_FILE.exists():
        return False

    try:
        with open(GATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("is_active") and now < float(data.get("active_until", 0.0)):
            return True
    except Exception as e:
        # Corrupt/unreadable gate file: stay fail-open but make it visible instead of
        # silently reporting "inactive" and disabling cross-process throttling.
        logger.warning("Research gate file unreadable (%s): %s", GATE_FILE, e)

    return False


def get_research_gate_status() -> Dict[str, Any]:
    """Return comprehensive status of the research gate for diagnostics."""
    now = time.time()
    is_active = False
    remaining = 0.0
    reason = ""

    with _local_lock:
        if _local_active and now < _local_active_until:
            is_active = True
            remaining = round(_local_active_until - now, 1)
            reason = _local_reason

    if not is_active and GATE_FILE.exists():
        try:
            with open(GATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            until = float(data.get("active_until", 0.0))
            if data.get("is_active") and now < until:
                is_active = True
                remaining = round(until - now, 1)
                reason = data.get("reason", "")
        except Exception:
            pass

    return {
        "is_research_active": is_active,
        "remaining_seconds": max(0.0, remaining),
        "reason": reason,
        "recommendation": "Surveillance throttled: 100% bandwidth given to research" if is_active else "Normal bandwidth",
    }

