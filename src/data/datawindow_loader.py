"""
src/data/datawindow_loader.py

Robust, unified Data Window discovery and loading across all directories:
- data/triage/<date>/_DEEP_RESEARCH/<ticker>/
- data/triage/<date>/force/<ticker>/
- data/triage/<date>/<ticker>/
- data/raw/<date>/<ticker>/
- data/artifacts/<date>/<ticker>/

Supports both JSON (*_datawindow.json) and CSV (*_datawindow.csv / *_data_window.csv) formats.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import config

logger = logging.getLogger(__name__)


from datetime import datetime
import time

FIXTURE_DATES = {"2029-01-01", "2099-12-31"}
TEST_TICKERS = {"ACME", "SHORTY", "TEST", "FOO", "BAR", "SAMPLE"}

_DATE_DIRS_CACHE: Dict[Tuple[str, str, bool], Tuple[float, List[Path]]] = {}
_DATE_DIRS_TTL = 60.0
_DW_CACHE: Dict[Tuple[str, str, str], Tuple[float, Optional[Path], float, Optional[Dict[str, Any]]]] = {}
_DW_CACHE_TTL = 60.0


def _recent_date_dirs(root_name: str, today_str: str, include_fixtures: bool) -> List[Path]:
    root_dir = config.BASE_DIR / "data" / root_name
    key = (str(root_dir), today_str, include_fixtures)
    now = time.time()
    hit = _DATE_DIRS_CACHE.get(key)
    if hit and (now - hit[0]) < _DATE_DIRS_TTL:
        return hit[1]
    if not root_dir.exists():
        return []
    try:
        dirs = [
            Path(e.path) for e in os.scandir(root_dir)
            if e.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", e.name)
        ]
        if not include_fixtures:
            dirs = [d for d in dirs if d.name not in FIXTURE_DATES and d.name <= today_str]
        dirs.sort(key=lambda d: d.name, reverse=True)
    except Exception as e:
        logger.debug(f"Error scanning {root_dir}: {e}")
        dirs = []
    _DATE_DIRS_CACHE[key] = (now, dirs)
    return dirs


def _iter_datawindow_paths(ticker: str, target_date: Optional[str] = None):
    """Yield candidate Data Window paths lazily, newest/most specific first.

    Avoids recursive ** globs across hundreds of sibling ticker folders unless direct paths miss.
    """
    ticker_u = ticker.upper()
    seen: set = set()
    today_str = datetime.now().strftime("%Y-%m-%d")

    def _emit(p: Path):
        k = str(p)
        if k not in seen:
            seen.add(k)
            return p
        return None

    # 1. Exact known paths for target_date first (O(1) stat checks, zero tree walks)
    if target_date and re.match(r"^\d{4}-\d{2}-\d{2}$", target_date.strip()):
        d_str = target_date.strip()
        specific_dirs = (
            config.BASE_DIR / "data" / "triage" / d_str / "_DEEP_RESEARCH" / ticker_u,
            config.BASE_DIR / "data" / "triage" / d_str / "force" / ticker_u,
            config.BASE_DIR / "data" / "triage" / d_str / ticker_u,
            config.BASE_DIR / "data" / "raw" / d_str / ticker_u,
            config.BASE_DIR / "data" / "artifacts" / d_str / ticker_u,
            config.BASE_DIR / "data" / "raw" / d_str,
        )
        for s_dir in specific_dirs:
            for fn in (f"{ticker_u}_datawindow.json", f"{ticker_u}_datawindow.csv", f"{ticker_u}_data_window.csv"):
                p = _emit(s_dir / fn)
                if p is not None:
                    yield p

    # 2. Exact known paths across recent historical date folders (newest first, memoized dir list)
    inc_fix = ticker_u in TEST_TICKERS
    for root_name in ("triage", "raw", "artifacts"):
        for d in _recent_date_dirs(root_name, today_str, inc_fix):
            if target_date and d.name == target_date.strip():
                continue
            for sub in (d / "_DEEP_RESEARCH" / ticker_u, d / "force" / ticker_u, d / ticker_u, d):
                for fn in (f"{ticker_u}_datawindow.json", f"{ticker_u}_datawindow.csv"):
                    p = _emit(sub / fn)
                    if p is not None:
                        yield p


def find_datawindow_paths(ticker: str, target_date: Optional[str] = None) -> List[Path]:
    """Find all candidate Data Window paths for a ticker, prioritized from newest/most specific to oldest."""
    return list(_iter_datawindow_paths(ticker, target_date))


def load_datawindow(ticker: str, target_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Find and load the authoritative Data Window dictionary for a ticker.
    Searches JSON and CSV across triage (_DEEP_RESEARCH, force), raw, and artifacts.
    Enriches with computed live/market R:R if stop and target are present.
    """
    ticker_u = ticker.upper()
    cache_key = (str(config.BASE_DIR), ticker_u, str(target_date or ""))
    now = time.time()
    cached = _DW_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _DW_CACHE_TTL:
        _, c_path, c_mtime, c_dict = cached
        if c_path is None:
            return None
        try:
            if c_path.exists() and c_path.stat().st_mtime == c_mtime:
                return dict(c_dict) if c_dict is not None else None
        except OSError:
            pass

    dw_dict = None
    found_path: Optional[Path] = None
    found_mtime: float = 0.0

    for p in _iter_datawindow_paths(ticker_u, target_date):
        if not p.exists():
            continue
        suffix = p.suffix.lower()
        if suffix == ".json":
            try:
                raw_json = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw_json, dict) and len(raw_json) > 0:
                    dw_dict = raw_json
                    found_path = p
                    found_mtime = p.stat().st_mtime
                    break
            except Exception as e:
                logger.debug(f"Failed parsing Data Window JSON {p}: {e}")
        elif suffix == ".csv":
            try:
                from src.data.csv_adapter import csv_to_datawindow
                snapshot, _, _, _ = csv_to_datawindow(str(p), ticker=ticker)
                if isinstance(snapshot, dict) and len(snapshot) > 0:
                    dw_dict = snapshot
                    found_path = p
                    found_mtime = p.stat().st_mtime
                    break
            except Exception as e:
                logger.debug(f"Failed parsing Data Window CSV {p}: {e}")

    if not dw_dict:
        _DW_CACHE[cache_key] = (now, None, 0.0, None)
        return None

    # Normalization & field derivation
    dw_dict["ticker"] = ticker.upper()

    # Mathematical R:R derivation if missing
    if dw_dict.get("long_rr_at_market") is None and dw_dict.get("Long RR At Market") is None:
        try:
            px_val = None
            for k in ["close", "Close", "price", "last", "bar_close"]:
                if k in dw_dict and dw_dict[k] is not None:
                    px_val = float(dw_dict[k])
                    break
            stop_val = None
            for k in ["Long Stop Loss", "long_stop_loss", "tactical_stop", "stop"]:
                if k in dw_dict and dw_dict[k] is not None:
                    stop_val = float(dw_dict[k])
                    break
            target_val = None
            for k in ["Long Target", "long_target", "target_1", "target"]:
                if k in dw_dict and dw_dict[k] is not None:
                    target_val = float(dw_dict[k])
                    break

            if px_val is not None and stop_val is not None and target_val is not None:
                if px_val > stop_val and target_val > px_val:
                    calc_rr = round((target_val - px_val) / (px_val - stop_val), 2)
                    dw_dict["long_rr_at_market"] = calc_rr
                    dw_dict["Long RR At Market"] = calc_rr
        except Exception:
            pass

    # Extract dw_bar_date and spot_age
    dw_bar_date = None
    for k in ["time", "date", "Date", "Time", "bar_date"]:
        if k in dw_dict and dw_dict[k]:
            raw_d = str(dw_dict[k]).strip()
            if len(raw_d) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", raw_d):
                dw_bar_date = raw_d[:10]
                break
    if not dw_bar_date and target_date:
        dw_bar_date = target_date[:10]
    dw_dict["dw_bar_date"] = dw_bar_date

    spot_age = 0
    ref_d_str = target_date or datetime.now().strftime("%Y-%m-%d")
    if dw_bar_date and re.match(r"^\d{4}-\d{2}-\d{2}$", dw_bar_date) and re.match(r"^\d{4}-\d{2}-\d{2}$", ref_d_str[:10]):
        try:
            d_bar = datetime.strptime(dw_bar_date, "%Y-%m-%d")
            d_ref = datetime.strptime(ref_d_str[:10], "%Y-%m-%d")
            spot_age = max(0, (d_ref - d_bar).days)
        except Exception:
            spot_age = 0
    dw_dict["spot_age"] = spot_age
    _DW_CACHE[cache_key] = (now, found_path, found_mtime, dict(dw_dict))

    return dw_dict

