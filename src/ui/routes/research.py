"""
Research dossier viewing, report listing, chart streaming, live quotes, options flow, and asynchronous research queue execution.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import sqlite3

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from src import config
from src.data.datawindow_loader import load_datawindow, find_datawindow_paths
from src.ui.services.research_queue import (
    CHAT_RESERVE,
    LLM_SLOTS,
    MAX_CONCURRENT_CLOUD,
    MAX_CONCURRENT_DEEP,
    MAX_CONCURRENT_FULL,
    MAX_CONCURRENT_MID,
    MAX_CONCURRENT_LOCAL,
    chat_reserve_count,
    dispatch_next_queued_job,
    find_live_research_pid,
    is_research_process_alive,
    get_active_cloud_research_count,
    get_active_deep_research_count,
    get_active_full_research_count,
    get_active_mid_research_count,
    get_active_local_research_count,
    get_active_research_count,
    run_research_worker,
)
from src.ui.state import (
    ACTIVE_RESEARCH_SUBPROCS,
    ACTIVE_RESEARCH_WORKERS,
    LOGS_DIR,
    MAX_CONCURRENT_RESEARCH,
    append_log,
    get_db,
    init_db,
)

logger = logging.getLogger("ui_server")

router = APIRouter(tags=["research"])

_REPORT_BUNDLE_CACHE: Dict[str, tuple[float, dict]] = {}


def _chart_date(path) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(path)) if path else None
    return m.group(1) if m else "latest"
_REPORT_CACHE_TTL = 300  # 5 minutes TTL

TICKER_REGEX = re.compile(r"^[A-Z0-9]{1,6}(?:[./-][A-Z0-9]{1,2})?$")


def validate_ticker(ticker: str) -> str:
    ticker_u = (ticker or "").strip().upper()
    if not TICKER_REGEX.match(ticker_u):
        raise HTTPException(status_code=400, detail=f"Invalid ticker symbol: {ticker!r}")
    return ticker_u


_EXTRACT_CARD_CACHE: dict[tuple[str, str, float], Dict[str, Any]] = {}


def extract_report_card(date: str, ticker: str) -> Dict[str, Any]:
    """Extract structured levels and PM verdict metadata for a research report."""
    ticker_u = ticker.upper()
    rep_dir = config.BASE_DIR / "reports" / date

    # Fast mtime check on report file to avoid hundreds of disk and SQLite queries
    main_rep = rep_dir / f"{ticker_u}_summary.md"
    arb_rep = rep_dir / f"{ticker_u}_arbitration.md"
    mtime = 0.0
    for cand_f in (arb_rep, main_rep):
        if cand_f.exists():
            try:
                mtime = cand_f.stat().st_mtime
                break
            except OSError:
                pass

    cache_key = (date, ticker_u, mtime)
    if mtime > 0.0 and cache_key in _EXTRACT_CARD_CACHE:
        return dict(_EXTRACT_CARD_CACHE[cache_key])

    # 1. Search for watch_levels.json across all known locations (raw, triage, reports)
    levels_candidates = [
        config.BASE_DIR / "data" / "raw" / date / ticker_u / f"{ticker_u}_watch_levels.json",
        config.BASE_DIR / "data" / "triage" / date / "force" / ticker_u / f"{ticker_u}_watch_levels.json",
        config.BASE_DIR / "data" / "triage" / date / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_watch_levels.json",
        rep_dir / f"{ticker_u}_watch_levels.json",
    ]

    levels_data = {}
    for cand in levels_candidates:
        if cand.exists():
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    levels_data = json.load(f)
                    if levels_data:
                        break
            except Exception:
                pass

    # 2. Check SQLite watch_targets database as fallback or complement
    db_target = None
    try:
        with get_db() as conn:
            row = conn.cursor().execute(
                "SELECT * FROM watch_targets WHERE ticker = ? AND (date = ? OR date LIKE ?) ORDER BY date DESC LIMIT 1",
                (ticker_u, date, f"{date}%")
            ).fetchone()
            if not row:
                row = conn.cursor().execute(
                    "SELECT * FROM watch_targets WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                    (ticker_u,)
                ).fetchone()
            if row:
                db_target = dict(row)
    except Exception:
        pass

    # 3. Fallback scan markdown files for embedded json:watch_levels if still missing
    if not levels_data:
        for md_cand in [rep_dir / f"{ticker_u}_arbitration.md", rep_dir / f"{ticker_u}_summary.md"]:
            if md_cand.exists():
                try:
                    txt = md_cand.read_text(encoding="utf-8")
                    m = re.search(r'```(?:json)?(?::watch_levels|\s+watch_levels)?\s*(\{[\s\S]*?"shares_plan"[\s\S]*?\})\s*```', txt)
                    if m:
                        levels_data = json.loads(m.group(1))
                        break
                except Exception:
                    pass

    # 4. Extract structured fields robustly from nested plans or DB row
    shares_plan = levels_data.get("shares_plan") or {}
    options_plan = levels_data.get("options_plan") or {}
    invalidation = levels_data.get("invalidation") or {}

    # Entry zone [low, high]
    ez_low = shares_plan.get("entry_zone_low")
    ez_high = shares_plan.get("entry_zone_high")
    if ez_low is None and db_target:
        ez_low = db_target.get("entry_zone_low")
    if ez_high is None and db_target:
        ez_high = db_target.get("entry_zone_high")

    if ez_low is not None and ez_high is not None:
        try:
            entry_zone = [float(ez_low), float(ez_high)]
        except (ValueError, TypeError):
            entry_zone = []
    elif levels_data.get("entry_zone"):
        entry_zone = levels_data["entry_zone"]
    else:
        entry_zone = []

    # Tactical stop
    stop = (
        shares_plan.get("tactical_stop")
        or levels_data.get("tactical_stop")
        or (db_target.get("tactical_stop") if db_target else None)
        or invalidation.get("price_level")
    )
    if stop is not None:
        try:
            stop = float(stop)
        except (ValueError, TypeError):
            stop = None

    # Targets
    t1 = shares_plan.get("target_1") or levels_data.get("target_1") or (db_target.get("target_1") if db_target else None)
    if t1 is not None:
        try:
            t1 = float(t1)
        except (ValueError, TypeError):
            t1 = None

    t2 = shares_plan.get("target_2") or levels_data.get("target_2") or (db_target.get("target_2") if db_target else None)
    if t2 is not None:
        try:
            t2 = float(t2)
        except (ValueError, TypeError):
            t2 = None

    # Options summary
    options_summary = (
        options_plan.get("summary")
        or levels_data.get("options_summary")
        or (db_target.get("options_summary") if db_target else "")
        or ""
    )
    if not options_summary:
        # Contract reports carry the three-tier menu; promote the best defined-risk tier.
        try:
            from src.logic.options_menu import promote_primary_option

            _om = levels_data.get("options_menu") or {}
            if not _om and db_target and db_target.get("raw_json"):
                _om = (json.loads(db_target["raw_json"]) or {}).get("options_menu") or {}
            options_summary = (promote_primary_option(_om, side=str(levels_data.get("side") or "LONG"))
                               .get("summary") or "")
        except Exception:
            options_summary = ""
    if not options_summary and options_plan.get("structure"):
        options_summary = f"{options_plan.get('structure')} (Exp: {options_plan.get('expiration', 'N/A')})"

    # Verdict & conviction
    verdict = levels_data.get("verdict") or (db_target.get("verdict") if db_target else None)
    if not verdict or verdict == "ANALYZED":
        arb_file = rep_dir / f"{ticker_u}_arbitration.md"
        if arb_file.exists():
            try:
                txt = arb_file.read_text(encoding="utf-8")
                if "ENTER (Options Credit)" in txt:
                    verdict = "ENTER (Credit Spread)"
                elif "ENTER (Long Call)" in txt:
                    verdict = "ENTER (Call Debit)"
                elif "ENTER" in txt:
                    verdict = "ENTER"
                elif "WATCH" in txt:
                    verdict = "WATCH"
                elif "AVOID" in txt:
                    verdict = "AVOID"
            except Exception:
                pass
    if not verdict:
        verdict = "ANALYZED"

    conviction = levels_data.get("conviction") or (db_target.get("conviction") if db_target else None) or 5

    # Researched timestamp (mtime of report file)
    researched_at = None
    for cand_f in [rep_dir / f"{ticker_u}_summary.md", rep_dir / f"{ticker_u}_arbitration.md", rep_dir / f"{ticker_u}_independent.md"]:
        if cand_f.exists():
            try:
                researched_at = datetime.fromtimestamp(cand_f.stat().st_mtime).isoformat()
                break
            except Exception:
                pass

    from src.logic.trade_state import trade_state

    dbt = db_target or {}
    state = trade_state(
        dbt.get("last_price"), *(entry_zone[:2] if len(entry_zone) >= 2 else (None, None)), stop, t1,
        dbt.get("atr_at_signal"), side=levels_data.get("side") or dbt.get("side") or "LONG",
        gate_rejected=bool(levels_data.get("level_gate_rejected")), reasons=levels_data.get("gate_reasons"),
        fade=dbt.get("fade"),
    )

    res_card = {
        "ticker": ticker_u,
        "date": date,
        "verdict": verdict,
        "conviction": conviction,
        "trade_state": state,
        "options_summary": options_summary,
        "entry_zone": entry_zone,
        "tactical_stop": stop,
        "target_1": t1,
        "target_2": t2,
        "researched_at": researched_at,
        "has_summary": (rep_dir / f"{ticker_u}_summary.md").exists(),
        "has_arbitration": (rep_dir / f"{ticker_u}_arbitration.md").exists(),
        "has_independent": (rep_dir / f"{ticker_u}_independent.md").exists(),
    }
    if mtime > 0.0:
        _EXTRACT_CARD_CACHE[cache_key] = dict(res_card)
    return res_card


def find_chart_path(date: str, ticker: str, chart_type: str) -> Optional[Path]:
    """Find chart image across raw and triage directories with automatic fallback to most recent date."""
    ticker_u = ticker.upper()
    fname = f"{ticker_u}_chart_zoom.png" if chart_type == "zoom" else f"{ticker_u}_chart_plain.png"
    fallback_fname = f"{ticker_u}_chart.png"

    # 1. Check specified date first
    if date:
        candidates = [
            config.BASE_DIR / "data" / "triage" / date / "force" / ticker_u / fname,
            config.BASE_DIR / "data" / "triage" / date / "_DEEP_RESEARCH" / ticker_u / fname,
            config.BASE_DIR / "data" / "raw" / date / ticker_u / fname,
            config.BASE_DIR / "data" / "triage" / date / "force" / ticker_u / fallback_fname,
            config.BASE_DIR / "data" / "triage" / date / "_DEEP_RESEARCH" / ticker_u / fallback_fname,
            config.BASE_DIR / "data" / "raw" / date / ticker_u / fallback_fname,
        ]
        for p in candidates:
            if p.exists():
                return p

    # 2. Search across all recent dates for this ticker (newest first)
    raw_root = config.BASE_DIR / "data" / "raw"
    if raw_root.exists():
        matches = sorted(list(raw_root.glob(f"202*/{ticker_u}/{fname}")), reverse=True)
        if matches:
            return matches[0]
        fallback_matches = sorted(list(raw_root.glob(f"202*/{ticker_u}/{fallback_fname}")), reverse=True)
        if fallback_matches:
            return fallback_matches[0]

    return None


@router.get("/api/research/queue")
def get_research_queue(date: Optional[str] = None):
    """
    Returns candidate tickers that need scraping or are ready for deep research:
    - Scraped candidates (charts & datawindow present, no deep research report yet).
    - Screener survivors from today's survivors.json.
    - Desk priority mega-caps ready to launch.
    """
    try:
        now_date = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")

        target_date = date.strip() if (date and date.strip()) else now_date
        raw_root = config.BASE_DIR / "data" / "raw" / target_date
        rep_root = config.BASE_DIR / "reports" / target_date

        # If date wasn't explicitly requested and now_date has no folder on disk, find latest date
        if not (date and date.strip()) and not raw_root.exists():
            raw_base = config.BASE_DIR / "data" / "raw"
            if raw_base.exists():
                avail_dates = sorted(
                    [d.name for d in raw_base.iterdir() if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name)],
                    reverse=True,
                )
                if avail_dates:
                    target_date = avail_dates[0]
                    raw_root = config.BASE_DIR / "data" / "raw" / target_date
                    rep_root = config.BASE_DIR / "reports" / target_date

        queue = []
        seen = set()

        # 1. Check target_date triage PASS or force candidates
        triage_dir = config.BASE_DIR / "data" / "triage" / target_date
        triage_pass_or_force = set()
        for sub in ("_DEEP_RESEARCH", "force"):
            s_dir = triage_dir / sub
            if s_dir.exists():
                for item in s_dir.iterdir():
                    if item.is_dir():
                        triage_pass_or_force.add(item.name.upper())

        # Also inspect raw_root thesis files if available
        if raw_root.exists():
            for item in raw_root.iterdir():
                if item.is_dir():
                    sym = item.name.upper()
                    th_file = item / f"{sym}_thesis.json"
                    if th_file.exists():
                        try:
                            th_data = json.loads(th_file.read_text(encoding="utf-8"))
                            triage_dict = th_data.get("triage", {})
                            send_flag = (
                                th_data.get("send_for_deep_research") is True
                                or th_data.get("llm_data", {}).get("send_for_deep_research") is True
                                or (isinstance(triage_dict, dict) and triage_dict.get("send_for_deep_research") is True)
                            )
                            is_pass = (isinstance(triage_dict, dict) and triage_dict.get("triage") == "PASS") or th_data.get("triage") == "PASS"
                            if is_pass and send_flag:
                                triage_pass_or_force.add(sym)
                        except Exception:
                            pass

        if raw_root.exists():
            for item in raw_root.iterdir():
                if item.is_dir():
                    sym = item.name.upper()
                    has_dw = (item / f"{sym}_datawindow.json").exists() or (item / f"{sym}_datawindow.csv").exists()
                    has_chart = (item / f"{sym}_chart.png").exists() or (item / f"{sym}_chart_zoom.png").exists()
                    has_report = rep_root.exists() and (rep_root / f"{sym}_arbitration.md").exists()

                    if has_dw and not has_report and sym in triage_pass_or_force:
                        queue.append({
                            "ticker": sym,
                            "date": target_date,
                            "status": "READY_FOR_RESEARCH",
                            "action": "deep_only",
                            "action_label": "⚡ Run Deep Research",
                            "reason": "Triage PASS / Force candidate",
                            "has_chart": has_chart,
                            "has_report": False,
                        })
                        seen.add(sym)
                    elif has_report:
                        seen.add(sym)

        # Also inspect triage subdirectories (_DEEP_RESEARCH and force)
        for sub_name in ["_DEEP_RESEARCH", "force"]:
            t_sub = triage_dir / sub_name
            if t_sub.exists():
                for item in t_sub.iterdir():
                    if item.is_dir():
                        sym = item.name.upper()
                        if sym in seen:
                            continue
                        has_dw = (item / f"{sym}_datawindow.json").exists() or (item / f"{sym}_datawindow.csv").exists()
                        has_chart = (item / f"{sym}_chart.png").exists() or (item / f"{sym}_chart_zoom.png").exists()
                        has_report = rep_root.exists() and (rep_root / f"{sym}_arbitration.md").exists()
                        if has_dw and not has_report:
                            queue.append({
                                "ticker": sym,
                                "date": target_date,
                                "status": "READY_FOR_RESEARCH",
                                "action": "deep_only",
                                "action_label": "⚡ Run Deep Research",
                                "reason": f"Triage {sub_name} candidate",
                                "has_chart": has_chart,
                                "has_report": False,
                            })
                            seen.add(sym)
                        elif has_report:
                            seen.add(sym)

        # 2. Research queue (survivors.json) + screener manifests for target_date
        for fname, reason in (
            ("survivors.json", "Research Queue"),
            ("schwab_survivors.json", "Screener Survivor"),
            ("short_survivors.json", "Short Screener Survivor"),
        ):
            surv_file = raw_root / fname if raw_root.exists() else None
            if not surv_file or not surv_file.exists():
                continue
            try:
                survs = json.loads(surv_file.read_text(encoding="utf-8"))
                for s in survs:
                    sym = (s.get("Symbol") or s.get("Ticker") or "").upper()
                    if sym and sym not in seen:
                        queue.append({
                            "ticker": sym,
                            # target_date, not now_date: asking for a past session must label its
                            # candidates with that session, or the per-date view mixes in today.
                            "date": target_date,
                            "status": "NEEDS_SCRAPE",
                            "action": "full",
                            "action_label": "📸 Scrape & Research",
                            "reason": reason,
                            "has_chart": False,
                            "has_report": False,
                        })
                        seen.add(sym)
            except Exception:
                pass

        return {"date": target_date, "queue": queue}
    except Exception as e:
        logger.error(f"Error in get_research_queue: {e}")
        return {"date": "", "queue": [], "error": str(e)}


_REPORTS_CACHE: dict = {}
_REPORTS_TTL_S = 15.0
_REPORTS_REFRESHING: set = set()


@router.get("/api/reports")
def list_available_reports(date: Optional[str] = None):
    """Reports listing, reused for _REPORTS_TTL_S: building every card reads many report files."""
    key = (str(config.BASE_DIR), date)
    hit = _REPORTS_CACHE.get(key)
    now_ts = time.time()
    if hit is not None:
        if now_ts - hit[0] >= _REPORTS_TTL_S and key not in _REPORTS_REFRESHING:
            _REPORTS_REFRESHING.add(key)
            threading.Thread(target=_refresh_reports, args=(key, date), daemon=True, name="ReportsRefresh").start()
        return hit[1]
    result = _list_available_reports_uncached(date)
    _REPORTS_CACHE[key] = (time.time(), result)
    return result


def _refresh_reports(key, date) -> None:
    try:
        _REPORTS_CACHE[key] = (time.time(), _list_available_reports_uncached(date))
    except Exception as e:
        logger.warning(f"[reports] refresh failed: {e}")
    finally:
        _REPORTS_REFRESHING.discard(key)


def _list_available_reports_uncached(date: Optional[str] = None):
    """List all available research reports grouped by date with rich summary metadata."""
    reports_dir = config.BASE_DIR / "reports"
    if not reports_dir.exists():
        return {"dates": [], "reports_by_date": {}, "date_labels": {}}

    all_dates = []
    reports_by_date = {}
    date_labels = {}
    today_str = datetime.now().strftime("%Y-%m-%d")

    for d in sorted(reports_dir.iterdir(), reverse=True):
        if d.is_dir():
            date_str = d.name
            tickers = set()
            for f in d.glob("*_summary.md"):
                t = f.name.replace("_summary.md", "")
                tickers.add(t)
            if tickers:
                all_dates.append(date_str)
                if not date or date == date_str or len(reports_by_date) < 5:
                    cards = [extract_report_card(date_str, t) for t in sorted(list(tickers))]
                    reports_by_date[date_str] = cards

    if all_dates:
        latest = all_dates[0]
        rep_d = reports_dir / latest
        has_today = any(
            datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d") == today_str
            for f in rep_d.glob("*.md")
        )
        for d_str in all_dates:
            if d_str == latest:
                if has_today and latest != today_str:
                    date_labels[d_str] = f"📅 {d_str} (Latest Session · Run Today)"
                else:
                    date_labels[d_str] = f"📅 {d_str} (Latest Session)"
            elif d_str == today_str:
                date_labels[d_str] = f"📅 {d_str} (Today)"
            else:
                date_labels[d_str] = f"📅 {d_str}"

    return {
        "dates": all_dates,
        "selected_date": date or (all_dates[0] if all_dates else None),
        "reports_by_date": reports_by_date,
        "date_labels": date_labels,
    }


def _build_local_research_dossier(target_date: str, ticker_u: str, fetch_live_price: bool = True) -> tuple[Optional[str], Optional[dict]]:
    """Synthesize a complete Local Research Dossier from alerts, triage thesis, and suggestions."""
    thesis_data = None
    triage_base = config.BASE_DIR / "data" / "triage" / target_date
    raw_base = config.BASE_DIR / "data" / "raw" / target_date / ticker_u
    candidates = [
        triage_base / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / "force" / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / "pass" / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / "watch" / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / "cut" / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / ticker_u / f"{ticker_u}_thesis.json",
        triage_base / f"{ticker_u}_thesis.json",
        raw_base / f"{ticker_u}_thesis.json",
        raw_base / f"{ticker_u}_triage.json",
        config.BASE_DIR / "data" / "raw" / target_date / f"{ticker_u}_triage.json",
        triage_base / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_triage.json",
        triage_base / "force" / ticker_u / f"{ticker_u}_triage.json",
        triage_base / f"{ticker_u}_triage.json",
    ]
    for c in candidates:
        if c.exists():
            try:
                with open(c, "r", encoding="utf-8") as f:
                    thesis_data = json.load(f)
                    if thesis_data:
                        break
            except Exception:
                pass

    if not thesis_data:
        # Check consolidated results
        cons_p = config.BASE_DIR / "data" / "raw" / target_date / "consolidate" / "consolidated_results.json"
        if cons_p.exists():
            try:
                with open(cons_p, "r", encoding="utf-8") as f:
                    c_all = json.load(f)
                    if isinstance(c_all, dict) and ticker_u in c_all:
                        thesis_data = c_all[ticker_u]
            except Exception:
                pass

    if not thesis_data:
        try:
            triage_dir = config.BASE_DIR / "data" / "triage"
            if triage_dir.exists():
                recent_dates = sorted([d.name for d in triage_dir.iterdir() if d.is_dir() and d.name != target_date], reverse=True)[:3]
                for rd in recent_dates:
                    r_base = triage_dir / rd
                    for cand_p in [
                        r_base / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_thesis.json",
                        r_base / "force" / ticker_u / f"{ticker_u}_thesis.json",
                        r_base / "pass" / ticker_u / f"{ticker_u}_thesis.json",
                        r_base / "watch" / ticker_u / f"{ticker_u}_thesis.json",
                        r_base / ticker_u / f"{ticker_u}_thesis.json",
                        r_base / f"{ticker_u}_thesis.json",
                    ]:
                        if cand_p.exists():
                            with open(cand_p, "r", encoding="utf-8") as f:
                                thesis_data = json.load(f)
                                if thesis_data:
                                    break
                    if thesis_data:
                        break
        except Exception:
            pass

    if not thesis_data:
        try:
            raw_dir = config.BASE_DIR / "data" / "raw"
            if raw_dir.exists():
                recent_raw = sorted([d.name for d in raw_dir.iterdir() if d.is_dir() and d.name != target_date], reverse=True)[:3]
                for rd in recent_raw:
                    cand_p = raw_dir / rd / ticker_u / f"{ticker_u}_triage.json"
                    if cand_p.exists():
                        with open(cand_p, "r", encoding="utf-8") as f:
                            thesis_data = json.load(f)
                            if thesis_data:
                                break
        except Exception:
            pass

    alert_row = None
    suggestion_row = None
    try:
        from src.tracking.alert_db import _get_connection as _get_alert_conn, _db_lock as _alert_db_lock
        with _alert_db_lock:
            with _get_alert_conn() as acon:
                ac = acon.cursor()
                ac.execute("""
                    SELECT * FROM alerts
                    WHERE (UPPER(symbol) = ? OR LOWER(symbol) = ?)
                      AND (date = ? OR ? = '' OR ? = 'latest')
                      AND llm_decision IS NOT NULL
                      AND llm_decision != ''
                    ORDER BY date DESC, rowid DESC
                    LIMIT 1
                """, (ticker_u, ticker_u.lower(), target_date, target_date, target_date))
                r = ac.fetchone()
                if not r:
                    ac.execute("""
                        SELECT * FROM alerts
                        WHERE (UPPER(symbol) = ? OR LOWER(symbol) = ?)
                          AND llm_decision IS NOT NULL
                          AND llm_decision != ''
                        ORDER BY date DESC, rowid DESC
                        LIMIT 1
                    """, (ticker_u, ticker_u.lower()))
                    r = ac.fetchone()
                if r:
                    alert_row = dict(r)

                ac.execute("""
                    SELECT * FROM suggestions
                    WHERE (UPPER(ticker) = ? OR LOWER(ticker) = ?)
                    ORDER BY date DESC, id DESC
                    LIMIT 1
                """, (ticker_u, ticker_u.lower()))
                sr = ac.fetchone()
                if sr:
                    suggestion_row = dict(sr)
    except Exception as e:
        logger.debug(f"Alert DB query error for {ticker_u}: {e}")

    if not thesis_data and not alert_row and not suggestion_row:
        return None, None

    triage_info = {}
    llm_data = {}
    if thesis_data:
        raw_triage = thesis_data.get("triage")
        if isinstance(raw_triage, dict):
            triage_info = raw_triage
            llm_data = thesis_data.get("llm_data") or {}
        else:
            triage_info = thesis_data
            llm_data = thesis_data.get("llm_data") or {}

    raw_dec = (alert_row.get("llm_decision") if alert_row else None) or triage_info.get("triage") or (suggestion_row.get("gate_status") if suggestion_row else None) or "WATCH"
    clean_verdict = "PASS" if "PASS" in str(raw_dec).upper() else ("CUT" if "CUT" in str(raw_dec).upper() else "WATCH")

    conv_val = None
    if alert_row and alert_row.get("llm_decision"):
        m = re.search(r"\((\d+(?:\.\d+)?(?:/\d+)?)\)", alert_row["llm_decision"])
        if m:
            conv_val = m.group(1)
    if not conv_val:
        conv_val = triage_info.get("conviction") or llm_data.get("conviction") or (alert_row.get("score") if alert_row else None)
    if conv_val is not None:
        try:
            if isinstance(conv_val, (int, float)):
                conv_str = f"{float(conv_val):.1f}"
            else:
                conv_str = str(conv_val)
        except Exception:
            conv_str = str(conv_val)
    else:
        conv_str = "--"

    setup = (alert_row.get("setup") if alert_row else None) or triage_info.get("mode") or (suggestion_row.get("setup_lane") if suggestion_row else None) or "Technical Coiling"
    mode = triage_info.get("mode") or (suggestion_row.get("setup_lane") if suggestion_row else None) or "REVERSAL / MOMENTUM"

    def _fmt(val):
        try:
            return f"{float(val):.2f}"
        except (ValueError, TypeError):
            return str(val) if val is not None else "--"

    playbook = (alert_row.get("llm_playbook") if alert_row else None) or triage_info.get("reason") or llm_data.get("sentiment_summary") or "Local technical triage completed."

    side = str(triage_info.get("chosen_side") or (alert_row.get("side") if alert_row else "") or "long").lower()
    plan = triage_info.get(f"{side}_plan") or triage_info.get("long_plan") or {}
    zone = plan.get("zone") or [None, None]
    entry_low = zone[0] if (len(zone) > 0 and zone[0] is not None) else (suggestion_row.get("entry_low") if suggestion_row else None)
    entry_high = zone[1] if (len(zone) > 1 and zone[1] is not None) else (suggestion_row.get("entry_high") if suggestion_row else None)
    stop = plan.get("stop") or (suggestion_row.get("stop") if suggestion_row else None) or triage_info.get("tight_stop")
    target_1 = plan.get("target") or (suggestion_row.get("target_1") if suggestion_row else None)
    target_2 = suggestion_row.get("target_2") if suggestion_row else None

    # Parse levels from playbook text if missing
    if stop is None and playbook:
        m_stop = re.search(r'Stop\s+\$?([0-9]+\.?[0-9]*)', playbook, re.IGNORECASE)
        if m_stop:
            try:
                stop = float(m_stop.group(1))
            except Exception:
                pass
    if target_1 is None and playbook:
        m_target = re.search(r'Target\s+\$?([0-9]+\.?[0-9]*)', playbook, re.IGNORECASE)
        if m_target:
            try:
                target_1 = float(m_target.group(1))
            except Exception:
                pass
    if entry_low is None and playbook:
        m_entry = re.search(r'Entry\s+(?:Zone\s+)?\$?([0-9]+\.?[0-9]*)(?:\s*[-–]\s*\$?([0-9]+\.?[0-9]*))?', playbook, re.IGNORECASE)
        if m_entry:
            try:
                entry_low = float(m_entry.group(1))
                entry_high = float(m_entry.group(2)) if m_entry.group(2) else entry_low
            except Exception:
                pass

    spot_price = (alert_row.get("alert_price") if alert_row else None) or (alert_row.get("market_price") if alert_row else None) or (suggestion_row.get("last_price") if suggestion_row else None)
    if not spot_price:
        # Check datawindow in raw/triage artifacts
        dw = load_datawindow(ticker_u, target_date)
        if dw:
            for k in ["close", "Close", "last", "Last", "bar_close", "price"]:
                if k in dw and dw[k] is not None:
                    try:
                        spot_price = float(dw[k])
                        break
                    except Exception:
                        pass
    if not spot_price and entry_low and entry_high:
        try:
            spot_price = (float(entry_low) + float(entry_high)) / 2.0
        except Exception:
            pass
    elif not spot_price and entry_low:
        try:
            spot_price = float(entry_low)
        except Exception:
            pass

    # If entry zone was not explicitly given, compute tactical zone from spot & stop
    if entry_low is None and spot_price:
        if stop and spot_price > stop:
            entry_low = round(spot_price * 0.99, 2)
            entry_high = round(spot_price, 2)
        else:
            entry_low = None
            entry_high = None

    # A3: Reject degenerate zones: if entry_low == entry_high == spot, set levels to None and tag no_levels
    no_levels = False
    if entry_low is not None and entry_high is not None and spot_price is not None:
        if abs(float(entry_low) - float(entry_high)) < 1e-4 and abs(float(entry_low) - float(spot_price)) < 0.01:
            entry_low = None
            entry_high = None
            stop = None
            target_1 = None
            target_2 = None
            no_levels = True

    # A1/A2: Live spot, move_since_bar_pct, and staleness
    dw = load_datawindow(ticker_u, target_date) or {}
    dw_bar_date = triage_info.get("dw_bar_date") or dw.get("dw_bar_date") or target_date
    spot_age = triage_info.get("spot_age") or dw.get("spot_age") or 0
    stale_data = bool(triage_info.get("stale_data") or (isinstance(spot_age, (int, float)) and spot_age > 1))

    live_spot = None
    if fetch_live_price:
        try:
            from src.clients.quote_router import quote_router
            with quote_router._cache_lock:
                cached_q = quote_router._cache_surveillance.get(ticker_u) or quote_router._cache_execution.get(ticker_u)
                if cached_q and cached_q[1] and cached_q[1].last_price > 0:
                    live_spot = cached_q[1].last_price
        except Exception:
            pass
        if not live_spot:
            try:
                with get_db() as conn:
                    r = conn.cursor().execute(
                        "SELECT last_price FROM watch_targets WHERE ticker = ? AND last_price > 0 ORDER BY date DESC LIMIT 1",
                        (ticker_u,)
                    ).fetchone()
                    if r and r["last_price"]:
                        live_spot = float(r["last_price"])
            except Exception:
                pass

    move_since_bar_pct = 0.0
    if spot_price and live_spot:
        move_since_bar_pct = round(((float(live_spot) - float(spot_price)) / float(spot_price)) * 100, 2)

    # Mathematical R:R computation if missing
    rr = triage_info.get("rr") or (suggestion_row.get("rr_at_market_at_signal") if suggestion_row else None)
    if rr is None and entry_high and stop and target_1:
        try:
            risk = float(entry_high) - float(stop)
            reward = float(target_1) - float(entry_high)
            if risk > 0 and reward > 0:
                rr = reward / risk
        except Exception:
            pass
    rr_str = f"{float(rr):.2f}" if rr is not None else "--"
    win_prob = triage_info.get("win_prob") or (suggestion_row.get("lane_prior_win") if suggestion_row else None)
    win_prob_str = f"{float(win_prob):.1f}%" if win_prob is not None else "--"
    ev_r = triage_info.get("ev_r") or (suggestion_row.get("lane_prior_ev") if suggestion_row else None)
    ev_str = f"{float(ev_r):.2f} R" if ev_r is not None else "--"

    # Extract recommended options vehicle from playbook
    vehicle = "EQUITY_SHARES"
    if playbook:
        m_veh = re.search(r'Vehicle:\s*([A-Za-z0-9_]+)', playbook)
        if m_veh:
            vehicle = m_veh.group(1).upper()

    flags = triage_info.get("flags") or llm_data.get("flags") or []
    flags_str = ", ".join(f"`{f}`" for f in flags) if flags else "None detected"
    recency = triage_info.get("recency") or {}
    warnings = recency.get("warnings_fresh") or []
    warnings_str = ", ".join(warnings) if warnings else "Clean (No active warnings)"
    reversals = recency.get("reversals_fresh") or []
    reversals_str = ", ".join(reversals) if reversals else "None"

    sentiment = triage_info.get("sentiment") or {}
    sentiment_label = sentiment.get("label") or llm_data.get("sentiment") or "neutral"
    sentiment_summary = sentiment.get("summary") or llm_data.get("sentiment_summary") or "No negative news contradictions detected."
    headlines = sentiment.get("headlines") or []
    headlines_formatted = "\n".join(f"- {h}" for h in headlines[:5]) if headlines else "- No recent breaking headlines flagged."

    spot_header = f"> **Dossier Spot**: ${_fmt(spot_price)} (Bar: {dw_bar_date}, Age: {spot_age}d)" if spot_price else ""
    if live_spot is not None:
        sign = "+" if move_since_bar_pct >= 0 else ""
        spot_header += f" | **Live Spot**: **${live_spot:.2f}** ({sign}{move_since_bar_pct:.1f}% since bar)"
    if stale_data:
        spot_header += f" | ⚠️ **STALE DATA** (not scored)"

    # Re-evaluate live structural posture / lane / measured vehicle from Data Window when stored thesis had `mode: NONE`
    s_lane = str(triage_info.get("setup_lane") or "").strip().upper()
    posture_txt = triage_info.get("structural_posture")
    unlock_txt = triage_info.get("unlock_trigger")
    rec_veh = triage_info.get("recommended_vehicle")
    veh_badge = triage_info.get("vehicle_badge")
    if (not posture_txt or mode in ("NONE", "N/A", "")) and dw:
        try:
            from src.logic.data_window_filter import run_data_window_filter
            _dw_vals = dw.get("values") if isinstance(dw.get("values"), dict) else dw
            _live_tr = run_data_window_filter(
                ticker_u, _dw_vals,
                realvol_10d=triage_info.get("realvol_10d") or dw.get("realvol_10d"),
                ret_10d=triage_info.get("ret_10d") or dw.get("ret_10d"),
            )
            if _live_tr and not _live_tr.get("bad_data"):
                s_lane = str(_live_tr.get("setup_lane") or s_lane or "WATCH_SHADOW").upper()
                posture_txt = _live_tr.get("structural_posture") or posture_txt
                unlock_txt = _live_tr.get("unlock_trigger") or unlock_txt
                rec_veh = _live_tr.get("recommended_vehicle") or rec_veh
                veh_badge = _live_tr.get("vehicle_badge") or veh_badge
                if entry_low is None and (_live_tr.get("long_plan") or {}).get("zone", [None, None])[0]:
                    _lz = _live_tr["long_plan"]["zone"]
                    entry_low, entry_high = _lz[0], _lz[1]
                    no_levels = False
        except Exception:
            pass
    try:
        from src.tracking.forward_log import measurement_badge as _mb_loc
        lane_badge = _mb_loc(s_lane) if s_lane and s_lane not in ("NONE", "WATCH_SHADOW") else "WATCH"
        if rec_veh and not veh_badge:
            veh_badge = _mb_loc(rec_veh)
    except Exception:
        lane_badge = "WATCH"

    eff_lane_display = s_lane if (s_lane and s_lane != "NONE") else (mode if mode not in ("NONE", "") else "STRUCTURAL_WATCH")
    mode_sfx = f" · Pine Signal: `{mode}`" if mode and mode not in ("NONE", "N/A", eff_lane_display) else ""
    lane_line = f"> **Setup Lane**: **`{eff_lane_display}`** (`{lane_badge}`){mode_sfx}"
    if posture_txt:
        lane_line += f" | **Structure**: {posture_txt}"
    veh_line = ""
    if unlock_txt or rec_veh:
        u_part = f"**Unlock Trigger**: {unlock_txt}" if unlock_txt else ""
        v_part = f"**Best Vehicle**: **`{rec_veh}`** (`{veh_badge}`)" if rec_veh else ""
        veh_line = "> " + " | ".join(p for p in (u_part, v_part) if p) + "\n"

    lines = [
        f"# {ticker_u} | LOCAL RESEARCH DOSSIER ({target_date})\n",
        f"> **System Decision**: **{raw_dec}** | **Score / Conviction**: **{conv_str}** | **Setup**: **{setup}**\n",
        f"{lane_line}\n",
    ]
    if veh_line:
        lines.append(veh_line)
    if spot_header:
        lines.append(f"{spot_header}\n")
    lines.extend([
        "\n---\n",
        "### 🛡️ Tactical Playbook & Evaluation\n",
        playbook.strip(),
        "\n\n---\n",
        "### 🎯 Structured Levels & Mathematical Plan\n",
    ])
    if no_levels:
        lines.append("- **Entry Zone**: None (degenerate zone rejected — entry equals spot)")
        lines.append("- **Tactical Invalidation Stop**: None")
        lines.append("- **Target 1**: None")
    else:
        if entry_low is not None and entry_high is not None:
            lines.append(f"- **Entry Zone**: ${_fmt(entry_low)} – ${_fmt(entry_high)}")
        if stop is not None:
            lines.append(f"- **Tactical Invalidation Stop**: ${_fmt(stop)}")
        if target_1 is not None:
            lines.append(f"- **Target 1 (Scale Out)**: ${_fmt(target_1)}")
        if target_2 is not None:
            lines.append(f"- **Target 2 (Runner)**: ${_fmt(target_2)}")
    lines.append(f"- **Risk / Reward**: {rr_str} | **Win Probability**: {win_prob_str} | **Expected Value**: {ev_str}")

    lines.extend([
        "\n### ⚠️ Technical Warnings & Flags\n",
        f"- **Active Flags**: {flags_str}",
        f"- **Recency Warnings**: {warnings_str}",
        f"- **Reversal Triggers**: {reversals_str}",
        "\n### 📰 News & Sentiment Dossier\n",
        f"- **Sentiment Stance**: **{sentiment_label.upper()}**",
        f"- **Synthesis**: {sentiment_summary}",
        "- **Recent Catalysts & Headlines**:\n" + headlines_formatted,
        "\n---\n",
        f"*Note: This Local Research Dossier was generated via the deterministic pre-filter and local Qwen LLM. Click **🔬 Run deep** to trigger multi-model quantitative arbitration.*"
    ])
    dossier_md = "\n".join(lines)

    is_cut_or_skip = clean_verdict in ("CUT", "CASH_SKIP", "NO_TRADE")
    conv_derived = 0.0 if is_cut_or_skip else (float(conv_val) if isinstance(conv_val, (int, float)) else (5.0 if clean_verdict == "WATCH" else 8.0))
    opt_actionable = False if is_cut_or_skip else (clean_verdict == "PASS")

    opt_summary = f"Local triage: {clean_verdict}. Vehicle: {vehicle}. Stalk entry zone ${float(entry_low):.2f}-${float(entry_high):.2f} with tactical stop at ${float(stop):.2f}." if (entry_low and stop and not is_cut_or_skip) else (f"Local triage: {clean_verdict}. Execution inactive." if is_cut_or_skip else f"Local triage: {vehicle} plan recommended.")

    watch_levels = {
        "ticker": ticker_u,
        "date": target_date,
        "verdict": clean_verdict,
        "conviction": conv_derived,
        "status": "CUT" if is_cut_or_skip else ("IN_ZONE" if (suggestion_row and suggestion_row.get("status") in ("IN_ZONE", "IN_TRADE")) else "STALKING"),
        "spot_price": spot_price,
        "spot_price_date": target_date,
        "shares_plan": {
            "entry_zone_low": entry_low if not is_cut_or_skip else None,
            "entry_zone_high": entry_high if not is_cut_or_skip else None,
            "tactical_stop": stop,
            "target_1": target_1 if not is_cut_or_skip else None,
            "target_2": target_2 if not is_cut_or_skip else None,
        },
        "options_plan": {
            "structure": vehicle,
            "actionable": opt_actionable,
            "summary": opt_summary,
        },
        "invalidation": {
            "condition": "DAILY CLOSE BELOW",
            "price_level": stop,
            "rationale": f"Thesis invalidated on candle close below ${float(stop):.2f}." if stop else "Invalidation below structural stop level.",
        }
    }

    return dossier_md, watch_levels


@router.get("/api/darkpool/{ticker}")
def get_darkpool_data_endpoint(ticker: str, force: bool = False, limit: int = 10000):
    """On-demand Dark Pool & off-exchange order flow analysis for a ticker."""
    ticker_u = validate_ticker(ticker)
    try:
        from src.data.darkpool import fetch_darkpool_data, format_darkpool_block, _AI_SUMMARY_CACHE
        data = fetch_darkpool_data(ticker_u, limit=limit, force_refresh=force)
        if data.get("status") == "ok":
            data["markdown_summary"] = format_darkpool_block(ticker_u)
            if ticker_u in _AI_SUMMARY_CACHE:
                _, cached = _AI_SUMMARY_CACHE[ticker_u]
                data["ai_summary"] = cached.get("summary")
                data["ai_provider"] = cached.get("provider")
        return data
    except Exception as e:
        logger.error(f"[{ticker_u}] Dark pool API error: {e}", exc_info=True)
        return {
            "status": "error",
            "message": str(e),
            "ticker": ticker_u,
            "ladder": [],
            "signature_prints": [],
            "major_shelves": [],
        }


@router.get("/api/darkpool/{ticker}/ai-summary")
def get_darkpool_ai_summary_endpoint(ticker: str, force: bool = False):
    """On-demand institutional AI summary of off-exchange / dark pool tape for a ticker."""
    ticker_u = validate_ticker(ticker)
    try:
        from src.data.darkpool import generate_darkpool_ai_summary
        res = generate_darkpool_ai_summary(ticker_u, force_refresh=force)
        return res
    except Exception as e:
        logger.error(f"[{ticker_u}] Dark pool AI summary endpoint error: {e}", exc_info=True)
        return {
            "status": "error",
            "ticker": ticker_u,
            "message": str(e),
            "summary": "⚠️ Unable to generate AI summary at this moment. Please retry.",
            "provider": "error",
        }


@router.post("/api/darkpool/{ticker}/sync-tastytrade-alerts")
def sync_darkpool_tastytrade_alerts_endpoint(ticker: str):
    """Disabled: off-exchange volume shelves failed measurement (no edge vs placebo), so they must not arm live alerts."""
    ticker_u = validate_ticker(ticker)
    return {
        "status": "disabled",
        "ticker": ticker_u,
        "message": "Alert arming from off-exchange shelves is disabled: shelves have no measured predictive edge (descriptive only).",
        "alerts": [],
    }


@router.get("/api/report/{ticker}")
def get_report_bundle_single(ticker: str):

    """Convenience alias resolving the latest available report bundle for a ticker."""
    return get_report_bundle("latest", ticker)


@router.get("/api/report/{date}/{ticker}")
def get_report_bundle(date: str, ticker: str):
    """Return all 3 model markdown reports, available dates, and historical timeline for a ticker."""
    ticker_u = validate_ticker(ticker)
    cache_key = f"{date}_{ticker_u}"
    now_ts = time.time()

    cached = _REPORT_BUNDLE_CACHE.get(cache_key)
    if cached and (now_ts - cached[0] < _REPORT_CACHE_TTL):
        c_date = cached[1].get("date") or date
        rep_d = config.BASE_DIR / "reports" / str(c_date)
        disk_mtime = max(
            (f.stat().st_mtime for n in (f"{ticker_u}_arbitration.md", f"{ticker_u}_summary.md", f"{ticker_u}_independent.md", f"{ticker_u}_report.json") if (f := rep_d / n).exists()),
            default=0.0,
        )
        if disk_mtime <= cached[0]:
            res = dict(cached[1])
            try:
                with get_db() as conn:
                    r = conn.cursor().execute(
                        "SELECT last_price FROM watch_targets WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                        (ticker_u,)
                    ).fetchone()
                    if r and r["last_price"]:
                        res["live_price"] = float(r["last_price"])
            except Exception:
                pass
            return res

    raw_root = config.BASE_DIR / "data" / "raw"
    rep_root = config.BASE_DIR / "reports"
    triage_root = config.BASE_DIR / "data" / "triage"

    md_dates_set = set()
    other_dates_set = set()
    scrape_dates_set = set()

    # 1. Reports root: check if any markdown file for ticker_u exists in reports/{date}
    if rep_root.exists():
        for d in rep_root.iterdir():
            if d.is_dir() and d.name.startswith("202"):
                if (
                    (d / f"{ticker_u}_arbitration.md").exists()
                    or (d / f"{ticker_u}_summary.md").exists()
                    or (d / f"{ticker_u}_independent.md").exists()
                    or (d / f"{ticker_u}_gemini_dr.md").exists()
                    or (d / f"{ticker_u}_thesis.md").exists()
                ):
                    md_dates_set.add(d.name)
                else:
                    for f in d.iterdir():
                        if f.is_file() and f.suffix.lower() == ".md" and (
                            f.name.upper().startswith(f"{ticker_u}_")
                            or f.name.upper().startswith(f"{ticker_u.replace(':', '_')}_")
                        ):
                            md_dates_set.add(d.name)
                            break

    # 2. Raw root: check if ticker_u folder has markdown files or datawindow
    if raw_root.exists():
        for d in raw_root.iterdir():
            if d.is_dir() and d.name.startswith("202"):
                sym_dir = d / ticker_u
                if sym_dir.exists():
                    has_md = False
                    for f in sym_dir.iterdir():
                        if f.is_file() and f.suffix.lower() == ".md":
                            md_dates_set.add(d.name)
                            has_md = True
                            break
                    if not has_md:
                        if (sym_dir / f"{ticker_u}_datawindow.json").exists() or (sym_dir / f"{ticker_u}_datawindow.csv").exists():
                            scrape_dates_set.add(d.name)
                        if (
                            (sym_dir / f"{ticker_u}_thesis.json").exists()
                            or (sym_dir / f"{ticker_u}_triage.json").exists()
                            or (sym_dir / f"{ticker_u}_watch_levels.json").exists()
                        ):
                            other_dates_set.add(d.name)

                if (d / f"{ticker_u}_triage.json").exists():
                    other_dates_set.add(d.name)

                if (d / "consolidate" / "consolidated_results.json").exists():
                    try:
                        with open(d / "consolidate" / "consolidated_results.json", "r", encoding="utf-8") as cr_f:
                            cr_data = json.load(cr_f)
                            if isinstance(cr_data, dict) and ticker_u in cr_data:
                                other_dates_set.add(d.name)
                    except Exception:
                        pass

    # 3. Triage root (check exact ticker folder/prefix `${ticker_u}_` instead of `**/${ticker_u}*`
    #    which falsely matched single-letter tickers like `U` -> `UBER`/`UNH` or `A` -> `AAPL`/`AMZN`!)
    if triage_root.exists():
        for d in triage_root.iterdir():
            if d.is_dir() and d.name.startswith("202"):
                t_dirs = [d / ticker_u] + [d / sub / ticker_u for sub in ("_DEEP_RESEARCH", "force", "WATCH", "CUT")]
                has_t_md = any(
                    td.is_dir() and any(f.suffix == ".md" and f.name.upper().startswith(f"{ticker_u}_") for f in td.iterdir())
                    for td in t_dirs
                )
                if has_t_md:
                    md_dates_set.add(d.name)
                elif (d / f"{ticker_u}_triage.json").exists() or any(
                    (td / f"{ticker_u}_thesis.json").exists() or (td / f"{ticker_u}_triage.json").exists()
                    for td in t_dirs if td.is_dir()
                ):
                    other_dates_set.add(d.name)
                if any(
                    (td / f"{ticker_u}_datawindow.json").exists() or (td / f"{ticker_u}_datawindow.csv").exists()
                    for td in t_dirs if td.is_dir()
                ):
                    scrape_dates_set.add(d.name)

    # 4. Alert & suggestions DB
    try:
        from src.tracking.alert_db import _get_connection as _get_alert_conn, _db_lock as _alert_db_lock
        with _alert_db_lock:
            with _get_alert_conn() as acon:
                rows = acon.cursor().execute(
                    "SELECT DISTINCT date FROM alerts WHERE (UPPER(symbol) = ? OR LOWER(symbol) = ?) AND llm_decision IS NOT NULL AND llm_decision != '' ORDER BY date DESC",
                    (ticker_u, ticker_u.lower())
                ).fetchall()
                for r in rows:
                    if r["date"] and str(r["date"]).startswith("202"):
                        other_dates_set.add(str(r["date"])[:10])
                s_rows = acon.cursor().execute(
                    "SELECT DISTINCT date FROM suggestions WHERE (UPPER(ticker) = ? OR LOWER(ticker) = ?) ORDER BY date DESC",
                    (ticker_u, ticker_u.lower())
                ).fetchall()
                for r in s_rows:
                    if r["date"] and str(r["date"]).startswith("202"):
                        other_dates_set.add(str(r["date"])[:10])
    except Exception as e:
        logger.debug(f"Could not load alert dates for {ticker_u}: {e}")

    try:
        with get_db() as conn:
            rows = conn.cursor().execute(
                "SELECT DISTINCT date FROM watch_targets WHERE ticker = ? ORDER BY date DESC",
                (ticker_u,)
            ).fetchall()
            for r in rows:
                if r["date"] and r["date"].startswith("202"):
                    other_dates_set.add(r["date"][:10])
    except Exception:
        pass

    all_sorted_dates = sorted(list(md_dates_set | other_dates_set | scrape_dates_set), reverse=True)
    if not all_sorted_dates:
        all_sorted_dates = [datetime.now().strftime("%Y-%m-%d")]

    req_date = (date or "").strip()
    target_date = req_date
    if not target_date or target_date in ("latest", "today", "now", "", "undefined", "null"):
        # Prioritize newest date with actual markdown dossier files on disk!
        if md_dates_set:
            target_date = sorted(list(md_dates_set), reverse=True)[0]
        else:
            target_date = all_sorted_dates[0]
    elif target_date not in all_sorted_dates:
        # Pinned date not in list, keep target_date as requested
        pass

    available_dates = all_sorted_dates[:50]
    if target_date not in available_dates:
        available_dates.insert(0, target_date)

    def _read_dossier_files(d_str: str):
        r_d = rep_root / d_str
        safe = ticker_u.replace(":", "_")
        w_d = raw_root / d_str / ticker_u
        s_md, i_md, a_md, deb_md, deb_json = None, None, None, None, None

        # 1. Senior-PM Arbitration
        a_cand = r_d / f"{ticker_u}_arbitration.md"
        if not a_cand.exists() and w_d.exists():
            c_p = w_d / f"{ticker_u}_arbitration.md"
            if c_p.exists():
                a_cand = c_p
        if a_cand and a_cand.exists():
            try:
                a_md = a_cand.read_text(encoding="utf-8")
            except Exception:
                pass

        # 2. Summary / Model A
        s_cand = r_d / f"{ticker_u}_summary.md"
        if not s_cand.exists() and r_d.exists():
            for alt_name in (
                f"{ticker_u}_gemini_dr.md",
                f"{ticker_u}_gemini_thesis.md",
                f"{ticker_u}_minimax_summary.md",
                f"{ticker_u}_mimo_summary.md",
                f"{ticker_u}_qwen3.7_summary.md",
                f"{ticker_u}_thesis.md",
            ):
                cand = r_d / alt_name
                if cand.exists():
                    s_cand = cand
                    break
        if not s_cand.exists() and w_d.exists():
            for c_name in (
                f"{ticker_u}_gemini_thesis.md",
                f"{ticker_u}_summary.md",
                f"{ticker_u}_thesis.md",
                f"{ticker_u}_news_research.md",
            ):
                c_p = w_d / c_name
                if c_p.exists():
                    s_cand = c_p
                    break
            if not s_cand.exists():
                for c_p in w_d.glob(f"{ticker_u}_*.md"):
                    if c_p.is_file() and not c_p.name.endswith(("_arbitration.md", "_independent.md", "_independent_thesis.md", "_debate.md", "_news_research.md")):
                        s_cand = c_p
                        break
        if s_cand and s_cand.exists():
            try:
                s_md = s_cand.read_text(encoding="utf-8")
            except Exception:
                pass

        # 3. Independent / Model B
        i_cand = r_d / f"{ticker_u}_independent.md"
        if not i_cand.exists() and w_d.exists():
            c_p = w_d / f"{ticker_u}_independent_thesis.md"
            if c_p.exists():
                i_cand = c_p
        if i_cand and i_cand.exists():
            try:
                i_md = i_cand.read_text(encoding="utf-8")
            except Exception:
                pass

        if a_md and "GATE_ONLY PRE-FILTER" in a_md[:160] and s_md and "GATE_ONLY PRE-FILTER" not in s_md[:160]:
            a_md = None

        # 4. Triage fallback if no reports in rep or raw
        if not s_md and not i_md and not a_md and triage_root.exists():
            triage_cands = [
                triage_root / d_str / "_DEEP_RESEARCH" / f"{ticker_u}_gemini_thesis.md",
                triage_root / d_str / "force" / f"{ticker_u}_gemini_thesis.md",
                triage_root / d_str / f"{ticker_u}_gemini_thesis.md",
                triage_root / d_str / f"{ticker_u}_thesis.md",
            ]
            for tc in triage_cands:
                if tc.exists():
                    try:
                        s_md = tc.read_text(encoding="utf-8")
                        break
                    except Exception:
                        pass
            if not s_md and not i_md and not a_md:
                t_sub = triage_root / d_str
                if t_sub.exists():
                    for tc in t_sub.glob(f"**/{ticker_u}_*.md"):
                        if tc.is_file() and not tc.name.endswith(("_arbitration.md", "_independent.md", "_independent_thesis.md", "_debate.md", "_news_research.md")):
                            try:
                                s_md = tc.read_text(encoding="utf-8")
                                break
                            except Exception:
                                pass

        deb_cand = r_d / f"{safe}_debate.md"
        if deb_cand.exists():
            try:
                deb_md = deb_cand.read_text(encoding="utf-8")
            except Exception:
                pass
        for dj in (
            w_d / f"{safe}_debate_v2.json",
            raw_root / d_str / safe / f"{safe}_debate_v2.json",
            triage_root / d_str / "_DEEP_RESEARCH" / safe / f"{safe}_debate_v2.json",
            triage_root / d_str / "_DEEP_RESEARCH" / f"{safe}_debate_v2.json",
            triage_root / d_str / "force" / safe / f"{safe}_debate_v2.json",
            triage_root / d_str / "force" / f"{safe}_debate_v2.json",
        ):
            if dj.exists():
                try:
                    deb_json = json.loads(dj.read_text(encoding="utf-8"))
                    break
                except Exception:
                    pass
        if deb_json and not deb_md:
            try:
                from src.logic.deep_research.debate import DebateResult, format_debate_markdown

                deb_md = format_debate_markdown(
                    ticker_u,
                    d_str,
                    DebateResult(
                        bull_case=str(deb_json.get("bull_case") or ""),
                        bear_case=str(deb_json.get("bear_case") or ""),
                        bull_rebuttal=str(deb_json.get("bull_rebuttal") or ""),
                        bear_rebuttal=str(deb_json.get("bear_rebuttal") or ""),
                    ),
                ) or None
            except Exception:
                pass

        return s_md, i_md, a_md, deb_md, deb_json

    summary_md, independent_md, arbitration_md, debate_md, debate_json = _read_dossier_files(target_date)

    # Check local research dossier for target date (fast non-blocking, no WAN price fetch)
    local_dossier_md, local_wl = _build_local_research_dossier(target_date, ticker_u, fetch_live_price=False)

    # Fallback to an older date if target_date has no deep research reports
    is_pinned_date = bool(req_date and req_date not in ("latest", "today", "now", "undefined", "null"))
    if not summary_md and not independent_md and not arbitration_md and not (is_pinned_date and debate_md):
        for alt_d in available_dates:
            if alt_d == target_date:
                continue
            alt_s, alt_i, alt_a, alt_deb_md, alt_deb_json = _read_dossier_files(alt_d)
            if alt_s or alt_i or alt_a:
                summary_md, independent_md, arbitration_md = alt_s, alt_i, alt_a
                debate_md, debate_json = alt_deb_md, alt_deb_json
                target_date = alt_d
                local_dossier_md, local_wl = _build_local_research_dossier(target_date, ticker_u, fetch_live_price=False)
                break

    # Do not mirror summary_md into arbitration_md or vice versa.
    # Each report tab (Arbitration, Model A Summary, Model B Independent, Local Triage)
    # maintains its true content so pending states render accurately without misleading the user.

    # Note: If deep reports are missing and only local_dossier_md exists, do NOT mirror it into
    # arbitration_md or summary_md. Each tab maintains its true content so pending states render cleanly.

    # Find newest available charts for this ticker across all dates
    zoom_path = find_chart_path("", ticker_u, "zoom") or find_chart_path(target_date, ticker_u, "zoom")
    plain_path = find_chart_path("", ticker_u, "plain") or find_chart_path(target_date, ticker_u, "plain")

    timeline = []
    for d_str in available_dates:
        t_raw = raw_root / d_str / ticker_u
        t_raw_date = raw_root / d_str
        t_rep = rep_root / d_str

        doc_candidates = [
            t_rep / f"{ticker_u}_arbitration.md",
            t_raw / f"{ticker_u}_arbitration.md",
            t_rep / f"{ticker_u}_summary.md",
            t_raw / f"{ticker_u}_summary.md",
            t_rep / f"{ticker_u}_independent.md",
            t_raw / f"{ticker_u}_independent_thesis.md",
            t_raw / f"{ticker_u}_gemini_thesis.md",
        ]

        chosen_doc = None
        for cand in doc_candidates:
            if cand.exists() and cand.stat().st_size > 250:
                txt_head = cand.read_text(encoding="utf-8")[:400]
                if not txt_head.strip().startswith("<tool_call>"):
                    chosen_doc = cand
                    break

        if not chosen_doc:
            loc_md, loc_wl = _build_local_research_dossier(d_str, ticker_u, fetch_live_price=False)
            if loc_md and loc_wl:
                v = loc_wl.get("verdict", "WATCH")
                c = loc_wl.get("conviction")
                conv_str = f" (Conviction: {c}/10)" if c else ""
                timeline.append({
                    "date": d_str,
                    "spot": loc_wl.get("spot_price"),
                    "verdict": f"{v}{conv_str}",
                    "summary": f"Local triage: {v}.",
                    "has_doc": True,
                })
            continue

        txt = chosen_doc.read_text(encoding="utf-8")

        spot_val = None
        dw_val = load_datawindow(ticker_u, d_str)
        if dw_val:
            for k in ["close", "Close", "last", "Last", "bar_close", "price"]:
                if k in dw_val and dw_val[k]:
                    try:
                        spot_val = float(dw_val[k])
                        break
                    except Exception:
                        pass

        if not spot_val:
            m_spot = re.search(r'(?:Spot Price|Bar close|\bSpot\b|\bClose\b)[\s\*:]+\$?([0-9]+\.[0-9]+)', txt, re.IGNORECASE)
            if m_spot:
                spot_val = float(m_spot.group(1))
            else:
                m_header_spot = re.search(rf'#\s*{ticker_u}\s*\|\s*\$([0-9]+\.[0-9]+)', txt)
                if m_header_spot:
                    spot_val = float(m_header_spot.group(1))

        if not spot_val:
            for other_cand in doc_candidates:
                if other_cand.exists() and other_cand != chosen_doc:
                    o_txt = other_cand.read_text(encoding="utf-8")[:800]
                    m_o_spot = re.search(r'(?:Spot Price|Bar close|\bSpot\b|\bClose\b)[\s\*:]+\$?([0-9]+\.[0-9]+)', o_txt, re.IGNORECASE)
                    if m_o_spot:
                        spot_val = float(m_o_spot.group(1))
                        break
                    m_o_hspot = re.search(rf'#\s*{ticker_u}\s*\|\s*\$([0-9]+\.[0-9]+)', o_txt)
                    if m_o_hspot:
                        spot_val = float(m_o_hspot.group(1))
                        break

        verdict_str = None
        m_json = re.search(r'"verdict":\s*"([^"]+)"', txt)
        if m_json:
            v_raw = m_json.group(1).strip()
            m_conv = re.search(r'"conviction":\s*([0-9]+(?:\.[0-9]+)?)', txt)
            conv_str = f" (Conviction: {m_conv.group(1)}/10)" if m_conv else ""
            verdict_str = f"{v_raw}{conv_str}"

        if not verdict_str:
            m_v = re.search(r'\*\*(?:Final\s+)?Verdict:\*\*\s*([^\n\r]+)', txt)
            if m_v:
                v_line = m_v.group(1).replace("**", "").strip()
                if not v_line.startswith("|") and "Vehicle" not in v_line:
                    v_clean = re.split(r'[\xb7\u2022]', v_line)[0].strip()
                    verdict_str = v_clean[:50]

        if not verdict_str:
            m_tr = re.search(r'\*\*Technical Rating:\*\*\s*([^\n\r·*]+)', txt)
            if m_tr:
                v_tr = m_tr.group(1).strip()
                if not v_tr.startswith("|") and "Vehicle" not in v_tr:
                    verdict_str = v_tr[:40]

        if not verdict_str or verdict_str == "ANALYZED":
            m_eq = re.search(r'\|\s*\*\*Equity(?:\s*\(Shares\))?\*\*\s*\|\s*\*\*?([^\*\|]+)\*\*?\s*\|', txt)
            if m_eq:
                v_eq = m_eq.group(1).strip()
                if "Vehicle" not in v_eq and "Verdict" not in v_eq:
                    verdict_str = v_eq[:40]

        if not verdict_str or verdict_str == "ANALYZED":
            try:
                with get_db() as conn:
                    row = conn.cursor().execute(
                        "SELECT verdict, conviction FROM watch_targets WHERE ticker = ? AND (date = ? OR date LIKE ?)",
                        (ticker_u, d_str, f"{d_str}%")
                    ).fetchone()
                    if row and row["verdict"]:
                        c_str = f" (Conviction: {row['conviction']}/10)" if row["conviction"] else ""
                        verdict_str = f"{row['verdict']}{c_str}"
            except Exception:
                pass

        if not verdict_str:
            verdict_str = "ANALYZED"

        verdict_str = verdict_str.replace("·", "·").strip(" |*·-")
        if "Vehicle" in verdict_str or "Actionable Setup" in verdict_str:
            verdict_str = "STALK"

        # Look for the executive 2-sentence thesis across summary, gemini, or arbitration docs
        summary_cand = None
        for s_cand in [t_rep / f"{ticker_u}_summary.md", t_raw / f"{ticker_u}_summary.md", t_raw / f"{ticker_u}_gemini_thesis.md"]:
            if s_cand.exists() and s_cand.stat().st_size > 200:
                summary_cand = s_cand
                break

        preview_text = None
        text_sources = [txt]
        if summary_cand and summary_cand != chosen_doc:
            try:
                text_sources.insert(0, summary_cand.read_text(encoding="utf-8"))
            except Exception:
                pass

        for src in text_sources:
            m_th = re.search(r'\*\*(?:The\s+)?Thesis in 2 Sentences:\*\*\s*([^\n\r]+(?:\n[^\n\r#]+)?)', src)
            if m_th:
                cand_th = m_th.group(1)
                cand_th = re.sub(r'```[a-zA-Z0-9_:]*[\s\S]*?```', '', cand_th)
                cand_th = cand_th.replace("**", "").replace("__", "").replace("`", "").strip()
                cand_th = re.sub(r'^\s*[\*\-\•]\s*', '', cand_th)
                if len(cand_th) > 20:
                    preview_text = cand_th[:260] + ('...' if len(cand_th) > 260 else '')
                    break

        if not preview_text:
            for src in text_sources:
                src_no_code = re.sub(r'```[a-zA-Z0-9_:]*[\s\S]*?```', '', src)
                m_judge = re.search(r'##\s*[^\n]*?(?:JUDGE|RULING|EXECUTIVE|DIRECTIVE|CASE FOR)[^\n]*\n([\s\S]+?)(?=\n##|\Z)', src_no_code, re.IGNORECASE)
                if m_judge:
                    raw_block = m_judge.group(1)
                    raw_block = re.sub(r'^\s*#+\s*.*$', '', raw_block, flags=re.MULTILINE)
                    raw_block = re.sub(r'^\s*[\*\-\•]\s+', '', raw_block, flags=re.MULTILINE)
                    raw_block = raw_block.replace("**", "").replace("__", "").replace("`", "")
                    lines = [l.strip() for l in raw_block.split('\n') if l.strip() and not l.strip().startswith('{') and not l.strip().startswith('}') and not l.strip().startswith('|')]
                    if lines:
                        cand_block = ' '.join(lines)
                        if len(cand_block) > 20:
                            preview_text = cand_block[:260] + ('...' if len(cand_block) > 260 else '')
                            break

        if not preview_text:
            for src in text_sources:
                src_clean = re.sub(r'```[a-zA-Z0-9_:]*[\s\S]*?```', '', src)
                src_clean = re.sub(r'<tool_call>[\s\S]*?</tool_call>', '', src_clean)
                src_clean = re.sub(r'\{[^\}]+\}', '', src_clean)
                paras = [p.strip() for p in src_clean.split('\n\n') if p.strip()]
                for p in paras:
                    if p.startswith('#') or p.startswith('|') or p.startswith('{'):
                        continue
                    p_clean = re.sub(r'^\s*[\*\-\•]\s+', '', p, flags=re.MULTILINE)
                    p_clean = p_clean.replace("**", "").replace("__", "").replace("`", "").strip()
                    lines = [l.strip() for l in p_clean.split('\n') if l.strip() and not l.strip().startswith('#') and not l.strip().startswith('|')]
                    cand = ' '.join(lines)
                    if len(cand) > 25:
                        preview_text = cand[:260] + ('...' if len(cand) > 260 else '')
                        break
                if preview_text:
                    break

        if preview_text:
            preview_text = preview_text.replace("\ufffd", "–").replace("Â", "").strip()

        timeline.append({
            "date": d_str,
            "spot": spot_val,
            "verdict": verdict_str,
            "preview": preview_text or f"Full research dossier archived for {d_str}.",
            "is_current": (d_str == date),
        })

    # Fast non-blocking resolution for live_price in dossier bundle:
    # 1. Check in-memory quote cache from quote_router (0ms)
    # 2. Check latest recorded price from watch_targets DB (1ms)
    # DO NOT perform synchronous WAN network requests (which block and hang 30s outside market hours or on Schwab timeouts).
    # The client UI immediately queries /api/quote/{ticker} asynchronously in the background.
    live_price = None
    try:
        from src.clients.quote_router import quote_router
        with quote_router._cache_lock:
            cached_q = quote_router._cache_surveillance.get(ticker_u) or quote_router._cache_execution.get(ticker_u)
            if cached_q and cached_q[1] and cached_q[1].last_price > 0:
                live_price = cached_q[1].last_price
    except Exception:
        pass

    if not live_price:
        try:
            with get_db() as conn:
                r = conn.cursor().execute(
                    "SELECT last_price FROM watch_targets WHERE ticker = ? AND last_price > 0 ORDER BY date DESC LIMIT 1",
                    (ticker_u,)
                ).fetchone()
                if r and r["last_price"]:
                    live_price = float(r["last_price"])
        except Exception:
            pass

    watch_levels = None
    for _lf_cand in (
        rep_root / target_date / f"{ticker_u}_watch_levels.json",
        raw_root / target_date / ticker_u / f"{ticker_u}_watch_levels.json",
        raw_root / target_date / f"{ticker_u}_watch_levels.json",
    ):
        if _lf_cand.exists():
            try:
                _cand_wl = json.loads(_lf_cand.read_text(encoding="utf-8"))
                if isinstance(_cand_wl, dict) and str(_cand_wl.get("ticker") or ticker_u).strip().upper() == ticker_u:
                    watch_levels = _cand_wl
                    break
            except Exception:
                pass

    # Extract directly from embedded json:watch_levels in arbitration_md or summary_md
    if not watch_levels:
        for md_txt in [arbitration_md, summary_md]:
            if md_txt:
                m_block = re.search(
                    r"```(?:json)?(?::watch_levels|\s+watch_levels)?\s*(\{[\s\S]*?\"shares_plan\"[\s\S]*?\})\s*```",
                    md_txt,
                )
                if m_block:
                    try:
                        _cand_wl = json.loads(m_block.group(1))
                        if isinstance(_cand_wl, dict) and str(_cand_wl.get("ticker") or ticker_u).strip().upper() == ticker_u:
                            watch_levels = _cand_wl
                            # Persist to raw folder so future lookups are instant
                            save_p = raw_root / target_date / ticker_u / f"{ticker_u}_watch_levels.json"
                            save_p.parent.mkdir(parents=True, exist_ok=True)
                            save_p.write_text(json.dumps(watch_levels, indent=2), encoding="utf-8")
                            break
                    except Exception:
                        pass

    if not watch_levels:
        try:
            with get_db() as conn:
                row = conn.cursor().execute(
                    "SELECT * FROM watch_targets WHERE ticker = ? AND (date = ? OR date LIKE ?) ORDER BY date DESC LIMIT 1",
                    (ticker_u, target_date, f"{target_date}%")
                ).fetchone()
                if not row:
                    row = conn.cursor().execute(
                        "SELECT * FROM watch_targets WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                        (ticker_u,)
                    ).fetchone()
                if row:
                    watch_levels = {
                        "ticker": ticker_u,
                        "date": row["date"] or target_date,
                        "verdict": row["verdict"],
                        "conviction": row["conviction"],
                        "shares_plan": {
                            "entry_zone_low": row["entry_zone_low"],
                            "entry_zone_high": row["entry_zone_high"],
                            "tactical_stop": row["tactical_stop"],
                            "target_1": row["target_1"],
                            "target_2": row["target_2"],
                        },
                        "options_plan": {
                            "actionable": bool(row["options_actionable"]),
                            "structure": row["options_structure"],
                            "summary": row["options_summary"],
                            "max_loss": row["options_max_loss"],
                            "max_profit": row["options_max_profit"],
                        },
                        "invalidation": {
                            "condition": row["invalidation_rule"],
                            "price_level": row["tactical_stop"],
                        },
                        "status": row["status"],
                    }
        except Exception:
            pass

    user_position = None
    try:
        from src.tracking.schwab_portfolio_manager import get_held_equity_map

        held_map = get_held_equity_map() or {}
        held_eq = held_map.get(ticker_u) or (held_map.get("GOOGL") if ticker_u == "GOOG" else None)
        if held_eq and (float(held_eq.get("quantity") or 0.0) > 0 or int(held_eq.get("pmcc_lots") or 0) >= 1):
            user_position = {
                "has_position": True,
                "source": "SCHWAB",
                "ticker": ticker_u,
                "side": "LONG",
                "quantity": held_eq["quantity"],
                "average_price": held_eq["avg_price"],
                "cc_lot_avg_price": held_eq.get("cc_lot_avg_price") or held_eq["avg_price"],
                "blended_average_price": held_eq["avg_price"],
                "market_value": held_eq["market_value"],
                "unrealized_pnl": held_eq["unrealized_pnl"],
                "unrealized_pnl_pct": held_eq["unrealized_pnl_pct"],
                "portfolio_weight_pct": held_eq.get("portfolio_weight_pct", 0.0),
                "deliverable_cc_lots": held_eq.get("deliverable_cc_lots", 0),
                "open_short_calls": held_eq.get("open_short_calls", 0),
                "available_cc_lots": held_eq.get("available_cc_lots", 0),
                "pmcc_lots": held_eq.get("pmcc_lots", 0),
                "pmcc_legs": held_eq.get("pmcc_legs", []),
                "accounts": held_eq.get("accounts", []),
                "short_call_legs": held_eq.get("short_call_legs", []),
            }
    except Exception as pe:
        logger.debug(f"Could not resolve Schwab position for {ticker_u}: {pe}")

    if not arbitration_md and not summary_md and not independent_md:
        if not local_dossier_md:
            local_dossier_md, local_wl = _build_local_research_dossier(target_date, ticker_u, fetch_live_price=False)
        if local_dossier_md:
            if not watch_levels and local_wl:
                watch_levels = local_wl
        elif watch_levels:
            sp = watch_levels.get("shares_plan") or {}
            op = watch_levels.get("options_plan") or {}
            v = watch_levels.get("verdict") or "WATCH"
            c = watch_levels.get("conviction") or "--"
            ez_l = sp.get("entry_zone_low")
            ez_h = sp.get("entry_zone_high")
            stop = sp.get("tactical_stop")
            t1 = sp.get("target_1")
            t2 = sp.get("target_2")
            opt_str = op.get("summary") or op.get("structure") or "Pullback trade only"
            lines = [
                f"# {ticker_u} | TACTICAL RADAR & WATCH DOSSIER ({target_date})\n",
                f"> **System Verdict**: **{v}** | **Conviction Score**: **{c}/10**\n",
                "### 🎯 Structured Levels",
            ]
            if ez_l is not None and ez_h is not None:
                lines.append(f"- **Entry Zone**: ${float(ez_l):.2f} – ${float(ez_h):.2f}")
            if stop is not None:
                lines.append(f"- **Tactical Invalidation Floor (Stop)**: ${float(stop):.2f}")
            if t1 is not None:
                lines.append(f"- **Target 1**: ${float(t1):.2f}")
            if t2 is not None:
                lines.append(f"- **Target 2**: ${float(t2):.2f}")
            lines.append(f"\n### 🛡️ Recommended Strategy\n{opt_str}\n")
            lines.append("---\n*Multi-model deep research narrative pending. Local triage and interactive Copilot are active.*")
            local_dossier_md = "\n".join(lines)
        else:
            local_dossier_md = (
                f"# {ticker_u} | LOCAL RESEARCH DOSSIER ({target_date})\n\n"
                f"No archived report or local research found for **{ticker_u}**.\n\n"
                f"👉 Use the interactive **AI Dossier Copilot** on the right to fetch live quotes, inspect options chains, or trigger fresh analysis."
            )
    else:
        # Deep research reports exist on disk! Also ensure local_dossier_md is populated
        if not local_dossier_md:
            local_dossier_md, local_wl = _build_local_research_dossier(target_date, ticker_u, fetch_live_price=False)

    if not watch_levels:
        if local_wl:
            watch_levels = local_wl
        else:
            _, local_wl = _build_local_research_dossier(target_date, ticker_u, fetch_live_price=False)
            if local_wl:
                watch_levels = local_wl

    # Extract spot_price (report bar close — NEVER substitute resting limit entry_zone as spot_price,
    # which corrupted header % change and cold-quote dual-lens R:R).
    spot_price = None
    if watch_levels:
        spot_price = watch_levels.get("spot_price")
    if not spot_price:
        rep_json_file = rep_root / target_date / f"{ticker_u}_report.json"
        if rep_json_file.exists():
            try:
                _rj = json.loads(rep_json_file.read_text(encoding="utf-8"))
                spot_price = float((_rj.get("as_of") or {}).get("close") or 0) or None
            except Exception:
                pass
    if not spot_price:
        for _dwp in (
            raw_root / target_date / ticker_u / f"{ticker_u}_datawindow.json",
            raw_root / target_date / f"{ticker_u}_datawindow.json",
            config.BASE_DIR / "data" / "triage" / target_date / "force" / ticker_u / f"{ticker_u}_datawindow.json",
            config.BASE_DIR / "data" / "triage" / target_date / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_datawindow.json",
        ):
            if _dwp.exists():
                try:
                    _dwd = json.loads(_dwp.read_text(encoding="utf-8"))
                    spot_price = float(_dwd.get("close") or _dwd.get("Close") or 0) or None
                    if spot_price:
                        break
                except Exception:
                    pass

    # Check if real multi-model deep research exists for target_date
    has_deep = bool(
        (summary_md and not summary_md.startswith(f"# {ticker_u} | LOCAL RESEARCH DOSSIER"))
        or (independent_md and not independent_md.startswith(f"# {ticker_u} | LOCAL RESEARCH DOSSIER"))
        or (arbitration_md and not arbitration_md.startswith(f"# {ticker_u} | LOCAL RESEARCH DOSSIER") and not arbitration_md.startswith(f"# {ticker_u} | TACTICAL RADAR"))
    )

    trade_ideas = []
    index_setup_payload = None
    try:
        effective_spot = float(live_price or spot_price or 0.0)
    except (TypeError, ValueError):
        effective_spot = 0.0
    try:
        from src.logic.trade_ideas_generator import generate_trade_ideas_for_target
        if watch_levels:
            sp = watch_levels.get("shares_plan") or {}
            op = watch_levels.get("options_plan") or {}
            om = watch_levels.get("options_menu") or {}
            lv_used = om.get("levels_used") or {}
            t_sp = om.get("tactical_spread") or {}
            cc_m = om.get("covered_call") or {}
            opt_summary = (
                op.get("summary")
                or t_sp.get("summary")
                or (om.get("leaps") or {}).get("summary")
                or (cc_m.get("summary") if cc_m.get("structure") == "COVERED_CALL" else None)
                or op.get("structure")
            )
            opt_struct = (
                op.get("structure")
                or t_sp.get("structure")
                or (cc_m.get("structure") if cc_m.get("structure") == "COVERED_CALL" else None)
                or "Bull Call Spread"
            )
            opt_r = op.get("r_at_t1") if op.get("r_at_t1") is not None else t_sp.get("r_at_t1")
            eff_stop = sp.get("tactical_stop") or lv_used.get("stop")
            eff_t1 = sp.get("target_1") or lv_used.get("t1")
            target_dict = {
                "ticker": ticker_u,
                "last_price": effective_spot,
                "entry_type": sp.get("entry_type"),
                "entry_max": sp.get("entry_max"),
                "breakout_level": sp.get("breakout_level"),
                "breakout_stop": sp.get("breakout_stop"),
                "entry_zone_low": sp.get("entry_zone_low"),
                "entry_zone_high": sp.get("entry_zone_high"),
                "tactical_stop": eff_stop,
                "target_1": eff_t1,
                "target_2": sp.get("target_2"),
                "verdict": watch_levels.get("verdict"),
                "judge_verdict": watch_levels.get("judge_verdict"),
                "options_summary": opt_summary,
                "options_structure": opt_struct,
                "options_r_at_t1": opt_r,
                "parsed_json": watch_levels,
            }
            trade_ideas = generate_trade_ideas_for_target(target_dict, position=user_position)
        elif user_position:
            trade_ideas = generate_trade_ideas_for_target(
                {"ticker": ticker_u, "last_price": effective_spot},
                position=user_position,
            )

        # For Big-4 Index ETFs + SPX cash index, prepend live 0DTE Condor + Intraday + Swing setups from Index Engine
        if ticker_u in ("SPY", "QQQ", "IWM", "SMH", "SPX"):
            from src.logic.index_trade_engine import get_index_setup

            index_setup_payload = get_index_setup(ticker_u, spot=effective_spot)
            if index_setup_payload:
                idx_cards = []
                for idx_i, tr in enumerate(index_setup_payload.get("active_trades") or []):
                    is_live = tr.get("state") in ("TRIGGERED", "RE_ARMED")
                    legs_sfx = f" · {tr['legs_text']}" if tr.get("legs_text") else ""
                    _meas = tr.get("measurement") or {}
                    _m_badge = _meas.get("badge") or ("MEASURED" if tr.get("measured") else "FWD LOG")
                    idx_cards.append({
                        "id": f"idx_engine_{idx_i}",
                        "category": f"{tr.get('horizon', '0DTE')} INDEX ENGINE · {_m_badge}",
                        "badge": f"{tr.get('state')} {tr.get('side') or ''}".strip(),
                        "color": "emerald" if (is_live and tr.get("side") == "LONG") else (
                            "cyan" if tr.get("side") == "CONDOR" else ("rose" if tr.get("side") == "SHORT" else "blue")
                        ),
                        "title": f"{ticker_u} {tr.get('structure')}{legs_sfx}",
                        "action": f"{tr.get('why') or ''} ({tr.get('time_box') or 'RTH'})".strip(),
                        "metrics": f"E: {tr.get('entry_text') or '–'} | S: {tr.get('stop_text') or '–'} | T: {tr.get('target_text') or '–'}"
                                   + (f" | {tr['pricing_text']}" if tr.get("pricing_text") else ""),
                        "rationale": tr.get("why") or "Big-4 Index Trade Engine",
                    })
                if idx_cards:
                    trade_ideas = idx_cards + trade_ideas
    except Exception as te:
        logger.debug(f"Could not generate trade ideas for {ticker_u}: {te}")

    dual_lens = _build_dual_lens_decision(ticker_u, live_price or spot_price, watch_levels)

    result_payload = {
        "ticker": ticker_u,
        "date": target_date,
        "live_price": live_price,
        "spot_price": spot_price,
        "user_position": user_position,
        "dual_lens": dual_lens,
        "trade_ideas": trade_ideas,
        "index_setup": index_setup_payload,
        "available_dates": available_dates,
        "historical_timeline": timeline,
        "summary_md": summary_md,
        "independent_md": independent_md,
        "arbitration_md": arbitration_md,
        "debate_md": debate_md,
        "debate_json": debate_json,
        "local_dossier_md": local_dossier_md,
        "has_local_dossier": bool(local_dossier_md),
        "has_deep_research": has_deep,
        "default_tab": "local" if (local_dossier_md and not has_deep) else "arb",
        "watch_levels": watch_levels,
        "has_zoom_chart": zoom_path is not None,
        "has_plain_chart": plain_path is not None,
        "has_report_json": (rep_root / target_date / f"{ticker_u.replace(':', '_')}_report.json").exists(),
        "zoom_chart_url": f"/api/charts/{_chart_date(zoom_path)}/{ticker_u}/zoom" if zoom_path else None,
        "plain_chart_url": f"/api/charts/{_chart_date(plain_path)}/{ticker_u}/plain" if plain_path else None,
    }

    _REPORT_BUNDLE_CACHE[cache_key] = (now_ts, result_payload)
    return result_payload


def _build_dual_lens_decision(
    ticker: str,
    live_price: Optional[float],
    watch_levels: Optional[Dict[str, Any]] = None,
    report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build side-by-side Dual-Lens trade decisions:
      1. without_position ('Standalone / Fresh Capital' — never suppressed by MANAGE mode!)
      2. with_position ('With Your Schwab Position' — core hold rule, portfolio %, & 100-sh CC lot math)
    """
    import math
    from src.logic.layered_entry import build_layers

    sym = str(ticker or "").upper().strip()
    wl = watch_levels or {}
    if not wl:
        try:
            rep_root = config.BASE_DIR / "reports"
            cands = sorted(rep_root.glob(f"202*/{sym.replace(':', '_')}_watch_levels.json"), reverse=True) if rep_root.exists() else []
            if cands:
                wl = json.loads(cands[0].read_text(encoding="utf-8")) or {}
        except Exception:
            wl = {}

    sp = (wl.get("shares_plan") or {}) if isinstance(wl, dict) else {}
    om_lv = ((wl.get("options_menu") or {}).get("levels_used") or {}) if isinstance(wl, dict) else {}
    op = (wl.get("options_plan") or {}) if isinstance(wl, dict) else {}

    px = float(live_price or wl.get("spot_price") or 0.0)
    if px <= 0:
        try:
            from src.tracking.execution_validator import get_bars_since_date
            from datetime import timedelta
            dfb = get_bars_since_date(sym, (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d"), allow_network=False)
            if dfb is not None and not dfb.empty:
                px = float(dfb["Close"].iloc[-1])
        except Exception:
            px = 0.0

    sa_p = (wl.get("standalone_plan") or {}) if isinstance(wl, dict) else {}
    stop = float(sp.get("tactical_stop") or sa_p.get("tactical_stop") or om_lv.get("stop") or 0.0)
    t1 = float(sp.get("target_1") or sa_p.get("target_1") or om_lv.get("t1") or 0.0)
    t2 = float(sp.get("target_2") or sa_p.get("target_2") or 0.0)
    atr = float(wl.get("atr14") or (px * 0.028 if px > 0 else 0.0))
    ez_l = float(sp.get("entry_zone_low") or sa_p.get("entry_zone_low") or 0.0)
    ez_h = float(sp.get("entry_zone_high") or sa_p.get("entry_zone_high") or 0.0)
    is_short = str(wl.get("side") or sp.get("side") or "LONG").upper() == "SHORT" or (0 < t1 < stop)

    verdict_wl = str(wl.get("verdict") or "").upper()
    is_manage_wl = bool(
        str(wl.get("kind") or "").upper() == "MANAGE"
        or str(wl.get("status") or "").upper() == "IN_TRADE"
        or verdict_wl in ("HOLD", "TRIM", "EXIT")
    )
    gate_reasons_wl = wl.get("gate_reasons") or wl.get("contract_failures") or []
    standalone_gate_failed = bool(
        (not is_manage_wl and (wl.get("level_gate_rejected") or "CASH_SKIP" in verdict_wl or "AVOID" in verdict_wl))
        or sa_p.get("standalone_gate_passed") is False
    )

    # 1. Reconstruct Standalone Entry Zone only when MANAGE mode zeroed entry_zone_low/high (never on gate-rejected non-held runs!)
    reconstructed = False
    if is_manage_wl and not is_short and (ez_l <= 0 or ez_h <= 0) and px > 0 and stop > 0 and t1 > stop and px > stop:
        reconstructed = True
        rr2_ceil = round((t1 + 2.0 * stop) / 3.0, 2)
        eff_hi = min(round(px - 0.15 * atr, 2), rr2_ceil) if rr2_ceil > stop + 0.5 * atr else round((px + stop) / 2.0, 2)
        eff_lo = round(max(stop + max(0.75 * atr, 0.015 * px), eff_hi - 0.55 * atr), 2)
        if stop < eff_lo <= eff_hi:
            ez_l, ez_h = eff_lo, eff_hi

    if is_short:
        rr_mkt = round((px - t1) / (stop - px), 2) if (stop > px > t1 > 0) else None
        rr_mkt_t2 = round((px - t2) / (stop - px), 2) if (stop > px > t2 > 0) else None
        if px > 0 and ez_l > 0 and ez_l < px and (rr_mkt is None or rr_mkt < 2.0):
            rr2_short_flr = round((t1 + 2.0 * stop) / 3.0, 2) if (stop > t1 > 0) else 0.0
            clamped_lo = max(ez_l, rr2_short_flr, round(px + 0.05, 2))
            if clamped_lo <= ez_h and clamped_lo < stop:
                ez_l = clamped_lo
            elif ez_h < px:
                ez_l = ez_h = 0.0
        rr_zone = round((ez_l - t1) / (stop - ez_l), 2) if (stop > ez_l > t1 > 0) else None
        lay = None
    else:
        rr_mkt = round((t1 - px) / (px - stop), 2) if (px > stop > 0 and t1 > px) else None
        rr_mkt_t2 = round((t2 - px) / (px - stop), 2) if (px > stop > 0 and t2 > px) else None
        # Never place a resting buy limit above live spot:
        # - If R:R at live >= 2.0 and spot <= ez_h, cap ez_h at spot -> EXECUTE NOW @ spot.
        # - If R:R at live < 2.0 and ez_h >= spot (e.g. AMZN $252.29 > live $251.50), clamp ez_h to <= min(spot - 0.05, 2.0R ceiling).
        if px > 0 and ez_h >= px:
            if rr_mkt is not None and rr_mkt >= 2.0 and not standalone_gate_failed:
                ez_h = round(px, 2)
                ez_l = round(min(ez_l, ez_h), 2) if ez_l > 0 else ez_h
            else:
                rr2_ceil_c = round((t1 + 2.0 * stop) / 3.0, 2) if (t1 > stop > 0) else 0.0
                clamped_hi = min(ez_h, rr2_ceil_c, round(px - 0.05, 2)) if rr2_ceil_c > 0 else round(px - 0.05, 2)
                if ez_l > 0 and stop < ez_l <= clamped_hi:
                    ez_h = clamped_hi
                    if standalone_gate_failed and is_manage_wl and (t1 - ez_h) / (ez_h - stop) >= 2.0 - 1e-9:
                        standalone_gate_failed = False
                else:
                    ez_l = ez_h = 0.0
        rr_zone = round((t1 - ez_h) / (ez_h - stop), 2) if (ez_h > stop > 0 and t1 > ez_h) else None
        lay = None
        orig_lay = sp.get("layers") if isinstance(sp.get("layers"), dict) else None
        if (
            orig_lay
            and not is_manage_wl
            and not reconstructed
            and abs(ez_l - float(sp.get("entry_zone_low") or 0.0)) < 0.01
            and abs(ez_h - float(sp.get("entry_zone_high") or 0.0)) < 0.01
        ):
            lay = orig_lay
        elif px > 0 and stop > 0 and ez_l > 0 and ez_h > 0 and stop < ez_l <= ez_h < t1 and px < t1:
            # Align rr_min=2.0 with sa_verdict so <2.0R setups emit LIMIT rungs only (never a contradictory MARKET rung!)
            lay = build_layers(px, ez_l, ez_h, stop, t1, atr, 500.0, rr_min=2.0, pyramid=True)

    rp = report if isinstance(report, dict) else {}
    xe = rp.get("ex_earnings") if isinstance(rp.get("ex_earnings"), dict) else {}
    veto_lbl = str(rp.get("veto") or wl.get("veto") or "").upper()
    if veto_lbl == "EVENT_RISK" and not is_manage_wl and not reconstructed and stop > 0 and t1 > 0 and ez_h <= 0:
        # The contract anchored a stop and targets but withheld a resting entry because the print is the
        # binding risk: say that with the real levels instead of a generic gate rejection or a re-run prompt.
        sa_verdict = "NO RESTING ENTRY — EVENT RISK"
        sa_summary = (
            f"Anchored levels: stop ${stop:.2f}, T1 ${t1:.2f}" + (f", T2 ${t2:.2f}" if t2 else "") + ". "
            + "The entry re-arms once the print resolves — "
            + (f"ex-earnings lane says {xe.get('verdict')}"
               + (f": {xe.get('read')}" if xe.get("read") else " — no bindable no-earnings entry.")
               if xe.get("verdict") else "re-run research for a post-print entry zone.")
        )
        lay = None
    elif standalone_gate_failed and not reconstructed:
        why_rej = str(gate_reasons_wl[0]) if gate_reasons_wl and not is_manage_wl else f"Zone R:R {rr_zone or 0:.2f}R / stop geometry below desk floor"
        sa_verdict = "AVOID — GATE REJECTED"
        sa_summary = f"Standalone fresh-capital gate rejected ({why_rej}); levels shown for reference only."
        lay = None
    elif is_short and stop > 0 and px >= stop:
        sa_verdict = "INVALIDATED — STOP BREACHED"
        sa_summary = f"Spot ${px:.2f} breached short invalidation ${stop:.2f}; stand aside until fresh levels form."
    elif is_short and t1 > 0 and 0 < px <= t1:
        sa_verdict = "TARGET 1 REACHED — DO NOT CHASE"
        sa_summary = f"Spot ${px:.2f} already reached downside T1 ${t1:.2f}; do not initiate new shorts here."
    elif is_short and rr_mkt is not None:
        sa_verdict = "BEAR PUT SPREAD (R:R >= 2.0)" if rr_mkt >= 2.0 else "SHORT ON RALLY TO ZONE"
        sa_summary = f"Short setup @ ${px:.2f}: {rr_mkt:.2f}R to downside T1 ${t1:.2f} against stop ${stop:.2f} (defined-risk puts only)."
    elif not is_short and stop > 0 and 0 < px <= stop:
        sa_verdict = "INVALIDATED — STOP BREACHED"
        sa_summary = f"Spot ${px:.2f} is at/below stop ${stop:.2f}; stand aside until structure re-bases."
    elif not is_short and t1 > 0 and px >= t1:
        sa_verdict = "TARGET 1 REACHED — DO NOT CHASE"
        sa_summary = f"Spot ${px:.2f} already reached T1 ${t1:.2f}" + (f" ({rr_mkt_t2:.2f}R left to T2 ${t2:.2f})." if rr_mkt_t2 else "; wait for pullback or re-arm.")
    elif (
        rr_mkt is not None
        and rr_mkt >= 2.0
        and (is_manage_wl or verdict_wl.startswith("ENTER") or (ez_h > 0 and px <= ez_h + 0.01))
        and str((lay or {}).get("mode") or "") != "LIMITS_ONLY"
    ):
        sa_verdict = "EXECUTE NOW (R:R >= 2.0)"
        sa_summary = f"Execute now @ ${px:.2f} (market / marketable limit <= ${px:.2f}): clears {rr_mkt:.2f}R to T1 ${t1:.2f} against stop ${stop:.2f}."
    elif rr_zone is not None and rr_zone < 2.0:
        sa_verdict = "STAND ASIDE — SUB-2.0R ZONE"
        sa_summary = f"Zone ${ez_l:.2f}–${ez_h:.2f} offers only {rr_zone:.2f}R to T1 ${t1:.2f} against stop ${stop:.2f} (< 2.0R floor); do not chase."
        lay = None
    elif ez_h > 0 and px > 0 and ez_l <= px <= ez_h:
        sa_verdict = "IN BUY ZONE — SCALE TRANCHE L1"
        sa_summary = f"Spot ${px:.2f} is inside entry zone ${ez_l:.2f}–${ez_h:.2f} ({rr_mkt or rr_zone or 0:.2f}R to T1 ${t1:.2f})."
    elif not is_short and ez_h > 0 and stop > 0 and t1 > ez_h:
        t2_note = f" ({rr_mkt_t2:.2f}R to T2 ${t2:.2f})" if rr_mkt_t2 else ""
        sa_verdict = "BUY ON PULLBACK / PYRAMID LIMITS"
        sa_summary = (
            f"At ${px:.2f}, immediate R:R to T1 ${t1:.2f} is {rr_mkt or 0:.2f}R{t2_note}. "
            f"Work resting pyramid limits at ${ez_l:.2f}–${ez_h:.2f} ({rr_zone or 0:.2f}R+ to T1, stop ${stop:.2f})."
        )
    elif stop > 0 and t1 > 0:
        # Levels anchored but no entry zone for a non-event reason (setup not armed yet).
        sa_verdict = "NO RESTING ENTRY — AWAIT SETUP"
        sa_summary = (
            f"Anchored levels: stop ${stop:.2f}, T1 ${t1:.2f}" + (f", T2 ${t2:.2f}" if t2 else "") + ". "
            + (f"ex-earnings lane says {xe.get('verdict')}"
               + (f": {xe.get('read')}" if xe.get("read") else " — no bindable no-earnings entry.")
               if xe.get("verdict") else "Re-run research for a post-print entry zone.")
        )
    else:
        sa_verdict = "STAND ASIDE / AWAIT LEVELS"
        sa_summary = "No entry, stop or target anchored yet — re-run Deep Research for levels."

    without_pos = {
        "verdict": sa_verdict,
        "summary": sa_summary,
        "reconstructed_from_manage": reconstructed,
        "entry_zone_low": round(ez_l, 2) if ez_l > 0 else None,
        "entry_zone_high": round(ez_h, 2) if ez_h > 0 else None,
        "stop": round(stop, 2) if stop > 0 else None,
        "target_1": round(t1, 2) if t1 > 0 else None,
        "target_2": round(t2, 2) if t2 > 0 else None,
        "rr_at_market": rr_mkt,
        "rr_to_t2": rr_mkt_t2,
        "rr_at_zone": rr_zone,
        "tranches": (lay or {}).get("tranches") or [],
        "options_alternative": op.get("summary") if op else None,
    }

    pos_path = config.BASE_DIR / "data" / "schwab_positions_last.json"
    tot_port = 0.0
    tot_sh = 0.0
    cost_sum = 0.0
    mkt_sum = 0.0
    accts_out = []
    if pos_path.exists():
        try:
            pdata = json.loads(pos_path.read_text(encoding="utf-8")) or {}
            accts = pdata.get("accounts") or []
            tot_port = float(pdata.get("total_liquidation_value") or sum(float(a.get("liquidation_value") or 0) for a in accts))
            mm_syms = {"SWVXX", "SNVXX", "SNOXX", "SPAXX", "SGOV", "BIL"}
            for a in accts:
                cash = float(a.get("cash_balance") or 0.0)
                mm_val = sum(float(p.get("market_value") or 0.0) for p in (a.get("positions") or []) if str(p.get("symbol") or "").upper() in mm_syms)
                for p in (a.get("positions") or []):
                    psym = str(p.get("symbol") or "").upper()
                    if psym == sym or (sym in ("GOOGL", "GOOG") and psym in ("GOOGL", "GOOG")):
                        q = float(p.get("quantity") or 0.0)
                        avg_c = float(p.get("average_price") or 0.0)
                        mv = float(p.get("market_value") or (q * px))
                        if q > 0:
                            tot_sh += q
                            cost_sum += q * avg_c
                            mkt_sum += mv
                            nxt_100 = math.ceil(q / 100.0) * 100 if (q % 100) != 0 else int(q) + 100
                            gap_100 = round(nxt_100 - q, 4)
                            accts_out.append({
                                "account": a.get("account_number"),
                                "shares": round(q, 4),
                                "avg_cost": round(avg_c, 2),
                                "market_value": round(mv, 2),
                                "dry_powder_usd": round(cash + mm_val, 2),
                                "next_cc_lot_target": int(nxt_100),
                                "shares_to_next_cc_lot": gap_100,
                                "cost_to_next_cc_lot_usd": round(gap_100 * (px or avg_c), 2),
                            })
        except Exception:
            pass

    if not accts_out:
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map

            hm = get_held_equity_map() or {}
            heq = hm.get(sym) or (hm.get("GOOGL") if sym == "GOOG" else None)
            if heq and float(heq.get("quantity") or 0.0) > 0:
                tot_sh = float(heq["quantity"])
                cost_sum = tot_sh * float(heq.get("avg_price") or 0.0)
                mkt_sum = float(heq.get("market_value") or (tot_sh * px))
                if heq.get("portfolio_weight_pct"):
                    tot_port = mkt_sum / (float(heq["portfolio_weight_pct"]) / 100.0)
                for a in (heq.get("accounts") or []):
                    q = float(a.get("quantity") or 0.0)
                    avg_c = float(a.get("average_price") or 0.0)
                    nxt_100 = math.ceil(q / 100.0) * 100 if (q % 100) != 0 else int(q) + 100
                    gap_100 = round(nxt_100 - q, 4)
                    accts_out.append({
                        "account": a.get("account"),
                        "shares": round(q, 4),
                        "avg_cost": round(avg_c, 2),
                        "market_value": round(float(a.get("market_value") or (q * px)), 2),
                        "dry_powder_usd": 0.0,
                        "cc_lots": int(q // 100),
                        "next_cc_lot_target": int(nxt_100),
                        "shares_to_next_cc_lot": gap_100,
                        "cost_to_next_cc_lot_usd": round(gap_100 * (px or avg_c), 2),
                    })
        except Exception:
            pass

    if tot_sh > 0:
        w_avg = round(cost_sum / tot_sh, 2) if tot_sh > 0 else 0.0
        eff_mv = round(tot_sh * px, 2) if px > 0 else round(mkt_sum, 2)
        unrl_pnl = round(eff_mv - cost_sum, 2)
        unrl_pct = round((eff_mv - cost_sum) / cost_sum * 100.0, 1) if cost_sum > 0 else 0.0
        wt_pct = round(eff_mv / tot_port * 100.0, 1) if tot_port > 0 else 0.0
        is_core = bool(wt_pct >= 10.0 or sym in ("GOOGL", "GOOG", "AMZN", "MSFT", "AAPL", "META", "NVDA"))
        top_a = max(accts_out, key=lambda x: x["shares"]) if accts_out else None
        lot_note = ""
        if top_a and 0 < top_a["shares_to_next_cc_lot"] <= 40:
            dp_txt = f" vs ${top_a['dry_powder_usd']:,.0f} dry powder" if top_a.get("dry_powder_usd", 0) > 0 else ""
            lot_note = (
                f" Adding +{top_a['shares_to_next_cc_lot']:.2f} sh (~${top_a['cost_to_next_cc_lot_usd']:,.0f}"
                f"{dp_txt}) in {top_a['account']} rounds to "
                f"{top_a['next_cc_lot_target']} sh ({top_a['next_cc_lot_target']//100} covered-call lots)."
            )
        om_dl = (wl.get("options_menu") or {}) if isinstance(wl, dict) else {}
        cc_m_dl = om_dl.get("covered_call") or {}
        cc_w_dl = om_dl.get("weekly_covered_call") or {}
        cc_ticket_dl = cc_m_dl.get("summary") if cc_m_dl.get("structure") == "COVERED_CALL" else None
        cc_weekly_dl = cc_w_dl.get("summary") if cc_w_dl.get("structure") == "COVERED_CALL" else None
        deliv_lots_dl = sum(int(float(a.get("shares") or 0) // 100) for a in accts_out) if accts_out else int(tot_sh // 100)
        cc_ticket_lots_dl = int(cc_m_dl.get("contracts") or cc_w_dl.get("contracts") or deliv_lots_dl or 1)
        has_zone = ez_l > 0 and ez_h > 0 and not standalone_gate_failed and (rr_zone is None or rr_zone >= 2.0 - 1e-9)
        can_exec_now = bool(not is_short and rr_mkt is not None and rr_mkt >= 2.0 and not standalone_gate_failed and (not ez_h or px <= ez_h + 0.01))
        rr2_hint = round((t1 + 2.0 * stop) / 3.0, 2) if (not is_short and t1 > stop > 0) else 0.0
        wait_txt = (
            f"await pullback <= ${rr2_hint:.2f} (2.0R ceiling, below live ${px:.2f}) before adding"
            if (rr2_hint > stop > 0 and px > rr2_hint)
            else "hold without adding at market until fresh 2.0R+ pullback levels form"
        )
        rr_zone_txt = f"{rr_zone:.2f}R" if rr_zone is not None else "R:R unmeasured"
        if wt_pct >= 25.0:
            wp_verdict = "HOLD CORE · EXECUTE ADD NOW" if can_exec_now else "HOLD CORE · SELECTIVE PULLBACK ADD ONLY"
            add_txt = (
                f"live ${px:.2f} already clears {rr_mkt:.2f}R — execute selective add now (<= ${px:.2f})"
                if can_exec_now else
                (f"only add via pullback limits below spot (${ez_l:.2f}–${ez_h:.2f}, {rr_zone_txt})" if has_zone else wait_txt)
            )
            wp_summary = (
                f"You hold {tot_sh:.2f} sh @ ${w_avg:.2f} (${eff_mv:,.0f} = {wt_pct:.1f}% of portfolio, "
                f"{'+' if unrl_pnl >= 0 else ''}${unrl_pnl:,.0f} / {unrl_pct:+.1f}%). "
                f"Core compounder rule: DO NOT trim unless business fundamentals break; because weight is {wt_pct:.1f}%, "
                f"{add_txt}.{lot_note}"
            )
        else:
            if can_exec_now:
                wp_verdict = "HOLD CORE · EXECUTE ADD NOW" if is_core else "MANAGE POSITION · EXECUTE ADD NOW"
                acc_txt = f"execute add now @ ${px:.2f} ({rr_mkt:.2f}R to T1 ${t1:.2f}, stop ${stop:.2f})"
            elif has_zone:
                wp_verdict = "HOLD CORE · ACCUMULATE ON PULLBACK" if is_core else "MANAGE POSITION · LIMIT BELOW SPOT"
                acc_txt = f"rest pullback limits below live spot in ${ez_l:.2f}–${ez_h:.2f} ({rr_zone_txt} to T1 ${t1:.2f})"
            else:
                wp_verdict = "HOLD CORE" if is_core else "MANAGE POSITION"
                acc_txt = wait_txt
            wp_summary = (
                f"You hold {tot_sh:.2f} sh @ ${w_avg:.2f} (${eff_mv:,.0f} = {wt_pct:.1f}% of portfolio, "
                f"{'+' if unrl_pnl >= 0 else ''}${unrl_pnl:,.0f} / {unrl_pct:+.1f}%). "
                f"Hold core unless thesis breaks; {acc_txt}.{lot_note}"
            )
        if is_core and str((wl or {}).get("verdict") or "").upper() == "TRIM":
            wp_summary += " Contract flagged TRIM, overridden by the core-compounder non-trim rule (no tax-triggering share trim at chart resistance)."
        with_pos = {
            "held": True,
            "is_core_compounder": is_core,
            "verdict": wp_verdict,
            "summary": wp_summary,
            "total_shares": round(tot_sh, 4),
            "avg_cost": w_avg,
            "market_value": eff_mv,
            "unrealized_pnl": unrl_pnl,
            "unrealized_pct": unrl_pct,
            "portfolio_weight_pct": wt_pct,
            "deliverable_cc_lots": deliv_lots_dl,
            "cc_ticket_lots": cc_ticket_lots_dl,
            "covered_call_ticket": cc_ticket_dl,
            "weekly_covered_call_ticket": cc_weekly_dl,
            "accounts": accts_out,
        }
    else:
        with_pos = {
            "held": False,
            "is_core_compounder": False,
            "verdict": "NO SCHWAB POSITION HELD",
            "summary": "You hold 0 shares in Schwab — execute directly from the Standalone Fresh-Capital plan.",
            "total_shares": 0.0,
            "accounts": [],
        }

    return {"without_position": without_pos, "with_position": with_pos}


@router.post("/api/research/backfill-idle")
def trigger_idle_gpu_backfill(max_enqueue: int = 2):
    """Manually or programmatically enqueue top unresearched/stale tickers onto idle local GPU slots."""
    from src.ui.services.research_queue import backfill_idle_gpu_queue, dispatch_next_queued_job
    added = backfill_idle_gpu_queue(max_enqueue=max(1, min(int(max_enqueue), 10)), _allow_test=True)
    if added:
        dispatch_next_queued_job()
    return {"success": True, "enqueued": added, "count": len(added)}


def _clear_completed_earnings_binary(ticker: str, rep: dict, now_et=None) -> None:
    """Clear stale pre-earnings binary fields on a frozen report once that print has landed, and flag
    the counterfactual no-earnings lane (ex_earnings) as now active."""
    em = rep.get("earnings")
    if not isinstance(em, dict) or not em.get("date"):
        return
    try:
        from src.clients.earnings_client import (
            _to_date,
            cached_earnings_time_of_day,
            is_same_day_earnings_done,
        )

        ed = _to_date(em.get("date"))
        if ed is None:
            return
        tod = cached_earnings_time_of_day(ticker, for_date=ed)
        if tod is None:
            blob = f"{em.get('rationale') or ''} {rep.get('veto_fact') or ''}".lower()
            if any(k in blob for k in ("before open", "before the open", "pre-market", "premarket", " bto", " bmo")):
                tod = "BTO"
        if not is_same_day_earnings_done(ed, time_of_day=tod, now_et=now_et):
            return
        ed_iso = ed.isoformat()
        em["reported_date"] = ed_iso
        em["date"] = None
        em["days"] = None
        em["stance"] = "NONE"
        em["rationale"] = f"Earnings ({ed_iso}) already reported — pre-earnings binary cleared; re-run research for post-print levels."
        vf = str(rep.get("veto_fact") or "").lower()
        # High-precision attribution only: a non-earnings binary (Investor Day, FDA,
        # merger) can share the earnings date, so a bare date match is not enough.
        # When in doubt the veto stays — conservative direction for a risk gate.
        earnings_driven_veto = "earning" in vf
        if str(rep.get("veto") or "").upper() == "EVENT_RISK" and earnings_driven_veto:
            rep["veto"] = "NONE"
            rep["veto_fact"] = f"Pre-earnings EVENT_RISK veto ({ed_iso}) cleared — earnings are done; re-run research for post-print levels."
            dec = rep.get("decision")
            if isinstance(dec, dict) and isinstance(dec.get("why"), list):
                kept = [w for w in dec["why"] if not str(w).lower().startswith("event risk:")]
                dec["why"] = kept or [rep["veto_fact"]]
        if isinstance(rep.get("catalysts"), list):
            rep["catalysts"] = [
                c for c in rep["catalysts"]
                if not (
                    isinstance(c, dict)
                    and str(c.get("date") or "")[:10] == ed_iso
                    and "earning" in str(c.get("event") or "").lower()
                )
            ]
        # The print is done, so the counterfactual no-earnings lane is the world now:
        # flag it as the operative lane for the UI and API consumers.
        xe = rep.get("ex_earnings")
        if isinstance(xe, dict):
            xe["now_active"] = True
    except Exception:
        pass


@router.get("/api/research/{ticker}/report-json")
def get_report_json(ticker: str, date: Optional[str] = None):
    """The structured contract report object that feeds the Decision tab ({T}_report.json)."""
    ticker_u = validate_ticker(ticker)
    safe = ticker_u.replace(":", "_")
    rep_root = config.BASE_DIR / "reports"
    if date and re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        candidates = [rep_root / date / f"{safe}_report.json"]
    else:
        candidates = sorted(rep_root.glob(f"202*/{safe}_report.json"), reverse=True) if rep_root.exists() else []
    path = next((p for p in candidates if p.exists()), None)
    if not path:
        raise HTTPException(status_code=404, detail="no structured report json for this ticker")
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
        wl_path = path.parent / f"{safe}_watch_levels.json"
        wl = json.loads(wl_path.read_text(encoding="utf-8")) if wl_path.exists() else {"shares_plan": rep.get("plan") or {}, "options_menu": rep.get("options_menu") or {}, "side": rep.get("side")}
        # Dossiers built before these flags moved into report.json: backfill from the watch
        # record so the dossier page can badge them without rewriting history.
        if wl.get("horizon_1m_conflict"):
            rep["horizon_1m_conflict"] = True
        audit = rep.setdefault("audit", {})
        if wl.get("adversary_revised"):
            audit["adversary_revised"] = True
        if wl.get("adversary_first_fail") and not audit.get("adversary_first_fail"):
            import html as _html
            audit["adversary_first_fail"] = _html.escape(str(wl["adversary_first_fail"]), quote=False)
        # Live quote from the in-memory router cache (never a blocking WAN call); fall back to the frozen as_of.
        live_px = None
        try:
            from src.clients.quote_router import quote_router

            with quote_router._cache_lock:
                cached_q = quote_router._cache_surveillance.get(ticker_u) or quote_router._cache_execution.get(ticker_u)
                if cached_q and cached_q[1] and cached_q[1].last_price > 0:
                    live_px = float(cached_q[1].last_price)
        except Exception:
            pass
        if not live_px:
            live_px = float((rep.get("as_of") or {}).get("live") or (rep.get("as_of") or {}).get("close") or 0.0)
        _clear_completed_earnings_binary(ticker_u, rep)
        rep["dual_lens"] = _build_dual_lens_decision(ticker_u, live_px or None, wl, report=rep)
        return rep
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"report json unreadable: {e}")


@router.get("/api/research/candidates")
def get_research_candidates(date: Optional[str] = None):
    """List of candidate tickers that have reports for the given date (or latest date)."""
    rep_root = config.BASE_DIR / "reports"
    if not rep_root.exists():
        return {"date": date or "", "candidates": []}
    target_date = date
    if not target_date or not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date):
        date_dirs = sorted([d.name for d in rep_root.iterdir() if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name)], reverse=True)
        target_date = date_dirs[0] if date_dirs else ""
    if not target_date:
        return {"date": "", "candidates": []}
    date_dir = rep_root / target_date
    if not date_dir.exists():
        return {"date": target_date, "candidates": []}
    tickers = []
    for f in sorted(date_dir.glob("*_report.json")):
        sym = f.stem.replace("_report", "").upper()
        if sym and sym not in tickers:
            tickers.append(sym)
    if not tickers:
        for f in sorted(date_dir.glob("*_summary.md")):
            sym = f.stem.replace("_summary", "").upper()
            if sym and sym not in tickers:
                tickers.append(sym)
    return {"date": target_date, "candidates": tickers}


@router.get("/api/research/{ticker}/candles")
def get_research_candles(ticker: str, date: Optional[str] = None, limit: int = 260):
    """Real daily OHLCV bars for the trade-level chart — never synthetic.

    The Data Window CSV is authoritative for the tail (it is what the report's
    levels were computed from, raw unadjusted prices); the yfinance cache fills
    history behind it. Either may serve alone."""
    ticker_u = validate_ticker(ticker)
    dw_bars: list = []
    dw_src = ""
    safe = ticker_u.replace(":", "_")
    raw_root = config.BASE_DIR / "data" / "raw"
    if date and re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        cands = [raw_root / date / ticker_u / f"{safe}_datawindow.csv"]
    else:
        cands = sorted(raw_root.glob(f"202*/{ticker_u}/{safe}_datawindow.csv"), reverse=True) if raw_root.exists() else []
    csv_path = next((p for p in cands if p.exists()), None)
    if not csv_path and date and raw_root.exists():
        fallback_cands = sorted(raw_root.glob(f"202*/{ticker_u}/{safe}_datawindow.csv"), reverse=True)
        csv_path = next((p for p in fallback_cands if p.exists()), None)
    if csv_path:
        try:
            from src.logic.deep_research import quant_facts as _qf

            dw_bars = _qf._parse_csv_bars(csv_path)
            dw_src = f"datawindow {csv_path.parent.parent.name}"
        except Exception as e:
            logger.debug(f"[{ticker_u}] datawindow csv parse failed: {e}")
    yf_bars: list = []
    yf_src = ""
    # If dw_bars already satisfies the requested limit, serve immediately without hitting yfinance
    if dw_bars and len(dw_bars) >= limit:
        bars = dw_bars
        src = dw_src
    else:
        try:
            from src.logic.deep_research import quant_facts as _qf

            yf_bars, yf_src = _qf.daily_bars(ticker_u, _qf._cache_dir(None))
        except Exception as e:
            logger.debug(f"[{ticker_u}] candle cache fetch failed: {e}")
        if dw_bars and yf_bars:
            lo, hi = str(dw_bars[0]["time"]), str(dw_bars[-1]["time"])
            bars = ([b for b in yf_bars if str(b["time"]) < lo] + dw_bars
                    + [b for b in yf_bars if str(b["time"]) > hi])
            src = f"{dw_src} + {yf_src} around it"
        elif dw_bars:
            bars, src = dw_bars, dw_src
        else:
            bars, src = yf_bars, yf_src or "none"
    candles = [{"time": b["time"], "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b.get("volume") or 0}
               for b in bars if b.get("close")][-max(1, min(limit, 2000)):]
    return {"ticker": ticker_u, "source": src, "candles": candles}


@router.get("/api/quote/{ticker}")
def get_ticker_quote(ticker: str):
    """Fetch live real-time price and day stats for a ticker directly from Schwab or QuoteRouter."""
    from src.clients.price_client import get_current_price, get_realtime_quote_data

    sym = validate_ticker(ticker)
    price = None
    net_change = 0.0
    net_pct = 0.0
    bid = 0.0
    ask = 0.0
    volume = 0
    source = "SCHWAB"
    quote_age = 0.0

    try:
        from src.clients.schwab_client import get_realtime_quote

        sq = get_realtime_quote(sym)
        if sq and sq.get("last_price") and float(sq["last_price"]) > 0:
            price = float(sq["last_price"])
            net_change = float(sq.get("net_change") or 0.0)
            net_pct = float(sq.get("net_percent_change") or 0.0)
            bid = float(sq.get("bid") or 0.0)
            ask = float(sq.get("ask") or 0.0)
            volume = int(sq.get("volume") or 0)
            source = "SCHWAB_REALTIME"
    except Exception as e:
        logger.debug(f"Schwab quote error for {sym}: {e}")

    if price is None:
        try:
            qd = get_realtime_quote_data(sym)
            if qd and qd.get("last_price") and float(qd["last_price"]) > 0:
                price = float(qd["last_price"])
                net_change = float(qd.get("net_change") or 0.0)
                net_pct = float(qd.get("net_percent_change") or 0.0)
                bid = float(qd.get("bid") or 0.0)
                ask = float(qd.get("ask") or 0.0)
                volume = int(qd.get("volume") or 0)
                source = qd.get("source") or "FALLBACK"
                if qd.get("timestamp"):
                    quote_age = max(0.0, round(time.time() - float(qd["timestamp"]), 1))
        except Exception:
            pass

    if price is None:
        try:
            price = get_current_price(sym)
            source = "FALLBACK"
        except Exception:
            pass

    if price is None:
        try:
            with get_db() as conn:
                r = conn.cursor().execute(
                    "SELECT last_price, updated_at FROM watch_targets WHERE ticker = ? ORDER BY date DESC LIMIT 1",
                    (sym,)
                ).fetchone()
                if r and r["last_price"]:
                    price = float(r["last_price"])
                    source = "DATABASE"
        except Exception:
            pass

    return {
        "ticker": sym,
        "price": price,
        "net_change": net_change,
        "net_percent_change": net_pct,
        "bid": bid,
        "ask": ask,
        "volume": volume,
        "source": source,
        "quote_age_seconds": quote_age,
        "time": datetime.now(timezone.utc).isoformat(),
    }


_INDEX_CACHE: Dict[str, Any] = {"data": None, "ts": 0.0}
_INDEX_LOCK = threading.Lock()


@router.get("/api/indexes")
def get_market_indexes(refresh: bool = False):
    """
    Fetch live real-time quotes and daily performance for major market indexes
    (SPY, QQQ, IWM, DIA, SMH, VIX). Cached for 6s to prevent broker throttling.
    """
    global _INDEX_CACHE
    now = time.time()
    if not refresh and _INDEX_CACHE["data"] and (now - _INDEX_CACHE["ts"]) < 6.0:
        return _INDEX_CACHE["data"]

    with _INDEX_LOCK:
        if not refresh and _INDEX_CACHE["data"] and (now - _INDEX_CACHE["ts"]) < 6.0:
            return _INDEX_CACHE["data"]

        try:
            etf_syms = ["SPY", "QQQ", "IWM", "DIA", "SMH", "SPX"]
            schwab_quotes = {}
            try:
                from src.clients.schwab_client import get_realtime_quotes_batch
                schwab_quotes = get_realtime_quotes_batch(etf_syms) or {}
            except Exception as e:
                logger.debug(f"Schwab index batch quote error: {e}")

            # VIX quote via quote router / yahoo
            vix_dict = {}
            try:
                from src.clients.price_client import get_realtime_quote_data
                vix_dict = get_realtime_quote_data("^VIX") or {}
            except Exception as e:
                logger.debug(f"VIX quote error: {e}")

            if not vix_dict.get("last_price"):
                try:
                    from src.clients.quote_router import get_quote_router
                    qr = get_quote_router()
                    vq = qr.get_index_quote("VIX")
                    if vq and vq.last_price > 0:
                        vix_dict = {
                            "last_price": vq.last_price,
                            "net_change": vq.net_change,
                            "net_percent_change": vq.net_percent_change,
                        }
                except Exception as e:
                    logger.debug(f"Quote router VIX fallback error: {e}")

            # Fallback for any missing ETF
            missing = [s for s in etf_syms if s != "SPX" and not (schwab_quotes.get(s, {}).get("last_price"))]
            fb_quotes = {}
            if missing:
                try:
                    from src.clients.price_client import get_current_prices_batch
                    fb_quotes = get_current_prices_batch(missing, context="surveillance") or {}
                except Exception:
                    pass
            if not (schwab_quotes.get("SPX", {}).get("last_price")):
                try:
                    from src.clients.quote_router import get_quote_router
                    sq_fb = get_quote_router().get_index_quote("SPX")
                    if sq_fb and sq_fb.last_price > 0:
                        schwab_quotes["SPX"] = {
                            "last_price": sq_fb.last_price,
                            "net_change": sq_fb.net_change,
                            "net_percent_change": sq_fb.net_percent_change,
                            "volume": 0,
                        }
                except Exception:
                    pass

            name_map = {
                "SPY": "S&P 500",
                "QQQ": "Nasdaq 100",
                "IWM": "Russell 2000",
                "DIA": "Dow Jones",
                "SMH": "Semiconductors",
                "SPX": "S&P 500 Index",
            }

            indexes = []
            for s in etf_syms:
                sq = schwab_quotes.get(s, {})
                px = float(sq.get("last_price") or fb_quotes.get(s) or 0.0)
                chg = float(sq.get("net_change") or 0.0)
                chg_pct = round(float(sq.get("net_percent_change") or 0.0), 2)
                indexes.append({
                    "symbol": s,
                    "name": name_map.get(s, s),
                    "price": round(px, 2) if px > 0 else None,
                    "change": round(chg, 2) if px > 0 else 0.0,
                    "change_pct": chg_pct if px > 0 else 0.0,
                    "volume": int(sq.get("volume") or 0),
                })

            vix_val = float(vix_dict.get("last_price") or 0.0)
            vix_chg = float(vix_dict.get("net_change") or 0.0)
            vix_pct = round(float(vix_dict.get("net_percent_change") or 0.0), 2)
            indexes.append({
                "symbol": "VIX",
                "name": "Volatility",
                "price": round(vix_val, 2) if vix_val > 0 else None,
                "change": round(vix_chg, 2),
                "change_pct": vix_pct,
                "volume": 0,
            })

            res = {
                "status": "ok",
                "timestamp": datetime.now(ZoneInfo("America/New_York")).strftime("%I:%M:%S %p ET"),
                "indexes": indexes,
            }
            _INDEX_CACHE = {"data": res, "ts": now}
            return res
        except Exception as e:
            logger.error(f"Error fetching market indexes: {e}")
            if _INDEX_CACHE.get("data"):
                return _INDEX_CACHE["data"]
            return {
                "status": "error",
                "timestamp": datetime.now(ZoneInfo("America/New_York")).strftime("%I:%M:%S %p ET"),
                "indexes": [],
                "error": str(e),
            }


def _build_options_flow_verification(data: Dict[str, Any]) -> Dict[str, Any]:
    """Verification/provenance block for /options-flow: measured vs descriptive.

    Flow bias and GEX walls are registered CONTEXT_ONLY_RULES and the 0DTE card
    is not forward-logged, so all three must render as context, never a signal.
    """
    from src.tracking.forward_log import (
        MIN_FORWARD_OBSERVATIONS,
        get_lane_measurement,
        get_rule_forward_stats,
        load_forward_lane_scorecard,
    )

    flow_m = get_lane_measurement("OPTIONS_FLOW_SENTIMENT")
    gex_m = get_lane_measurement("GEX_CONTEXT")
    zd_stats = get_rule_forward_stats("OPTIONS_FLOW_0DTE")
    zd_m = get_lane_measurement("OPTIONS_FLOW_0DTE")
    zd_n = int(zd_stats.get("observations") or 0)
    zd_status = zd_m.get("status") or "UNMEASURED"
    zd_badge = (
        zd_m.get("badge") if zd_status in ("MEASURED", "MEASURED_NEGATIVE", "UNVERIFIED_ERA")
        else f"FWD LOG · n={zd_n}/{MIN_FORWARD_OBSERVATIONS}"
    )
    score = load_forward_lane_scorecard() or {}
    return {
        "flow_bias": {
            "status": flow_m.get("status") or "CONTEXT",
            "badge": flow_m.get("badge") or "CONTEXT",
            "detail": "P/C + premium-share heuristic; no measured edge",
        },
        "gex_walls": {
            "status": gex_m.get("status") or "CONTEXT",
            "badge": gex_m.get("badge") or "CONTEXT",
            "detail": "Dealer sign assumed; wall strikes are reference levels",
            "validation": score.get("gex_validation") or {},
        },
        "zero_dte_card": {
            "status": zd_status,
            "badge": zd_badge,
            "observations": zd_n,
            "required": int(zd_stats.get("required") or MIN_FORWARD_OBSERVATIONS),
            "detail": "Forward-logged reference card; not a trade until n>=200 and positive expectancy",
        },
        "source": data.get("data_source") or "Schwab option chain",
        "as_of_et": data.get("as_of") or datetime.now(ZoneInfo("America/New_York")).strftime("%H:%M:%S"),
        "chain_days": data.get("days_out"),
        "scorecard_scored_at": score.get("scored_at"),
        "oi_note": "Open interest is prior-session; volume and notional are cumulative session totals valued at the last price",
        "tape_note": "Totals and P/C cover the surfaced tape (dust under 50 contracts and $25k excluded), not the entire chain",
        "side_note": "Side is the last print's location vs the current quote, not the direction of the session's volume",
    }


@router.get("/api/options-flow/{ticker}")
def get_options_flow_endpoint(ticker: str, refresh: bool = False):
    """
    Fetch unusual options flow anomalies, session sweep metrics,
    and Tastytrade volatility dynamics from the Schwab chain + volatility feeds.
    """
    from src.clients.schwab_client import get_unusual_options_flow_data
    from src.clients.quote_router import get_quote_router

    sym = validate_ticker(ticker)
    qr = get_quote_router()

    # 1. Fetch Schwab unusual options flow data
    try:
        data = get_unusual_options_flow_data(sym, force_refresh=refresh)
    except Exception as e:
        logger.error(f"Failed to fetch Schwab options flow for {sym}: {e}")
        data = {
            "ticker": sym,
            "status": "error",
            "error": str(e),
            "anomalies": [],
        }

    # 2. Enrich with live spot quote and daily change from QuoteRouter
    try:
        q = qr.get_quote(sym)
        if q and q.last_price > 0:
            if not data.get("underlying_price"):
                data["underlying_price"] = q.last_price
            if data.get("net_change") is None and q.net_change is not None:
                data["net_change"] = q.net_change
            if data.get("net_percent_change") is None and q.net_percent_change is not None:
                data["net_percent_change"] = q.net_percent_change
    except Exception as e:
        logger.debug(f"Could not fetch spot quote for {sym}: {e}")

    # 3. Enrich with Tastytrade institutional volatility metrics
    try:
        from src.clients.tastytrade_client import get_tastytrade_client
        tt_client = get_tastytrade_client()
        metrics_list = tt_client.get_market_metrics([sym])
        if metrics_list:
            m = metrics_list[0]
            
            def _to_flt(val):
                try:
                    return float(val) if val is not None else None
                except (ValueError, TypeError):
                    return None

            ivr_raw = _to_flt(m.get("tos-implied-volatility-index-rank") or m.get("implied-volatility-index-rank"))
            ivp_raw = _to_flt(m.get("implied-volatility-percentile"))
            hv30_raw = _to_flt(m.get("historical-volatility-30-day"))
            iv30_raw = _to_flt(m.get("implied-volatility-30-day"))
            iv_hv_diff = _to_flt(m.get("iv-hv-30-day-difference"))

            ivr = round(ivr_raw * 100, 1) if ivr_raw is not None and ivr_raw <= 1.0 else (round(ivr_raw, 1) if ivr_raw else None)
            ivp = round(ivp_raw * 100, 1) if ivp_raw is not None and ivp_raw <= 1.0 else (round(ivp_raw, 1) if ivp_raw else None)
            hv30 = round(hv30_raw, 1) if hv30_raw is not None else None
            iv30 = round(iv30_raw, 1) if iv30_raw is not None else None

            data["iv_rank"] = ivr
            data["iv_percentile"] = ivp
            data["hv_30"] = hv30
            data["iv_30"] = iv30
            data["iv_hv_spread"] = round(iv30 - hv30, 1) if (iv30 is not None and hv30 is not None) else (round(iv_hv_diff, 1) if iv_hv_diff is not None else None)
            data["beta"] = _to_flt(m.get("beta"))
            data["liquidity_rating"] = m.get("liquidity-rating")
            
            # Per-expiration IV curve
            exp_vols = m.get("option-expiration-implied-volatilities", [])
            data["expiration_implied_vols"] = [
                {
                    "expiration": ev.get("expiration-date"),
                    "implied_vol": round(float(ev["implied-volatility"]) * 100, 1) if ev.get("implied-volatility") else None
                }
                for ev in exp_vols[:12]
            ]
    except Exception as e:
        logger.debug(f"Tastytrade metrics enrichment failed for {sym}: {e}")

    # 4. If Schwab had an issue but Tastytrade metrics succeeded, upgrade status to 'partial' so UI renders cleanly
    if data.get("status") == "error" and (data.get("iv_rank") is not None or data.get("underlying_price")):
        data["status"] = "partial"
        data["data_source"] = "Tastytrade Live Volatility & Multi-Broker Spot"
        if not data.get("sentiment_label"):
            ivr_val = data.get("iv_rank")
            if ivr_val is not None:
                if ivr_val >= 65:
                    data["sentiment"] = "ELEVATED_VOLATILITY"
                    data["sentiment_label"] = f"Elevated IV Rank ({ivr_val}%) — Premium Rich"
                elif ivr_val <= 30:
                    data["sentiment"] = "LOW_VOLATILITY"
                    data["sentiment_label"] = f"Low IV Rank ({ivr_val}%) — Cheap Options"
                else:
                    data["sentiment"] = "NEUTRAL_VOLATILITY"
                    data["sentiment_label"] = f"Moderate IV Rank ({ivr_val}%)"
            else:
                data["sentiment"] = "NEUTRAL"
                data["sentiment_label"] = "Live Market Volatility Active"
    elif data.get("status") == "ok":
        data["data_source"] = "Schwab option chain + Tastytrade volatility"

    # 5. Enrich with Unusual Whales-style AI summary & 0DTE Action Setup
    try:
        from src.data.etf_flow_engine import generate_options_flow_ai_summary
        ai_res = generate_options_flow_ai_summary(sym, data)
        data["ai_summary"] = ai_res
        data["zero_dte_setup"] = ai_res.get("zero_dte_setup")
    except Exception as e_ai:
        logger.debug(f"Failed to generate AI options flow summary for {sym}: {e_ai}")

    # 5b. Verification & provenance for the flow page: what is measured vs descriptive.
    try:
        data["verification"] = _build_options_flow_verification(data)
    except Exception as e_ver:
        logger.debug(f"Failed to attach options-flow verification for {sym}: {e_ver}")

    # 6. Persist daily snapshot to 30-day historical options ledger
    try:
        from src.tracking.options_history_manager import record_options_snapshot
        record_options_snapshot(data)
    except Exception as e_hist:
        logger.debug(f"Failed to record options snapshot for {sym}: {e_hist}")

    # 7. Attach latest index prices if cached
    if _INDEX_CACHE.get("data"):
        data["indexes"] = _INDEX_CACHE["data"].get("indexes", [])

    # 8. Attach 5-Factor Mechanical Index Direction Compass for Big-4 ETFs (replaces synthetic P/C hype)
    if sym in ("SPY", "QQQ", "IWM", "SMH", "SPX"):
        try:
            from src.data.etf_flow_engine import get_etf_matrix_with_fallback
            from src.clients.quote_router import get_quote_router

            mat = get_etf_matrix_with_fallback() or {}
            rec = (mat.get("etfs") or {}).get(sym) or (mat.get("index_gex") or {}).get(sym) or {}
            idx_setup = rec.get("index_setup") or {}
            ip = idx_setup.get("intraday_plan") or {}
            raw_ig = rec.get("intraday_gex") or {}
            has_intra_gex = str(raw_ig.get("regime") or "UNKNOWN").upper() not in ("", "UNKNOWN", "UNAVAILABLE")
            ig = raw_ig if has_intra_gex else (rec.get("gex") or {})
            gex_scope_lbl = "0DTE Dealer GEX" if has_intra_gex else "45DTE Dealer GEX"
            is_rth_sess = idx_setup.get("session") == "RTH"
            spot_v = float(data.get("underlying_price") or rec.get("spot") or 0.0)
            factors = []
            score = 0

            # Factor 1: VWAP + 15m OR + RVOL (validated intraday structure on index_setup)
            vwap = idx_setup.get("vwap")
            orh, orl, rvol_v = idx_setup.get("or_high"), idx_setup.get("or_low"), idx_setup.get("rvol")
            if spot_v > 0 and vwap:
                sess_sfx = "" if is_rth_sess else " · prior RTH"
                if orh and spot_v > float(orh) and spot_v > float(vwap):
                    f1_dir, f1_s = "UP", 2 if (rvol_v and float(rvol_v) >= 1.2) else 1
                    f1_txt = f"Above ORH ${float(orh):.2f} & VWAP ${float(vwap):.2f}" + (f" ({float(rvol_v):.1f}x RVOL)" if rvol_v else "") + sess_sfx
                elif orl and spot_v < float(orl) and spot_v < float(vwap):
                    f1_dir, f1_s = "DOWN", -2 if (rvol_v and float(rvol_v) >= 1.2) else -1
                    f1_txt = f"Below ORL ${float(orl):.2f} & VWAP ${float(vwap):.2f}" + (f" ({float(rvol_v):.1f}x RVOL)" if rvol_v else "") + sess_sfx
                else:
                    f1_dir, f1_s = "PINNED", 0
                    f1_txt = f"Inside OR / near VWAP ${float(vwap):.2f}{sess_sfx}"
                score += f1_s
                factors.append({"name": "VWAP + OR + RVOL", "dir": f1_dir, "detail": f1_txt})

            # Factor 2: 0-7 DTE 25-Delta IV Skew (pricing truth from shared 80-strike Schwab chain cache — zero extra HTTP)
            sk = data.get("iv_skew_25d")
            if not sk:
                try:
                    from src.clients.schwab_client import fetch_schwab_option_chain_raw
                    raw_c = fetch_schwab_option_chain_raw(sym, strike_count=80, days_out=45, force_refresh=False) or {}
                    best_c, best_p = {}, {}
                    for m_k, is_c in (("callExpDateMap", True), ("putExpDateMap", False)):
                        for e_k, s_map in (raw_c.get(m_k) or {}).items():
                            try:
                                d_v = int(str(e_k).split(":")[1]) if ":" in str(e_k) else 99
                            except Exception:
                                d_v = 99
                            if not (0 <= d_v <= 7):
                                continue
                            for s_s, cl in (s_map or {}).items():
                                if not cl:
                                    continue
                                cx = next(
                                    (x for x in cl if str(x.get("settlementType") or "").upper() == "P"
                                     or str(x.get("symbol") or "").upper().startswith(("SPXW", "NDXP"))),
                                    cl[0],
                                )
                                dl, iv_v = cx.get("delta"), cx.get("volatility")
                                if dl is None or iv_v is None:
                                    continue
                                iv_f = float(iv_v)
                                if 0 < iv_f <= 500:
                                    dist = abs(abs(float(dl)) - 0.25)
                                    tgt = best_c if is_c else best_p
                                    if d_v not in tgt or dist < tgt[d_v][0]:
                                        tgt[d_v] = (dist, iv_f)
                    cdtes = sorted(set(best_c.keys()) & set(best_p.keys()))
                    if cdtes:
                        d0 = cdtes[0]
                        c_iv, p_iv = round(best_c[d0][1], 2), round(best_p[d0][1], 2)
                        diff = round(p_iv - c_iv, 2)
                        sk = {"dte": d0, "put_25d_iv": p_iv, "call_25d_iv": c_iv, "skew_pts": diff,
                              "label": "Put-Bid Fear" if diff >= 4.0 else ("Call-Chasing Squeeze" if diff <= -1.5 else "Balanced Skew")}
                        data["iv_skew_25d"] = sk
                except Exception:
                    sk = None
            if sk:
                spts = float(sk["skew_pts"])
                f2_dir = "DOWN" if spts >= 4.0 else ("UP" if spts <= -1.5 else "NEUTRAL")
                score += (-1 if f2_dir == "DOWN" else (1 if f2_dir == "UP" else 0))
                factors.append({
                    "name": f"{sk['dte']}DTE 25Δ IV Skew",
                    "dir": f2_dir,
                    "detail": f"{sk['label']} ({spts:+.1f} pts · P {sk['put_25d_iv']:.1f}% vs C {sk['call_25d_iv']:.1f}%)",
                })

            # Factor 3: VIX Slope + Semi/Breadth Leadership (weight IWM-SPY on IWM, SMH-QQQ + breadth on tech/broad)
            semi_lead = float(mat.get("semi_lead_spread") or 0.0)
            br_lead = float(mat.get("breadth_lead_spread") or 0.0)
            vix_chg = None
            for ix in (data.get("indexes") or []):
                if str(ix.get("symbol") or "").upper() in ("^VIX", "VIX", "$VIX"):
                    vix_chg = ix.get("change_pct")
            if vix_chg is None:
                try:
                    vq = get_quote_router().get_index_quote("VIX")
                    if vq and vq.last_price > 0:
                        vix_chg = round(float(vq.net_percent_change or 0.0), 2)
                except Exception:
                    pass
            lead_metric = br_lead if sym == "IWM" else semi_lead
            lead_pts = 1 if lead_metric >= 0.4 else (-1 if lead_metric <= -0.4 else 0)
            if sym in ("SPY", "SPX") and lead_pts == 0:
                lead_pts = 1 if br_lead >= 0.5 else (-1 if br_lead <= -0.5 else 0)
            vix_pts = 1 if (vix_chg is not None and float(vix_chg) <= -2.0) else (-1 if (vix_chg is not None and float(vix_chg) >= 3.0) else 0)
            f3_pts = lead_pts + vix_pts
            f3_dir = "UP" if f3_pts > 0 else ("DOWN" if f3_pts < 0 else "NEUTRAL")
            score += (1 if f3_pts > 0 else (-1 if f3_pts < 0 else 0))
            vix_txt = f" · VIX {float(vix_chg):+.1f}%" if vix_chg is not None else ""
            factors.append({"name": "VIX + Leadership", "dir": f3_dir, "detail": f"SMH-QQQ {semi_lead:+.2f}% · IWM-SPY {br_lead:+.2f}%{vix_txt}"})

            # Factor 4: Dealer GEX Pin vs Expansion (0-1DTE when present, 45DTE fallback on weekly-only ETFs)
            greg = str(ig.get("regime") or "UNKNOWN").upper()
            cw, pw = ig.get("call_wall"), ig.get("put_wall")
            if greg == "LONG_GAMMA":
                f4_dir = "PINNED"
                f4_txt = f"+GEX Pin (walls {pw or '--'}/{cw or '--'} · Condor friendly)"
            elif greg == "SHORT_GAMMA":
                f4_dir = "EXPANSION"
                f4_txt = f"-GEX Expansion (two-way convexity; walls {pw or '--'}/{cw or '--'})"
            elif greg == "LOW_CONFIDENCE":
                f4_dir = "NEUTRAL"
                f4_txt = f"Low-confidence GEX sign (residual net gamma / near flip; walls {pw or '--'}/{cw or '--'})"
            else:
                f4_dir, f4_txt = "NEUTRAL", "GEX unavailable"
            factors.append({"name": gex_scope_lbl, "dir": f4_dir, "detail": f4_txt})

            # Factor 5: Kalshi Implied Close Median vs Live Index Spot (SPX for SPY, NDX for QQQ)
            kal = ip.get("kalshi_odds") or idx_setup.get("kalshi_odds") or {}
            p50 = kal.get("implied_median") or kal.get("p50") or kal.get("median")
            if p50 and spot_v > 0:
                p50_f = float(p50)
                ref_px, ref_lbl = spot_v, "spot"
                if p50_f > spot_v * 3.0:
                    idx_sym = "NDX" if sym == "QQQ" else "SPX"
                    iq = get_quote_router().get_index_quote(idx_sym)
                    ref_px = float(iq.last_price) if (iq and iq.last_price > 0) else (spot_v * 10.0 if sym == "SPY" else 0.0)
                    ref_lbl = idx_sym if (iq and iq.last_price > 0) else "~SPX"
                if ref_px > 0:
                    k_diff = round((p50_f - ref_px) / ref_px * 100, 2)
                    f5_dir = "UP" if k_diff >= 0.15 else ("DOWN" if k_diff <= -0.15 else "PINNED")
                    score += (1 if f5_dir == "UP" else (-1 if f5_dir == "DOWN" else 0))
                    med_fmt = f"{p50_f:,.0f}" if p50_f >= 2000 else f"${p50_f:.2f}"
                    factors.append({"name": "Kalshi Close Odds", "dir": f5_dir, "detail": f"Implied median {med_fmt} ({k_diff:+.2f}% vs {ref_lbl})"})

            if greg == "LONG_GAMMA" and abs(score) <= 1:
                verdict = "PINNED (CONDOR)"
            elif score >= 2:
                verdict = "UP"
            elif score <= -2:
                verdict = "DOWN"
            else:
                verdict = "MIXED"
            data["direction_compass"] = {"verdict": verdict, "score": score, "factors": factors}
        except Exception as e_dc:
            logger.debug(f"[{sym}] direction_compass skipped: {e_dc}")

    return data


@router.get("/api/options-flow/{ticker}/history")
def get_options_flow_history_endpoint(ticker: str, days: int = 30):
    """Retrieve up to 30 days of historical options flow, institutional sweeps, and volatility metrics."""
    from src.tracking.options_history_manager import get_options_history

    sym = validate_ticker(ticker)
    effective_days = max(1, min(days, 90))
    history = get_options_history(sym, days=effective_days)
    return {
        "ticker": sym,
        "days": effective_days,
        "count": len(history),
        "history": history,
    }


@router.get("/api/options-flow/{ticker}/sweeps")
def get_options_sweeps_history_endpoint(ticker: str, date: Optional[str] = None, days: int = 30):
    """Retrieve granular historical institutional sweep block orders for a ticker."""
    from src.tracking.options_history_manager import get_sweeps_history

    sym = validate_ticker(ticker)
    effective_days = max(1, min(days, 90))
    sweeps = get_sweeps_history(sym, date=date, days=effective_days)
    return {
        "ticker": sym,
        "date": date,
        "days": effective_days,
        "count": len(sweeps),
        "sweeps": sweeps,
    }


@router.get("/api/charts/{date}/{ticker}/{chart_type}")
def get_chart_image(date: str, ticker: str, chart_type: str):
    """Serve chart PNG images."""
    ticker_u = validate_ticker(ticker)
    img_path = find_chart_path(date, ticker_u, chart_type)
    if not img_path or not img_path.exists():
        raise HTTPException(status_code=404, detail="Chart image not found")
    return FileResponse(str(img_path), media_type="image/png")


@router.get("/api/charts/latest/{ticker}/{chart_type}")
def get_latest_chart_image(ticker: str, chart_type: str):
    """Serve most recent chart PNG image for a ticker without requiring a date."""
    ticker_u = validate_ticker(ticker)
    img_path = find_chart_path("", ticker_u, chart_type)
    if not img_path or not img_path.exists():
        raise HTTPException(status_code=404, detail=f"Chart image not found for {ticker}")
    return FileResponse(str(img_path), media_type="image/png")


@router.get("/api/research/{ticker}/trades")
def get_ticker_trades_endpoint(ticker: str, refresh: bool = False):
    """
    Returns all trades taken under this ticker by name from:
    1. suggestions (user-taken or filled swing trades)
    2. positions (alert ingestor live/closed positions)
    3. schwab_positions (live Schwab broker open holdings)
    4. schwab_trades_history (live Schwab broker prior orders, fills, & option executions)
    """
    sym = validate_ticker(ticker)
    trades = []

    def _val(row, key, default=None):
        return row[key] if key in row.keys() else default

    # 1. suggestions from research_watch.db (complete suggested trade history & performance)
    try:
        with get_db() as conn:
            c = conn.cursor()
            table_check = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='suggestions'").fetchone()
            if table_check:
                rows = c.execute(
                    "SELECT * FROM suggestions WHERE UPPER(ticker) = ? ORDER BY taken DESC, CASE WHEN source IN ('contract','judge') THEN 0 ELSE 1 END, date DESC, id DESC",
                    (sym,)
                ).fetchall()
                seen_sugg_keys = set()
                for r in rows:
                    f_price = _val(r, "your_fill") if _val(r, "your_fill") is not None else _val(r, "fill_price")
                    exit_d = _val(r, "exit_date")
                    exit_p = _val(r, "exit_price")
                    r_net = _val(r, "r_net")
                    gross_r = _val(r, "gross_r")

                    # Only filled and closed suggestions
                    if not f_price or float(f_price) <= 0:
                        continue
                    if not exit_d and not exit_p:
                        continue

                    # Deduplicate consecutive daily scans (e.g. Nov 16/17/18 OVERSOLD) that filled & exited on the exact same trade
                    is_real_taken = bool(_val(r, "taken"))
                    dedup_key = (
                        str(_val(r, "fill_date") or _val(r, "date") or "")[:10],
                        str(exit_d or "")[:10],
                        str(_val(r, "side") or "LONG").upper(),
                        str(_val(r, "setup_lane") or "").upper(),
                        bool(is_real_taken),
                    )
                    if dedup_key in seen_sugg_keys:
                        continue
                    seen_sugg_keys.add(dedup_key)

                    if r_net is not None and float(r_net) > 0:
                        status = "WIN"
                    elif r_net is not None and float(r_net) < 0:
                        status = "LOSS"
                    else:
                        status = "CLOSED"

                    trades.append({
                        "id": f"sugg_{r['id']}",
                        "name": _val(r, "setup_lane") or _val(r, "kind") or "Swing Setup",
                        "source": "Swing Suggestion (Taken)" if is_real_taken else "Simulated Paper Suggestion",
                        "is_simulated": not is_real_taken,
                        "side": _val(r, "side") or "LONG",
                        "date": _val(r, "date"),
                        "status": status,
                        "gate_status": _val(r, "gate_status") or "PASS",
                        "gate_reasons": _val(r, "gate_reasons"),
                        "entry_type": _val(r, "entry_type") or "LIMIT",
                        "entry_low": _val(r, "entry_low"),
                        "entry_high": _val(r, "entry_high"),
                        "breakout_level": _val(r, "breakout_level"),
                        "stop_loss": _val(r, "stop"),
                        "target_1": _val(r, "target_1"),
                        "target_2": _val(r, "target_2"),
                        "planned_rr": _val(r, "planned_rr"),
                        "fill_date": _val(r, "fill_date") or _val(r, "date"),
                        "fill_price": f_price,
                        "exit_date": exit_d,
                        "exit_price": exit_p,
                        "exit_reason": _val(r, "exit_reason"),
                        "bars_held": _val(r, "bars_held"),
                        "gross_r": gross_r,
                        "r_net": r_net,
                        "mae_r": _val(r, "mae_r"),
                        "taken": is_real_taken,
                        "verdict": _val(r, "verdict"),
                        "notes": _val(r, "notes"),
                    })

                # 1b. Resolved defined-risk Options spreads from suggested_trades_audit (so winning BEAR_PUT_SPREAD / BULL_CALL_SPREAD appear too)
                try:
                    opt_rows = c.execute(
                        "SELECT id, date, side, trade_structure, trade_label, entry_price, tactical_stop, target_1, "
                        "exit_date, last_price, status, r_multiple, dollar_pnl, outcome_notes "
                        "FROM suggested_trades_audit WHERE UPPER(ticker) = ? AND trade_type IN ('OPTIONS', 'INCOME') "
                        "AND status IN ('TARGET_HIT', 'COMPLETED', 'STOP_BREACHED', 'STOPPED', 'RECOVERY_EXIT', 'TIME_EXIT') "
                        "AND r_multiple IS NOT NULL ORDER BY date DESC, id DESC",
                        (sym,),
                    ).fetchall()
                    seen_opt = set()
                    for o in opt_rows:
                        ok = (str(o["date"] or "")[:10], str(o["side"] or "").upper(), str(o["trade_structure"] or "").upper())
                        if ok in seen_opt:
                            continue
                        seen_opt.add(ok)
                        rv = float(o["r_multiple"])
                        trades.append({
                            "id": f"audit_opt_{o['id']}",
                            "name": o["trade_label"] or o["trade_structure"] or "Option Spread",
                            "source": "Simulated Options Audit",
                            "is_simulated": True,
                            "asset_type": "OPTION",
                            "side": o["side"] or "LONG",
                            "date": o["date"],
                            "status": "WIN" if rv >= 0.1 else ("LOSS" if rv <= -0.1 else "CLOSED"),
                            "entry_type": o["trade_structure"],
                            "fill_date": o["date"],
                            "fill_price": o["entry_price"],
                            "exit_date": o["exit_date"] or o["date"],
                            "exit_price": o["last_price"],
                            "r_net": round(rv, 2),
                            "pnl_dollars": o["dollar_pnl"],
                            "notes": o["outcome_notes"] or "",
                        })
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"Error querying suggestions for ticker trades {sym}: {e}")

    # 2. positions from trading_alerts.db (only filled & closed)
    try:
        alerts_db = config.alerts_db_path()
        if alerts_db.exists():
            with sqlite3.connect(str(alerts_db), timeout=5.0) as aconn:
                aconn.row_factory = sqlite3.Row
                c = aconn.cursor()
                table_check = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='positions'").fetchone()
                if table_check:
                    rows = c.execute(
                        "SELECT * FROM positions WHERE UPPER(symbol) = ? ORDER BY opened_at DESC",
                        (sym,)
                    ).fetchall()
                    for r in rows:
                        entry_p = _val(r, "entry_price")
                        exit_p = _val(r, "exit_price")
                        closed_at = _val(r, "closed_at")
                        st = (_val(r, "status") or "").upper()
                        # Only filled and closed positions
                        if not entry_p or float(entry_p) <= 0:
                            continue
                        if st != "CLOSED" and not exit_p and not closed_at:
                            continue

                        strat = _val(r, "strategy") or _val(r, "strategy_id") or "Alert Ingestor Trade"
                        trades.append({
                            "id": _val(r, "trade_id") or f"pos_{sym}_{_val(r, 'opened_at')}",
                            "name": strat,
                            "source": "Alert Ingestor",
                            "side": _val(r, "side") or "LONG",
                            "status": "CLOSED",
                            "fill_date": _val(r, "opened_at"),
                            "fill_price": entry_p,
                            "stop_loss": _val(r, "stop"),
                            "target_1": _val(r, "target"),
                            "target_2": None,
                            "exit_date": closed_at,
                            "exit_price": exit_p,
                            "exit_reason": _val(r, "exit_reason"),
                            "quantity": _val(r, "quantity"),
                            "pnl_dollars": _val(r, "realized_broker_pnl"),
                            "notes": f"Quantity: {_val(r, 'quantity')}" if _val(r, "quantity") else "",
                        })
    except Exception as e:
        logger.warning(f"Error querying positions for ticker trades {sym}: {e}")

    # 3. schwab_positions omitted because only filled and closed trades are requested

    # 4. Schwab live trade orders and settled transactions history
    schwab_trades_count = 0
    try:
        from src.clients.schwab_client import get_schwab_trades_history
        schwab_history = get_schwab_trades_history(sym, days=60, force_refresh=refresh)
        for st in schwab_history:
            trades.append(st)
            schwab_trades_count += 1
    except Exception as e_schwab:
        logger.warning(f"Error fetching Schwab trade history for {sym}: {e_schwab}")

    # Sort all trades descending by date/time
    trades.sort(key=lambda x: str(x.get("fill_date") or x.get("date") or ""), reverse=True)

    total = len(trades)
    closed = sum(1 for t in trades if t.get("exit_price") is not None or t.get("status") in ["WIN", "LOSS", "CLOSED", "FILLED"])
    wins = sum(1 for t in trades if (t.get("r_net") is not None and float(t["r_net"]) > 0) or t.get("status") == "WIN")
    losses = sum(1 for t in trades if (t.get("r_net") is not None and float(t["r_net"]) < 0) or t.get("status") == "LOSS")
    active = sum(1 for t in trades if t.get("status") in ["ACTIVE", "OPEN", "WORKING"])
    pending = sum(1 for t in trades if t.get("status") == "PENDING")

    valid_r = [float(t["r_net"]) for t in trades if t.get("r_net") is not None]
    total_r = sum(valid_r)
    avg_r = (total_r / len(valid_r)) if valid_r else 0.0
    # Win rate denominator must be scored outcomes (WIN + LOSS), NEVER diluted by raw Schwab buy fills lacking r_net!
    scored_outcomes = wins + losses
    win_rate = (wins / scored_outcomes * 100.0) if scored_outcomes > 0 else 0.0

    options_trades_count = sum(1 for t in trades if t.get("asset_type") == "OPTION" or " " in str(t.get("symbol") or ""))
    equity_trades_count = sum(1 for t in trades if (t.get("asset_type") == "EQUITY" or not t.get("asset_type")) and " " not in str(t.get("symbol") or ""))
    schwab_orders_count = sum(1 for t in trades if t.get("source") == "Schwab Broker")
    suggestions_count = sum(1 for t in trades if "Suggestion" in str(t.get("source") or "") or t.get("source") == "Swing Research")
    simulated_count = sum(1 for t in trades if t.get("is_simulated"))
    alerts_count = sum(1 for t in trades if t.get("source") == "Alert Ingestor")

    summary = {
        "total_trades": total,
        "schwab_trades_count": schwab_trades_count,
        "schwab_orders_count": schwab_orders_count,
        "options_trades_count": options_trades_count,
        "equity_trades_count": equity_trades_count,
        "suggestions_count": suggestions_count,
        "total_suggestions": suggestions_count,
        "alerts_count": alerts_count,
        "closed_trades": closed,
        "wins": wins,
        "losses": losses,
        "active_trades": active,
        "pending_trades": pending,
        "win_rate_pct": round(win_rate, 1),
        "total_r_net": round(total_r, 2),
        "avg_r_net": round(avg_r, 2),
    }

    dual_lens_tr = None
    try:
        dual_lens_tr = _build_dual_lens_decision(sym, None, None)
    except Exception:
        dual_lens_tr = None

    return {
        "success": True,
        "ticker": sym,
        "total_trades": total,
        "summary": summary,
        "dual_lens": dual_lens_tr,
        "trades": trades,
    }


@router.get("/api/research/sessions")
def get_session_history(limit: int = 30):
    """Per-session summary: what arrived, what was triaged, what went to deep research.

    The queue panels answer "what is running now". This answers "what happened on the 29th",
    which is a different question and needs a different read: it joins the alerts ledger by date
    rather than looking at job rows.
    """
    try:
        # The two halves live in different files. `alerts` is in the alerts/intraday DB
        # (trading_alerts.db); research jobs are in the cockpit watch DB (research_watch.db).
        # get_db() is only the latter, so a single-connection join here fails with
        # "no such table: alerts".
        from src.tracking.alert_db import _get_connection as _alerts_conn

        with _alerts_conn() as ac:
            sessions = ac.execute("""
                SELECT date AS session,
                       COUNT(*) AS alerts,
                       SUM(CASE WHEN strategy = 'Intraday' THEN 1 ELSE 0 END) AS intraday,
                       SUM(CASE WHEN llm_decision IS NOT NULL AND TRIM(llm_decision) != ''
                                THEN 1 ELSE 0 END) AS graded,
                       SUM(CASE WHEN COALESCE(routing_stage, '') = 'ARCHIVED'
                                THEN 1 ELSE 0 END) AS archived,
                       SUM(CASE WHEN COALESCE(setup, '') != '' THEN 1 ELSE 0 END) AS with_setup
                FROM alerts
                WHERE date IS NOT NULL AND TRIM(date) != ''
                  -- A session date in the future is a fixture, not a session. data/raw carries a
                  -- 2029-01-01 test directory and it was sorting to the top of the picker.
                  AND date <= ?
                GROUP BY date
                ORDER BY date DESC
                LIMIT ?
            """, (datetime.now().strftime("%Y-%m-%d"), int(limit))).fetchall()

        with get_db() as conn:
            c = conn.cursor()
            jobs_by_date = {}
            for r in c.execute("""
                SELECT target_date AS session,
                       mode,
                       status,
                       COUNT(*) AS n
                FROM active_research_jobs
                WHERE target_date IS NOT NULL AND TRIM(target_date) != ''
                  AND target_date <= ?
                GROUP BY target_date, mode, status
            """, (datetime.now().strftime("%Y-%m-%d"),)).fetchall():
                d = dict(r)
                bucket = jobs_by_date.setdefault(d["session"], {
                    "local_running": 0, "local_queued": 0, "local_other": 0,
                    "deep_running": 0, "deep_queued": 0, "deep_done": 0, "deep_failed": 0,
                })
                is_local = d["mode"] == "local_only"
                st = (d["status"] or "").upper()
                if is_local:
                    bucket["local_running" if st == "RUNNING"
                           else "local_queued" if st == "QUEUED" else "local_other"] += d["n"]
                else:
                    if st == "RUNNING":
                        bucket["deep_running"] += d["n"]
                    elif st == "QUEUED":
                        bucket["deep_queued"] += d["n"]
                    elif st in ("COMPLETED", "DONE"):
                        bucket["deep_done"] += d["n"]
                    else:
                        bucket["deep_failed"] += d["n"]

            # Sessions that only have jobs (a run with no surviving alerts) still belong here.
            known = {dict(r)["session"] for r in sessions}
            extra = [d for d in jobs_by_date if d not in known]

        rows = []
        for r in sessions:
            d = dict(r)
            d.update(jobs_by_date.get(d["session"], {}))
            rows.append(d)
        for d in extra:
            rows.append({
                "session": d, "alerts": 0, "intraday": 0, "graded": 0, "archived": 0,
                "with_setup": 0, **jobs_by_date[d],
            })
        rows.sort(key=lambda x: x["session"], reverse=True)

        # Drop dates with neither alerts nor jobs. A weekend (or a day the poller was down) has no
        # alerts and no jobs, and an empty row in this table reads as "we lost something".
        def _is_empty(r):
            job_total = sum(
                v for k, v in r.items()
                if k.startswith(("local_", "deep_")) and isinstance(v, int)
            )
            return not r.get("alerts") and not job_total

        dropped = [r["session"] for r in rows if _is_empty(r)]
        rows = [r for r in rows if not _is_empty(r)]

        return {"sessions": rows, "limit": int(limit), "empty_dates_hidden": dropped}
    except Exception as e:
        logger.error(f"Error in get_session_history: {e}")
        return {"sessions": [], "error": str(e)}


@router.get("/api/jobs")
def get_research_jobs(date: Optional[str] = None):
    """Fetch research jobs from SQLite with accurate master-thread liveness tracking.

    `date` filters to a single session via active_research_jobs.target_date. Without it the
    panels mixed every date together, so a job that failed 21 hours ago sat in the same list as
    one that had been running for 51 seconds. `available_dates` is always returned so the UI can
    offer the picker.
    """
    with get_db() as conn:
        c = conn.cursor()
        today_str = datetime.now().strftime("%Y-%m-%d")
        utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        eff_date = (date or "").strip()
        if not eff_date:
            eff_date = today_str

        if eff_date.lower() == "all":
            where = ""
            params: tuple = ()
        elif eff_date == today_str:
            # `started_at` is written in UTC across the codebase, so after ~5pm local the
            # UTC date is already tomorrow: filtering today's panel on the LOCAL date alone
            # dropped every evening job out of the list. When viewing today, accept either
            # clock; a past-date filter stays exact.
            where = (
                "WHERE (target_date = ? OR substr(started_at, 1, 10) IN (?, ?)) "
                "OR status IN ('RUNNING', 'QUEUED')"
            )
            params = (eff_date, eff_date, utc_today)
        else:
            where = "WHERE (target_date = ? OR substr(started_at, 1, 10) = ?) OR status IN ('RUNNING', 'QUEUED')"
            params = (eff_date, eff_date)

        available_dates = [
            r[0] for r in c.execute(
                "SELECT DISTINCT COALESCE(target_date, substr(started_at, 1, 10)) FROM active_research_jobs "
                "WHERE (target_date IS NOT NULL AND TRIM(target_date) != '') OR started_at IS NOT NULL "
                "ORDER BY 1 DESC LIMIT 60"
            ).fetchall() if r[0] and (r[0] <= today_str or r[0] == utc_today)
        ]
        if today_str not in available_dates:
            available_dates.insert(0, today_str)

        jobs = c.execute(f"""
            SELECT * FROM active_research_jobs
            {where}
            ORDER BY
                CASE status
                    WHEN 'RUNNING' THEN 1
                    WHEN 'QUEUED' THEN 2
                    ELSE 3
                END,
                started_at DESC
            LIMIT 300
        """, params).fetchall()
        raw_jobs_list = []
        for r in jobs:
            item = dict(r)
            job_id = item.get("job_id")
            thread = ACTIVE_RESEARCH_WORKERS.get(job_id)
            subproc = ACTIVE_RESEARCH_SUBPROCS.get(job_id)

            t_date = item.get("target_date") or (item.get("started_at") or "")[:10] or today_str
            item["target_date"] = t_date
            ticker_sym = (item.get("ticker") or "").upper().strip()
            rep_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_summary.md"
            arb_file = config.BASE_DIR / "reports" / t_date / f"{ticker_sym}_arbitration.md"
            has_arb = arb_file.exists()
            has_rep = rep_file.exists() or has_arb
            item["has_report"] = has_rep
            item["has_arbitration"] = has_arb
            item["report_date"] = t_date

            if thread is not None and thread.is_alive():
                is_alive = True
            elif subproc is not None and subproc.poll() is None:
                is_alive = True
            else:
                if item["status"] == "RUNNING":
                    pid = item.get("pid")
                    is_alive = is_research_process_alive(pid, ticker_sym, job_id)
                    if not is_alive:
                        live_pid = find_live_research_pid(ticker_sym, job_id)
                        if live_pid:
                            is_alive = True
                            item["pid"] = live_pid

                    if not is_alive:
                        started_dt = None
                        if item.get("started_at"):
                            try:
                                started_dt = datetime.fromisoformat(item["started_at"])
                                if started_dt.tzinfo is None:
                                    started_dt = started_dt.replace(tzinfo=timezone.utc)
                            except Exception:
                                pass
                        elapsed_s = (datetime.now(timezone.utc) - started_dt).total_seconds() if started_dt else 9999
                        if elapsed_s > 120 or item.get("stage") not in ("SCRAPING", "STARTING"):
                            if has_rep:
                                item["status"] = "COMPLETED"
                                item["stage"] = "DONE"
                                new_err = None
                            else:
                                item["status"] = "FAILED"
                                item["stage"] = "ERROR"
                                new_err = "Process terminated before generating report"
                                item["error_message"] = new_err
                            try:
                                with get_db() as c_db:
                                    c_db.cursor().execute(
                                        "UPDATE active_research_jobs SET status = ?, stage = ?, completed_at = ?, error_message = ? WHERE job_id = ? AND status = 'RUNNING'",
                                        (item["status"], item["stage"], datetime.now(timezone.utc).isoformat(), new_err, job_id),
                                    )
                                    c_db.commit()
                            except Exception:
                                pass
                else:
                    is_alive = False

            item["is_alive"] = is_alive
            if job_id:
                from src.utils.research_wrap_up import is_wrap_up_requested
                item["log_url"] = f"/api/jobs/{job_id}/logs"
                item["raw_log_url"] = f"/api/jobs/{job_id}/logs?raw=true"
                item["wrapping_up"] = bool(item.get("status") == "RUNNING" and is_wrap_up_requested(job_id, item.get("ticker") or ""))
            raw_jobs_list.append(item)

        # Deduplicate strictly: each ticker appears exactly once (RUNNING > QUEUED > latest finished)
        seen_tickers = set()
        deduped_jobs = []
        for j in raw_jobs_list:
            sym = (j.get("ticker") or "").upper().strip()
            if not sym or sym in seen_tickers:
                continue
            seen_tickers.add(sym)
            deduped_jobs.append(j)

        def _is_local_job(j):
            if j.get("mode") == "local_only":
                return True
            if j.get("stage") == "LOCAL_DONE":
                return True
            if "skipped by triage gate" in str(j.get("stage_detail") or "").lower():
                return True
            if j.get("status") == "COMPLETED" and not j.get("has_report") and j.get("stage") not in ("DONE", "DEEP_RESEARCH", "ARBITRATION"):
                return True
            return False

        local_queue = [j for j in deduped_jobs if _is_local_job(j)]
        deep_queue = [j for j in deduped_jobs if not _is_local_job(j)]

        active_local_count = get_active_local_research_count()
        active_full_count = get_active_full_research_count()
        active_mid_count = get_active_mid_research_count()
        active_cloud_count = get_active_cloud_research_count()
        active_deep_count = get_active_deep_research_count()
        return {
            "jobs": deduped_jobs,
            "local_queue": local_queue,
            "deep_queue": deep_queue,
            # Slot counts stay GLOBAL, not date-scoped: you cannot free a GPU slot by filtering
            # to another day, so showing a per-date count would under-report real occupancy.
            "local_slots_used": active_local_count,
            "local_slots_max": MAX_CONCURRENT_LOCAL,
            "full_slots_used": active_full_count,
            "full_slots_max": MAX_CONCURRENT_FULL,
            "mid_slots_used": active_mid_count,
            "mid_slots_max": MAX_CONCURRENT_MID,
            "cloud_slots_used": active_cloud_count,
            "cloud_slots_max": MAX_CONCURRENT_CLOUD,
            "deep_slots_used": active_deep_count,
            "deep_slots_max": MAX_CONCURRENT_DEEP,
            "max_concurrent": MAX_CONCURRENT_RESEARCH,
            "date": eff_date,
            "today": today_str,
            "available_dates": available_dates,
        }


class ResearchRequest(BaseModel):
    ticker: Optional[str] = None
    tickers: Optional[List[str]] = None
    mode: str = "full"  # "full" | "scrape_only" | "deep_only" | "local_only"
    date: Optional[str] = None
    force: bool = False
    tier: str = "MID"  # "LITE" | "MID" | "FULL" | "CLOUD"


@router.post("/api/research/run")
def trigger_research(req: ResearchRequest):
    """Trigger research pipeline asynchronously with automatic slot queueing and SQLite tracking."""
    init_db()

    ticker_raw = (req.ticker or "").strip()
    if not ticker_raw and req.tickers:
        ticker_raw = ",".join(str(t) for t in req.tickers if t).strip()
    if not ticker_raw:
        raise HTTPException(status_code=400, detail="Ticker is required")

    tickers = [t.strip().upper() for t in re.split(r"[,;\s]+", ticker_raw) if t.strip()]
    if not tickers:
        raise HTTPException(status_code=400, detail="Ticker is required")
    for t in tickers:
        if not re.match(r"^[A-Z0-9]{1,6}(?:[./][A-Z0-9]{1,2})?$", t):
            raise HTTPException(status_code=400, detail=f"Invalid ticker format: {t}")
    if req.date and req.date.strip():
        if not re.match(r'^\d{4}-\d{2}-\d{2}$', req.date.strip()):
            raise HTTPException(status_code=400, detail=f"Invalid date format: {req.date}")

    req_mode = str(req.mode or "full").lower().strip()
    req_tier = str(req.tier or "MID").upper().strip()
    if req_mode == "lite_only":
        req_mode = "deep_only"
        req_tier = "LITE"
    elif req_mode == "mid_only":
        req_mode = "deep_only"
        req_tier = "MID"
    elif req_mode == "deep_full":
        req_mode = "deep_only"
        req_tier = "FULL"
    elif req_mode == "cloud_only":
        req_mode = "deep_only"
        req_tier = "CLOUD"

    if req_tier not in ("LITE", "MID", "FULL", "CLOUD"):
        req_tier = "MID"

    # CLOUD is a provider switch: run the deep-research phase only so no local-LLM
    # triage subprocess is started. Missing artifacts are auto-scraped by the pipeline.
    if req_tier == "CLOUD" and req_mode in ("full", "scrape_deep", "deep_only"):
        req_mode = "deep_only"

    if len(tickers) > 1:
        results = []
        for t in tickers:
            sub_req = ResearchRequest(ticker=t, mode=req_mode, date=req.date, force=req.force, tier=req_tier)
            results.append(trigger_research(sub_req))
        started = sum(1 for r in results if r.get("status") == "started")
        queued = sum(1 for r in results if r.get("status") == "queued")
        return {
            "status": "batch_dispatched",
            "count": len(results),
            "started": started,
            "queued": queued,
            "jobs": results,
        }

    ticker_u = tickers[0]

    # Prevent duplicate active or queued jobs for the same ticker
    with get_db() as conn:
        c = conn.cursor()
        # Ensure tier column exists
        try:
            c.execute("ALTER TABLE active_research_jobs ADD COLUMN tier TEXT DEFAULT 'MID'")
        except Exception:
            pass
        existing = c.execute(
            "SELECT job_id, status, pid, mode, tier FROM active_research_jobs WHERE ticker = ? AND status IN ('RUNNING', 'QUEUED')",
            (ticker_u,)
        ).fetchone()
        existing_queued_jid = None
        if existing:
            jid = existing["job_id"]
            thread = ACTIVE_RESEARCH_WORKERS.get(jid)
            is_alive = thread.is_alive() if thread else False
            existing_pid = existing["pid"] if "pid" in existing.keys() else None
            if not is_alive and existing_pid:
                is_alive = is_research_process_alive(existing_pid, ticker_u, jid)

            if not is_alive:
                live_pid = find_live_research_pid(ticker_u, jid)
                if live_pid:
                    is_alive = True
                    c.execute("UPDATE active_research_jobs SET pid = ? WHERE job_id = ?", (live_pid, jid))
                    conn.commit()

            if existing["status"] == "RUNNING" and is_alive:
                return {
                    "status": "running",
                    "job_id": jid,
                    "ticker": ticker_u,
                    "mode": existing["mode"] if "mode" in existing.keys() else req_mode,
                    "tier": existing["tier"] if "tier" in existing.keys() else req_tier,
                }
            elif existing["status"] == "QUEUED":
                existing_queued_jid = jid
            else:
                c.execute(
                    "UPDATE active_research_jobs SET status = 'FAILED', stage = 'ERROR', error_message = 'Process died unexpectedly', completed_at = ? WHERE job_id = ?",
                    (datetime.now(timezone.utc).isoformat(), jid),
                )
                conn.commit()

    target_date = req.date.strip() if (req.date and req.date.strip()) else datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")

    if not req.force and req_mode in ("full", "deep_only"):
        report_file = config.BASE_DIR / "reports" / target_date / f"{ticker_u}_summary.md"
        arbitration_file = config.BASE_DIR / "reports" / target_date / f"{ticker_u}_arbitration.md"
        if report_file.exists() and arbitration_file.exists():
            append_log(f"⏭️ [Skip] {ticker_u} already has a completed deep research report for {target_date}. Skipping to preserve slots.")
            return {
                "status": "skipped",
                "job_id": None,
                "ticker": ticker_u,
                "mode": req_mode,
                "tier": req_tier,
                "target_date": target_date,
                "message": f"{ticker_u} already researched for {target_date}",
            }

    if not req.force and req_mode in ("full", "deep_only"):
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
        with get_db() as conn:
            gated = conn.cursor().execute(
                "SELECT job_id FROM active_research_jobs WHERE ticker = ? AND target_date = ? AND status = 'COMPLETED' "
                "AND stage_detail LIKE '%skipped by triage gate%' AND completed_at > ? LIMIT 1",
                (ticker_u, target_date, cutoff),
            ).fetchone()
        if gated:
            return {
                "status": "skipped",
                "job_id": None,
                "ticker": ticker_u,
                "mode": req_mode,
                "tier": req_tier,
                "target_date": target_date,
                "message": f"{ticker_u} failed the triage gate for {target_date} within 12h; use force to re-run",
            }

    job_id = existing_queued_jid or f"job_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{ticker_u}"
    log_file = str(LOGS_DIR / f"{job_id}.log")

    from src.ui.services.research_queue import DEEP_SLOTS_PER_JOB, local_slot_cap
    is_local_job = (req_mode == "local_only")
    is_cloud_job = (req_tier == "CLOUD")
    active_local_count = get_active_local_research_count()
    active_deep_count = get_active_deep_research_count()
    active_cloud_count = get_active_cloud_research_count()
    deep_gpu_used = (
        (min(LLM_SLOTS - 1, active_deep_count * DEEP_SLOTS_PER_JOB) if LLM_SLOTS >= 2 else active_deep_count)
        if is_local_job else active_deep_count
    )
    total_slots_available = max(
        0,
        LLM_SLOTS - chat_reserve_count() - deep_gpu_used - active_local_count,
    )

    with get_db() as conn:
        remaining_deep_queued = conn.cursor().execute(
            "SELECT COUNT(*) FROM active_research_jobs WHERE status = 'QUEUED' AND mode != 'local_only' "
            "AND UPPER(COALESCE(tier, 'MID')) != 'CLOUD'"
        ).fetchone()[0]

    if is_local_job:
        eff_local_cap = local_slot_cap(has_queued_deep=(remaining_deep_queued > 0), queued_deep_count=remaining_deep_queued)
        can_run = (
            active_local_count < eff_local_cap
            and total_slots_available > 0
        )
        max_slots = MAX_CONCURRENT_LOCAL
        q_label = "Local Queue"
        active_slot_count = active_local_count
    elif is_cloud_job:
        # CLOUD inference is external, so it does not consume a local GPU slot.
        can_run = active_cloud_count < MAX_CONCURRENT_CLOUD
        max_slots = MAX_CONCURRENT_CLOUD
        q_label = "Cloud Slot"
        active_slot_count = active_cloud_count
    else:
        can_run = (
            active_deep_count < MAX_CONCURRENT_DEEP
            and total_slots_available > 0
        )
        max_slots = MAX_CONCURRENT_DEEP
        q_label = f"Deep Slot ({req_tier})"
        active_slot_count = active_deep_count

    if can_run:
        try:
            with get_db() as conn:
                start_stage = "LOCAL_TRIAGE" if is_local_job else "STARTING"
                start_detail = "Starting Local Triage" if is_local_job else f"Starting Deep Research ({req_tier})"
                if existing_queued_jid:
                    conn.cursor().execute("""
                        UPDATE active_research_jobs
                        SET mode = ?, pid = ?, stage = ?, status = 'RUNNING', started_at = ?, log_file = ?, target_date = ?, stage_detail = ?, tier = ?
                        WHERE job_id = ?
                    """, (req_mode, os.getpid(), start_stage, datetime.now(timezone.utc).isoformat(), log_file, target_date, start_detail, req_tier, job_id))
                else:
                    conn.cursor().execute("""
                        INSERT INTO active_research_jobs (job_id, ticker, mode, pid, stage, status, started_at, log_file, target_date, stage_detail, tier)
                        VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?)
                    """, (job_id, ticker_u, req_mode, os.getpid(), start_stage, datetime.now(timezone.utc).isoformat(), log_file, target_date, start_detail, req_tier))
                conn.commit()
        except sqlite3.IntegrityError:
            # Duplicate active job for this ticker — return the existing one
            with get_db() as conn:
                row = conn.cursor().execute(
                    "SELECT job_id FROM active_research_jobs WHERE ticker = ? AND status IN ('RUNNING','QUEUED')",
                    (ticker_u,),
                ).fetchone()
            if row:
                return {"status": "running", "job_id": row["job_id"], "ticker": ticker_u, "mode": req_mode, "tier": req_tier}
            raise HTTPException(status_code=409, detail="Duplicate job conflict for ticker")

        worker_thread = threading.Thread(target=run_research_worker, args=(job_id, ticker_u, req_mode, target_date, req.force, req_tier), daemon=True)
        ACTIVE_RESEARCH_WORKERS[job_id] = worker_thread
        worker_thread.start()
        append_log(f"🚀 Started research [{req_tier}] for {ticker_u} in open slot ({q_label}: {active_slot_count + 1}/{max_slots}).")
        return {
            "status": "started",
            "job_id": job_id,
            "ticker": ticker_u,
            "mode": req_mode,
            "tier": req_tier,
            "stage": start_stage,
            "log_file": log_file,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "active_slots": active_slot_count + 1,
            "max_slots": max_slots,
        }
    else:
        try:
            with get_db() as conn:
                q_detail = "Queued for Local Triage" if is_local_job else f"Queued for Deep Research ({req_tier})"
                if existing_queued_jid:
                    conn.cursor().execute("""
                        UPDATE active_research_jobs
                        SET mode = ?, stage = 'QUEUED', status = 'QUEUED', started_at = ?, log_file = ?, target_date = ?, stage_detail = ?, tier = ?
                        WHERE job_id = ?
                    """, (req_mode, datetime.now(timezone.utc).isoformat(), log_file, target_date, q_detail, req_tier, job_id))
                else:
                    conn.cursor().execute("""
                        INSERT INTO active_research_jobs (job_id, ticker, mode, pid, stage, status, started_at, log_file, target_date, stage_detail, tier)
                        VALUES (?, ?, ?, ?, 'QUEUED', 'QUEUED', ?, ?, ?, ?, ?)
                    """, (job_id, ticker_u, req_mode, None, datetime.now(timezone.utc).isoformat(), log_file, target_date, q_detail, req_tier))
                conn.commit()
        except sqlite3.IntegrityError:
            with get_db() as conn:
                row = conn.cursor().execute(
                    "SELECT job_id FROM active_research_jobs WHERE ticker = ? AND status IN ('RUNNING','QUEUED')",
                    (ticker_u,),
                ).fetchone()
            if row:
                return {"status": "queued", "job_id": row["job_id"], "ticker": ticker_u, "mode": req_mode, "tier": req_tier}
            raise HTTPException(status_code=409, detail="Duplicate job conflict for ticker")

        q_label = "Local Queue" if is_local_job else "Deep Queue"
        append_log(f"📥 [{q_label}] Concurrency slots full ({active_slot_count}/{max_slots}). Queued {ticker_u} [{req_tier}] for research.")
        return {
            "status": "queued",
            "job_id": job_id,
            "ticker": ticker_u,
            "mode": req_mode,
            "tier": req_tier,
            "stage": "QUEUED",
            "log_file": log_file,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "active_slots": active_slot_count,
            "max_slots": max_slots,
        }


@router.post("/api/research/arbitrate/{ticker}")
def run_arbitration_for_ticker_endpoint(ticker: str, date: Optional[str] = None):
    """
    Fast-path endpoint to execute Senior PM Ponytail Arbitration for a ticker
    that already has Model A & Model B reports generated.
    """
    ticker_u = validate_ticker(ticker)
    target_date = date.strip() if (date and date.strip()) else datetime.now().strftime("%Y-%m-%d")

    from scripts.run_arbitration_pass import run_ticker_arbitration
    import threading

    def _bg_arbitrate():
        try:
            run_ticker_arbitration(ticker=ticker_u, date_str=target_date)
        except Exception as e:
            logger.error(f"[{ticker_u}] Fast arbitration error: {e}", exc_info=True)

    t = threading.Thread(target=_bg_arbitrate, daemon=True)
    t.start()

    return {
        "status": "started",
        "ticker": ticker_u,
        "date": target_date,
        "message": f"Senior PM Arbitration launched in background for {ticker_u}.",
    }


@router.get("/api/research/timings")
def get_research_timings_endpoint(
    ticker: Optional[str] = None,
    job_id: Optional[str] = None,
    target_date: Optional[str] = None,
    date: Optional[str] = None,
    limit: int = 100,
):
    """Retrieve stage timings recorded for deep research jobs."""
    from src.tracking.watch_manager import get_research_timings
    d = target_date or date
    timings = get_research_timings(ticker=ticker, job_id=job_id, target_date=d, limit=limit)
    return {"status": "ok", "count": len(timings), "timings": timings}


@router.post("/api/jobs/{job_id}/kill")
def kill_research_job_endpoint(job_id: str):
    """Terminate a specific research job and its entire subprocess tree, freeing slot for queue."""
    subproc = ACTIVE_RESEARCH_SUBPROCS.get(job_id)
    if subproc:
        try:
            subproc.kill()
        except Exception:
            pass

    with get_db() as conn:
        c = conn.cursor()
        job = c.execute("SELECT * FROM active_research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if job:
            pid = job["pid"]
            if is_research_process_alive(pid, job["ticker"], job_id) and pid != os.getpid():
                try:
                    parent = psutil.Process(pid)
                    for child in parent.children(recursive=True):
                        child.kill()
                    parent.kill()
                except Exception:
                    pass

            c.execute(
                "UPDATE active_research_jobs SET status = 'KILLED', stage = 'TERMINATED', completed_at = ? WHERE job_id = ?",
                (datetime.now(timezone.utc).isoformat(), job_id),
            )
            conn.commit()

    ACTIVE_RESEARCH_WORKERS.pop(job_id, None)
    ACTIVE_RESEARCH_SUBPROCS.pop(job_id, None)

    ticker_name = job["ticker"] if job else job_id
    try:
        from src.utils.research_wrap_up import clear_wrap_up
        clear_wrap_up(job_id, ticker_name)
    except Exception:
        pass
    kill_msg = f"🛑 Terminated Research Job {job_id} ({ticker_name}) to free VRAM slot."
    append_log(kill_msg)

    # Write kill marker to the job log file so the log viewer shows why it stopped
    try:
        log_file = LOGS_DIR / f"{job_id}.log"
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write(f"[{datetime.now().strftime('%H:%M:%S')}] 🛑 Job killed by user via UI. Process tree terminated.\n")
    except Exception:
        pass

    dispatch_next_queued_job()
    return {"status": "killed", "job_id": job_id}


@router.post("/api/jobs/{job_id}/wrap-up")
def wrap_up_research_job_endpoint(job_id: str):
    """Signal a running Deep Research job to stop extra tool rounds/rebuttals and finalize its report + arbitration soon."""
    from src.utils.research_wrap_up import request_wrap_up

    ticker_name = ""
    with get_db() as conn:
        c = conn.cursor()
        job = c.execute("SELECT job_id, ticker, status FROM active_research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
        ticker_name = str(job["ticker"] or "").upper()
        c.execute(
            "UPDATE active_research_jobs SET stage_detail = '⚡ Wrapping up (user requested)...' WHERE job_id = ? AND status = 'RUNNING'",
            (job_id,),
        )
        conn.commit()

    request_wrap_up(job_id, ticker_name)
    msg = f"⚡ [Wrap Up] Signaled {ticker_name} ({job_id}) to skip remaining tool rounds & finalize report + arbitration."
    append_log(msg)
    try:
        log_file = LOGS_DIR / f"{job_id}.log"
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")
    except Exception:
        pass
    return {"status": "wrapping_up", "job_id": job_id, "ticker": ticker_name}


def _resolve_job_record_and_log(job_id: str) -> tuple[Optional[dict], Optional[Path]]:
    """Resolve database job record and log file path for a given job_id or ticker symbol."""
    raw_str = (job_id or "").strip()
    if not raw_str:
        return None, None
    clean_id = Path(raw_str).name
    if clean_id.endswith(".log"):
        clean_id = clean_id[:-4]

    job_row = None
    with get_db() as conn:
        c = conn.cursor()
        r = c.execute("SELECT * FROM active_research_jobs WHERE job_id = ?", (clean_id,)).fetchone()
        if r:
            job_row = dict(r)
        else:
            r = c.execute(
                "SELECT * FROM active_research_jobs WHERE UPPER(ticker) = ? ORDER BY started_at DESC LIMIT 1",
                (clean_id.upper(),),
            ).fetchone()
            if r:
                job_row = dict(r)

    candidates: list[Path] = []
    if job_row and job_row.get("log_file"):
        candidates.append(Path(job_row["log_file"]))
    candidates.append(LOGS_DIR / f"{clean_id}.log")
    if job_row:
        candidates.append(LOGS_DIR / f"{job_row['job_id']}.log")
        ticker = job_row.get("ticker")
        if ticker:
            for p in sorted(LOGS_DIR.glob(f"job_*_{ticker}.log"), reverse=True):
                candidates.append(p)
            for p in sorted(LOGS_DIR.glob(f"*{ticker}*.log"), reverse=True):
                candidates.append(p)

    resolved_path = None
    for cand in candidates:
        if cand and cand.exists():
            resolved_path = cand.resolve()
            break

    # Security check: prevent directory traversal outside workspace
    if resolved_path:
        base_res = str(config.BASE_DIR.resolve())
        logs_res = str(LOGS_DIR.resolve())
        p_res = str(resolved_path)
        if not (p_res.startswith(logs_res) or p_res.startswith(base_res)):
            return job_row, None

    if not resolved_path:
        target_id = job_row["job_id"] if job_row else clean_id
        resolved_path = (LOGS_DIR / f"{target_id}.log").resolve()

    return job_row, resolved_path


@router.get("/api/jobs/{job_id}")
def get_research_job_endpoint(job_id: str):
    """Retrieve metadata, execution status, and log endpoints for a specific research job or ticker."""
    job_row, log_path = _resolve_job_record_and_log(job_id)
    if not job_row and (not log_path or not log_path.exists()):
        raise HTTPException(status_code=404, detail=f"No job or log file found for '{job_id}'")

    jid = job_row["job_id"] if job_row else Path(job_id).name
    is_alive = False
    if job_row:
        thread = ACTIVE_RESEARCH_WORKERS.get(jid)
        subproc = ACTIVE_RESEARCH_SUBPROCS.get(jid)
        if thread is not None and thread.is_alive():
            is_alive = True
        elif subproc is not None and subproc.poll() is None:
            is_alive = True
        elif job_row.get("status") == "RUNNING":
            pid = job_row.get("pid")
            ticker_sym = job_row.get("ticker", "")
            is_alive = is_research_process_alive(pid, ticker_sym, jid)
            if not is_alive:
                live_pid = find_live_research_pid(ticker_sym, jid)
                if live_pid:
                    is_alive = True
                    job_row["pid"] = live_pid

    has_log = bool(log_path and log_path.exists())
    log_size = log_path.stat().st_size if has_log else 0

    return {
        "status": "ok",
        "job_id": jid,
        "ticker": job_row.get("ticker") if job_row else None,
        "is_alive": is_alive,
        "has_log": has_log,
        "log_file": str(log_path) if log_path else None,
        "log_size_bytes": log_size,
        "log_url": f"/api/jobs/{jid}/logs",
        "raw_log_url": f"/api/jobs/{jid}/logs?raw=true",
        "job": job_row,
    }


@router.get("/api/jobs/{job_id}/logs")
@router.get("/api/jobs/{job_id}/log")
def get_job_logs_endpoint(
    job_id: str,
    lines: int = 500,
    tail: Optional[int] = None,
    offset: int = 0,
    raw: bool = False,
    format: Optional[str] = None,
    download: bool = False,
):
    """Expose research job logs via the API (JSON lines by default, or plain text / download)."""
    job_row, log_path = _resolve_job_record_and_log(job_id)
    jid = job_row["job_id"] if job_row else Path(job_id).name
    t_sym = job_row.get("ticker") if job_row else None

    # Handle QUEUED state before log file is created
    if job_row and job_row.get("status") == "QUEUED" and (not log_path or not log_path.exists()):
        msg = f"Job {jid} ({t_sym or 'unknown'}) is currently QUEUED. Log file will be generated once execution begins."
        if raw or (format and format.lower() in ("raw", "text", "plain")):
            return PlainTextResponse(msg)
        return {
            "status": "queued",
            "job_id": jid,
            "ticker": t_sym,
            "job_status": "QUEUED",
            "stage": job_row.get("stage", "QUEUED"),
            "stage_detail": job_row.get("stage_detail"),
            "tier": job_row.get("tier"),
            "mode": job_row.get("mode"),
            "is_alive": False,
            "message": msg,
            "total_lines": 0,
            "returned_lines": 0,
            "lines": [],
            "logs": [],
            "log_file": str(log_path) if log_path else None,
            "raw_url": f"/api/jobs/{jid}/logs?raw=true",
        }

    if not log_path or not log_path.exists():
        if job_row:
            err_msg = job_row.get("error_message") or f"No log content recorded yet for job {jid} (status: {job_row.get('status')})."
            if raw or (format and format.lower() in ("raw", "text", "plain")):
                return PlainTextResponse(err_msg)
            return {
                "status": "ok",
                "job_id": jid,
                "ticker": t_sym,
                "job_status": job_row.get("status", "UNKNOWN"),
                "stage": job_row.get("stage"),
                "stage_detail": job_row.get("stage_detail"),
                "tier": job_row.get("tier"),
                "mode": job_row.get("mode"),
                "is_alive": False,
                "message": err_msg,
                "total_lines": 0,
                "returned_lines": 0,
                "lines": [],
                "logs": [],
                "log_file": str(log_path) if log_path else None,
                "raw_url": f"/api/jobs/{jid}/logs?raw=true",
            }
        raise HTTPException(status_code=404, detail=f"No log file found for job '{job_id}'")

    if download:
        return FileResponse(
            path=str(log_path),
            filename=f"{jid}.log",
            media_type="text/plain",
        )

    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read log file: {e}")

    if raw or (format and format.lower() in ("raw", "text", "plain")):
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    all_lines = content.splitlines()
    limit = tail if tail is not None else lines

    if limit and limit > 0:
        sliced = all_lines[-limit:]
    else:
        sliced = all_lines

    if offset and offset > 0:
        sliced = sliced[offset:]

    is_alive = False
    if job_row:
        thread = ACTIVE_RESEARCH_WORKERS.get(jid)
        subproc = ACTIVE_RESEARCH_SUBPROCS.get(jid)
        if thread is not None and thread.is_alive():
            is_alive = True
        elif subproc is not None and subproc.poll() is None:
            is_alive = True
        elif job_row.get("status") == "RUNNING":
            pid = job_row.get("pid")
            is_alive = is_research_process_alive(pid, t_sym, jid)
            if not is_alive:
                live_pid = find_live_research_pid(t_sym, jid)
                if live_pid:
                    is_alive = True

    return {
        "status": "ok",
        "job_id": jid,
        "ticker": t_sym,
        "job_status": job_row.get("status") if job_row else "COMPLETED",
        "stage": job_row.get("stage") if job_row else "DONE",
        "stage_detail": job_row.get("stage_detail") if job_row else None,
        "tier": job_row.get("tier") if job_row else None,
        "mode": job_row.get("mode") if job_row else None,
        "is_alive": is_alive,
        "error_message": job_row.get("error_message") if job_row else None,
        "started_at": job_row.get("started_at") if job_row else None,
        "completed_at": job_row.get("completed_at") if job_row else None,
        "target_date": job_row.get("target_date") if job_row else None,
        "log_file": str(log_path),
        "total_lines": len(all_lines),
        "returned_lines": len(sliced),
        "lines": sliced,
        "logs": sliced,
        "raw_url": f"/api/jobs/{jid}/logs?raw=true",
    }


@router.get("/api/jobs/{job_id}/raw")
def get_job_raw_log_endpoint(job_id: str):
    """Direct plain-text endpoint for a job log."""
    return get_job_logs_endpoint(job_id=job_id, raw=True)


_ECO_LOCKS_GUARD = threading.Lock()
_ECO_LOCKS: dict[str, threading.Lock] = {}


@router.get("/api/research/ecosystem/{ticker}")
def get_ecosystem_endpoint(ticker: str, run: bool = False, refresh: bool = False):
    """On-demand ecosystem map: serves 14d SQLite cache immediately; ONLY runs grounded search when `run=1`.

    Uses a per-ticker lock so concurrent clicks on the same ticker deduplicate onto SQLite cache
    while distinct tickers run in parallel.
    """
    try:
        from src.logic.ecosystem_discovery import discover_and_score_theme

        sym = str(ticker or "").strip().upper()
        if not sym:
            return {"success": False, "available": False, "error": "ticker required"}
        cache_only = not bool(run or refresh)
        with _ECO_LOCKS_GUARD:
            tk_lock = _ECO_LOCKS.setdefault(sym, threading.Lock())
        with tk_lock:
            out = discover_and_score_theme(
                f"{sym} suppliers customers and competitors",
                anchor_ticker=sym,
                allow_web=True,
                cache_only=cache_only,
                force_refresh=bool(refresh),
            )
        avail = bool(out.get("candidates"))
        return {"success": True, "available": avail, "needs_run": bool(cache_only and not avail), **out}
    except Exception as e:
        logger.error(f"Error in get_ecosystem_endpoint: {e}", exc_info=True)
        return {"success": False, "available": False, "error": str(e)}


@router.post("/api/research/ecosystem/{ticker}/queue")
def queue_ecosystem_endpoint(ticker: str, top_n: int = 3):
    """Queue the top N unmoved Stage-2 ecosystem candidates into Deep Research."""
    try:
        from src.logic.ecosystem_discovery import discover_and_score_theme

        sym = str(ticker or "").strip().upper()
        out = discover_and_score_theme(f"{sym} suppliers customers and competitors", anchor_ticker=sym, queue_top_n=int(top_n))
        return {"success": True, "queued": out.get("queued") or [], "candidates": out.get("candidates") or []}
    except Exception as e:
        logger.error(f"Error in queue_ecosystem_endpoint: {e}", exc_info=True)
        return {"success": False, "queued": [], "error": str(e)}


