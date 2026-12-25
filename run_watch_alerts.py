"""
Watchlist Trigger & Price Alert Engine
Polls live real-time quotes against extracted research report levels,
evaluates state transitions (STALKING -> IN_ZONE -> TARGET_HIT / INVALIDATED),
emits desktop/console alerts, and syncs live status to Google Sheets.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

load_dotenv()

from src import config
from src.clients.price_client import get_current_price
from src.clients.tastytrade_client import TastytradeClient
from src.logic.report_level_extractor import extract_watch_levels_from_report
from src.tracking.level_engine import (
    bars_high_20d_and_adv20,
    get_engine_state,
    rearm_for_new_day,
    volume_pace,
)
from src.tracking.sheets_tracker import SheetsTracker
from src.tracking.alert_db import get_eastern_now
from src.tracking.rsi2_scan import entry_open_passed
from src.tracking.watch_manager import (
    get_active_watch_targets,
    get_all_watch_targets,
    has_level_alert_today,
    log_trigger_alert,
    sweep_expired_watch_targets,
    sync_active_suggestions_to_watch_targets,
    update_target_live_state,
    upsert_watch_target,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] (WatchAlerts) %(message)s"
)
yf_log = logging.getLogger("yfinance")
yf_log.setLevel(logging.CRITICAL)
yf_log.propagate = False
logging.getLogger("urllib3").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class SyncResult(int):
    """An int subclass representing the count of indexed targets, enriched with sync metadata."""
    def __new__(
        cls,
        count: int,
        indexed: Optional[List[str]] = None,
        rejected: Optional[List[Dict[str, Any]]] = None,
        tt_alerts_count: int = 0,
        tt_synced: Optional[List[str]] = None,
    ):
        obj = super().__new__(cls, count)
        obj.indexed = indexed or []
        obj.rejected = rejected or []
        obj.tt_alerts_count = tt_alerts_count
        obj.tt_synced = tt_synced or []
        return obj


def _reconcile_watch_status(ticker: str, verdict: str, stop_val: Optional[float] = None) -> None:
    """The freshest dossier verdict owns the row status.

    A non-actionable verdict (CASH_SKIP / WATCH (EVENT RISK)) demotes an armed row so it can never sit in
    the live Stalking tab, and a now-valid actionable plan revives an INVALIDATED row whose stop sits below
    the live price. Terminal rows (IN_TRADE / TARGET_HIT / STOP_BREACHED / COMPLETED) are never touched.
    """
    v = str(verdict or "").upper()
    new = ("IN_ZONE" if v.startswith("ENTER") else
           "STALKING" if v in ("STALK", "ARMED", "PASS") else
           "WATCH" if v.startswith("WATCH") else
           "SKIPPED_NO_PLAN")
    try:
        from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso

        with _db_lock, _get_connection() as conn:
            row = conn.execute(
                "SELECT status, last_price FROM watch_targets WHERE UPPER(ticker) = ?", (ticker.upper(),)).fetchone()
            if not row:
                return
            cur = str(row[0] or "").upper()
            if cur in ("IN_TRADE", "TARGET_HIT", "STOP_BREACHED", "COMPLETED"):
                return
            last = row[1]
            if new in ("SKIPPED_NO_PLAN", "WATCH") and cur in ("STALKING", "IN_ZONE", "WATCH"):
                conn.execute("UPDATE watch_targets SET status = ?, updated_at = ? WHERE UPPER(ticker) = ?",
                             (new, _now_iso(), ticker.upper()))
            elif new == "STALKING" and cur == "INVALIDATED" and (last is None or (stop_val and last > stop_val)):
                conn.execute("UPDATE watch_targets SET status = 'STALKING', is_active = 1, updated_at = ?"
                             " WHERE UPPER(ticker) = ?", (_now_iso(), ticker.upper()))
            conn.commit()
    except Exception as e_rs:
        logger.debug(f"[{ticker}] watch status reconcile skipped: {e_rs}")


def sync_reports_to_watchlist(
    target_date: Optional[str] = None,
    target_ticker: Optional[str] = None,
    sync_tastytrade: Optional[bool] = None,
    force: bool = False,
) -> int:
    """Discover all generated research reports and index their structured levels into SQLite & Tastytrade.
    
    NOTE: Tastytrade cloud quote alert generation is strictly gated. By default, alerts are NOT generated
    after deep research unless explicitly enabled via sync_tastytrade=True or ENABLE_TASTYTRADE_ALERTS=1.
    """
    if sync_tastytrade is None:
        sync_tastytrade = os.getenv("ENABLE_TASTYTRADE_ALERTS", "0").lower() in ("1", "true", "yes")

    if target_ticker and not target_date:
        safe_sym = target_ticker.strip().upper().replace(":", "_")
        reports_base = config.BASE_DIR / "reports"
        if reports_base.exists():
            for d in sorted([p for p in reports_base.iterdir() if p.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", p.name)], reverse=True):
                if (d / f"{safe_sym}_summary.md").exists() or (d / f"{safe_sym}_arbitration.md").exists():
                    target_date = d.name
                    break
        if not target_date:
            raw_base = config.BASE_DIR / "data" / "raw"
            if raw_base.exists():
                for d in sorted([p for p in raw_base.iterdir() if p.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", p.name)], reverse=True):
                    if (d / safe_sym).exists():
                        target_date = d.name
                        break

    date_str = target_date or datetime.now().strftime("%Y-%m-%d")
    reports_dir = config.BASE_DIR / "reports" / date_str
    count = 0
    indexed_list: List[str] = []
    rejected_list: List[Dict[str, Any]] = []
    tt_synced_list: List[str] = []
    tt_alerts_total = 0

    if target_ticker:
        tickers = [target_ticker.strip().upper()]
    elif reports_dir.exists():
        # Find all summary or arbitration files
        tickers = set()
        for p in reports_dir.glob("*_summary.md"):
            t = p.name.replace("_summary.md", "").upper()
            tickers.add(t)
        for p in reports_dir.glob("*_arbitration.md"):
            t = p.name.replace("_arbitration.md", "").upper()
            tickers.add(t)
    else:
        tickers = set()

    tasty_client = TastytradeClient() if sync_tastytrade else None

    logger.info(f"Indexing research levels for {len(tickers)} ticker(s) on date '{date_str}'...")
    for t in sorted(tickers):
        data = extract_watch_levels_from_report(t, date_str, overwrite=force)
        if data and data.get("level_gate_rejected"):
            # Arbitration already gated and logged this plan (display-only file); re-validating it here would
            # double-log the rejection and, after a gate change, could resurrect a stale plan as a watch target.
            # The fresh non-actionable verdict still owns the row status, so demote any armed row.
            _reconcile_watch_status(t, str(data.get("verdict") or ""))
            continue
        if data:
            # Load ticker's same-date data window: data/raw/<report date>/<T>/<T>_datawindow.json
            dw_dict = {}
            safe_sym = t.replace(":", "_")
            dw_paths = [config.BASE_DIR / "data" / "raw" / date_str / safe_sym / f"{safe_sym}_datawindow.json", config.BASE_DIR / "data" / "triage" / date_str / "_DEEP_RESEARCH" / safe_sym / f"{safe_sym}_datawindow.json", config.BASE_DIR / "data" / "triage" / date_str / "force" / safe_sym / f"{safe_sym}_datawindow.json", config.BASE_DIR / "data" / "raw" / date_str / f"{safe_sym}_datawindow.json", config.BASE_DIR / "data" / "raw" / date_str / f"{safe_sym}_triage.json"]
            dw_file = next((p for p in dw_paths if p.exists()), dw_paths[0])
            if dw_file.exists():
                try:
                    dw_dict = json.loads(dw_file.read_text(encoding="utf-8"))
                except Exception as e:
                    logger.warning(f"[{t}] Error reading DW JSON {dw_file}: {e}")

            if not dw_dict:
                logger.warning(f"[{t}] No same-date Data Window found at data/raw/{date_str}/{safe_sym}/{safe_sym}_datawindow.json. Gate cannot run fully — SKIPPING upsert.")
                # Fallback to minimal dict with spot price so validate_levels can still run
                dw_dict = {"Close": data.get("current_price") or data.get("spot") or 0.0}

            # THE PLAN'S TRIGGER WINS. The stored plan for this (ticker, date) is the
            # arbitration's binding directive, so where the row already carries a
            # different breakout level the plan's trigger overwrites it here, before
            # the gate runs on it — the live GOOGL case: the row held 355.00 (the
            # options put wall a manual cockpit save picked out of the GEX block)
            # while the plan's own directive is 356.83. Without this the open-thesis
            # guard would keep the row's number and the name would alert on a level
            # the research never authorized, and the gate would validate the wrong
            # trigger. Only the trigger is corrected: the row's own zone, stop and
            # targets are a live record and stay as they are.
            try:
                from src.tracking import plan_repair

                _existing = next(
                    (r for r in get_all_watch_targets()
                     if r.get("ticker") == t and str(r.get("date") or "") == date_str),
                    None,
                )
                _recon = plan_repair.reconcile_row_with_plan(_existing) if _existing else None
                if _recon:
                    _plan_trigger = _f(_recon["_data"].get("breakout_level"))
                    if _plan_trigger > 0 and isinstance(data.get("shares_plan"), dict):
                        data["shares_plan"]["breakout_level"] = _plan_trigger
                        data["breakout_level"] = _plan_trigger
                        data["force_update"] = True
                        logger.info(f"[{t}] {_recon['reason']} — the plan wins.")
            except Exception as e_recon:
                logger.debug(f"[{t}] trigger reconciliation skipped: {e_recon}")

            from src.logic.level_validation import validate_levels
            plan = {
                **data.get("shares_plan", {}),
                "options_plan": data.get("options_plan", {}),
                "ticker": t,
                "date": date_str,
                "side": data.get("side", "LONG"),
                "setup_lane": data.get("setup_lane") or data.get("lane") or dw_dict.get("setup_lane"),
                "spot": data.get("current_price") or data.get("spot") or dw_dict.get("Close"),
                "source": data.get("source", "judge"),
                "is_judge": str(data.get("source", "judge")).lower() in ("judge", "arbitration"),
                "earnings_stance": data.get("earnings_stance") or (data.get("shares_plan") or {}).get("earnings_stance"),
                "earnings_rationale": data.get("earnings_rationale") or (data.get("shares_plan") or {}).get("earnings_rationale"),
                "kind": data.get("kind") or "NEW",
            }
            try:
                _ok, _reasons = validate_levels(plan, dw_dict, data.get("side", "LONG"), ticker=t, date_str=date_str)
            except Exception as e_gate:
                logger.warning(f"[{t}] Gate validation crashed: {e_gate} — SKIPPING upsert.")
                rejected_list.append({"ticker": t, "reasons": [f"Gate validation error: {e_gate}"]})
                continue
            # SHADOW_SHORT / STAGE4_BEAR_PUT dossiers are defined-risk put research, not live equity
            # shorts: the equity "short side is long-only" rejection does not apply to them.
            if str(plan.get("setup_lane") or "").upper() in ("SHADOW_SHORT", "STAGE4_BEAR_PUT"):
                _reasons = [r for r in (_reasons or []) if "SHORT side rejected" not in str(r)]
                _ok = not _reasons

            # C1's keep-and-rebuild must reach the stored plan: `plan` is a copy of
            # shares_plan, and upsert_watch_target persists data["shares_plan"]. The
            # trigger is never zeroed — it is kept with its targets rebuilt above it.
            if plan.get("breakout_demoted_reason") and isinstance(data.get("shares_plan"), dict):
                _sp = data["shares_plan"]
                _sp["breakout_level"] = plan.get("breakout_level") or _sp.get("breakout_level") or 0.0
                _sp["breakout_stop"] = plan.get("breakout_stop") or _sp.get("breakout_stop") or 0.0
                _sp["target_1"] = plan.get("target_1", _sp.get("target_1"))
                _sp["target_2"] = plan.get("target_2", _sp.get("target_2"))
                if plan.get("breakout_target_1"):
                    _sp["breakout_target_1"] = plan["breakout_target_1"]
                    _sp["breakout_target_2"] = plan.get("breakout_target_2") or 0.0
                _sp["targets_rebuilt"] = bool(plan.get("targets_rebuilt"))
                _sp["targets_rebuilt_basis"] = plan.get("targets_rebuilt_basis")
                _sp["breakout_demoted_reason"] = plan["breakout_demoted_reason"]

            if not _ok:
                data["verdict"] = "REJECTED_BY_GATE"
            verdict_str = str(data.get("verdict") or "").upper()
            source_str = str(data.get("source") or "").lower()

            if (
                not _ok
                or source_str == "fallback"
                or verdict_str in ("NO_LEVELS", "REJECTED", "REJECTED_BY_GATE")
            ):
                fail_reasons = list(_reasons)
                if source_str == "fallback":
                    fail_reasons.append("source is fallback regex")
                if verdict_str in ("NO_LEVELS", "REJECTED", "REJECTED_BY_GATE"):
                    fail_reasons.append(f"verdict is {verdict_str}")
                logger.warning(
                    f"[{t}] Plan rejected: {'; '.join(fail_reasons)} — SKIPPING upsert to watch_targets."
                )
                from src.tracking.suggestions_ledger import log_rejected_plan
                log_rejected_plan(t, date_str, plan, fail_reasons)
                rejected_list.append({"ticker": t, "reasons": fail_reasons})
                _reconcile_watch_status(t, str(data.get("verdict") or ""))
                continue
            # STALK is only a label for armed levels: a plan that arms nothing has no
            # cross to alert on, so it is rejected here rather than stored as a watch
            # target that can never fire.
            from src.tracking.level_engine import has_armed_level

            if not has_armed_level(
                {k: plan.get(k) for k in (
                    "entry_zone_low", "entry_zone_high", "breakout_level", "breakout_stop",
                    "tactical_stop", "target_1", "target_2", "invalidation_price",
                    "breakout_demoted_reason",
                )},
                side=str(data.get("side") or "LONG").upper(),
            ):
                fail_reasons = ["STALK with no armed level — the plan arms nothing to watch"]
                logger.warning(
                    f"[{t}] Plan rejected: {fail_reasons[0]} — SKIPPING upsert to watch_targets."
                )
                from src.tracking.suggestions_ledger import log_rejected_plan
                log_rejected_plan(t, date_str, plan, fail_reasons)
                rejected_list.append({"ticker": t, "reasons": fail_reasons})
                _reconcile_watch_status(t, str(data.get("verdict") or ""))
                continue

            if not data.get("suggestion_id"):
                try:
                    from src.tracking.watch_manager import _get_connection, _db_lock
                    with _db_lock:
                        with _get_connection() as sconn:
                            scur = sconn.cursor()
                            srow = scur.execute(
                                "SELECT id FROM suggestions WHERE ticker = ? AND date = ? AND source = 'judge' ORDER BY id DESC LIMIT 1",
                                (t, date_str)
                            ).fetchone()
                            if srow:
                                data["suggestion_id"] = srow[0]
                            else:
                                from src.tracking.suggestions_ledger import append_suggestion
                                from src.logic.actionable_gate import gate_inputs_from_datawindow
                                sp = data.get("shares_plan", {})
                                dw_data = data.get("datawindow") or data.get("_datawindow") or {}
                                gate_in = gate_inputs_from_datawindow(dw_data)
                                atr_at_sig = data.get("atr_at_signal") or gate_in.get("atr14")
                                rr_at_sig = data.get("rr_at_market_at_signal") or gate_in.get("long_rr_at_market")
                                sig_pack = data.get("signal_pack") or gate_in.get("signal_pack")
                                fade_val = data.get("fade") or gate_in.get("fade_long")
                                ext_z_val = data.get("ext_z") or gate_in.get("ext_z_self")
                                stop_val = sp.get("tactical_stop") or gate_in.get("long_stop_loss")
                                entry_val = sp.get("entry_zone_high") or gate_in.get("price")
                                stop_width_atr = None
                                if atr_at_sig and atr_at_sig > 0 and stop_val and entry_val:
                                    stop_width_atr = round(abs(entry_val - stop_val) / atr_at_sig, 3)
                                raw_sig = data.get("pb_funnel")
                                if raw_sig is None and sig_pack is not None:
                                    try:
                                        raw_sig = int(bool(int(round(float(sig_pack))) & 32))
                                    except Exception:
                                        raw_sig = None
                                sid = append_suggestion({
                                    "ticker": t,
                                    "date": date_str,
                                    "source": "judge",
                                    "side": data.get("side", "LONG"),
                                    "entry_type": sp.get("entry_type", "LIMIT"),
                                    "entry_low": sp.get("entry_zone_low"),
                                    "entry_high": sp.get("entry_zone_high"),
                                    "breakout_level": sp.get("breakout_level"),
                                    "stop": stop_val,
                                    "target_1": sp.get("target_1"),
                                    "target_2": sp.get("target_2"),
                                    "planned_rr": sp.get("rr_ratio"),
                                    "verdict": data.get("verdict"),
                                    "gate_status": data.get("gate_status", "PASS"),
                                    "setup_lane": data.get("setup_lane") or data.get("lane"),
                                    "kind": data.get("kind", "NEW"),
                                    "atr_at_signal": atr_at_sig,
                                    "rr_at_market_at_signal": rr_at_sig,
                                    "pb_funnel": raw_sig,
                                    "signal_pack": sig_pack,
                                    "fade": fade_val,
                                    "ext_z": ext_z_val,
                                    "stop_width_atr": stop_width_atr,
                                    "notes": f"Judge directive: {data.get('verdict')}",
                                })
                                if sid and sid > 0:
                                    data["suggestion_id"] = sid

                                data["signal_pack"] = sig_pack
                                data["fade"] = fade_val
                                data["ext_z"] = ext_z_val
                                data["action_long"] = gate_in.get("action_long")
                                data["atr_at_signal"] = atr_at_sig
                                data["rr_at_market_at_signal"] = rr_at_sig
                                data["zone_rr_flags"] = dw_data.get("Zone RR Flags Pack") or dw_data.get("zone_rr_flags")
                                data["datawindow"] = gate_in
                except Exception:
                    pass

            upsert_watch_target(data)
            count += 1
            indexed_list.append(t)

            # Sync to Tastytrade cloud alerts: ONLY after deep research levels pass the validation gate
            if tasty_client and _ok and data.get("verdict") != "REJECTED_BY_GATE":
                try:
                    tt_alerts = tasty_client.sync_watch_levels(data)
                    if tt_alerts:
                        logger.info(f"[{t}] Registered {len(tt_alerts)} cloud alert(s) in Tastytrade.")
                        tt_alerts_total += len(tt_alerts)
                        tt_synced_list.append(t)
                except Exception as e_tt:
                    logger.warning(f"[{t}] Tastytrade alert sync failed: {e_tt}")
            elif tasty_client and not _ok:
                logger.info(f"[{t}] Skipped Tastytrade cloud alert registration because level validation failed.")

    return SyncResult(
        count,
        indexed=indexed_list,
        rejected=rejected_list,
        tt_alerts_count=tt_alerts_total,
        tt_synced=tt_synced_list,
    )


# ---------------------------------------------------------------------------
# A. Universal level engine + B. At-market re-score (plan/no-lost-movers)
# ---------------------------------------------------------------------------

def _has_scenarios(t: Dict[str, Any]) -> bool:
    raw = t.get("raw_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or t)
    except Exception:
        return False
    return bool(data.get("scenarios"))


_CATALYST_NEWS_CACHE: Dict[Tuple[str, str], Tuple[float, str]] = {}
_CATALYST_NEWS_TTL_SEC = 900.0  # throttle Finnhub/Alpaca news HTTP fetches to 15 min per ticker


def _run_tranche_recalibration(
    ticker: str,
    t: Dict[str, Any],
    live_price: float,
    side: str,
    now_et,
    rvol: Optional[float],
    cross_kinds: List[str],
    etf_matrix: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Run deterministic stateful tranche evaluation & level recalibration on LAYER_* touches,
    overnight gap-downs, active +1.0R/T1/6-bar positions, and unfilled BREAKOUT rebuilds."""
    if side != "LONG" or live_price <= 0:
        return None
    from src.logic.layered_entry import build_layers, evaluate_and_recalibrate_layers
    from src.tracking.watch_manager import persist_recalibrated_layers

    pv = _plan_view_from_row(t)
    lay = pv.get("layers") if isinstance(pv.get("layers"), dict) else None
    sig_day = str(t.get("date") or "")[:10]
    today_str = now_et.strftime("%Y-%m-%d")

    # Case A: Unfilled BREAKOUT / HIGH_20D runaway -> rebuild pyramid layers on new higher shelf via reevaluate_plan
    filled_sh = int((lay or {}).get("filled_shares") or 0)
    if filled_sh == 0 and any(k in ("BREAKOUT", "HIGH_20D") for k in cross_kinds) and (rvol is None or rvol >= 1.2):
        try:
            from src.tracking.plan_outcome import reevaluate_plan
            from src.tracking import trade_rules as _tr

            rev = reevaluate_plan(ticker, side="LONG", live_price=live_price, plan=t)
            if rev and rev.get("status") == "RE_ARMED":
                new_stop = float(rev["stop"])
                new_t1 = float(rev["target_1"])
                new_atr = float(rev.get("atr14") or t.get("atr_at_signal") or 0.0)
                if new_stop > 0 and new_t1 > live_price > new_stop:
                    rebuilt = build_layers(
                        live_price, max(new_stop + 0.35 * new_atr, live_price - 0.8 * new_atr),
                        live_price - 0.15 * new_atr, new_stop, new_t1, new_atr,
                        _tr.DEFAULT_RISK_BUDGET_USD, equity_usd=_tr.ACCOUNT_EQUITY_USD, pyramid=True,
                    )
                    if rebuilt:
                        rebuilt["recalibrated_at"] = now_et.isoformat(timespec="seconds")
                        persist_recalibrated_layers(ticker, rebuilt, tactical_stop=new_stop, target_1=new_t1)
                        msg = (f"[{ticker}] BREAKOUT REBUILD @ ${live_price:.2f}: re-armed pyramid layers "
                               f"(stop ${new_stop:.2f}, T1 ${new_t1:.2f}, {rev.get('rr')}R)")
                        _emit_level_alert(ticker, "TRANCHE_REBUILD_BREAKOUT", msg, live_price)
                        return {"layers": rebuilt, "action": "REBUILD_BREAKOUT", "alert_type": "TRANCHE_REBUILD_BREAKOUT", "message": msg, "changed": True}
        except Exception as e_rb:
            logger.debug(f"[{ticker}] breakout tranche rebuild skipped: {e_rb}")

    if not lay or not lay.get("tranches"):
        return None
    if len(sig_day) == 10 and not entry_open_passed(sig_day, now_et):
        return None

    has_layer_cross = any(str(k).startswith("LAYER_") for k in cross_kinds)
    has_gap_hit = any(
        str(tr.get("status") or "ARMED").upper() == "ARMED" and live_price <= float(tr.get("price") or 0) + 0.005
        for tr in lay["tranches"]
    )
    if not (has_layer_cross or has_gap_hit or filled_sh > 0):
        return None

    # Gather 5m candles, daily ATR/EMA20, news veto, and actual Schwab holdings safely
    bars_5m = None
    if has_layer_cross or has_gap_hit:
        try:
            from src.clients.schwab_client import get_intraday_candles
            from src.tracking.candle_service import _normalize_intraday

            raw_5m = _normalize_intraday(get_intraday_candles(ticker, frequency=5, lookback_bars=80))
            cut_ts = time.time()
            # Filter strictly to COMPLETED 5m bars so a still-forming candle never flashes a false pivot
            bars_5m = [
                b for b in raw_5m
                if b.get("date") == today_str and b.get("session") == "RTH"
                and (not b.get("datetime") or float(b["datetime"]) / 1000.0 + 300.0 <= cut_ts)
            ]
        except Exception:
            bars_5m = None

    # Strict 3-verdict Arrival Catalyst Check: fires on L1/L2/L3 touches AND >=2.5% active-trade shocks
    # (content-hashed cache -> zero GPU spam on repeated 60s polls; THESIS_BROKEN requires verbatim post-t1 headline!)
    catalyst_check = None
    veto_reason = None
    blended_ref = _f(lay.get("blended_avg")) or _f(t.get("fill_price"))
    active_shock = bool(filled_sh > 0 and blended_ref > 0 and abs(live_price - blended_ref) / blended_ref >= 0.025)
    if has_layer_cross or has_gap_hit or active_shock:
        try:
            from datetime import date as _d_cat
            from src.clients.news_client import get_fresh_news
            from src.logic.layered_entry import arrival_catalyst_check

            p_day = sig_day or today_str
            days_back = max(1, min(10, (_d_cat.fromisoformat(today_str) - _d_cat.fromisoformat(p_day)).days + 1))
            _nkey = (ticker.upper(), p_day)
            _nc = _CATALYST_NEWS_CACHE.get(_nkey)
            if _nc and (time.time() - _nc[0]) < _CATALYST_NEWS_TTL_SEC:
                fresh_news = _nc[1]
            else:
                fresh_news = get_fresh_news(ticker, p_day, days=days_back) or ""
                _CATALYST_NEWS_CACHE[_nkey] = (time.time(), fresh_news)
            raw_obj = _parse_watch_raw(t)
            thesis_txt = " | ".join(str(b) for b in (raw_obj.get("pm_bullets") or [])[:3]) or str(t.get("invalidation_rationale") or "")
            etfs_m = (etf_matrix or {}).get("etfs") or {}
            spy_c = (etfs_m.get("SPY") or {}).get("change_pct_1d")
            qqq_c = (etfs_m.get("QQQ") or {}).get("change_pct_1d")
            tape_str = f"SPY {spy_c:+.2f}% / QQQ {qqq_c:+.2f}%" if (spy_c is not None and qqq_c is not None) else "unknown"
            catalyst_check = arrival_catalyst_check(
                ticker, p_day, fresh_news,
                thesis_summary=thesis_txt, market_tape=tape_str, side=side,
            )
        except Exception as e_cat:
            logger.debug(f"[{ticker}] arrival_catalyst_check skipped: {e_cat}")

    real_held = real_basis = None
    if t.get("user_taken"):
        try:
            from src.tracking.position_targets import held_shares
            real_held = held_shares(ticker)
            if real_held and real_held > 0:
                real_basis = _f(t.get("fill_price")) or None
        except Exception:
            pass

    daily_atr = _f(t.get("atr_at_signal")) or None
    daily_ema20 = None
    try:
        dw_c = _live_datawindow(t)
        daily_ema20 = _f(dw_c.get("MA 20 Fast") or dw_c.get("ema20")) or None
    except Exception:
        pass

    res = evaluate_and_recalibrate_layers(
        ticker, lay, live_price,
        bars_5m=bars_5m, daily_atr=daily_atr, daily_ema20=daily_ema20,
        rvol=rvol, veto_reason=veto_reason, catalyst_check=catalyst_check,
        now_et=now_et, real_held_shares=real_held, real_avg_cost=real_basis,
        target_2=_f(pv.get("target_2")) or None,
    )
    if res.get("changed"):
        nl = res["layers"]
        act_name = res.get("action")
        if act_name in ("ABORT_EXIT", "ABORT_CANCEL"):
            new_st = "INVALIDATED"
        elif act_name == "SCALE_T1" and int(nl.get("filled_shares") or 0) == 0:
            new_st = "TARGET_HIT"
        elif int(nl.get("filled_shares") or 0) > 0:
            new_st = "IN_TRADE"
        else:
            new_st = None
        persist_recalibrated_layers(
            ticker, nl,
            tactical_stop=nl.get("stop"), target_1=nl.get("target_1"),
            fill_price=nl.get("blended_avg"), quantity=nl.get("filled_shares"),
            status=new_st,
        )
        # Keep in-memory watch row raw_json synchronized within this poll cycle
        try:
            _rj = _parse_watch_raw(t)
            _sp = _rj.get("shares_plan") if isinstance(_rj.get("shares_plan"), dict) else {}
            _sp["layers"] = nl
            _rj["shares_plan"] = _sp
            t["raw_json"] = json.dumps(_rj, default=str)
        except Exception:
            pass
        if res.get("alert_type") and res.get("message"):
            _emit_level_alert(ticker, res["alert_type"], res["message"], live_price)
    return res


def _scenario_arrival(ticker: str, t: Dict[str, Any], live_price: float, how: str) -> None:
    """A scenario trigger reached: act_on_touch queues the arrival re-research, or tickets after it ran today."""
    try:
        from src.logic.order_ticket import act_on_touch

        act = act_on_touch(ticker, live_price, get_eastern_now().strftime("%Y-%m-%d"), "touch", wd=t)
        log_trigger_alert(ticker, "SCENARIO_ARRIVAL", f"{act['text']} | scenario {how} [UNMEASURED]", live_price)
    except Exception as e:
        logger.warning(f"[{ticker}] scenario arrival failed: {e}")


def _f(val) -> float:
    try:
        f = float(val)
        return f if f == f else 0.0
    except (TypeError, ValueError):
        return 0.0


def _live_datawindow(t: Dict[str, Any]) -> Dict[str, Any]:
    """The most recent compact data window for a row, from raw_json. {} when absent."""
    raw = t.get("raw_json")
    if not raw:
        return {}
    try:
        rj = json.loads(raw) if isinstance(raw, str) else raw
        return rj.get("datawindow") or rj.get("_datawindow") or {}
    except Exception:
        return {}


def _plan_view_from_row(t: Dict[str, Any]) -> Dict[str, Any]:
    """The row's plan in the vocabulary build_armed_levels() reads.

    The demotion bookkeeping rides along: a plan stored by the old gate (trigger
    zeroed, reason recorded) re-arms through restore_demoted_trigger, and the
    targets_rebuilt tag tells every surface the T1/T2 it reads were rebuilt above
    the trigger rather than authored.
    """
    sp = t.get("shares_plan") or {}
    if not sp:
        # DB rows keep the plan inside raw_json; sync callers pass it directly.
        try:
            rj = t.get("raw_json")
            sp = (json.loads(rj) if isinstance(rj, str) else (rj or {})).get("shares_plan") or {}
        except Exception:
            sp = {}
    return {
        "entry_type": sp.get("entry_type") or t.get("entry_type") or "LIMIT",
        "entry_zone_low": t.get("entry_zone_low") or sp.get("entry_zone_low"),
        "entry_zone_high": t.get("entry_zone_high") or sp.get("entry_zone_high"),
        "breakout_level": t.get("breakout_level") or sp.get("breakout_level"),
        "breakout_stop": t.get("breakout_stop") or sp.get("breakout_stop"),
        "tactical_stop": t.get("tactical_stop") or sp.get("tactical_stop"),
        "target_1": t.get("target_1") or sp.get("target_1"),
        "target_2": t.get("target_2") or sp.get("target_2"),
        "breakout_target_1": t.get("breakout_target_1") or sp.get("breakout_target_1"),
        "breakout_target_2": t.get("breakout_target_2") or sp.get("breakout_target_2"),
        "invalidation_price": t.get("invalidation_price") or sp.get("invalidation_price"),
        "breakout_demoted_reason": t.get("breakout_demoted_reason") or sp.get("breakout_demoted_reason"),
        "targets_rebuilt": t.get("targets_rebuilt") or sp.get("targets_rebuilt"),
        "targets_rebuilt_basis": t.get("targets_rebuilt_basis") or sp.get("targets_rebuilt_basis"),
        "setup_lane": t.get("setup_lane") or t.get("lane") or sp.get("setup_lane"),
        "close_only_stop": sp.get("close_only_stop") or t.get("close_only_stop"),
        "catastrophic_r": sp.get("catastrophic_r") or t.get("catastrophic_r"),
        "layers": sp.get("layers"),
    }


def _leg_targets(pv: Dict[str, Any], price: float, breakout_cross: bool = False) -> Tuple[float, float]:
    """T1/T2 for the leg price is on: the breakout targets once price is at or through the trigger, else the zone targets."""
    bl, bt1, bt2 = _f(pv.get("breakout_level")), _f(pv.get("breakout_target_1")), _f(pv.get("breakout_target_2"))
    if bl > 0 and bt1 > 0 and (breakout_cross or price >= bl):
        return bt1, bt2
    return _f(pv.get("target_1")), _f(pv.get("target_2"))


_BARS_STATS_CACHE: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
_BARS_STATS_CACHE_TS: float = 0.0
_BARS_STATS_CACHE_TTL: float = 900.0  # 15 minutes TTL for daily bar stats


def _bars_stats_for_ticker(
    ticker: str, dw: Optional[Dict[str, Any]] = None, allow_network: bool = True
) -> Tuple[Optional[float], Optional[float]]:
    """(prior 20-day high, ADV20) for a ticker, cached with TTL.

    The live Data Window carries the 20-day high when present; ADV20 only exists on
    daily bars. Both bar-derived numbers use the LAST COMPLETED sessions — the plan
    measured today's print against them, so the window must not stop at the setup
    date (that made RVOL a stale denominator when a thesis was days old). Absent
    means absent — a missing 20d high simply arms no HIGH_20D level, and a missing
    ADV20 leaves crosses tagged unmeasured, never dropped.
    When allow_network=False, skips external network requests.
    """
    key = (ticker.upper(), dw_high20_key(dw))
    if key in _BARS_STATS_CACHE:
        return _BARS_STATS_CACHE[key]
    dw_high = 0.0
    if isinstance(dw, dict):
        for k in ("high_20d", "High 20D", "20d high", "20d_high", "high_20d_high", "Highest 20D"):
            v = _f(dw.get(k))
            if v > 0:
                dw_high = v
                break
    bars_high, adv20 = bars_high_20d_and_adv20(ticker, allow_network=allow_network)
    _BARS_STATS_CACHE[key] = (dw_high if dw_high > 0 else bars_high, adv20)
    return _BARS_STATS_CACHE[key]


def dw_high20_key(dw: Optional[Dict[str, Any]]) -> float:
    """The Data Window's 20-day high, or 0.0 when absent — the cache key's second part,
    so a later call carrying a different DW value is not shadowed by an earlier one."""
    if not isinstance(dw, dict):
        return 0.0
    for k in ("high_20d", "High 20D", "20d high", "20d_high", "high_20d_high", "Highest 20D"):
        v = _f(dw.get(k))
        if v > 0:
            return v
    return 0.0


def _cooldown_elapsed(state, kind: str, now_et) -> bool:
    """A4 cooldown: a same-level alert may not re-fire inside LEVEL_ALERT_COOLDOWN_MIN."""
    lv = state.by_kind(kind)
    if not lv or not lv.last_fired_at:
        return True
    try:
        last = datetime.fromisoformat(lv.last_fired_at)
        return (now_et - last) >= timedelta(minutes=config.LEVEL_ALERT_COOLDOWN_MIN)
    except Exception:
        return True


def _emit_level_alert(ticker: str, trigger_type: str, message: str, price: float) -> bool:
    """Log a level/re-score alert unless the same (ticker, level, day) already fired.

    The dedupe key is derived from the same clock that files the row (log_trigger_alert
    writes date = datetime.now()), so the COUNT and the INSERT can never disagree about
    what "today" is — an ET-vs-local skew would otherwise break the dedupe (or suppress
    the wrong day) in the late-night window.
    """
    date_str = datetime.now().strftime("%Y-%m-%d")
    try:
        if has_level_alert_today(ticker, trigger_type, date_str):
            return False
    except Exception as e:
        # A dedupe read failure must not suppress the alert itself.
        logger.debug(f"[{ticker}] level dedupe check failed ({e}); emitting {trigger_type}.")
    try:
        log_trigger_alert(ticker, trigger_type, message, price)
        return True
    except Exception as e:
        logger.debug(f"[{ticker}] level alert {trigger_type} failed: {e}")
        return False


_CREDIT_OPTION_STRUCTS = {
    "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "CASH_SECURED_PUT",
    "COVERED_CALL", "PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD",
}
_OPTION_MENU_TIERS = ("tactical_spread", "leaps", "income_or_csp", "covered_call", "weekly_covered_call")


def _parse_watch_raw(t: Dict[str, Any]) -> Dict[str, Any]:
    """The watch row's raw_json payload, {} when absent/unparseable."""
    raw = t.get("raw_json")
    if not raw:
        return {}
    try:
        return json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}


def _option_menu_structures(raw: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Every real option structure the research emitted: the four options_menu
    tiers plus the ticket's option_alternative."""
    om = raw.get("options_menu") or {}
    out = [(tier, om[tier]) for tier in _OPTION_MENU_TIERS
           if isinstance(om.get(tier), dict)
           and str(om[tier].get("structure") or "").upper() not in ("", "NONE")]
    alt = raw.get("option_alternative") or (raw.get("ticket") or {}).get("option_alternative") or {}
    if isinstance(alt, dict) and str(alt.get("structure") or "").upper() not in ("", "NONE"):
        out.append(("option_alternative", alt))
    return out


def _net_structure_mid(ticker: str, expiry: str, struct: str, long_k, short_k):
    """Net mid per share to BUY the structure now (long legs +, short -) via the
    4-provider router, or (None, provider)."""
    try:
        from src.clients.options_client import quote_option_legs

        cp = "P" if "PUT" in str(struct).upper() else "C"
        legs = [(cp, float(k)) for k in (long_k, short_k) if k and float(k) > 0]
        if not legs:
            return None, None
        res = quote_option_legs(ticker, expiry, legs)
        if not res.get("priced"):
            return None, res.get("provider")
        net = 0.0
        for (_c, k), q in res["quotes"].items():
            m = float(q.get("mid") or 0.0)
            net += m if (long_k and abs(k - float(long_k)) < 1e-6) else -m
        return net, res.get("provider")
    except Exception:
        return None, None


def _evaluate_vehicle_opportunities(t: Dict[str, Any], live_price: float, now_et) -> None:
    """Option + lifecycle opportunity evaluator for one watch row.

    Tranche (LAYER_<n>) entries are armed in level_engine and fire as normal
    cross alerts; this evaluator covers what the level engine cannot see:
    option structures that only become actionable once priced across the
    4-provider router, plus DTE/stop/target lifecycle events.
    """
    ticker = str(t.get("ticker") or "").upper()
    if not ticker or live_price <= 0:
        return
    raw = _parse_watch_raw(t)
    if not raw:
        return
    pv = _plan_view_from_row(t)
    z_lo, z_hi = _f(pv.get("entry_zone_low")), _f(pv.get("entry_zone_high"))
    bo = _f(pv.get("breakout_level"))
    stop = _f(pv.get("tactical_stop")) or _f(pv.get("invalidation_price"))
    t1 = _f(pv.get("target_1"))
    # Short structures mirror every threshold: the zone sits above price, the stop above it and
    # the target below. The same evaluator then covers BEAR_PUT_SPREAD / LONG_PUT / BEAR_CALL_SPREAD.
    short_side = str(t.get("side") or pv.get("side") or "LONG").upper() == "SHORT"
    actionable = bool((z_lo > 0 and z_lo <= live_price <= (z_hi or z_lo))
                      or (bo > 0 and (live_price <= bo if short_side else live_price >= bo))
                      or bool(t.get("options_actionable")))
    stopped = bool(stop > 0 and (live_price >= stop if short_side else live_price <= stop))
    target_hit = bool(t1 > 0 and (live_price <= t1 if short_side else live_price >= t1))
    in_trade = str(t.get("status") or "").upper() in ("IN_TRADE", "IN_ZONE")
    if not (actionable or stopped or target_hit or in_trade):
        return
    today = now_et.date() if hasattr(now_et, "date") else now_et

    for tier, m in _option_menu_structures(raw):
        struct = str(m.get("structure") or "").upper()
        exp = str(m.get("expiration") or "")[:10]
        lk, sk = _f(m.get("long_strike")), _f(m.get("short_strike"))
        plan_px = _f(m.get("mid_debit") or m.get("target_debit") or m.get("mid_credit"))
        is_credit = struct in _CREDIT_OPTION_STRUCTS
        try:
            dte = (datetime.strptime(exp, "%Y-%m-%d").date() - today).days if exp else None
        except Exception:
            dte = None

        # Lifecycle: roll/expiry window — fires regardless of underlying state.
        if dte is not None and 0 <= dte <= 7:
            msg = f"[{ticker}] {struct} {exp} DTE {dte}: roll/expire window ({tier})"
            if _emit_level_alert(ticker, f"OPT_DTE_{tier}", msg, live_price):
                try:
                    from src.tracking import notification_center
                    notification_center.add("RISK", "WARN", f"{ticker} option roll window",
                                            msg, ticker=ticker,
                                            dedupe_key=f"optdte:{ticker}:{tier}:{exp}:{today}")
                except Exception:
                    pass
        if dte is not None and dte < 0:
            continue

        # Underlying-state lifecycle alerts need no option quote.
        if stopped:
            msg = (f"[{ticker}] {struct} {exp} ({tier}): underlying stop ${stop:.2f} breached "
                   f"at ${live_price:.2f} — structure invalidated")
            if _emit_level_alert(ticker, f"OPT_STOP_{tier}", msg, live_price):
                try:
                    from src.tracking import notify as _notify
                    _notify.notify("RISK", f"{ticker} option structure stopped", msg,
                                   dedupe_key=f"optstop:{ticker}:{tier}:{today}")
                except Exception:
                    pass
            continue
        if target_hit:
            msg = (f"[{ticker}] {struct} {exp} ({tier}): underlying T1 ${t1:.2f} reached "
                   f"at ${live_price:.2f} — profit-taking window on the structure")
            _emit_level_alert(ticker, f"OPT_TARGET_{tier}", msg, live_price)
            continue

        net, provider = _net_structure_mid(ticker, exp, struct, lk, sk)
        if net is None or plan_px <= 0:
            continue

        # +50%–75% option profit lifecycle alert when active/in-trade, even before underlying hits T1.
        if in_trade:
            max_p = _f(m.get("max_profit"))
            gain_ps = (plan_px - (-net)) if is_credit else (net - plan_px)
            pct_prof = ((100.0 * gain_ps / plan_px) if is_credit
                        else (100.0 * (gain_ps * 100.0) / max_p if max_p > 0 else 100.0 * gain_ps / plan_px))
            if pct_prof >= 50.0:
                pmsg = (f"[{ticker}] {struct} {exp} ({tier}): +{pct_prof:.0f}% profit captured "
                        f"(mark {(-net if is_credit else net):.2f} vs plan {plan_px:.2f} via {provider}) — scale/take profit")
                if _emit_level_alert(ticker, f"OPT_PROFIT50_{tier}", pmsg, live_price):
                    try:
                        from src.tracking import notify as _notify, notification_center
                        _notify.notify("EXIT", f"{ticker} {struct} +{pct_prof:.0f}% profit", pmsg,
                                       dedupe_key=f"optprof50:{ticker}:{tier}:{today}")
                        notification_center.add("EXIT", "INFO", f"{ticker} {struct} +{pct_prof:.0f}% profit",
                                                pmsg, ticker=ticker,
                                                dedupe_key=f"optprof50:{ticker}:{tier}:{today}")
                    except Exception:
                        pass

        # Entry opportunity: underlying/option actionable AND the structure re-prices at
        # or better than the plan, with the plan's own R:R floor.
        if not actionable:
            continue
        rr = _f(m.get("r_at_t1"))
        if rr and rr < 1.5:
            continue
        if is_credit:
            better = (-net) >= plan_px     # live credit available >= planned credit
            live_val = -net
        else:
            better = net <= plan_px        # live debit cost <= planned debit
            live_val = net
        if not better:
            continue
        unit = "credit" if is_credit else "debit"
        k_txt = f" {lk:g}/{sk:g}" if (lk and sk) else (f" {sk:g}" if sk else (f" {lk:g}" if lk else ""))
        msg = (f"[{ticker}] {struct}{k_txt} {exp} ({tier}): live {unit} {live_val:.2f} vs plan "
               f"{plan_px:.2f} via {provider} — structure actionable with spot ${live_price:.2f}")
        if _emit_level_alert(ticker, f"ENTRY_OPPORTUNITY_OPT_{tier}", msg, live_price):
            try:
                from src.tracking import notify as _notify, notification_center
                _notify.notify("ENTRY", f"{ticker} {struct} actionable", msg,
                               dedupe_key=f"optopp:{ticker}:{tier}:{today}")
                notification_center.add("ENTRY", "INFO", f"{ticker} {struct} actionable",
                                        msg, ticker=ticker,
                                        dedupe_key=f"optopp:{ticker}:{tier}:{today}")
            except Exception:
                pass


def _evaluate_open_short_calls(
    prices: Dict[str, float],
    now_et,
    positions: Optional[List[Dict[str, Any]]] = None,
    ticker_filter: Optional[str] = None,
    live_chain_quotes: bool = False,
) -> List[Dict[str, Any]]:
    """Monitor open Schwab covered calls for +75% BTC profit harvest and pre-ITM (98.5% strike) roll defense."""
    from datetime import date as _date

    tf_u = str(ticker_filter or "").strip().upper() or None
    if positions is None:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return []
        try:
            from src.tracking.schwab_portfolio_manager import get_portfolio_positions

            positions = get_portfolio_positions() or []
            live_chain_quotes = True
        except Exception:
            return []
    if not positions:
        return []

    today_d = now_et.date() if hasattr(now_et, "date") else _date.today()
    today_s = today_d.isoformat()
    eq_sh_by_acct: Dict[Tuple[str, str], float] = {}
    long_call_exps: set = set()
    short_calls: List[Dict[str, Any]] = []
    index_roots = {"SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "VIX", "VIXW", "DJX", "XSP"}

    for p in positions:
        at = str(p.get("asset_type") or "").upper()
        acct = str(p.get("account_number_masked") or p.get("account_id") or "")
        qty = _f(p.get("quantity"))
        sym_u = str(p.get("underlying_symbol") or str(p.get("symbol") or "").split()[0]).strip().upper()
        if tf_u and sym_u != tf_u:
            continue
        if at in ("EQUITY", "COLLECTIVE_INVESTMENT") and qty > 0 and sym_u:
            eq_sh_by_acct[(sym_u, acct)] = eq_sh_by_acct.get((sym_u, acct), 0.0) + qty
        elif at == "OPTION" and str(p.get("option_type") or "").upper() == "CALL" and sym_u not in index_roots:
            exp_s = str(p.get("option_expiration") or p.get("expiration_date") or "")[:10]
            if qty > 0 and exp_s:
                long_call_exps.add((sym_u, acct, exp_s))
            elif qty < 0 and exp_s:
                short_calls.append(p)

    if not short_calls:
        return []

    local_prices = dict(prices or {})
    if live_chain_quotes:
        missing_syms = sorted({
            str(p.get("underlying_symbol") or str(p.get("symbol") or "").split()[0]).strip().upper()
            for p in short_calls
        } - {k for k, v in local_prices.items() if v and float(v) > 0})
        if missing_syms:
            try:
                from src.clients.quote_router import quote_router

                qb = quote_router.get_watchlist_quotes_batch(missing_syms)
                for k, qd in (qb or {}).items():
                    if qd and qd.last_price > 0:
                        local_prices[k] = float(qd.last_price)
            except Exception:
                pass

    fired: List[Dict[str, Any]] = []
    for p in short_calls:
        acct = str(p.get("account_number_masked") or p.get("account_id") or "")
        sym_u = str(p.get("underlying_symbol") or str(p.get("symbol") or "").split()[0]).strip().upper()
        exp_s = str(p.get("option_expiration") or p.get("expiration_date") or "")[:10]
        if (sym_u, acct, exp_s) in long_call_exps or eq_sh_by_acct.get((sym_u, acct), 0.0) < 100.0:
            continue
        try:
            dte = (_date.fromisoformat(exp_s) - today_d).days
        except ValueError:
            continue
        if dte < 0:
            continue
        opt_sym = str(p.get("symbol") or f"{sym_u} {exp_s}").strip()
        strike = _f(p.get("option_strike") or p.get("strike_price"))
        entry_px = _f(p.get("average_price"))
        mark = _f(p.get("current_price"))
        if live_chain_quotes and strike > 0:
            net_m, _ = _net_structure_mid(sym_u, exp_s, "COVERED_CALL", None, strike)
            if net_m is not None and abs(float(net_m)) > 0:
                mark = round(abs(float(net_m)), 4)
        contracts = int(round(abs(_f(p.get("quantity")))))
        spot = _f(local_prices.get(sym_u))
        if spot <= 0 and eq_sh_by_acct.get((sym_u, acct), 0.0) > 0:
            for ep in positions:
                if str(ep.get("symbol") or "").upper() == sym_u and _f(ep.get("current_price")) > 0:
                    spot = _f(ep.get("current_price"))
                    break

        if entry_px >= 0.15 and mark > 0:
            captured = (entry_px - mark) / entry_px
            if captured >= 0.75 or (mark <= 0.10 and dte >= 5 and captured >= 0.50):
                net_gain = (entry_px - mark) * 100.0 * contracts
                trig = f"CC_PROFIT_HARVEST_{exp_s}_{strike:g}"
                msg = (
                    f"[{sym_u}] BTC HARVEST ({acct}): {contracts}x {exp_s} ${strike:g}C decayed to ${mark:.2f} "
                    f"vs ${entry_px:.2f} entry ({captured * 100:.0f}% max profit, +${net_gain:,.0f}, {dte}d left) "
                    f"— buy-to-close to free upside & re-arm for next rally"
                )
                if _emit_level_alert(sym_u, trig, msg, spot or mark):
                    fired.append({"ticker": sym_u, "kind": "CC_PROFIT_HARVEST", "contract": opt_sym, "message": msg})
                    try:
                        from src.tracking import notify as _notify, notification_center
                        _notify.notify("INCOME", f"{sym_u} CC +{captured * 100:.0f}% — BTC harvest", msg,
                                       dedupe_key=f"cc_btc:{opt_sym}:{today_s}")
                        notification_center.add("INCOME", "SUCCESS", f"{sym_u} CC +{captured * 100:.0f}% — BTC harvest",
                                                msg, ticker=sym_u, dedupe_key=f"cc_btc:{opt_sym}:{today_s}")
                    except Exception:
                        pass

        if strike > 0 and spot >= strike * 0.985 and dte >= 1:
            dist_pct = (spot / strike - 1.0) * 100.0
            trig = f"CC_ROLL_DEFENSE_{exp_s}_{strike:g}"
            msg = (
                f"[{sym_u}] CC ROLL DEFENSE ({acct}): spot ${spot:.2f} is {dist_pct:+.1f}% vs ${strike:g}C "
                f"({contracts}x {exp_s}, {dte}d left) — evaluate rolling up & out for net credit before deep-ITM lock-in / tax assignment"
            )
            if _emit_level_alert(sym_u, trig, msg, spot):
                fired.append({"ticker": sym_u, "kind": "CC_ROLL_DEFENSE", "contract": opt_sym, "message": msg})
                try:
                    from src.tracking import notify as _notify, notification_center
                    _notify.notify("RISK", f"{sym_u} approaching ${strike:g}C — roll check", msg,
                                   dedupe_key=f"cc_roll:{opt_sym}:{today_s}")
                    notification_center.add("RISK", "WARN", f"{sym_u} approaching ${strike:g}C — roll check",
                                            msg, ticker=sym_u, dedupe_key=f"cc_roll:{opt_sym}:{today_s}")
                except Exception:
                    pass
    return fired


_FLOW_CHECK_TTL_SEC = 600  # one unusual-flow pass per 10 min (each check is a full 90d chain fetch)
_FLOW_CHECK_LAST = 0.0


def _evaluate_whale_flow(targets: List[Dict[str, Any]]) -> None:
    """Alert when Whale/Sweep flow lands on a held Schwab name or an IN_ZONE watch target.

    Held = skin in the game; IN_ZONE = the entry is armed right now. Either way a
    whale print is actionable information. Fires into notification_center +
    notify, deduped per (ticker, sentiment, day).
    """
    global _FLOW_CHECK_LAST
    if time.time() - _FLOW_CHECK_LAST < _FLOW_CHECK_TTL_SEC:
        return
    _FLOW_CHECK_LAST = time.time()

    names: Dict[str, str] = {}  # sym -> "HELD" | "IN_ZONE"
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions
        for p in get_portfolio_positions(asset_type="EQUITY") or []:
            s = str(p.get("underlying_symbol") or p.get("symbol") or "").upper().strip()
            if s:
                names.setdefault(s, "HELD")
    except Exception as e:
        logger.debug(f"whale-flow held positions read failed: {e}")
    for t in targets:
        if str(t.get("status") or "").upper() == "IN_ZONE" and t.get("ticker"):
            names.setdefault(str(t["ticker"]).upper(), "IN_ZONE")
    if not names:
        return

    from src.clients.schwab_client import get_unusual_options_flow_data
    from src.tracking import notification_center
    try:
        from src.tracking import notify as _notify
    except Exception:
        _notify = None
    today = datetime.now().strftime("%Y-%m-%d")
    for sym, role in names.items():
        try:
            flow = get_unusual_options_flow_data(sym) or {}
        except Exception as e:
            logger.debug(f"[{sym}] whale-flow fetch failed: {e}")
            continue
        if flow.get("status") != "ok" or not flow.get("total_anomalies_count"):
            continue
        sentiment = flow.get("sentiment")
        if sentiment not in ("BULLISH_SWEEPS", "BEARISH_SWEEPS"):
            continue
        whales = flow.get("call_sweeps_count", 0) + flow.get("put_sweeps_count", 0)
        msg = (f"[{sym}] {sentiment.replace('_', ' ')} on {role} name — "
               f"{whales} unusual prints, {flow.get('sentiment_label', '')}")
        severity = "INFO" if sentiment == "BULLISH_SWEEPS" else "WARN"
        try:
            notification_center.add("FLOW", severity, f"{sym} {sentiment.replace('_', ' ')} ({role})",
                                    msg, ticker=sym, dedupe_key=f"flow:{sym}:{sentiment}:{today}")
            if _notify is not None:
                _flow_tier = "RISK" if sentiment == "BEARISH_SWEEPS" else "OPS"
                _notify.notify(_flow_tier, f"{sym} unusual options flow", msg,
                               dedupe_key=f"flow:{sym}:{sentiment}:{today}")
        except Exception as e:
            logger.debug(f"[{sym}] whale-flow alert emit failed: {e}")


def _level_cross_message(ticker: str, cross, t: Dict[str, Any], rvol: Optional[float]) -> str:
    """The cross alert: what crossed, at what price, on what volume, and the judgment.

    A cross of a real level on RVOL >= 1.0 raises this alert whether or not the gate
    passes. It states the R:R at market to the plan's (possibly rebuilt) T1/T2, the
    lane's MEASURED / UNMEASURED tag, and that the level stays ARMED for a re-test —
    never a bare price print.
    """
    side = str(t.get("side") or "LONG").upper()
    vol_txt = f"RVOL {rvol:.2f}" if rvol is not None else "RVOL unmeasured"
    verb = "crossed up through" if (side == "LONG") == (cross.kind not in ("STOP", "CATASTROPHIC_STOP", "INVALIDATION")) else "crossed down through"
    head = (
        f"[{ticker}] {cross.kind} {verb} ${cross.price:.2f} "
        f"(${cross.prev_price:.2f} -> ${cross.curr_price:.2f}) | {vol_txt}"
    )

    pv = _plan_view_from_row(t)
    stop = _f(pv.get("tactical_stop")) or _f(pv.get("invalidation_price"))
    px = _f(cross.curr_price)
    t1, t2 = _leg_targets(pv, px, breakout_cross=cross.kind == "BREAKOUT")
    rr_bits = []
    if stop > 0 and px > stop:
        if t1 > px:
            rr_bits.append(f"R:R to T1 ${t1:.2f} = {(t1 - px) / (px - stop):.2f}")
        elif t1 > 0:
            rr_bits.append(f"T1 ${t1:.2f} already above the print")
        if t2 > px:
            rr_bits.append(f"R:R to T2 ${t2:.2f} = {(t2 - px) / (px - stop):.2f}")
        elif t2 > 0:
            rr_bits.append(f"T2 ${t2:.2f} already above the print")
    rr_txt = (" | " + "; ".join(rr_bits)) if rr_bits else ""

    # Every cross carries its lane tag: an unmeasured lane says so, fail-closed.
    try:
        lane_label = _runaway_rule_label(runaway_rule_for([cross.kind]))
        lane_txt = f" | lane {lane_label['rule']} [{lane_label['label']}]"
    except Exception:
        lane_txt = " | lane UNMEASURED"

    judge_txt = ""
    if cross.kind in ("ZONE_TOP", "BREAKOUT", "HIGH_20D"):
        try:
            from src.tracking.rr_config import min_rr

            res = _rescore_at_market(ticker, px, t, side, get_eastern_now(), [cross.kind])
            judge_txt = (
                f" | at market: {res['outcome']} "
                f"(best R:R {res['live_rr']:.2f}@mkt vs {min_rr():.2f} floor)"
            )
        except Exception:
            judge_txt = ""

    if cross.kind == "CATASTROPHIC_STOP":
        tail = " | MANDATORY INTRABAR EXIT (-1.5R circuit breaker)"
    elif cross.kind == "STOP" and pv.get("close_only_stop"):
        tail = " | DAILY-CLOSE STOP PROBE (hold unless daily close <= stop or CATASTROPHIC_STOP hits)"
    else:
        tail = " | level ARMED for a re-test"
    return f"{head}{rr_txt}{lane_txt}{judge_txt}{tail}"


_RULE_LABELS_PATH = config.BASE_DIR / "data" / "research" / "rule_labels.json"
_RULE_LABELS_TTL_S = 900
_rule_labels_cache: Dict[str, Any] = {"ts": 0.0, "data": None}

# Which runaway rule a crossing maps to (E1's three rules decide the wording).
_CROSS_TO_RULE = {
    "HIGH_20D": "high_20d_break",
    "BREAKOUT": "zone_top_market",
    "ZONE_TOP": "zone_top_market",
}


def runaway_rule_for(cross_kinds: List[str], reached_target: bool = False) -> str:
    """The E1 rule a crossing belongs to; the corpus decides that rule's wording."""
    if reached_target:
        return "post_t1_reentry"
    for kind in ("HIGH_20D", "BREAKOUT", "ZONE_TOP"):
        if kind in (cross_kinds or []):
            return _CROSS_TO_RULE[kind]
    return "zone_top_market"


def _runaway_rule_label(rule: str = "zone_top_market") -> Dict[str, Any]:
    """E1/E2: the replay corpus decides a rule's label and whether it may say "actionable".

    ``rule_labels.json`` is written by ``scripts/research/replay_runaway_rules.py --write-labels``.
    A rule whose honest replay passes (n, win rate, expectancy, fire-rate) gets to say
    actionable; a rule that fails — or has no corpus, or an unreadable one — is watch-only
    and its alerts carry the UNMEASURED/measured-negative reason. Fail-closed in every
    direction, so no alert can claim more than the corpus measured.
    """
    import time as _time

    now = _time.time()
    if now - _rule_labels_cache["ts"] < _RULE_LABELS_TTL_S and _rule_labels_cache["data"] is not None:
        data = _rule_labels_cache["data"]
    else:
        data = {}
        try:
            if _RULE_LABELS_PATH.exists():
                raw = json.loads(_RULE_LABELS_PATH.read_text(encoding="utf-8"))
                data = raw.get("rules") or {}
        except Exception as e:
            logger.debug(f"[E2] rule_labels unreadable ({e}); every lane stays watch-only.")
        _rule_labels_cache["ts"] = now
        _rule_labels_cache["data"] = data

    rule_meta = data.get(rule) or {}
    allowed = bool(rule_meta.get("actionable_wording_allowed")) and rule_meta.get("verdict") == "MEASURED"
    return {
        "rule": rule,
        "label": "MEASURED" if allowed else "UNMEASURED",
        "actionable_allowed": allowed,
        "source": "replay_corpus" if rule_meta else "absent",
        "note": rule_meta.get("note"),
    }


def _rescore_at_market(
    ticker: str, live_price: float, t: Dict[str, Any], side: str, now_et, cross_kinds: List[str]
) -> Dict[str, Any]:
    """B1/B2: re-score a running name at the live price.

    Math reuses zone_arrival_evaluator's live R:R ((t1 - price) / (price - stop))
    and the single gate is_actionable / gate_inputs_from_datawindow. The running
    lane sits above the zone by definition, so the in-zone bit is the one gate
    input that can never hold for a runner: it is the MEASURED lane's requirement,
    and every other gate reason must clear. A runaway or breakout buy is therefore
    UNMEASURED (B4) — it never borrows the in-zone PB lane's measured edge.
    """
    from src.logic.actionable_gate import gate_inputs_from_datawindow, is_actionable
    from src.tracking.rr_config import min_rr

    pv = _plan_view_from_row(t)
    stop = _f(pv.get("tactical_stop")) or _f(pv.get("invalidation_price"))
    t1, t2 = _leg_targets(pv, live_price, breakout_cross="BREAKOUT" in cross_kinds)
    entry_high = _f(pv.get("entry_zone_high"))
    entry_low = _f(pv.get("entry_zone_low"))

    is_short = str(side or pv.get("side") or "LONG").upper() == "SHORT"
    live_rr = 0.0
    if is_short:
        if stop > live_price > 0 and 0 < t1 < live_price:
            live_rr = round((live_price - t1) / (stop - live_price), 2)
    elif 0 < stop < live_price and t1 > live_price:
        live_rr = round((t1 - live_price) / (live_price - stop), 2)

    dw = _live_datawindow(t)
    gate_in = gate_inputs_from_datawindow(dw) if dw else {
        "atr14": t.get("atr_at_signal"),
        "fade_long": t.get("fade"),
        "long_in_zone": None,
        "signal_pack": t.get("signal_pack"),
        "action_long": t.get("action_long"),
        "ext_z_self": t.get("ext_z"),
        "price": live_price,
        "long_rr_at_market": None,
        "long_stop_loss": stop,
    }
    gate_in["price"] = live_price
    gate_in["long_rr_at_market"] = live_rr
    gate_in["long_stop_loss"] = stop
    in_zone = bool(entry_low > 0 and entry_low <= live_price <= entry_high)
    gate_in["long_in_zone"] = 1.0 if in_zone else 0.0

    if is_short:
        running_reasons = ["short side watch-only (defined-risk puts only; naked shares negative EV)"]
    else:
        _ok, gate_reasons = is_actionable(gate_in, {"side": "long", "entry": live_price})
        running_reasons = [r for r in gate_reasons if "zone" not in r.lower()]
    try:
        # EARNINGS_BLOCK_DAYS lives in order_ticket; importing it from level_validation raised
        # ImportError, which the except below swallowed, so this earnings block never ran.
        from src.logic.level_validation import earnings_days_for
        from src.logic.order_ticket import EARNINGS_BLOCK_DAYS

        _ed = earnings_days_for(ticker, allow_network=False)
        if _ed is not None and 0 <= _ed <= EARNINGS_BLOCK_DAYS:
            running_reasons.append(f"earnings in {_ed} trading days (blocked inside {EARNINGS_BLOCK_DAYS})")
    except Exception as e_earn:
        logger.debug(f"[{ticker}] earnings check skipped: {e_earn}")

    floor = min_rr()
    gates_clear = not running_reasons
    stop_is_real = (stop > live_price > 0) if is_short else (0 < stop < live_price)
    actionable = gates_clear and stop_is_real and live_rr >= floor

    lane_label = _runaway_rule_label(runaway_rule_for(cross_kinds))
    lane = lane_label["label"]
    gates_ok = gates_clear and stop_is_real and live_rr >= floor
    # E2: the corpus decides who may say "actionable". A gate pass on an unmeasured (or
    # measured-negative) rule is a watch-only alert with the reason stated, never a buy.
    actionable = bool(gates_ok and lane_label["actionable_allowed"])
    outcome = "RUNNING_ACTIONABLE" if actionable else "RUNNING_NO_ROOM"
    crosses_txt = ",".join(cross_kinds) if cross_kinds else "above-zone"

    if actionable:
        message = (
            f"BUY 100 {ticker} at market-${live_price:.2f} | stop ${stop:.2f} | "
            f"T1 ${t1:.2f} | R:R {live_rr:.2f}@mkt | lane {lane} | trigger {crosses_txt}"
        )
    elif gates_ok:
        zone_txt = f"${entry_low:.2f}-${entry_high:.2f}" if entry_low > 0 else "no stored zone"
        reason = lane_label.get("note") or "no replay corpus yet"
        message = (
            f"[{ticker}] ran: gate clears at market (R:R {live_rr:.2f}@mkt, stop ${stop:.2f} below price) "
            f"but lane {lane} ({lane_label['rule']}: {reason}) — watch-only, wait for pullback to "
            f"{zone_txt} or a new level. Level stays armed; no buy instruction."
        )
    else:
        zone_txt = f"${entry_low:.2f}-${entry_high:.2f}" if entry_low > 0 else "no stored zone"
        message = (
            f"[{ticker}] ran, no room: price ${live_price:.2f} above the plan "
            f"(R:R {live_rr:.2f}@mkt vs {floor:.2f} floor; gates: {'; '.join(running_reasons) or 'clear'}) "
            f"— wait for pullback to {zone_txt} or a new level. Level stays armed."
        )
    return {
        "outcome": outcome,
        "lane": lane,
        "rule": lane_label["rule"],
        "gates_ok": gates_ok,
        "label_allows_actionable": lane_label["actionable_allowed"],
        "live_rr": live_rr,
        "stop": stop,
        "target_1": t1,
        "target_2": t2,
        "gate_reasons": running_reasons,
        "message": message,
    }


def _requeue_for_local_triage(ticker: str, t: Dict[str, Any], live_price: float, today_str: str) -> bool:
    """B3: a name that completed T1 without a fill is queued once per day for local triage on the
    live bar so levels refresh, and dispatched into a free research slot. The queue and the
    dispatch both use TODAY: the plan's own date always has a report, so it would be skipped."""
    date_str = str(today_str)[:10]
    try:
        from src.tracking.alert_db import queue_for_research

        newly = queue_for_research(
            symbol=ticker,
            date_str=date_str,
            setup=None,
            source="watch_runaway",
            reason=f"T1 reached without a fill at ${live_price:.2f} — levels need refresh",
        )
    except Exception as e:
        logger.debug(f"[{ticker}] runaway re-queue failed: {e}")
        return False
    if not newly:
        return True
    try:
        from src.screener.continuous_screener_daemon import _daemon_instance

        if _daemon_instance and _daemon_instance.is_slot_available():
            _daemon_instance.dispatch_candidate_research(ticker, date_str, candidate_dict={"symbol": ticker})
    except Exception as e:
        logger.debug(f"[{ticker}] runaway dispatch skipped: {e}")
    return True


def _collect_armed_coverage(existing_syms: set) -> List[Dict[str, Any]]:
    """A5: arm every name, not 16.

    The armed universe is active watch_targets UNION the dossiers written in the
    last 21 sessions UNION the screener candidates. Screener candidates reach the
    engine through their dossiers (a candidate with no levels has nothing to arm);
    dossier names carry their long_plan levels straight into the engine with no
    watch_targets row required. Placeholder rows (universe storage, not a thesis)
    are excluded, and a newer session's plan wins over an older one.
    """
    try:
        base = config.BASE_DIR / "data"
        if not base.exists():
            return []
        session_dirs = []
        for sub in ("raw", "triage"):
            sub_root = base / sub
            if not sub_root.exists():
                continue
            session_dirs.extend(d for d in sub_root.iterdir() if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name))
        recent = sorted({d.name for d in session_dirs if d.name <= datetime.now().strftime("%Y-%m-%d")}, reverse=True)[:21]
        scan_dirs = [
            d for d in session_dirs if d.name in recent
        ]

        placeholder_tickers = set()
        try:
            from src.tracking.watch_manager import get_all_watch_targets, is_placeholder_row
            for row in get_all_watch_targets():
                if is_placeholder_row(row):
                    placeholder_tickers.add(str(row.get("ticker") or "").upper())
        except Exception:
            pass

        armed: Dict[str, Dict[str, Any]] = {}
        for d in sorted(scan_dirs, key=lambda p: p.name, reverse=True):
            for thesis_path in sorted(d.glob("**/*_thesis.json"), reverse=True):
                try:
                    data = json.loads(thesis_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                sym = str(data.get("ticker") or data.get("symbol") or "").upper().strip()
                if not sym or sym in existing_syms or sym in placeholder_tickers or sym in armed:
                    continue
                triage = data.get("triage") or {}
                long_p = triage.get("long_plan") or data.get("long_plan") or {}
                if not long_p or not (_f(long_p.get("stop")) > 0 and (_f(long_p.get("target")) > 0 or _f(long_p.get("target_1")) > 0)):
                    continue
                # Gate inputs that actually exist in the thesis triage are mapped so the
                # at-market re-score's gate reasons are precise instead of claiming every
                # input is missing. signal_pack / ext_z / atr14 are NOT synthesised from
                # derived facts — absent means absent, the gate fails closed on them.
                action_long = triage.get("action_long")
                fade_long = triage.get("fade_long")
                zone = long_p.get("zone") or []
                zone_low = _f(zone[0]) if len(zone) > 0 else _f(long_p.get("entry_zone_low"))
                zone_high = _f(zone[1]) if len(zone) > 1 else _f(long_p.get("entry_zone_high"))
                armed[sym] = {
                    "ticker": sym,
                    "date": d.name,
                    "side": str(triage.get("side") or "LONG").upper(),
                    "entry_zone_low": zone_low if zone_low and zone_low > 0 else None,
                    "entry_zone_high": zone_high if zone_high and zone_high > 0 else None,
                    "breakout_level": _f(long_p.get("breakout_level")) or None,
                    "breakout_stop": _f(long_p.get("breakout_stop")) or None,
                    "tactical_stop": _f(long_p.get("stop")),
                    "target_1": _f(long_p.get("target") or long_p.get("target_1")),
                    "target_2": _f(long_p.get("target_2")),
                    "invalidation_price": None,
                    "action_long": action_long if action_long is not None else None,
                    "fade": fade_long if fade_long is not None else None,
                    "status": "STALKING",
                    "verdict": triage.get("triage") or "STALK",
                    "raw_json": json.dumps({"datawindow": triage.get("datawindow_signals") or triage.get("dw") or {}}),
                }
        if armed:
            logger.info(f"[A5 coverage] Arming {len(armed)} unstored dossier name(s) with live levels.")
        return list(armed.values())
    except Exception as e:
        logger.debug(f"A5 coverage collection failed: {e}")
        return []


def _process_coverage_row(
    c: Dict[str, Any], live_price: float, now_et, volumes: Dict[str, float]
) -> None:
    """A5: evaluate one armed-but-unstored name (a dossier from the last 21 sessions).

    Same engine, same re-score, same dedupe as a stored row; the only difference is
    that there is no watch_targets row to update, so the outcome lives in the alert
    log and the forward ledger only.
    """
    ticker = c["ticker"]
    side = str(c.get("side") or "LONG").upper()
    today_str = now_et.strftime("%Y-%m-%d")
    date_str = str(c.get("date") or "")[:10] or None

    plan_identity = str(c.get("thesis_id") or f"{ticker}_{date_str or ''}")
    dw_compact = _live_datawindow(c)
    _high, adv20 = _bars_stats_for_ticker(ticker, dw_compact, allow_network=False)
    state = get_engine_state(
        ticker, plan=_plan_view_from_row(c), plan_identity=plan_identity,
        side=side, high_20d=_high, last_price=None,
    )
    rearm_for_new_day(state.levels, today_str)
    rvol = volume_pace(volumes.get(ticker), adv20)
    crosses = state.detect_crosses(live_price, rvol=rvol)
    cross_kinds: List[str] = []
    for _c in crosses:
        state.last_price = live_price
        if not _c.volume_confirmed:
            continue
        if not _cooldown_elapsed(state, _c.kind, now_et):
            continue
        _emit_level_alert(
            ticker, _c.trigger_type, _level_cross_message(ticker, _c, c, rvol), live_price
        )
        state.mark_fired(_c.kind, when=now_et)
        cross_kinds.append(_c.kind)
    state.last_price = live_price

    pv = _plan_view_from_row(c)
    target_1 = _f(pv.get("target_1"))
    target_2 = _f(pv.get("target_2"))
    entry_low = _f(pv.get("entry_zone_low"))
    entry_high = _f(pv.get("entry_zone_high"))
    tactical_stop = _f(pv.get("tactical_stop"))
    hit_t1 = target_1 > 0 and live_price >= target_1
    hit_t2 = target_2 > 0 and live_price >= target_2
    above_zone = side == "LONG" and (
        (entry_high > 0 and live_price > entry_high)
        or (entry_high <= 0 and entry_low <= 0 and tactical_stop > 0 and live_price > tactical_stop * 1.10)
    )
    if not above_zone and not (hit_t1 or hit_t2):
        return

    _apply_running_rescore(
        ticker, live_price, c, side, now_et, cross_kinds, today_str,
        reached_target=bool(hit_t1 or hit_t2),
    )
    if cross_kinds or hit_t1 or hit_t2:
        logger.info(f"[{ticker}] (coverage) Spot: ${live_price:.2f} | crossings: {cross_kinds or 'none'}")
    else:
        logger.debug(f"[{ticker}] (coverage) Spot: ${live_price:.2f} | crossings: none")


def _apply_running_rescore(
    ticker: str,
    live_price: float,
    t: Dict[str, Any],
    side: str,
    now_et,
    cross_kinds: List[str],
    today_str: str,
    reached_target: bool,
) -> Dict[str, Any]:
    """B: apply the at-market re-score and report the outcome.

    RUNNING_ACTIONABLE when the gate clears, the stop is a real level below price
    and R:R at market clears the floor (the name goes IN_TRADE). Otherwise the name
    "ran, no room": it stays armed and waits for a pullback or a new level. When a
    target was reached WITHOUT a fill, the outcome additionally carries the
    informational TARGET_HIT_NO_FILL note and re-queues local triage (B3) so the
    levels refresh — never a terminal status either way.

    Returns dict: new_status, alert_fired, is_actionable_now, eval_verdict, outcome.
    """
    res = _rescore_at_market(ticker, live_price, t, side, now_et, cross_kinds)
    out = {
        "new_status": "STALKING",
        "alert_fired": None,
        "is_actionable_now": 0,
        "eval_verdict": "STAND_ASIDE",
        "outcome": res["outcome"],
    }

    # E2/B4: the rule fired (gate + R:R at market). Forward-log the observation either way —
    # that is how an UNMEASURED lane graduates — but only a corpus-measured rule may say
    # "actionable"; everything else is watch-only wording.
    if res["gates_ok"]:
        _forward_log_runaway(ticker, res, cross_kinds)

    if res["outcome"] == "RUNNING_ACTIONABLE":
        out["new_status"] = "IN_TRADE"
        out["alert_fired"] = "RUNNING_ACTIONABLE"
        out["is_actionable_now"] = 1
        out["eval_verdict"] = "TAKE"
        _emit_level_alert(ticker, "RUNNING_ACTIONABLE", res["message"], live_price)
        return out

    # No room at market.
    if reached_target:
        pv = _plan_view_from_row(t)
        tgt = _f(pv.get("target_2")) if _f(pv.get("target_2")) and live_price >= _f(pv.get("target_2")) else _f(pv.get("target_1"))
        if _emit_level_alert(
            ticker, "TARGET_HIT_NO_FILL",
            f"[{ticker}] Target ${tgt:.2f} reached without a fill (price ${live_price:.2f}) — "
            f"ran, no room at market; levels re-queued for local triage, thesis stays alive.",
            live_price,
        ):
            out["alert_fired"] = "TARGET_HIT_NO_FILL"
        _requeue_for_local_triage(ticker, t, live_price, today_str)
    else:
        if _emit_level_alert(ticker, "RUNNING_NO_ROOM", res["message"], live_price):
            out["alert_fired"] = "RUNNING_NO_ROOM"
    return out


def _forward_log_runaway(ticker: str, res: Dict[str, Any], cross_kinds: List[str]) -> None:
    """B4: a runaway/breakout buy is UNMEASURED. Forward-log it as its own rule so the
    lane can only claim an edge once the honest replay corpus has measured it."""
    try:
        from src.tracking.forward_log import record_forward_observation

        record_forward_observation(
            "RUNAWAY_AT_MARKET", ticker,
            {
                "rr_at_market": res["live_rr"],
                "stop": res["stop"],
                "target_1": res["target_1"],
                "target_2": res.get("target_2"),
                "crosses": cross_kinds,
                "lane": res["lane"],
            },
        )
    except Exception:
        pass


def _engine_verdict(
    ticker: str,
    live_price: float,
    t: Dict[str, Any],
    side: str,
    new_status: str,
    alert_fired: Optional[str],
    cross_kinds: List[str],
    armed_levels: int,
) -> Dict[str, Any]:
    """The printed verdict, from the level engine and the gate — never the LLM's mood.

    STALK is not a decision: it means the levels are armed. A STALKING row is printed
    with its armed level count (and labelled ARMED when a trigger level is armed), and
    a STALKING row with no armed level at all is labelled UNARMED — that plan is
    rejected at write time, so seeing one here means a stored row outlived its levels.
    """
    from src.tracking.rr_config import min_rr

    lane_label = _runaway_rule_label(runaway_rule_for(cross_kinds))
    out: Dict[str, Any] = {
        "verdict": new_status,
        "lane": lane_label["label"],
        "rr_at_market": None,
        "gate_ok": None,
        "gate_reasons": [],
        "armed_levels": armed_levels,
        "crosses": list(cross_kinds or []),
    }

    try:
        res = _rescore_at_market(ticker, live_price, t, side, get_eastern_now(), cross_kinds)
        out["rr_at_market"] = res.get("live_rr")
        out["gate_ok"] = bool(res.get("gates_ok"))
        out["gate_reasons"] = res.get("gate_reasons") or []
        out["floor"] = round(min_rr(), 2)
        pv = _plan_view_from_row(t)
        z_low, z_high = _f(pv.get("entry_zone_low")), _f(pv.get("entry_zone_high"))
        in_zone = bool(z_low > 0 and z_low <= live_price <= z_high)
        ran_from_zone = bool(
            (z_low > 0 and live_price < z_low)
            if str(side or "LONG").upper() == "SHORT"
            else (z_high > 0 and live_price > z_high)
        )
        if alert_fired in ("RUNNING_ACTIONABLE", "RUNNING_NO_ROOM", "TARGET_HIT_NO_FILL"):
            out["verdict"] = res["outcome"]
        elif in_zone or new_status == "IN_ZONE":
            # A deduped alert must not downgrade the verdict: the gate decides it.
            out["verdict"] = (
                "ACTIONABLE_BUY" if alert_fired in ("ENTRY_ACTIONABLE_BUY", "ENTRY_ACTIONABLE_SHORT") else "IN_ZONE_GATE_VETO"
            )
        elif ran_from_zone:
            # The name ran from its zone: the at-market re-score is the verdict even
            # when the alert itself was already fired once today.
            out["verdict"] = res["outcome"]
    except Exception as e_v:
        logger.debug(f"[{ticker}] engine verdict fell back to status {new_status}: {e_v}")

    # A trigger level armed = the name is one trade-through from a decision.
    try:
        from src.tracking import level_engine as _le

        trg = [lv.kind for lv in _le.build_armed_levels(
            _plan_view_from_row(t), side=side
        ) if lv.kind in ("BREAKOUT", "HIGH_20D", "ZONE_TOP")]
        out["trigger_armed"] = bool(trg)
        out["trigger_kinds"] = trg
    except Exception:
        out["trigger_armed"] = False
        out["trigger_kinds"] = []
    return out


def _verdict_line(v: Dict[str, Any]) -> str:
    """Render the engine verdict as one printed line."""
    bits = [f"{v['verdict']} [{v.get('lane') or 'UNMEASURED'}]"]
    rr = v.get("rr_at_market")
    if rr is not None:
        floor = v.get("floor")
        bits.append(f"R:R@mkt {rr:.2f}" + (f" vs {floor:.2f} floor" if floor else ""))
    if v.get("gate_reasons"):
        bits.append(f"gate: {'; '.join(v['gate_reasons'])}")
    elif v.get("gate_ok"):
        bits.append("gate: clear")
    armed = v.get("armed_levels") or 0
    if armed:
        tag = "ARMED" + (f" ({','.join(v['trigger_kinds'])} armed)" if v.get("trigger_armed") else "")
        bits.append(f"{tag} {armed} levels")
    else:
        bits.append("UNARMED (no armed level)")
    if v.get("crosses"):
        bits.append(f"cross: {','.join(v['crosses'])}")
    return " | ".join(bits)


def evaluate_watch_cycle(sync_sheets: bool = True, ticker_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """Run one single price polling and trigger evaluation cycle (scoped to ticker_filter when set)."""
    tf_u = str(ticker_filter or "").strip().upper() or None
    # Daily bar stats (20-day high and ADV20) are cached with TTL to avoid redundant fetches across 60s cycles
    global _BARS_STATS_CACHE_TS
    _now = time.time()
    if _now - _BARS_STATS_CACHE_TS > _BARS_STATS_CACHE_TTL:
        _BARS_STATS_CACHE.clear()
        _BARS_STATS_CACHE_TS = _now
    # 1. Automatically sync all active PASS suggestions (last 21 days) into watch_targets
    try:
        if not getattr(evaluate_watch_cycle, "_identity_universe_synced", False):
            from src.tracking.watch_manager import backfill_watch_target_identity, ensure_universe_prepopulated
            backfill_watch_target_identity()
            ensure_universe_prepopulated()
            evaluate_watch_cycle._identity_universe_synced = True
        sync_active_suggestions_to_watch_targets(lookback_days=21)
    except Exception as e_sync:
        logger.debug(f"Sync active suggestions to watch targets exception: {e_sync}")

    # 2. Sweep expired targets (21 days lookback aligned with suggestions)
    try:
        now_et = get_eastern_now()
        sweep_expired_watch_targets(days=5, as_of_date=now_et.strftime("%Y-%m-%d"))
    except Exception as e_swp:
        logger.debug(f"Sweep expired watch targets exception: {e_swp}")
    targets = get_active_watch_targets()
    if tf_u:
        targets = [t for t in targets if str(t.get("ticker") or "").upper() == tf_u]
        coverage = []
    else:
        # A5: the armed universe is every name with a recent dossier, not just stored rows. Collected BEFORE the
        # empty-targets exit so dossiers keep being armed on days when no stored row is active.
        coverage = _collect_armed_coverage({str(t["ticker"]).upper() for t in targets if t.get("ticker")})
    if not targets and not coverage:
        try:
            _evaluate_open_short_calls({}, get_eastern_now(), ticker_filter=tf_u)
        except Exception as e_sc0:
            logger.debug(f"open short-call lifecycle monitor failed: {e_sc0}")
        logger.info(f"No active watch targets{f' for {tf_u}' if tf_u else ''} in SQLite DB.")
        return []

    logger.info(f"Evaluating {len(targets)} armed name(s) + {len(coverage)} dossier(s) through the level engine...")
    updated_targets = []

    # Skip global Big-4 ETF matrix + 15-stock whale-flow sweeps during single-ticker post-research syncs
    # (the background --loop daemon already runs them; running them per-job triggered 40+ Schwab chain calls).
    etf_matrix = None
    if not tf_u:
        try:
            from src.data.etf_flow_engine import get_etf_matrix
            etf_matrix = get_etf_matrix()
            logger.info(
                f"[ETF FLOW] Regime: {etf_matrix.get('master_regime')} | "
                f"SMH-QQQ: {etf_matrix.get('semi_lead_spread', 0.0):+.2f}% | "
                f"IWM-SPY: {etf_matrix.get('breadth_lead_spread', 0.0):+.2f}%"
            )
        except Exception as e_etf:
            logger.debug(f"ETF flow check failed: {e_etf}")

        # Whale/Sweep flow on held or IN_ZONE names (self-throttled to 10 min)
        try:
            _evaluate_whale_flow(targets)
        except Exception as e_wf:
            logger.debug(f"whale-flow check failed: {e_wf}")

    target_syms = [t["ticker"] for t in targets if t.get("ticker")]
    coverage_syms = [c["ticker"] for c in coverage]
    from src.clients.quote_router import quote_router

    # Offload watchlist stalking to Surveillance Channel (Yahoo Direct REST / Alpaca) - zero Schwab calls
    q_raw = quote_router.get_watchlist_quotes_batch(target_syms + coverage_syms, include_invalid=True)
    q_batch = {sym: qd for sym, qd in q_raw.items() if quote_router.quote_triggerable(qd)}
    prices: Dict[str, float] = {
        sym: qd.last_price for sym, qd in q_batch.items() if qd and qd.last_price > 0
    }
    volumes: Dict[str, float] = {
        sym: _f(getattr(qd, "volume", 0) or 0) for sym, qd in q_batch.items() if qd
    }

    def _trigger_price(sym: str) -> Optional[float]:
        """Fresh trigger price only; a rejected batch quote must not be resurrected by the float fallback."""
        qd = q_raw.get(sym)
        if qd is not None:
            return float(qd.last_price) if quote_router.quote_triggerable(qd) else None
        qd = quote_router.get_watchlist_quote(sym)
        if qd is not None:
            return float(qd.last_price) if quote_router.quote_triggerable(qd) else None
        return get_current_price(sym)

    skipped_no_quote: List[str] = []
    for t in targets:
        ticker = t["ticker"]
        side = str(t.get("side") or "LONG").upper()
        entry_low = t.get("entry_zone_low")
        entry_high = t.get("entry_zone_high")
        breakout_level = t.get("breakout_level")
        tactical_stop = t.get("tactical_stop")
        target_1 = t.get("target_1")
        target_2 = t.get("target_2")
        inv_price = t.get("invalidation_price") or tactical_stop
        old_status = t.get("status", "STALKING")

        # 1. Fetch a fresh triggerable quote (from parallel pre-fetch or the single-symbol path)
        live_price = prices.get(ticker) or _trigger_price(ticker)
        if not live_price or live_price <= 0:
            skipped_no_quote.append(ticker)
            continue

        # 2. Compute Distance to Entry Zone
        distance_pct = None
        if entry_low and entry_high:
            if side == "LONG":
                if live_price > entry_high:
                    distance_pct = round(((live_price - entry_high) / entry_high) * 100, 2)
                elif live_price < entry_low:
                    if inv_price and live_price > inv_price:
                        distance_pct = 0.0
                    else:
                        distance_pct = round(((live_price - entry_low) / entry_low) * 100, 2)
                else:
                    distance_pct = 0.0
            else:  # SHORT
                if live_price < entry_low:
                    distance_pct = round(((entry_low - live_price) / entry_low) * 100, 2)
                elif live_price > entry_high:
                    if inv_price and live_price < inv_price:
                        distance_pct = 0.0
                    else:
                        distance_pct = round(((entry_high - live_price) / entry_high) * 100, 2)
                else:
                    distance_pct = 0.0

        # ── Phase 1 (A1/A2): record armed-level cross events ────────────────
        # Every armed level on this name is checked, one alert per (ticker, level, day),
        # with an N-minute cooldown. These events feed the decision matrix below; they
        # are not suppressed by it.
        now_et = get_eastern_now()
        today_str = now_et.strftime("%Y-%m-%d")
        # The daily-close invalidation rule (an intraday wick is a floor probe, not a
        # thesis kill) still needs the clock, and so does the after-close re-arm. The
        # breakout path itself no longer has any after-close gate (A3).
        is_after_close = (now_et.hour > 16) or (now_et.hour == 16 and now_et.minute >= 0)
        plan_identity = str(t.get("thesis_id") or f"{ticker}_{str(t.get('date') or '')[:10]}")
        dw_compact = _live_datawindow(t)
        high_20d, adv20 = _bars_stats_for_ticker(ticker, dw_compact)
        state = get_engine_state(
            ticker,
            plan=_plan_view_from_row(t),
            plan_identity=plan_identity,
            side=side,
            high_20d=high_20d,
            last_price=t.get("last_price"),
        )
        rearm_for_new_day(state.levels, today_str)
        rvol = volume_pace(volumes.get(ticker), adv20)
        crosses = state.detect_crosses(live_price, rvol=rvol)
        cross_kinds: List[str] = []
        for _c in crosses:
            state.last_price = live_price
            if not _c.volume_confirmed:
                logger.debug(f"[{ticker}] {_c.kind} cross held: RVOL {_c.rvol} below 1.0 floor")
                continue
            if not _cooldown_elapsed(state, _c.kind, now_et):
                continue
            _emit_level_alert(
                ticker, _c.trigger_type, _level_cross_message(ticker, _c, t, rvol), live_price
            )
            state.mark_fired(_c.kind, when=now_et)
            cross_kinds.append(_c.kind)
            if _c.kind == "BREAKOUT" and side == "LONG" and _has_scenarios(t):
                _scenario_arrival(ticker, t, live_price, "breakout")
        state.last_price = live_price

        # A4: the poll price is the close proxy — a level whose price closed back through
        # it re-arms immediately (intraday), so tomorrow's session can fire it again and a
        # failed breakout is recognised the moment price gives the level back.
        state.rearm_on_close(live_price)

        # Phase 1.5: Stateful Tranche Re-Evaluation & Dynamic Level Recalibration (L1/L2/L3, +1R BE, T1 scale, breakout rebuild)
        tranche_in_trade = False
        tranche_target_done = False
        inferred_fill = float(t.get("fill_price") or 0.0) or None
        try:
            tr_res = _run_tranche_recalibration(ticker, t, live_price, side, now_et, rvol, cross_kinds, etf_matrix)
            if tr_res and tr_res.get("changed") and isinstance(tr_res.get("layers"), dict):
                nl = tr_res["layers"]
                if nl.get("stop"):
                    tactical_stop = float(nl["stop"])
                    inv_price = tactical_stop
                    t["tactical_stop"] = tactical_stop
                    t["invalidation_price"] = tactical_stop
                if nl.get("target_1"):
                    target_1 = float(nl["target_1"])
                    t["target_1"] = target_1
                if int(nl.get("filled_shares") or 0) > 0:
                    old_status = "IN_TRADE"
                    tranche_in_trade = True
                    if nl.get("blended_avg") and float(nl["blended_avg"]) > 0:
                        inferred_fill = float(nl["blended_avg"])
                elif tr_res.get("action") == "SCALE_T1":
                    # Single-share position trimmed 100% at T1 -> mark TARGET_HIT cleanly
                    tranche_target_done = True
        except Exception as e_tr:
            logger.debug(f"[{ticker}] tranche recalibration skipped: {e_tr}")

        # 3. Evaluate State Transitions & Alerts
        new_status = "STALKING"
        alert_fired = None

        # Check conditions
        inv_cond = str(t.get("invalidation_condition") or "DAILY_CLOSE_BELOW").upper()
        is_stop_breached = False
        is_testing_floor = False

        if inv_price and inv_price > 0:
            if side == "LONG":
                if live_price <= inv_price:
                    # Invalidation requires market close: intraday wicks within 2% are testing floor
                    if not is_after_close and live_price >= (inv_price * 0.98):
                        is_testing_floor = True
                    elif "CLOSE" in inv_cond and live_price > (inv_price * 0.99) and not is_after_close:
                        is_testing_floor = True
                    else:
                        is_stop_breached = True
            elif side == "SHORT":
                if live_price >= inv_price:
                    if not is_after_close and live_price <= (inv_price * 1.02):
                        is_testing_floor = True
                    elif "CLOSE" in inv_cond and live_price < (inv_price * 1.01) and not is_after_close:
                        is_testing_floor = True
                    else:
                        is_stop_breached = True

        hit_t2 = False
        if target_2 and target_2 > 0:
            if side == "LONG" and live_price >= target_2:
                hit_t2 = True
            elif side == "SHORT" and live_price <= target_2:
                hit_t2 = True

        hit_t1 = False
        if target_1 and target_1 > 0:
            if side == "LONG" and live_price >= target_1:
                hit_t1 = True
            elif side == "SHORT" and live_price <= target_1:
                hit_t1 = True

        hit_breakout = False
        if breakout_level and breakout_level > 0:
            # A3: no after-close precondition. The level engine fires the cross the
            # moment price trades through the breakout and the B re-score decides
            # the outcome; a midday breakout is no longer invisible.
            if side == "LONG" and live_price >= breakout_level:
                hit_breakout = True
            elif side == "SHORT" and live_price <= breakout_level:
                hit_breakout = True

        # Check Entry Zone: strictly entry_low <= live_price <= entry_high (no 1% buffer, no stop-to-zone gap)
        hit_in_zone = False
        in_proximity_zone = False
        if entry_low and entry_high and entry_low > 0 and entry_high > 0:
            if entry_low <= live_price <= entry_high:
                hit_in_zone = True
        # A setup bar's close is not fillable: the zone opens at the next session's open.
        sig_day = str(t.get("date") or "")[:10]
        if hit_in_zone and len(sig_day) == 10 and not entry_open_passed(sig_day, now_et):
            hit_in_zone = False

        # Quarantined rows (LONG_TERM_WATCH / SKIPPED_NO_PLAN) stay quarantined across non-stop polls
        # so a CASH_SKIP compounder (e.g. ORLY) is never flipped back into the live Stalking tab.
        _quarantined = old_status in ("LONG_TERM_WATCH", "SKIPPED_NO_PLAN")

        # A. Invalidation / Hard Stop Breach Check
        if is_stop_breached:
            new_status = "INVALIDATED"
            if old_status != "INVALIDATED":
                alert_fired = "STOP_BREACHED"
                msg = f"[{ticker}] Price ${live_price:.2f} breached invalidation level (${inv_price:.2f}). Thesis dead."
                log_trigger_alert(ticker, alert_fired, msg, live_price)

        # A2. Floor Probe / Testing Support Check (intraday wicks on DAILY_CLOSE rules)
        elif is_testing_floor:
            new_status = "TESTING_SUPPORT"
            if old_status != "TESTING_SUPPORT":
                alert_fired = "TESTING_SUPPORT"
                msg = f"[{ticker}] Structural floor probe: Price ${live_price:.2f} testing support (${inv_price:.2f}). Invalidation requires Daily Close Below."
                log_trigger_alert(ticker, alert_fired, msg, live_price)

        # B. Breakout Entry Trigger Check (the B re-score decides the outcome)
        elif hit_breakout and old_status in ("STALKING", "IN_ZONE"):
            _rr = _apply_running_rescore(
                ticker, live_price, t, side, now_et, cross_kinds, today_str,
                reached_target=bool(hit_t1 or hit_t2),
            )
            new_status = _rr["new_status"]
            alert_fired = _rr["alert_fired"]

        # C. Target Reached Check (Differentiate IN_TRADE vs STALKING with bar verification; IN_ZONE is NOT filled)
        elif hit_t2 and not _quarantined:
            if old_status in ("IN_TRADE",):
                new_status = "TARGET_HIT"
                if old_status != "TARGET_HIT":
                    alert_fired = "TARGET_2_REACHED"
                    msg = f"[{ticker}] Price ${live_price:.2f} reached Target 2 (${target_2:.2f})! Full profit target met."
                    log_trigger_alert(ticker, alert_fired, msg, live_price)
            else:
                # Check bar extremes before declaring runaway
                from src.tracking.execution_validator import evaluate_setup_lifecycle
                eval_res = evaluate_setup_lifecycle(
                    ticker=ticker,
                    setup_date=str(t.get("date") or ""),
                    side=side,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    stop_loss=inv_price,
                    target_1=target_1,
                    target_2=target_2,
                    live_price=live_price,
                    current_status=old_status,
                )
                if eval_res["was_filled"]:
                    new_status = "TARGET_HIT"
                    inferred_fill = inferred_fill or float(eval_res.get("fill_price") or 0.0) or None
                    if old_status != "TARGET_HIT":
                        alert_fired = "TARGET_2_REACHED"
                        msg = f"[{ticker}] Price ${live_price:.2f} reached Target 2 (${target_2:.2f}) after filling entry (${eval_res['fill_price']:.2f})! Full profit target met."
                        log_trigger_alert(ticker, alert_fired, msg, live_price)
                else:
                    # B2: a target reached WITHOUT a fill is never terminal. Re-score at
                    # market (the MISSED_RUNAWAY replacement) and, when the name ran,
                    # re-queue local triage on the live bar so levels refresh.
                    _rr = _apply_running_rescore(
                        ticker, live_price, t, side, now_et, cross_kinds, today_str, reached_target=True
                    )
                    new_status = _rr["new_status"]
                    alert_fired = _rr["alert_fired"]

        elif hit_t1 and not _quarantined:
            if old_status in ("IN_TRADE",):
                new_status = "TARGET_HIT"
                if old_status != "TARGET_HIT":
                    alert_fired = "TARGET_1_REACHED"
                    msg = f"[{ticker}] Price ${live_price:.2f} reached Target 1 (${target_1:.2f}). Consider trimming."
                    log_trigger_alert(ticker, alert_fired, msg, live_price)
            else:
                from src.tracking.execution_validator import evaluate_setup_lifecycle
                eval_res = evaluate_setup_lifecycle(
                    ticker=ticker,
                    setup_date=str(t.get("date") or ""),
                    side=side,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    stop_loss=inv_price,
                    target_1=target_1,
                    target_2=target_2,
                    live_price=live_price,
                    current_status=old_status,
                )
                if eval_res["was_filled"]:
                    new_status = "TARGET_HIT"
                    inferred_fill = inferred_fill or float(eval_res.get("fill_price") or 0.0) or None
                    if old_status != "TARGET_HIT":
                        alert_fired = "TARGET_1_REACHED"
                        msg = f"[{ticker}] Price ${live_price:.2f} reached Target 1 (${target_1:.2f}) after filling entry (${eval_res['fill_price']:.2f}). Consider trimming."
                        log_trigger_alert(ticker, alert_fired, msg, live_price)
                else:
                    # B2: a target reached WITHOUT a fill is never terminal. Re-score at
                    # market (the MISSED_RUNAWAY replacement) and, when the name ran,
                    # re-queue local triage on the live bar so levels refresh.
                    _rr = _apply_running_rescore(
                        ticker, live_price, t, side, now_et, cross_kinds, today_str, reached_target=True
                    )
                    new_status = _rr["new_status"]
                    alert_fired = _rr["alert_fired"]

        # D. Entry Zone Stalking Trigger Check (With Real-Time On-Arrival Local Evaluation)
        elif hit_in_zone and not _quarantined:
            new_status = "IN_ZONE"
            # Trigger On-Arrival Real-Time Local Evaluation & Tactical Triage only on status transition
            if old_status != "IN_ZONE":
                try:
                    from src.logic.zone_arrival_evaluator import evaluate_target_on_zone_arrival
                    eval_res = evaluate_target_on_zone_arrival(ticker, live_price, t)
                    if eval_res.get("is_actionable_now"):
                        # Dedupe: one push per (ticker, setup onset)
                        onset_d = str(t.get("date") or datetime.now().strftime("%Y-%m-%d"))[:10]
                        already_pushed = False
                        try:
                            from src.tracking.watch_manager import _get_connection, _db_lock
                            with _db_lock:
                                with _get_connection() as conn:
                                    cur = conn.cursor()
                                    r_cnt = cur.execute(
                                        "SELECT COUNT(*) FROM watch_alerts WHERE ticker = ? AND date = ? AND trigger_type IN ('ENTRY_ACTIONABLE_BUY', 'ENTRY_ACTIONABLE_SHORT')",
                                        (ticker, onset_d)
                                    ).fetchone()
                                    if r_cnt and r_cnt[0] > 0:
                                        already_pushed = True
                        except Exception:
                            pass

                        if not already_pushed:
                            alert_fired = "ENTRY_ACTIONABLE_BUY" if side == "LONG" else "ENTRY_ACTIONABLE_SHORT"
                            
                            from src.logic.order_ticket import act_on_touch

                            act = (
                                act_on_touch(ticker, live_price, datetime.now().strftime("%Y-%m-%d"), "touch", wd=t)
                                if side == "LONG"
                                else {"text": f"{ticker} short zone reached at {live_price:.2f}; levels only, no measured short edge"}
                            )
                            lane_val = t.get("setup_lane") or t.get("lane") or "RR_SETUP"
                            lane_lbl = "MEASURED" if lane_val in ("CODE20", "RR_SETUP", "RSI2") else "UNMEASURED"
                            msg = f"{act['text']} | lane {lane_val} [{lane_lbl}]"

                            log_trigger_alert(ticker, alert_fired, msg, live_price)
                    elif side == "LONG" and _has_scenarios(t):
                        _scenario_arrival(ticker, t, live_price, "zone")
                    else:
                        # Non-passing arrivals write a log row, no push, no ENTRY_TRIGGERED to the user
                        logger.info(
                            f"[{ticker}] Price ${live_price:.2f} in zone [${entry_low:.2f}–${entry_high:.2f}] "
                            f"failed actionable gate ({'; '.join(eval_res.get('reasons', []))}). No push emitted."
                        )
                except Exception as e_eval:
                    logger.warning(f"[{ticker}] On-arrival zone evaluation error: {e_eval}")
        else:
            # B1: running above the plan — above the zone top and below T1. Re-score
            # at market; this is where a strong stock that ran used to fall through
            # to a bare STALKING with no alert at all. A name already IN_TRADE is
            # excluded: the trade owns it, and "ran, no room" would demote a live
            # position to STALKING.
            _above_zone = (
                (entry_high and entry_high > 0 and live_price > float(entry_high))
                or ((not entry_high or entry_high <= 0) and entry_low and entry_low > 0 and live_price > float(entry_low))
            )
            _below_t1 = (
                ((side == "LONG") and ((not target_1) or live_price < float(target_1)))
                or ((side == "SHORT") and ((not target_1) or live_price > float(target_1)))
            )
            if _above_zone and _below_t1 and old_status != "IN_TRADE" and not _quarantined:
                _rr = _apply_running_rescore(
                    ticker, live_price, t, side, now_et, cross_kinds, today_str,
                    reached_target=bool(hit_t1 or hit_t2),
                )
                new_status = _rr["new_status"]
                alert_fired = _rr["alert_fired"]
            elif old_status in ("IN_TRADE", "IN_ZONE"):
                # Maintain active trade holding above stop loss
                new_status = "IN_TRADE"
            elif old_status == "INVALIDATED" and is_stop_breached:
                new_status = "INVALIDATED"
            elif old_status in ("INVALIDATED", "STOP_BREACHED") and not is_stop_breached:
                new_status = "STALKING"
                alert_fired = "SUPPORT_RECLAIMED"
                msg = (
                    f"[{ticker}] Resistance Rejected! Price ${live_price:.2f} fell back below invalidation level (${inv_price:.2f}). Short thesis restored."
                    if side == "SHORT"
                    else f"[{ticker}] Bullish Reclaim! Price ${live_price:.2f} dipped and recovered above support level (${inv_price:.2f}). Thesis restored."
                )
                log_trigger_alert(ticker, alert_fired, msg, live_price)
            else:
                setup_date_str = str(t.get("date") or "")
                is_expired = False
                if setup_date_str:
                    try:
                        s_dt = datetime.strptime(setup_date_str[:10], "%Y-%m-%d").date()
                        t_dt = get_eastern_now().date()
                        days_diff = (t_dt - s_dt).days
                        if days_diff > 0:
                            bus_days = sum(1 for d in range(days_diff) if (s_dt + timedelta(days=d)).weekday() < 5)
                            if bus_days >= 21:
                                is_expired = True
                    except Exception:
                        pass
                new_status = old_status if _quarantined else ("EXPIRED" if is_expired else "STALKING")

        # Never let IN_ZONE downgrade a newly filled stateful tranche back from IN_TRADE
        if tranche_target_done:
            new_status = "TARGET_HIT"
        elif tranche_in_trade and new_status == "IN_ZONE":
            new_status = "IN_TRADE"

        # Determine if target should remain actionable or be reset
        target_actionable = None
        eval_verdict = None
        if new_status in ("TARGET_HIT", "COMPLETED"):
            target_actionable = 0
            eval_verdict = "TARGET_HIT"
        elif new_status in ("INVALIDATED", "STOP_BREACHED", "STOPPED", "EXPIRED", "REJECTED_BY_GATE"):
            target_actionable = 0
            eval_verdict = "STAND_ASIDE"
        elif new_status in ("LONG_TERM_WATCH", "SKIPPED_NO_PLAN"):
            target_actionable = 0
            eval_verdict = new_status
        elif new_status != "IN_ZONE":
            target_actionable = 0
            eval_verdict = "STALKING"
        elif alert_fired in ("ENTRY_ACTIONABLE_BUY", "ENTRY_ACTIONABLE_SHORT"):
            target_actionable = 1

        if alert_fired in ("RUNNING_ACTIONABLE",):
            # B2: a market re-entry that passed the gate. UNMEASURED lane (B4), so the
            # verdict is recorded but the lane label in the alert says UNMEASURED.
            target_actionable = 1
            eval_verdict = "TAKE"

        if new_status == "IN_TRADE" and not inferred_fill:
            if old_status == "IN_ZONE" and entry_low and entry_high and float(entry_low) > 0 and float(entry_high) > 0:
                inferred_fill = min(float(live_price), float(entry_high)) if side == "LONG" else max(float(live_price), float(entry_low))
            elif live_price and float(live_price) > 0:
                inferred_fill = float(live_price)

        # Update SQLite DB
        update_target_live_state(
            ticker,
            live_price=live_price,
            status=new_status,
            distance_to_entry_pct=distance_pct,
            alert_type=alert_fired,
            is_actionable_now=target_actionable,
            evaluation_verdict=eval_verdict,
            fill_price=inferred_fill,
        )

        t_copy = dict(t)
        t_copy["last_price"] = live_price
        t_copy["status"] = new_status
        t_copy["distance_to_entry_pct"] = distance_pct
        if alert_fired:
            t_copy["last_alert_type"] = alert_fired
        t_copy["rvol"] = rvol
        t_copy["crosses"] = cross_kinds
        # The printed verdict is the level engine's, not the judge's word.
        engine_v = _engine_verdict(
            ticker, live_price, t, side, new_status, alert_fired, cross_kinds,
            armed_levels=len([lv for lv in state.levels if lv.armed]),
        )
        t_copy["verdict_line"] = _verdict_line(engine_v)
        t_copy["engine_verdict"] = engine_v
        updated_targets.append(t_copy)

        status_icon = (
            "🎯" if new_status == "IN_ZONE"
            else "📈" if new_status == "IN_TRADE"
            else "⏳" if new_status == "STALKING"
            else "🏁" if new_status == "TARGET_HIT"
            else "🛑"
        )
        dist_str = f"{distance_pct:+.2f}%" if distance_pct is not None else "N/A"
        logger.info(
            f"[{ticker}] ({side}) Spot: ${live_price:.2f} | Dist: {dist_str} | "
            f"Status: {status_icon} {new_status} | Verdict: {t_copy['verdict_line']}"
        )

    if skipped_no_quote:
        _now_q = get_eastern_now()
        _sample_q = ", ".join(skipped_no_quote[:10]) + ("..." if len(skipped_no_quote) > 10 else "")
        _msg_q = f"No fresh triggerable quote for {len(skipped_no_quote)} ticker(s) ({_sample_q}); skipping level evaluation."
        if _now_q.weekday() < 5 and 9 <= _now_q.hour < 17:
            logger.warning(_msg_q)
        else:
            logger.debug(_msg_q)

    # A5: armed-but-unstored names (dossiers from the last 21 sessions). They alert
    # through the level engine like any stored row; their status is not persisted
    # because no watch_targets row exists for them yet.
    for c in coverage:
        ticker = c["ticker"]
        live_price = prices.get(ticker)
        if not live_price:
            live_price = _trigger_price(ticker)
        if not live_price or live_price <= 0:
            continue
        try:
            _process_coverage_row(c, live_price, get_eastern_now(), volumes)
        except Exception as e_cov:
            logger.debug(f"[{ticker}] coverage evaluation failed: {e_cov}")

    # A6: zone ledger. Every zone from recent dossiers stays watched after a newer plan replaces it.
    try:
        from src.tracking import zone_ledger

        def _fetch_zone_prices(syms: List[str]) -> Dict[str, float]:
            qb = quote_router.get_watchlist_quotes_batch(syms)
            return {k: qd.last_price for k, qd in qb.items() if qd and qd.last_price > 0 and quote_router.quote_triggerable(qd)}

        def _emit_zone(tk: str, typ: str, msg: str, px: float, plan_date: Optional[str] = None) -> bool:
            if typ in ("ZONE_TOUCH", "ZONE_APPROACH"):
                from src.logic.order_ticket import act_on_touch

                act = act_on_touch(tk, px, get_eastern_now().strftime("%Y-%m-%d"), "touch" if typ == "ZONE_TOUCH" else "approach", plan_date=plan_date)
                if act["action"] == "NO TRADE" and typ == "ZONE_APPROACH":
                    return False
                msg = msg + (" | " if act["action"] == "NO TRADE" else " -> ") + act["text"]
            return _emit_level_alert(tk, typ, msg, px)

        zone_ledger.run_cycle(prices, get_eastern_now().strftime("%Y-%m-%d"), _emit_zone, _fetch_zone_prices)
    except Exception as e_zone:
        logger.debug(f"zone ledger failed: {e_zone}")

    # A7: log live option quotes for every suggested option structure (suggestion-time mid, then daily marks).
    try:
        from src.tracking import option_quote_log

        option_quote_log.run_cycle()
    except Exception as e_oq:
        logger.debug(f"option quote log failed: {e_oq}")

    # A8: option + lifecycle vehicle evaluator — deduplicated opportunity alerts
    # for structures that price actionable across the 4-provider router, and
    # DTE/stop/target lifecycle events. Layered tranches fire as LAYER_<n> crosses.
    now_et8 = get_eastern_now()
    for t in targets:
        try:
            lp = prices.get(t.get("ticker")) or 0.0
            if lp and lp > 0:
                _evaluate_vehicle_opportunities(t, lp, now_et8)
        except Exception as e_veh:
            logger.debug(f"[{t.get('ticker')}] vehicle opportunity eval failed: {e_veh}")

    # A9: active short-call / covered-call lifecycle monitor (+75% BTC harvest & pre-ITM roll defense).
    try:
        _evaluate_open_short_calls(prices, now_et8, ticker_filter=tf_u)
    except Exception as e_sc:
        logger.debug(f"open short-call lifecycle monitor failed: {e_sc}")

    # 4. Mirror to Google Sheets WATCH-TRIGGERS tab
    if sync_sheets and updated_targets:
        all_targets = get_all_watch_targets()
        try:
            tracker = SheetsTracker()
            tracker.sync_watch_targets_to_sheet(all_targets)
        except Exception as e:
            logger.warning(f"Google Sheets sync failed: {e}")

    return updated_targets


def run_watch_loop(poll_interval: int = 60, sync_sheets: bool = True):
    """Continuous background polling loop."""
    logger.info(f"Starting Watchlist Alert Daemon (Polling interval: {poll_interval}s)...")
    try:
        while True:
            try:
                evaluate_watch_cycle(sync_sheets=sync_sheets)
            except Exception as e:
                logger.error(f"Error in watch cycle: {e}", exc_info=True)
            try:
                from src.logic.order_ticket import maybe_run_preopen

                maybe_run_preopen()
            except Exception as e_pre:
                logger.error(f"pre-open check failed: {e_pre}", exc_info=True)
            # Carry the thesis paper positions forward on live quotes and resolve any
            # thesis that has now played out (target hit / stop hit / expiry).
            try:
                from src.tracking.thesis_evaluator import refresh_thesis_paper_trades
                res = refresh_thesis_paper_trades()
                if res.get("resolved"):
                    logger.info(
                        f"[PAPER] {res['resolved']} thesis paper position(s) resolved "
                        f"({res.get('refreshed', 0)} refreshed)."
                    )
            except Exception as e_paper:
                logger.debug(f"[PAPER] refresh failed: {e_paper}")
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        logger.info("Watchlist Alert Daemon stopped by user.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Watchlist Trigger & Price Alert Engine")
    parser.add_argument("--sync", action="store_true", help="Sync/index research reports into Watchlist DB")
    parser.add_argument(
        "--sync-tastytrade",
        action="store_true",
        default=False,
        help="Explicitly enable Tastytrade cloud quote alert generation (default: False)",
    )
    parser.add_argument("--date", type=str, default=datetime.now().strftime("%Y-%m-%d"), help="Target date (YYYY-MM-DD)")
    parser.add_argument("--ticker", type=str, default=None, help="Target specific ticker")
    parser.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuous monitoring loop")
    parser.add_argument("--interval", type=int, default=60, help="Polling interval in seconds (default: 60)")
    parser.add_argument("--no-sheets", action="store_true", help="Disable Google Sheets sync")
    parser.add_argument(
        "--repair-breakouts",
        action="store_true",
        help="One-time sweep: rebuild and re-arm stored plans whose breakout trigger was dropped (GOOGL case), then exit",
    )
    parser.add_argument(
        "--repair-dry-run",
        action="store_true",
        help="With --repair-breakouts: report what would change without writing",
    )
    parser.add_argument(
        "--reconcile-rows",
        action="store_true",
        help="With --repair-breakouts: enforce each active row's trigger on the stored plan of record (the GOOGL 355-vs-356.83 case)",
    )
    parser.add_argument("--force", action="store_true", help="Force overwrite/re-extract existing watch levels")

    args = parser.parse_args()

    # One-time sweep: plans already stored with a dropped breakout are rebuilt and
    # re-armed here so they arm without re-running research.
    if args.repair_breakouts:
        from src.tracking.plan_repair import sweep_stored_plans

        report = sweep_stored_plans(write=not args.repair_dry_run, reconcile_rows=args.reconcile_rows)
        logger.info(f"[repair-breakouts] {report['summary']}")
        for entry in report.get("repaired", []):
            logger.info(
                f"[repair-breakouts] {entry.get('ticker')}: trigger "
                f"${entry.get('breakout_level')} armed, T1 {entry.get('target_1')} / "
                f"T2 {entry.get('target_2')} ({entry.get('targets_rebuilt_basis')})"
            )
        for entry in report.get("skipped", []):
            logger.info(
                f"[repair-breakouts] skipped {entry.get('ticker')}: {entry.get('reason')}"
            )
        raise SystemExit(0)

    # Index reports
    if args.sync or not get_all_watch_targets():
        should_sync_tt = args.sync_tastytrade or (
            os.getenv("ENABLE_TASTYTRADE_ALERTS", "0").lower() in ("1", "true", "yes")
        )
        indexed = sync_reports_to_watchlist(args.date, args.ticker, sync_tastytrade=should_sync_tt, force=args.force)
        logger.info(f"Indexed {indexed} report(s) into Watchlist DB (Tastytrade alerts: {'ENABLED' if should_sync_tt else 'DISABLED'}).")

    if args.loop:
        run_watch_loop(poll_interval=args.interval, sync_sheets=not args.no_sheets)
    else:
        results = evaluate_watch_cycle(sync_sheets=not args.no_sheets, ticker_filter=args.ticker)
        print("\n" + "=" * 60)
        print(f"WATCHLIST EVALUATION COMPLETE ({len(results)} targets evaluated)")
        print("=" * 60)
        for r in results:
            dist = f"{r.get('distance_to_entry_pct'):+.2f}%" if r.get('distance_to_entry_pct') is not None else "-"
            # Verdict from the level engine and the gate: status, R:R at market, lane
            # label, armed levels — the judge's conviction never prints here.
            print(
                f"[{r.get('ticker')}] Spot: ${r.get('last_price', 0):.2f} | "
                f"Verdict: {r.get('verdict_line') or r.get('status') or 'N/A'} | "
                f"Status: {r.get('status')} | "
                f"Dist to Entry: {dist} | "
                f"Zone: ${r.get('entry_zone_low', 0):.2f}-${r.get('entry_zone_high', 0):.2f} | "
                f"Stop: ${r.get('tactical_stop', 0):.2f}"
            )
