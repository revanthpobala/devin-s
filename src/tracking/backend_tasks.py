"""Scheduled jobs run by the detached backend: daily options-chain log, database backups, universe sweep, the
nightly suggestion scorer (forward record) and the counterfactual scorer.

End-of-day jobs are keyed to the last completed session (not the calendar day), so a machine that was off at the
close catches up the next time the backend starts. `python -m src.tracking.backend_tasks --once` runs whatever is
due and exits (Windows Task Scheduler).

The chain log is irreplaceable history (there is no options data in the corpus), so it starts now and runs
once per trading day after the close. Rows are the raw quotes the premium-selling question needs:
implied vol, bid, ask, delta, open interest, volume near the money, 20-50 days out.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from src import config
from src.tracking import backend_control as bc

logger = logging.getLogger("backend_tasks")

DTE_MIN, DTE_MAX, BAND = 20, 50, 0.10
ALWAYS = ["SPY", "QQQ"]
MAX_TICKERS = 40
BACKUP_KEEP = 7
SKIP_DB_PREFIXES = ("notifications",)


def chain_db_path():
    return config.BASE_DIR / "data" / "options_chain_log.db"


def _init_chain_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chain (date TEXT, ticker TEXT, spot REAL, expiry TEXT, dte INTEGER, cp TEXT, strike REAL,"
        " bid REAL, ask REAL, iv REAL, delta REAL, oi INTEGER, volume INTEGER, logged_at TEXT,"
        " UNIQUE(date, ticker, expiry, cp, strike))"
    )


def parse_chain(data: Dict[str, Any], day: str, ticker: str) -> List[Dict[str, Any]]:
    """Near-the-money contracts 20-50 days out from a Schwab chain response."""
    spot = float(data.get("underlyingPrice") or 0.0)
    if spot <= 0:
        return []
    rows = []
    for cp, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for exp_key, strikes in (data.get(key) or {}).items():
            expiry = exp_key.split(":")[0]
            for strike, contracts in strikes.items():
                k = float(strike)
                if abs(k / spot - 1.0) > BAND:
                    continue
                for c in contracts:
                    dte = int(c.get("daysToExpiration") or 0)
                    if not DTE_MIN <= dte <= DTE_MAX:
                        continue
                    iv = c.get("volatility")
                    rows.append({
                        "date": day, "ticker": ticker, "spot": spot, "expiry": expiry, "dte": dte, "cp": cp, "strike": k,
                        "bid": float(c.get("bid") or 0.0), "ask": float(c.get("ask") or 0.0),
                        "iv": float(iv) if iv not in (None, "NaN") else None,
                        "delta": float(c.get("delta")) if c.get("delta") not in (None, "NaN") else None,
                        "oi": int(c.get("openInterest") or 0), "volume": int(c.get("totalVolume") or 0),
                    })
    return rows


def store_rows(rows: Iterable[Dict[str, Any]]) -> int:
    rows = list(rows)
    if not rows:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(str(chain_db_path()), timeout=30) as conn:
        _init_chain_db(conn)
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO chain VALUES (:date,:ticker,:spot,:expiry,:dte,:cp,:strike,:bid,:ask,:iv,:delta,:oi,:volume,:now)",
            [{**r, "now": now} for r in rows],
        )
        return conn.total_changes - before


def fetch_chain(ticker: str) -> Optional[Dict[str, Any]]:
    """DTE-window chain via the 4-provider router, normalized back to the
    Schwab response shape for parse_chain."""
    try:
        from src.clients.options_client import get_option_chain_grid, grid_to_schwab_chain

        return grid_to_schwab_chain(get_option_chain_grid(ticker, DTE_MIN, DTE_MAX), ticker=ticker)
    except Exception as e:
        logger.warning("chain %s failed: %s", ticker, e)
        return None


def chain_universe() -> List[str]:
    from src.tracking.position_state import list_open
    from src.tracking.schwab_portfolio_manager import get_portfolio_positions
    from src.tracking.watch_manager import get_active_watch_targets

    names: List[str] = list(ALWAYS)
    for p in get_portfolio_positions() or []:
        if p.get("asset_type") == "EQUITY":
            names.append(p.get("underlying_symbol") or p.get("symbol"))
    names += list(list_open())
    names += [t["ticker"] for t in get_active_watch_targets()]
    out: List[str] = []
    for n in names:
        n = (n or "").upper().strip()
        if n and n not in out:
            out.append(n)
    return out[:MAX_TICKERS]


def run_suggested_audit() -> Dict[str, Any]:
    """Daily multi-vehicle pass for the research ledger: sync every suggested
    vehicle (shares, layered tranches, option tiers) from watch_targets, take the
    RTH option-quote snapshot, then evaluate outcomes. Runs whether or not the
    /trades page is ever opened."""
    from src.tracking.suggested_trades_auditor import (
        backfill_missing_report_menus, evaluate_all_suggested_trades,
        sync_suggested_trades_from_watch_targets)

    try:
        out: Dict[str, Any] = {"menus_backfilled": backfill_missing_report_menus()}
    except Exception as e:
        logger.warning("report-menu backfill failed: %s", e)
        out = {"menus_backfilled": 0}
    out["synced"] = sync_suggested_trades_from_watch_targets()
    try:
        from src.tracking.regime_snapshot import log_daily_regime

        out["etf_regime_daily"] = log_daily_regime()
    except Exception as e:
        logger.warning("etf_regime_daily log failed: %s", e)
        out["etf_regime_daily"] = 0
    try:
        from src.tracking import option_quote_log

        out["option_marks"] = option_quote_log.capture(_et_now())
    except Exception as e:
        logger.warning("option quote capture failed: %s", e)
        out["option_marks"] = 0
    try:
        res = evaluate_all_suggested_trades()
        out["evaluated"] = (res or {}).get("summary", res)
    except Exception as e:
        logger.warning("suggested-trades evaluation failed: %s", e)
        out["evaluated"] = {"error": str(e)}
    return out


def run_chain_log(day: str, tickers: Optional[List[str]] = None) -> Dict[str, Any]:
    tickers = tickers if tickers is not None else chain_universe()
    stored, failed = 0, []
    for t in tickers:
        try:
            data = fetch_chain(t)
            if data is None:
                failed.append(t)
            else:
                stored += store_rows(parse_chain(data, day, t))
        except Exception as e:
            logger.warning("chain %s failed: %s", t, e)
            failed.append(t)
        time.sleep(0.6)
    return {"date": day, "tickers": len(tickers), "rows": stored, "failed": failed}


def backup_databases(day: str, keep: int = BACKUP_KEEP) -> Dict[str, Any]:
    """Consistent copies of every data/*.db (sqlite backup API) plus positions.json, pruned to `keep` days."""
    data_dir = config.BASE_DIR / "data"
    dest = data_dir / "backups" / day
    dest.mkdir(parents=True, exist_ok=True)
    done, failed = [], []
    for db in sorted(data_dir.glob("*.db")):
        if db.name.startswith(SKIP_DB_PREFIXES):
            continue
        try:
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
            dst = sqlite3.connect(str(dest / db.name))
            with dst:
                src.backup(dst)
            src.close()
            dst.close()
            done.append(db.name)
        except Exception as e:
            failed.append(f"{db.name}: {e}")
    pos = data_dir / "positions.json"
    if pos.exists():
        shutil.copy2(pos, dest / pos.name)
    days = sorted(p for p in (data_dir / "backups").iterdir() if p.is_dir())
    for old in days[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    return {"date": day, "databases": len(done), "failed": failed}


def _et_now() -> datetime:
    return datetime.now(ZoneInfo("America/New_York"))


SESSION_CLOSE = (16, 10)
MARKET_OPEN = (9, 30)
_spy_cache: Dict[str, Any] = {"ts": 0.0, "dates": None}


def last_session(now_et: datetime, spy_dates: Optional[Iterable[str]] = None) -> str:
    """Date of the last completed NYSE session (holiday- and early-close-aware).
    Clamps to the latest SPY bar date when known."""
    from src.utils.market_calendar import last_closed_session

    s = last_closed_session(now_et, close_pad_min=10).isoformat()
    prior = [x for x in (spy_dates or []) if x <= s]
    return max(prior) if prior else s


def _refresh_spy() -> None:
    dates = None
    try:
        from src.tracking.bars_store import fetch_daily

        dates = [str(b["date"])[:10] for b in fetch_daily(["SPY"], 15).get("SPY", [])] or None
    except Exception as e:
        logger.warning("session lookup failed: %s", e)
    _spy_cache.update(ts=time.time(), dates=dates or _spy_cache["dates"], busy=False)


def _spy_dates(block: bool = False) -> Optional[List[str]]:
    """Cached SPY dates; a stale cache refreshes in the background so the tick loop never waits on the network."""
    if time.time() - _spy_cache["ts"] >= 3600 and not _spy_cache.get("busy"):
        _spy_cache["busy"] = True
        if block or not _spy_cache["ts"]:
            _refresh_spy()
        else:
            threading.Thread(target=_refresh_spy, daemon=True).start()
    return _spy_cache["dates"]


def current_session(now_et: Optional[datetime] = None) -> str:
    now_et = now_et or _et_now()
    return last_session(now_et, _spy_dates())


def due_jobs(now_et: datetime, ctl: Dict[str, Any], session: Optional[str] = None) -> List[str]:
    day = now_et.strftime("%Y-%m-%d")
    session = session or last_session(now_et)
    now_ts = now_et.timestamp()
    jobs = []
    if ctl.get("last_backup_date") != day:
        jobs.append("backup")
    if ctl.get("last_log_prune_date") != day:
        jobs.append("prune_logs")
    from src.utils.market_calendar import is_trading_day

    # Chain quotes are live: only valid for the session while the market is closed since it.
    quotes_current = day == session or not is_trading_day(now_et.date()) or (now_et.hour, now_et.minute) < MARKET_OPEN
    retry = lambda key: now_ts - float(ctl.get(key) or 0) > 3600
    if quotes_current and ctl.get("last_chain_date") != session and retry("last_chain_attempt_ts"):
        jobs.append("chain")
    if retry("last_thesis_attempt_ts"):
        try:
            from src.tracking import thesis_ledger

            if thesis_ledger.has_active() and thesis_ledger.last_processed() != session:
                jobs.append("thesis")
        except Exception as e:
            logger.warning("thesis due check failed: %s", e)
    if ctl.get("last_sweep_date") != session and retry("last_sweep_attempt_ts"):
        jobs.append("sweep")
    sweeping = "sweep" in jobs
    if not sweeping and ctl.get("last_score_date") != session and retry("last_score_attempt_ts"):
        jobs.append("score")
    if (not sweeping and "score" not in jobs and ctl.get("last_counterfactual_date") != session
            and retry("last_counterfactual_attempt_ts")):
        jobs.append("counterfactual")
    if (not sweeping and "score" not in jobs and "counterfactual" not in jobs
            and ctl.get("last_scorecard_date") != session and retry("last_scorecard_attempt_ts")):
        jobs.append("scorecard")
    # Self-evaluation loops that used to be orphaned: pattern mining, forward-lane replay and
    # the superforecasting Brier calibration run after the day's scoring has written its rows.
    if (not sweeping and not {"score", "counterfactual", "scorecard"} & set(jobs)
            and ctl.get("last_learn_date") != session and retry("last_learn_attempt_ts")):
        jobs.append("learn")
    # Multi-vehicle audit runs dead last: it evaluates what the day's scoring
    # and scorecard passes just wrote, so it waits for all of them.
    if (not sweeping and "score" not in jobs and "counterfactual" not in jobs
            and "scorecard" not in jobs and ctl.get("last_audit_date") != session
            and retry("last_audit_attempt_ts")):
        jobs.append("audit")
    return jobs


_running: set = set()


def run_job(job: str, day: str, session: str) -> Any:
    """Runs one job to completion and records its result in the control file."""
    if job == "backup":
        res = backup_databases(day)
        bc.update(last_backup_date=day, last_backup=res)
    elif job == "prune_logs":
        import os
        from src.tracking.log_pruner import prune_all_logs

        action = os.getenv("LOG_PRUNE_ACTION", getattr(config, "LOG_PRUNE_ACTION", "archive")).lower()
        days = int(os.getenv("LOG_RETENTION_DAYS", getattr(config, "LOG_RETENTION_DAYS", 10)))
        res = prune_all_logs(retention_days=days, action=action, dry_run=False)
        bc.update(last_log_prune_date=day, last_log_prune=res)
    elif job == "sweep":
        from src.tracking import universe_sweep

        bc.update(last_sweep_attempt_ts=time.time())
        res = universe_sweep.run()
        bc.update(last_sweep_date=session if res["with_bars"] else None)
    elif job == "score":
        from src.tracking.suggestion_scorer import evaluate_all_suggestions

        bc.update(last_score_attempt_ts=time.time())
        out = evaluate_all_suggestions()
        res = {"scored": out["scored"], "errors": len(out["errors"])}
        bc.update(last_score_date=session, last_score=res)
    elif job == "counterfactual":
        from src.tracking import counterfactual

        bc.update(last_counterfactual_attempt_ts=time.time())
        res = counterfactual.run_all()
        bc.update(last_counterfactual_date=session, last_counterfactual=res)
    elif job == "scorecard":
        from src.tracking import research_scorecard

        bc.update(last_scorecard_attempt_ts=time.time())
        res = research_scorecard.run()
        bc.update(last_scorecard_date=session, last_scorecard=res)
    elif job == "learn":
        bc.update(last_learn_attempt_ts=time.time())
        res = {}
        try:
            from src.tracking import pattern_miner

            res["pattern_miner"] = pattern_miner.mine()
        except Exception as e_pm:
            logger.warning("pattern miner failed: %s", e_pm)
            res["pattern_miner"] = {"error": str(e_pm)}
        try:
            from src.tracking.forward_log import score_forward_lanes

            res["forward_lanes"] = score_forward_lanes(write_output=True)
        except Exception as e_fl:
            logger.warning("forward lane replay failed: %s", e_fl)
            res["forward_lanes"] = {"error": str(e_fl)}
        try:
            from src.tracking.superforecasting_auditor import run_superforecasting_audit

            res["superforecasting"] = run_superforecasting_audit()
        except Exception as e_sf:
            logger.warning("superforecasting audit failed: %s", e_sf)
            res["superforecasting"] = {"error": str(e_sf)}
        bc.update(last_learn_date=session, last_learn=res)
    elif job == "audit":
        bc.update(last_audit_attempt_ts=time.time())
        res = run_suggested_audit()
        bc.update(last_audit_date=session, last_audit=res)
    elif job == "thesis":
        from src.tracking import thesis_ledger

        bc.update(last_thesis_attempt_ts=time.time())
        res = thesis_ledger.run_nightly(session)
        bc.update(last_thesis=res)
    else:
        bc.update(last_chain_attempt_ts=time.time())
        res = run_chain_log(session)
        try:
            from src.tracking import cc_postmortem

            logger.info("cc postmortem: %s", cc_postmortem.sync(session))
        except Exception as e_cc:
            logger.warning("cc postmortem failed: %s", e_cc)
        try:
            from src.tracking import catalyst_ledger

            logger.info("catalyst ledger: %s", catalyst_ledger.run_daily(session))
        except Exception as e_cat:
            logger.warning("catalyst ledger failed: %s", e_cat)
        try:
            from src.logic import earnings_move

            logger.info("earnings ledger: %s", earnings_move.score_ledger())
        except Exception as e_el:
            logger.warning("earnings ledger failed: %s", e_el)
        try:
            from src.logic import postmortem

            logger.info("postmortem scan: %s", postmortem.scan(date.fromisoformat(session)))
        except Exception as e_pm:
            logger.warning("postmortem scan failed: %s", e_pm)
        ctl = bc.read()
        tries = ctl.get("chain_tries", {}).get(session, 0) + 1
        done = res["rows"] > 0 or tries >= 3
        bc.update(last_chain=res, chain_tries={session: tries}, **({"last_chain_date": session} if done else {}))
    logger.info("%s done: %s", job, res)
    return res


def tick() -> None:
    """Called from the backend loop. Each due job runs once in its own thread and records its result."""
    now = _et_now()
    day = now.strftime("%Y-%m-%d")
    session = current_session(now)
    for job in due_jobs(now, bc.read(), session):
        if job in _running or (job in ("score", "counterfactual", "scorecard") and "sweep" in _running):
            continue
        _running.add(job)

        def _work(job=job):
            try:
                run_job(job, day, session)
            except Exception as e:
                logger.error("%s failed: %s", job, e)
                bc.update(**{f"last_{job}_error": str(e)})
            finally:
                _running.discard(job)

        threading.Thread(target=_work, name=f"task-{job}", daemon=True).start()
    _tick_intraday_stress(now)
    _tick_paper_0dte(now)
    _tick_condor_0dte(now)
    _tick_leader_dip(now)


_leader_dip_done_date: Optional[str] = None


def _tick_leader_dip(now: datetime) -> None:
    global _leader_dip_done_date
    from src.tracking import leader_dip

    day = now.strftime("%Y-%m-%d")
    if _leader_dip_done_date == day or "leader_dip" in _running or not leader_dip.is_scan_due(now):
        return
    _running.add("leader_dip")

    def _work():
        global _leader_dip_done_date
        try:
            res = leader_dip.maybe_run_scheduled_scan(now_et=now, source="backend")
            if res.get("skipped") in (None, "already_claimed", "all_leaders_open") and not res.get("error"):
                _leader_dip_done_date = day
        except Exception as e:
            logger.warning("LEADER_DIP scan failed: %s", e)
        finally:
            _running.discard("leader_dip")

    threading.Thread(target=_work, name="task-leader-dip", daemon=True).start()


def _tick_intraday_stress(now: datetime) -> None:
    from src.tracking import market_stress

    if "intraday_stress" in _running or not market_stress.intraday_due(now, bc.read().get("last_intraday_stress_ts")):
        return
    _running.add("intraday_stress")
    bc.update(last_intraday_stress_ts=now.timestamp())

    def _work():
        try:
            market_stress.intraday_check(now)
        except Exception as e:
            logger.warning("intraday stress failed: %s", e)
        finally:
            _running.discard("intraday_stress")

    threading.Thread(target=_work, name="task-intraday-stress", daemon=True).start()


def _tick_paper_0dte(now: datetime) -> None:
    from src.tracking import paper_0dte

    ctl = bc.read()
    if "paper_0dte" not in _running and paper_0dte.is_scan_due(now, ctl.get("last_paper_0dte_minute")):
        _running.add("paper_0dte")
        bc.update(last_paper_0dte_minute=now.strftime("%Y-%m-%d %H:%M"))

        def _scan():
            try:
                paper_0dte.run_paper_0dte_scan(now)
            except Exception as e:
                logger.warning("paper 0DTE scan failed: %s", e)
            finally:
                _running.discard("paper_0dte")

        threading.Thread(target=_scan, name="task-paper-0dte", daemon=True).start()

    if "paper_0dte_score" not in _running and paper_0dte.is_score_due(now, ctl.get("last_paper_0dte_score_ts")):
        _running.add("paper_0dte_score")
        bc.update(last_paper_0dte_score_ts=now.timestamp())

        def _score():
            try:
                paper_0dte.score_pending_rows(now)
            except Exception as e:
                logger.warning("paper 0DTE score failed: %s", e)
            finally:
                _running.discard("paper_0dte_score")

        threading.Thread(target=_score, name="task-paper-0dte-score", daemon=True).start()


def _condor_bar_key(now: datetime) -> Optional[str]:
    from src.utils.market_calendar import is_trading_day, session_close_hm

    if not is_trading_day(now.date()):
        return None
    ch, cm = session_close_hm(now.date())
    hm = now.hour * 60 + now.minute
    if not (575 <= hm <= ch * 60 + cm):
        return None
    return now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")


def _condor_close_cost(legs_map: Dict[Any, Dict[str, Any]], short_put: float, short_call: float, wing_width: float) -> Optional[float]:
    long_put = round(short_put - wing_width, 2)
    long_call = round(short_call + wing_width, 2)

    def _leg_val(cp: str, strike: float) -> Optional[float]:
        q = legs_map.get((cp, float(strike)))
        if q is None:
            q = next((v for (c, sk), v in legs_map.items() if c == cp and abs(float(sk) - strike) < 1e-3), None)
        if not q:
            return None
        bid = q.get("bid")
        if bid is None or float(bid) <= 0:
            return 0.0
        mid = q.get("mid")
        return float(mid) if mid is not None and float(mid) > 0 else float(bid)

    sp, lp = _leg_val("P", short_put), _leg_val("P", long_put)
    sc, lc = _leg_val("C", short_call), _leg_val("C", long_call)
    if None in (sp, lp, sc, lc):
        return None
    return round(max(0.0, min(wing_width, (sp - lp) + (sc - lc))), 2)


def _last_completed_5m_close(ticker: str, now: datetime) -> Optional[float]:
    import pandas as pd
    from src.clients.schwab_client import get_intraday_candles
    from src.tracking.paper_0dte import candles_to_et_df

    raw = get_intraday_candles(ticker, frequency=5, lookback_bars=30, lookback_days=2, need_extended_hours_data=False)
    df = candles_to_et_df(raw)
    if df.empty:
        return None
    now_ts = pd.Timestamp(now)
    done = df[(df.index.date == now.date()) & (df.index + pd.Timedelta(minutes=5) <= now_ts)]
    return float(done["close"].iloc[-1]) if not done.empty else None


def check_open_condors_0dte(now: datetime) -> int:
    """Check open INDEX_0DTE_CONDOR rows expiring today; close on TARGET_HIT, STOP_BREACHED, or TIME_EXIT."""
    from src.clients.options_client import get_option_legs
    from src.tracking.alert_db import record_alert, update_alert_llm
    from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso
    from src.utils.market_calendar import session_close_hm

    today = now.strftime("%Y-%m-%d")
    ch, cm = session_close_hm(now.date())
    time_exit_min = ch * 60 + cm - 30
    hm = now.hour * 60 + now.minute

    with _db_lock:
        with _get_connection() as conn:
            rows = [
                dict(r)
                for r in conn.cursor().execute(
                    "SELECT id, ticker, date, options_expiration, long_strike, short_strike, "
                    "target_debit, max_loss, max_profit, trade_label "
                    "FROM suggested_trades_audit "
                    "WHERE trade_structure = 'IRON_CONDOR__INDEX_0DTE_CONDOR' "
                    "AND options_expiration = ? "
                    "AND UPPER(status) = 'IN_TRADE' "
                    "AND COALESCE(mark_provider, '') != 'condor_live'",
                    (today,),
                ).fetchall()
            ]
    if not rows:
        return 0

    closed = 0
    eval_time = _now_iso()
    for row in rows:
        tk = str(row["ticker"] or "").upper().strip()
        short_put = float(row.get("long_strike") or 0.0)
        short_call = float(row.get("short_strike") or 0.0)
        credit = float(row.get("target_debit") or 0.0)
        max_loss = float(row.get("max_loss") or 0.0)
        if not (tk and short_put > 0 and short_call > short_put and credit > 0 and max_loss > 0):
            continue
        wing_width = round(max_loss / 100.0 + credit, 4)
        chain = get_option_legs(tk, today, ttl=15)
        cost = _condor_close_cost((chain or {}).get("legs") or {}, short_put, short_call, wing_width)
        if cost is None:
            continue
        last_close = _last_completed_5m_close(tk, now)

        status = None
        if last_close is not None and (last_close < short_put or last_close > short_call):
            status = "STOP_BREACHED"
        elif cost <= 0.5 * credit:
            status = "TARGET_HIT"
        elif hm >= time_exit_min:
            status = "TIME_EXIT"
        if not status:
            continue

        max_loss_ps = max_loss / 100.0
        r_mult = round((credit - cost) / max_loss_ps, 2)
        dollar_pnl = round((credit - cost) * 100.0, 2)
        roc_pct = round(dollar_pnl / max_loss * 100.0, 2)
        px_str = f"${last_close:.2f}" if last_close is not None else "n/a"
        notes = (
            f"condor_live {status} {now.strftime('%H:%M')} ET: cost ${cost:.2f} vs credit ${credit:.2f} "
            f"(5m close {px_str}, wing {round(short_put - wing_width, 2):g}/{short_put:g}P · {short_call:g}/{round(short_call + wing_width, 2):g}C)"
        )
        with _db_lock:
            with _get_connection() as conn:
                cur = conn.cursor().execute(
                    "UPDATE suggested_trades_audit "
                    "SET status = ?, r_multiple = ?, dollar_pnl = ?, roc_pct = ?, "
                    "exit_date = ?, exit_option_mid = ?, mark_provider = 'condor_live', "
                    "outcome_notes = ?, evaluated_at = ?, last_price = COALESCE(NULLIF(?, 0), last_price) "
                    "WHERE id = ? AND UPPER(status) = 'IN_TRADE' AND COALESCE(mark_provider, '') != 'condor_live'",
                    (status, r_mult, dollar_pnl, roc_pct, today, cost, notes, eval_time, last_close or 0.0, row["id"]),
                )
                conn.commit()
                if cur.rowcount == 0:
                    continue
        mid = f"idxeng-{tk}-INDEX_0DTE_CONDOR-CONDOR-{str(row['date'])[:10]}-EXIT"
        if record_alert({
            "symbol": tk,
            "action": "EXIT",
            "strategy": "Index Engine",
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "alert_price": last_close,
            "market_price": last_close,
            "event": f"INDEX_0DTE_CONDOR {status}",
            "setup": "INDEX_0DTE_CONDOR",
            "verdict": status,
            "message_id": mid,
        }) is not False:
            update_alert_llm(mid, f"CONDOR EXIT: {status} ({r_mult:+.2f}R)", notes)
        closed += 1
    return closed


def _tick_condor_0dte(now: datetime) -> None:
    bar_key = _condor_bar_key(now)
    if not bar_key or "condor_0dte" in _running:
        return
    if bc.read().get("last_condor_0dte_bar") == bar_key:
        return
    _running.add("condor_0dte")
    bc.update(last_condor_0dte_bar=bar_key)

    def _run():
        try:
            check_open_condors_0dte(now)
        except Exception as e:
            logger.warning("condor 0DTE check failed: %s", e)
        finally:
            _running.discard("condor_0dte")

    threading.Thread(target=_run, name="task-condor-0dte", daemon=True).start()


def run_due_once() -> Dict[str, Any]:
    """Runs every due job in order (sweep, then score, then counterfactual) and returns. Skips when the backend is alive."""
    if bc.alive():
        return {"skipped": "backend running; it catches up on its own"}
    now = _et_now()
    day, session = now.strftime("%Y-%m-%d"), current_session(now)
    results: Dict[str, Any] = {"session": session}
    for _ in range(4):
        jobs = [j for j in due_jobs(now, bc.read(), session) if j not in results]
        if not jobs:
            break
        for job in jobs:
            try:
                results[job] = run_job(job, day, session)
            except Exception as e:
                logger.error("%s failed: %s", job, e)
                results[job] = {"error": str(e)}
    return results


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run due end-of-day jobs and exit")
    a = ap.parse_args()
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if a.once:
        print(run_due_once())
