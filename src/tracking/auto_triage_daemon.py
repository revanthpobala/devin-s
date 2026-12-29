"""
Autonomous Background Alert Triage Daemon.
Continuously monitors SQLite trading_alerts.db for pending or newly ingested alerts
and automatically runs local LLM triage without requiring manual user interaction.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from src import config
from src.tracking.alert_db import update_research_status
from src.tracking.alert_evaluator import evaluate_alert_payload
from src.ui.services.research_queue import dispatch_next_queued_job
from src.tracking.watch_manager import _get_connection, _db_lock

logger = logging.getLogger(__name__)


def _coverage_prices(symbols: List[str]) -> Dict[str, float]:
    """Surveillance batch first (Yahoo/Alpaca), Schwab execution batch for whatever it missed."""
    from src.clients.price_client import get_current_prices_batch

    prices: Dict[str, float] = {}
    try:
        prices = dict(get_current_prices_batch(symbols, context="surveillance") or {})
    except Exception as e_px:
        logger.warning(f"Queue coverage surveillance prices failed: {type(e_px).__name__} {e_px}")
    rest = [s for s in symbols if not prices.get(s)]
    if rest:
        try:
            prices.update({k: v for k, v in (get_current_prices_batch(rest, context="execution") or {}).items() if v})
        except Exception as e_px:
            logger.warning(f"Queue coverage execution prices failed: {type(e_px).__name__} {e_px}")
    return prices


def _ensure_queue_coverage(today_str: Optional[str] = None):
    """Coverage guarantee: ensure any research_queue symbol with no alert today gets a synthetic alert to evaluate."""
    today_str = today_str or datetime.now().strftime("%Y-%m-%d")
    try:
        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT symbol, setup FROM research_queue
                WHERE date = ?
            """, (today_str,))
            items = cur.fetchall()
            if not items:
                return
            now_iso = datetime.now(timezone.utc).isoformat()
            syms = sorted({(s_ or "").strip().upper() for s_, _ in items if (s_ or "").strip()})
            known = {r[0] for r in cur.execute("SELECT symbol FROM alerts WHERE date = ?", (today_str,))}
            prices: Dict[str, float] = {}
            fresh = [x for x in syms if x not in known]
            # Synthetic rows from earlier cycles that never got a price (the surveillance batch fails
            # intermittently in market hours: 30-70% of weekday synth rows were stored with NULL).
            unpriced = {r[0] for r in cur.execute(
                "SELECT symbol FROM alerts WHERE date = ? AND message_id LIKE 'synth-%' "
                "AND alert_price IS NULL AND market_price IS NULL", (today_str,))}
            need = sorted(set(fresh) | unpriced)
            if need:
                prices = _coverage_prices(need)
            for sym, setup in items:
                sym_u = (sym or "").strip().upper()
                if not sym_u:
                    continue
                msg_id = f"synth-{sym_u}-{today_str}"
                px = prices.get(sym_u) or None
                cur.execute("""
                    INSERT OR IGNORE INTO alerts (
                        message_id, date, timestamp, symbol, action, strategy, setup, status, created_at, raw_payload,
                        alert_price, market_price
                    ) VALUES (?, ?, ?, ?, 'LONG', 'Swing', ?, 'PENDING', ?, '{}', ?, ?)
                """, (msg_id, today_str, now_iso, sym_u, setup or 'Screener', now_iso, px, px))
            # Self-heal: fill rows inserted earlier without a price; never overwrite a stored price.
            for sym_u in unpriced:
                px = prices.get(sym_u)
                if px:
                    cur.execute(
                        "UPDATE alerts SET alert_price = ?, market_price = ? "
                        "WHERE message_id = ? AND alert_price IS NULL AND market_price IS NULL",
                        (px, px, f"synth-{sym_u}-{today_str}"),
                    )
            missing = [s for s in need if not prices.get(s)]
            if missing:
                logger.warning(f"Queue coverage: no price for {len(missing)} of {len(need)} symbol(s): {', '.join(missing[:10])}")
            conn.commit()
    except Exception as e:
        logger.debug(f"Queue coverage sync note: {e}")


# --- material-change gate: re-run deep research only when the prior plan is stale or the picture changed ---

MAX_AGE_SESSIONS = 5
MOVE_ATR_TRIGGER = 1.0


def _sessions_between(d0: date, d1: date) -> int:
    from src.utils.market_calendar import trading_days_between

    return trading_days_between(d0, d1)


def last_report_date(ticker: str, before: str) -> Optional[str]:
    root = config.BASE_DIR / "reports"
    if not root.exists():
        return None
    for d in sorted((p.name for p in root.iterdir() if p.is_dir() and p.name < before), reverse=True):
        if (root / d / f"{ticker}_watch_levels.json").exists():
            return d
    return None


def _live_price(ticker: str) -> Optional[float]:
    try:
        from src.clients.price_client import get_current_prices_batch

        px = (get_current_prices_batch([ticker], context="surveillance") or {}).get(ticker)
        return float(px) if px else None
    except Exception:
        return None


def _prior_close_and_daily_atr(ticker: str, d: str) -> Tuple[Optional[float], Optional[float]]:
    try:
        from src.data.datawindow_loader import load_datawindow

        dw = load_datawindow(ticker, d) or {}
        close = float(dw.get("close") or 0) or None
        em = float(dw.get("Exp Move Pct 21b") or 0)
        atr = close * em / 100.0 / math.sqrt(21) if close and em else None
        return close, atr
    except Exception:
        return None, None


def _todays_dossier(ticker: str, today: str) -> Optional[Tuple[bool, str]]:
    """Research done today is extended, not redone: stale only when price broke its stop or reached target 1."""
    levels = None
    for f in (config.BASE_DIR / "data" / "raw" / today / ticker / f"{ticker}_watch_levels.json",
              config.BASE_DIR / "reports" / today / f"{ticker}_watch_levels.json"):
        if f.exists():
            try:
                levels = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                levels = None
            break
    if levels is None:
        rep = config.BASE_DIR / "reports" / today
        return (False, "researched today") if (rep / f"{ticker}_arbitration.md").exists() or (rep / f"{ticker}_summary.md").exists() else None
    plan = levels.get("shares_plan") or {}
    stop = plan.get("tactical_stop") or plan.get("breakout_stop")
    t1 = plan.get("target_1")
    px = _live_price(ticker)
    sign = -1.0 if str(plan.get("side") or levels.get("side") or "LONG").upper() == "SHORT" else 1.0
    if px and stop and sign * (px - float(stop)) < 0:
        return True, f"price {px:g} broke today's stop {float(stop):g}"
    if px and t1 and sign * (px - float(t1)) >= 0:
        return True, f"price {px:g} reached today's target 1 {float(t1):g}"
    return False, "researched today, levels intact"


def needs_fresh_research(ticker: str, today: str, held: bool = False) -> Tuple[bool, str]:
    """True when no recent plan exists, the plan is >= 5 sessions old, or price moved >= 1 ATR since it. Held names always refresh."""
    ticker = ticker.upper()
    if held:
        return True, "held position"
    done = _todays_dossier(ticker, today)
    if done is not None:
        return done
    prior = last_report_date(ticker, today)
    if not prior:
        return True, "no prior plan"
    age = _sessions_between(datetime.strptime(prior, "%Y-%m-%d").date(), datetime.strptime(today, "%Y-%m-%d").date())
    if age >= MAX_AGE_SESSIONS:
        return True, f"plan {age} sessions old"
    close, atr = _prior_close_and_daily_atr(ticker, prior)
    px = _live_price(ticker)
    if close and atr and px and abs(px - close) >= MOVE_ATR_TRIGGER * atr:
        return True, f"moved {abs(px - close) / atr:.1f} ATR since {prior}"
    return False, f"plan from {prior} still valid"


def _dispatch_deep_research_if_needed(ticker: str, date_str: str):
    ticker = ticker.upper()
    if not ticker:
        return
    report_dir = config.BASE_DIR / "reports" / date_str
    has_report = (
        (report_dir / f"{ticker}_summary.md").exists()
        or (report_dir / f"{ticker}_arbitration.md").exists()
    )
    if has_report:
        return
    try:
        from src.tracking.catalyst_ledger import held_book

        fresh, why = needs_fresh_research(ticker, date_str, held=ticker in set(held_book()["equity"]))
        if not fresh:
            logger.info(f"[AutoTriageDaemon] {ticker}: {why}; no re-research.")
            return
    except Exception as e_fr:
        logger.debug(f"freshness check skipped for {ticker}: {e_fr}")
    db_path = config.research_watch_db_path()
    if not db_path.exists():
        return
    try:
        with _db_lock:
            with _get_connection() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT job_id FROM active_research_jobs WHERE LOWER(ticker) = ? AND target_date = ? "
                    "AND status IN ('QUEUED', 'RUNNING', 'COMPLETED') "
                    "AND NOT (COALESCE(mode, '') = 'scrape_only' AND status = 'COMPLETED')",
                    (ticker.lower(), date_str),
                )
                if c.fetchone():
                    return
                job_id = f"auto-{ticker}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
                c.execute(
                    "INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, target_date, stage_detail) VALUES (?, ?, 'local_only', 'QUEUED', 'QUEUED', ?, ?, 'Queued for Local Triage')",
                    (job_id, ticker, datetime.now(timezone.utc).isoformat(), date_str),
                )
                conn.commit()
        dispatch_next_queued_job()
        logger.info(f"🤖 [AutoTriageDaemon] Enqueued local research triage for {ticker}: {job_id}")
    except Exception as e:
        logger.warning(f"Failed to dispatch research for {ticker}: {e}")

def enqueue_touch_mid(ticker: str, date_str: str) -> bool:
    """Priority MID deep job for a zone touch on a stale dossier. One live job per ticker."""
    ticker = ticker.upper()
    try:
        with _db_lock:
            with _get_connection() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT 1 FROM active_research_jobs WHERE LOWER(ticker) = ? AND mode != 'local_only' AND status IN ('QUEUED', 'RUNNING')",
                    (ticker.lower(),),
                )
                if c.fetchone():
                    return False
                c.execute(
                    "INSERT INTO active_research_jobs (job_id, ticker, mode, stage, status, started_at, target_date, stage_detail, tier) VALUES (?, ?, 'deep_only', 'QUEUED', 'QUEUED', ?, ?, 'TOUCH zone arrival', 'MID')",
                    (f"touch-{ticker}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}", ticker, datetime.now(timezone.utc).isoformat(), date_str),
                )
                conn.commit()
        dispatch_next_queued_job()
        return True
    except Exception as e:
        logger.warning(f"Failed to queue touch research for {ticker}: {e}")
        return False


def _top_up_idle_deep_slots():
    """Capacity governor: when a deep slot idles and nothing is queued, enqueue held names then today's queue names with a stale/missing plan."""
    try:
        from src.ui.services.research_queue import (
            MAX_CONCURRENT_DEEP,
            get_active_deep_research_count,
            get_active_local_research_count,
        )
        from src.tracking.catalyst_ledger import held_book

        today = datetime.now().strftime("%Y-%m-%d")
        db_path = config.research_watch_db_path()
        if not db_path.exists():
            return
        with _db_lock:
            with _get_connection() as conn:
                queued = conn.execute("SELECT COUNT(*) FROM active_research_jobs WHERE status = 'QUEUED'").fetchone()[0]
        idle = MAX_CONCURRENT_DEEP - get_active_deep_research_count() - get_active_local_research_count() - queued
        if idle <= 0:
            return
        held = list(held_book()["equity"])
        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
            pool = [r[0].strip().upper() for r in conn.execute("SELECT symbol FROM research_queue WHERE date = ?", (today,)) if r[0]]
        for sym in list(dict.fromkeys(held + pool)):
            if idle <= 0:
                break
            before = queued
            _dispatch_deep_research_if_needed(sym, today)
            with _db_lock:
                with _get_connection() as conn:
                    queued = conn.execute("SELECT COUNT(*) FROM active_research_jobs WHERE status = 'QUEUED'").fetchone()[0]
            if queued > before:
                idle -= 1
    except Exception as e:
        logger.debug(f"capacity governor note: {e}")


_daemon_instance: Optional["AutoTriageDaemon"] = None
_daemon_lock = threading.Lock()


def is_llm_server_online(timeout: float = 2.0) -> bool:
    """Check if the local llama-server /health endpoint is responsive."""
    try:
        r = requests.get("http://127.0.0.1:8000/health", timeout=timeout)
        return r.status_code == 200
    except Exception:
        return False


def _gate_exempt(alert: Dict[str, Any]) -> bool:
    """Coverage rows (research_queue) and Intraday position alerts keep the LLM path."""
    return (
        str(alert.get("message_id") or "").startswith("synth-")
        or str(alert.get("strategy") or "").strip() == "Intraday"
    )


def _data_window_gate(alert: Dict[str, Any], dw: Optional[Dict[str, Any]] = None) -> tuple:
    from src.logic.data_window_filter import datawindow_gate

    try:
        return datawindow_gate((alert.get("symbol") or "").strip().upper(), alert.get("date"), dw=dw)
    except Exception as e:
        return False, [f"gate error {type(e).__name__}"]


def _alerts_db():
    """Alerts DB path, resolved per call.

    `from ... import DB_PATH` captured the value at import time, so this module kept
    pointing at the original database even when DB_PATH was redirected -- which is how it
    could read a different alerts table than the rest of the pipeline wrote to.
    """
    from src.tracking.alert_db import DB_PATH

    return DB_PATH


def _open_daily_session_date(now_et: Optional[datetime] = None) -> Optional[str]:
    """Previous completed NYSE session date while its Daily alert window is still open (weekends, holidays, pre-open)."""
    from src.utils.market_calendar import last_completed_session, next_session_open_et, to_et

    cur_et = to_et(now_et)
    last_done = last_completed_session(cur_et)
    if last_done.isoformat() != cur_et.date().isoformat() and cur_et < next_session_open_et(last_done):
        return last_done.isoformat()
    return None


def _is_measured_alert(alert: Dict[str, Any]) -> bool:
    blob = f"{alert.get('setup') or ''} {alert.get('raw_payload') or ''}"
    return "Measured Lane Check" in blob


def _update_daily_alert_state(
    msg_id: Optional[str],
    status: str,
    routing_stage: str,
    llm_decision: Optional[str],
) -> None:
    if not msg_id:
        return
    with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
        conn.execute(
            "UPDATE alerts SET status = ?, routing_stage = ?, llm_decision = ? WHERE message_id = ?",
            (status, routing_stage, llm_decision, msg_id),
        )
        conn.commit()


SCRAPE_RETRY_COOLDOWN_SEC = 300


def enqueue_daily_scrape(ticker: str, alert_date: str, is_measured: bool = False) -> bool:
    """Queue one scrape_only job per (ticker, alert_date).

    Dedupes QUEUED/RUNNING jobs, promotes QUEUED jobs for Measured Lane Check alerts,
    and retries after FAILED (or stale midday COMPLETED) with a cooldown against tight failure loops.
    """
    ticker = (ticker or "").strip().upper()
    d_str = str(alert_date or "").strip()[:10]
    if not ticker or not d_str:
        return False
    desired_detail = "Measured Lane Check (scrape)" if is_measured else "Daily close scrape"
    try:
        from src.ui.state import get_db as _get_rq_db, init_db as _init_rq_db

        _init_rq_db()
        with _db_lock:
            with _get_rq_db() as conn:
                c = conn.cursor()
                existing = c.execute(
                    "SELECT job_id, status, stage_detail FROM active_research_jobs "
                    "WHERE UPPER(ticker) = ? AND target_date = ? AND mode = 'scrape_only' "
                    "AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
                    (ticker, d_str),
                ).fetchone()
                if existing:
                    if (
                        is_measured
                        and existing["status"] == "QUEUED"
                        and not str(existing["stage_detail"] or "").startswith("Measured Lane Check")
                    ):
                        c.execute(
                            "UPDATE active_research_jobs SET stage_detail = ? WHERE job_id = ?",
                            (desired_detail, existing["job_id"]),
                        )
                        conn.commit()
                    return False
                recent = c.execute(
                    "SELECT completed_at FROM active_research_jobs "
                    "WHERE UPPER(ticker) = ? AND target_date = ? AND mode = 'scrape_only' "
                    "AND status IN ('FAILED', 'COMPLETED') AND completed_at IS NOT NULL "
                    "ORDER BY completed_at DESC LIMIT 1",
                    (ticker, d_str),
                ).fetchone()
                if recent and recent["completed_at"]:
                    try:
                        done_dt = datetime.fromisoformat(str(recent["completed_at"]).replace("Z", "+00:00"))
                        if done_dt.tzinfo is None:
                            done_dt = done_dt.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc) - done_dt).total_seconds() < SCRAPE_RETRY_COOLDOWN_SEC:
                            return False
                    except ValueError:
                        pass
                job_id = f"daily-scrape-{ticker}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
                c.execute(
                    "INSERT INTO active_research_jobs "
                    "(job_id, ticker, mode, stage, status, started_at, target_date, stage_detail, tier) "
                    "VALUES (?, ?, 'scrape_only', 'QUEUED', 'QUEUED', ?, ?, ?, 'MID')",
                    (job_id, ticker, datetime.now(timezone.utc).isoformat(), d_str, desired_detail),
                )
                conn.commit()
        dispatch_next_queued_job()
        logger.info(f"[DailyAlert] Queued scrape_only for {ticker} ({d_str}): {job_id} [{desired_detail}]")
        return True
    except Exception as e:
        logger.warning(f"Failed to enqueue daily scrape for {ticker} ({d_str}): {e}")
        return False


def handle_daily_alert(alert: Dict[str, Any], *, now_et: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Shared entry point for every Daily alert (used by main.py, AutoTriageDaemon, and evaluate_batch_pending).

    1. Requires a fresh Data Window from the alert date captured at/after bar-final time (no older fallback).
    2. If missing/stale: expires as EXPIRED_NO_DATA after next session open, else queues one scrape_only job
       (Measured Lane Check first) and keeps status PENDING_SCRAPE with llm_decision NULL.
    3. Once fresh: runs maybe_measured_ticket FIRST for every Daily alert. Measured Lane Check alerts always
       terminate with a 'MEASURED:' decision and never fall through to the Data Window gate.
    """
    if str(alert.get("strategy") or "").strip() != "Daily":
        return None
    from src.data.datawindow_loader import load_fresh_datawindow
    from src.tracking.alert_db import get_eastern_date_str
    from src.utils.market_calendar import next_session_open_et, to_et

    symbol = (alert.get("symbol") or alert.get("ticker") or "").strip().upper()
    msg_id = alert.get("message_id")
    alert_date = str(alert.get("date") or "").strip()[:10] or get_eastern_date_str(alert.get("timestamp"))
    is_measured = _is_measured_alert(alert)
    cur_et = to_et(now_et)
    try:
        expired = cur_et >= next_session_open_et(date.fromisoformat(alert_date))
    except ValueError:
        expired = True

    dw, reason = load_fresh_datawindow(symbol, alert_date)
    if dw is None:
        if expired:
            decision = f"EXPIRED_NO_DATA: {reason}"
            _update_daily_alert_state(msg_id, "EXPIRED_NO_DATA", "ARCHIVED", decision)
            logger.info(f"[DailyAlert] {symbol} ({alert_date}) -> {decision}")
            return {"handled": True, "status": "EXPIRED_NO_DATA", "llm_decision": decision, "reason": reason, "ticket": None}
        enqueue_daily_scrape(symbol, alert_date, is_measured=is_measured)
        _update_daily_alert_state(msg_id, "PENDING_SCRAPE", "PENDING_SCRAPE", None)
        logger.info(f"[DailyAlert] {symbol} ({alert_date}) -> PENDING_SCRAPE ({reason})")
        return {"handled": True, "status": "PENDING_SCRAPE", "llm_decision": "", "reason": reason, "ticket": None}

    mt = None
    ticket_err: Optional[str] = None
    try:
        from src.logic.order_ticket import maybe_measured_ticket

        mt = maybe_measured_ticket(symbol, alert_date, dw=dw, now_et=cur_et)
    except Exception as e_mt:
        ticket_err = type(e_mt).__name__
        logger.warning(f"[DailyAlert] measured ticket failed for {symbol} ({alert_date}): {e_mt}")

    if is_measured:
        if mt:
            decision = f"MEASURED: PAPER ticket {mt['lane']}"
        elif expired:
            decision = f"MEASURED: expired past next session open ({alert_date})"
        elif ticket_err:
            decision = f"MEASURED: ticket check failed ({ticket_err})"
        else:
            decision = "MEASURED: no lane on Data Window"
        _update_daily_alert_state(msg_id, "PROCESSED", "COMPLETED", decision)
        logger.info(f"[DailyAlert] {symbol} ({alert_date}) -> {decision}")
        return {"handled": True, "status": "PROCESSED", "llm_decision": decision, "ticket": mt, "dw": dw}

    if expired:
        decision = f"EXPIRED_NO_DATA: past next session open ({alert_date})"
        _update_daily_alert_state(msg_id, "EXPIRED_NO_DATA", "ARCHIVED", decision)
        return {"handled": True, "status": "EXPIRED_NO_DATA", "llm_decision": decision, "ticket": None, "dw": dw}

    if str(alert.get("status") or "") == "PENDING_SCRAPE":
        _update_daily_alert_state(msg_id, "INGESTED", "RECORDED", None)

    return {"handled": False, "status": "READY", "ticket": mt, "dw": dw}


def get_pending_alerts_count(date_str: Optional[str] = None) -> int:
    """Alerts not yet triaged for `date_str` (default: today ET plus any open-window prior-session Daily alerts)."""
    try:
        explicit_date = date_str is not None
        if date_str is None:
            from src.tracking.alert_db import get_eastern_date_str

            date_str = get_eastern_date_str()
        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
            cur = conn.cursor()
            base_where = """
                (llm_decision IS NULL OR llm_decision = '' OR llm_decision = '```' OR llm_decision = '...' OR llm_decision = 'AI EVALUATED')
                  AND COALESCE(status, '') NOT IN ('FAILED', 'EXPIRED_NO_DATA')
                  AND COALESCE(routing_stage, 'RECORDED') != 'ARCHIVED'
            """
            total = 0
            if date_str:
                row = cur.execute(f"SELECT count(*) FROM alerts WHERE {base_where} AND date = ?", (date_str,)).fetchone()
                total += int(row[0]) if row else 0
            else:
                row = cur.execute(f"SELECT count(*) FROM alerts WHERE {base_where}").fetchone()
                total += int(row[0]) if row else 0
            if not explicit_date:
                prev_daily = _open_daily_session_date()
                if prev_daily and prev_daily != date_str:
                    row2 = cur.execute(
                        f"SELECT count(*) FROM alerts WHERE {base_where} AND date = ? AND strategy = 'Daily'",
                        (prev_daily,),
                    ).fetchone()
                    total += int(row2[0]) if row2 else 0
                exp_clause = "AND date != ?" if (prev_daily and prev_daily != date_str) else ""
                exp_params = (date_str, prev_daily) if exp_clause else (date_str,)
                row3 = cur.execute(
                    f"SELECT count(*) FROM alerts WHERE {base_where} AND strategy = 'Daily' "
                    f"AND status = 'PENDING_SCRAPE' AND date < ? {exp_clause}",
                    exp_params,
                ).fetchone()
                total += int(row3[0]) if row3 else 0
            return total
    except Exception as e:
        logger.debug(f"Error querying pending alerts count: {e}")
        return 0


class AutoTriageDaemon(threading.Thread):
    """Background worker daemon that polls for pending alerts and automatically triages them."""

    def __init__(self, poll_interval: int = 8, batch_size: int = 15):
        super().__init__(name="AutoTriageDaemon", daemon=True)
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self._stop_event = threading.Event()
        self.total_triaged = 0
        self.total_skipped = 0
        self.last_run_time: Optional[str] = None
        self.is_processing = False

    def stop(self):
        self._stop_event.set()

    def run(self):
        logger.info(f"🤖 [AutoTriageDaemon] started (poll_interval={self.poll_interval}s, batch_size={self.batch_size}).")
        while not self._stop_event.is_set():
            try:
                # 0. Coverage guarantee: ensure queue candidates are staged as pending alerts
                _ensure_queue_coverage()

                # 1. Quick check: Are there any pending alerts in SQLite?
                pending = get_pending_alerts_count()
                if pending > 0:
                    llm_online = is_llm_server_online()
                    self.is_processing = True
                    self._process_batch(llm_online=llm_online)
                    self.is_processing = False
                    if not llm_online:
                        logger.debug("[AutoTriageDaemon] Local LLM server offline or busy. Daily checks ran; LLM triage waiting...")
            except Exception as e:
                self.is_processing = False
                logger.warning(f"[AutoTriageDaemon] cycle error: {e}")

            self._stop_event.wait(self.poll_interval)

        logger.info("🤖 [AutoTriageDaemon] stopped.")

    def _process_batch(self, llm_online: bool = True):
        """Evaluate pending alerts with attempt cap and fair rotation across PENDING_SCRAPE backlogs."""
        try:
            from src.tracking.alert_db import get_eastern_date_str

            today = get_eastern_date_str()
            prev_daily = _open_daily_session_date()
            with sqlite3.connect(str(_alerts_db()), timeout=20.0) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                query = """
                    SELECT * FROM alerts
                    WHERE date = ?
                      AND (llm_decision IS NULL OR llm_decision = ''
                           OR llm_decision = '```' OR llm_decision = '...'
                           OR llm_decision = 'AI EVALUATED')
                      AND COALESCE(status, '') NOT IN ('FAILED', 'EXPIRED_NO_DATA')
                      AND COALESCE(routing_stage, 'RECORDED') != 'ARCHIVED'
                    ORDER BY timestamp DESC
                """
                cur.execute(query, (today,))
                all_rows = list(cur.fetchall())
                seen_ids = {r["message_id"] for r in all_rows}
                if prev_daily and prev_daily != today:
                    cur.execute(
                        """
                        SELECT * FROM alerts
                        WHERE date = ?
                          AND strategy = 'Daily'
                          AND (llm_decision IS NULL OR llm_decision = ''
                               OR llm_decision = '```' OR llm_decision = '...'
                               OR llm_decision = 'AI EVALUATED')
                          AND COALESCE(status, '') NOT IN ('FAILED', 'EXPIRED_NO_DATA')
                          AND COALESCE(routing_stage, 'RECORDED') != 'ARCHIVED'
                        ORDER BY timestamp DESC
                        """,
                        (prev_daily,),
                    )
                    for r in cur.fetchall():
                        if r["message_id"] not in seen_ids:
                            seen_ids.add(r["message_id"])
                            all_rows.append(r)
                cur.execute(
                    """
                    SELECT * FROM alerts
                    WHERE strategy = 'Daily'
                      AND status = 'PENDING_SCRAPE'
                      AND date < ?
                      AND (llm_decision IS NULL OR llm_decision = '')
                      AND COALESCE(routing_stage, 'RECORDED') != 'ARCHIVED'
                    ORDER BY timestamp ASC
                    """,
                    (today,),
                )
                for r in cur.fetchall():
                    if r["message_id"] not in seen_ids:
                        seen_ids.add(r["message_id"])
                        all_rows.append(r)

            if not all_rows:
                return

            checked_seq = getattr(self, "_checked_seq", None)
            if checked_seq is None:
                checked_seq = {}
                self._checked_seq = checked_seq
            for stale_id in list(checked_seq):
                if stale_id not in seen_ids:
                    checked_seq.pop(stale_id, None)
            seq_num = getattr(self, "_seq_counter", 0)
            # Rotate oldest-checked first (never starve rows 16+ behind PENDING_SCRAPE),
            # keeping newly arrived non-PENDING_SCRAPE alerts ahead on ties.
            ordered = sorted(
                enumerate(all_rows),
                key=lambda pair: (
                    checked_seq.get(pair[1]["message_id"], 0),
                    1 if str(pair[1]["status"] or "") == "PENDING_SCRAPE" else 0,
                    pair[0],
                ),
            )
            rows = [r for _, r in ordered[:self.batch_size]]

            logger.info(f"🤖 [AutoTriageDaemon] Autonomously triaging batch of {len(rows)} pending alert(s) (pool={len(all_rows)})...")
            batch_count = 0
            for row in rows:
                if self._stop_event.is_set():
                    break
                alert_dict = dict(row)
                msg_id = alert_dict.get("message_id")
                seq_num += 1
                checked_seq[msg_id] = seq_num
                self._seq_counter = seq_num
                raw_attempts = alert_dict.get("triage_attempts") or 0
                try:
                    attempts = int(raw_attempts)
                except (ValueError, TypeError):
                    attempts = 0

                # Check paper-only Pine EARLY before anything else (Intraday alerts skip the DW gate).
                from src.tracking.paper_0dte import is_pine_early_alert, record_pine_early
                if is_pine_early_alert(alert_dict):
                    try:
                        record_pine_early(alert_dict)
                    except Exception as e_pe:
                        logger.warning(f"[AutoTriageDaemon] Pine EARLY store failed for {alert_dict.get('symbol')}: {e_pe}")
                    _update_daily_alert_state(msg_id, "PROCESSED", "COMPLETED", "PAPER_ONLY: Pine EARLY")
                    self.total_skipped += 1
                    continue

                daily_dw = None
                if str(alert_dict.get("strategy") or "").strip() == "Daily":
                    daily_res = handle_daily_alert(alert_dict)
                    if daily_res and daily_res.get("handled"):
                        if daily_res.get("status") != "PENDING_SCRAPE":
                            self.total_skipped += 1
                        continue
                    daily_dw = daily_res.get("dw") if daily_res else None

                if not llm_online:
                    continue

                # Attempt cap (3 attempts max)
                if attempts >= 3:
                    try:
                        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
                            conn.execute(
                                "UPDATE alerts SET status = 'FAILED', llm_decision = 'FAILED', routing_stage = 'ARCHIVED' WHERE message_id = ?",
                                (msg_id,)
                            )
                            conn.commit()
                        logger.info(f"[AutoTriageDaemon] Alert {msg_id} exceeded attempt cap ({attempts} >= 3) -> marked FAILED")
                    except Exception as e_up:
                        logger.warning(f"[AutoTriageDaemon] Failed marking {msg_id} as FAILED: {e_up}")
                    continue

                if not _gate_exempt(alert_dict):
                    gate_ok, gate_fails = _data_window_gate(alert_dict, dw=daily_dw) if daily_dw is not None else _data_window_gate(alert_dict)
                    if not gate_ok:
                        reason = "; ".join(gate_fails)
                        try:
                            with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
                                conn.execute(
                                    "UPDATE alerts SET llm_decision = ? WHERE message_id = ?",
                                    (f"SKIPPED (no LLM): Data Window gate: {reason}", msg_id),
                                )
                                conn.commit()
                        except Exception as e_skip:
                            logger.warning(f"[AutoTriageDaemon] Failed recording skip for {msg_id}: {e_skip}")
                            continue
                        self.total_skipped += 1
                        logger.info(f"[AutoTriageDaemon] {alert_dict.get('symbol')} skipped, no LLM: {reason}")
                        continue

                new_attempts = attempts + 1
                try:
                    with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
                        try:
                            conn.execute("UPDATE alerts SET triage_attempts = ? WHERE message_id = ?", (new_attempts, msg_id))
                        except sqlite3.OperationalError:
                            conn.execute("ALTER TABLE alerts ADD COLUMN triage_attempts INTEGER DEFAULT 0")
                            conn.execute("UPDATE alerts SET triage_attempts = ? WHERE message_id = ?", (new_attempts, msg_id))
                        conn.commit()
                except Exception as e_att:
                    logger.debug(f"[AutoTriageDaemon] Error recording attempt for {msg_id}: {e_att}")

                try:
                    res = evaluate_alert_payload(alert_dict, use_tools=False)
                    batch_count += 1
                    self.total_triaged += 1
                    decision = (res.get('llm_decision') or '').upper()
                    sym = (alert_dict.get('symbol') or '').strip().upper()
                    d_str = alert_dict.get('date') or today
                    logger.info(f"🤖 [AutoTriageDaemon] Triaged {sym} ({d_str}): {decision}")
                    if 'PASS' in decision:
                        update_research_status(sym, d_str, 'LOCAL_PASS')
                        _dispatch_deep_research_if_needed(sym, d_str)
                    elif 'WATCH' in decision:
                        update_research_status(sym, d_str, 'LOCAL_WATCH')
                        if str(alert_dict.get("strategy") or "").strip() != "Intraday":
                            # The alert card cannot PASS without a scraped Data Window, and the scrape only happens inside
                            # the local_only job, so a WATCH-only dispatch would never start. Real local research
                            # (scrape + run_local_research) decides send_for_deep_research.
                            _dispatch_deep_research_if_needed(sym, d_str)
                    elif 'CUT' in decision:
                        update_research_status(sym, d_str, 'LOCAL_CUT')
                    elif 'NO CHART DATA' in decision:
                        enqueue_daily_scrape(sym, d_str)
                    elif new_attempts >= 3 and not decision:
                        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
                            conn.execute(
                                "UPDATE alerts SET status = 'FAILED', llm_decision = 'FAILED', routing_stage = 'ARCHIVED' WHERE message_id = ?",
                                (msg_id,)
                            )
                            conn.commit()
                except Exception as e:
                    logger.warning(f"[AutoTriageDaemon] Failed evaluating {alert_dict.get('symbol')}: {e}")
                    status_val = 'FAILED' if new_attempts >= 3 else 'PENDING'
                    decision_val = 'FAILED' if new_attempts >= 3 else None
                    stage_val = 'ARCHIVED' if new_attempts >= 3 else None
                    try:
                        with sqlite3.connect(str(_alerts_db()), timeout=10.0) as conn:
                            conn.execute(
                                """UPDATE alerts SET status = ?,
                                   llm_decision = COALESCE(?, llm_decision),
                                   routing_stage = COALESCE(?, routing_stage)
                                   WHERE message_id = ?""",
                                (status_val, decision_val, stage_val, msg_id)
                            )
                            conn.commit()
                    except Exception as e_db:
                        logger.warning(f"[AutoTriageDaemon] Error updating attempt count for {msg_id}: {e_db}")

            _top_up_idle_deep_slots()
            self.last_run_time = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            logger.info(f"✅ [AutoTriageDaemon] Batch complete: {batch_count} alert(s) triaged.")
        except Exception as err:
            logger.error(f"[AutoTriageDaemon] Batch processing error: {err}")

    def get_status(self) -> Dict[str, Any]:
        return {
            "is_alive": self.is_alive(),
            "is_processing": self.is_processing,
            "total_triaged": self.total_triaged,
            "total_skipped": self.total_skipped,
            "pending_count": get_pending_alerts_count(),
            "last_run_time": self.last_run_time,
            "llm_online": is_llm_server_online(),
        }


def start_auto_triage_daemon(poll_interval: int = 8, batch_size: int = 15) -> AutoTriageDaemon:
    """Start the global AutoTriageDaemon singleton if not already running."""
    global _daemon_instance
    with _daemon_lock:
        if _daemon_instance is None or not _daemon_instance.is_alive():
            daemon = AutoTriageDaemon(poll_interval=poll_interval, batch_size=batch_size)
            daemon.start()
            _daemon_instance = daemon
            logger.info("🤖 [AutoTriageDaemon] Global instance launched.")
        return _daemon_instance


def get_auto_triage_status() -> Dict[str, Any]:
    """Retrieve current operational status of the auto-triage daemon."""
    global _daemon_instance
    if _daemon_instance and _daemon_instance.is_alive():
        return _daemon_instance.get_status()
    from src.tracking import backend_control as bc

    remote = bc.read()
    if bc.alive(remote) and remote.get("triage"):
        return {**remote["triage"], "pending_count": get_pending_alerts_count(), "backend": "detached"}
    return {
        "is_alive": False,
        "is_processing": False,
        "total_triaged": 0,
        "pending_count": get_pending_alerts_count(),
        "last_run_time": None,
        "llm_online": is_llm_server_online(),
    }
