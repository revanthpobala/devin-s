"""Cross-process 'Finish Up Soon' (wrap-up) signaling for active Deep Research jobs.

When the user clicks '⚡ Finish' in the UI, a tiny flag file is written under data/logs/.
Running debate, Pass 2 tool loops, and the external Contract Writer poll this flag
between steps and wrap up cleanly into the final report + arbitration instead of
starting more tool rounds or rebuttals.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from src import config

_LOGS_DIR = config.BASE_DIR / "data" / "logs"


def _safe(token: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", str(token or "").strip())


def _flag_paths(job_id: str = "", ticker: str = "") -> list[Path]:
    jid = _safe(job_id or os.getenv("RESEARCH_JOB_ID", ""))
    tkr = _safe((ticker or os.getenv("RESEARCH_TICKER", "")).upper())
    out: list[Path] = []
    if jid:
        out.append(_LOGS_DIR / f"{jid}.wrap_up")
    if tkr:
        out.append(_LOGS_DIR / f"wrap_up_{tkr}.flag")
    return out


def request_wrap_up(job_id: str, ticker: str = "") -> list[str]:
    _LOGS_DIR.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for p in _flag_paths(job_id, ticker):
        try:
            p.write_text("1", encoding="utf-8")
            written.append(str(p))
        except OSError:
            pass
    return written


def is_wrap_up_requested(job_id: str = "", ticker: str = "") -> bool:
    for p in _flag_paths(job_id, ticker):
        try:
            if p.exists():
                return True
        except OSError:
            pass
    return False


def clear_wrap_up(job_id: str = "", ticker: str = "") -> None:
    for p in _flag_paths(job_id, ticker):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
