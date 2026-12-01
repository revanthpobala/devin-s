"""
Watchlist targets, price polling, trigger alerts, and Tastytrade cloud quote alert endpoints.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from src import config
from src.tracking.watch_manager import placeholder_rows_sql
from src.ui.state import append_log, get_db

import time

logger = logging.getLogger("ui_server")
router = APIRouter(tags=["watchlist"])

_WATCH_TARGETS_CACHE: Dict[str, Any] = {}
_WATCH_TARGETS_CACHE_TTL = 10.0  # 10 seconds
_RESEARCH_TS_CACHE: Dict[tuple, tuple] = {}
_RESEARCH_TS_CACHE_TTL = 120.0  # 2 minutes
_DECISION_CACHE: Dict[tuple, Dict[str, Any]] = {}


def _report_decision(rep_root: Path, d_str: str, sym: str) -> Dict[str, Any]:
    """Read reports/<date>/<SYM>_report.json decision {code,label,why}, cached by mtime+size."""
    p = rep_root / str(d_str or "")[:10] / f"{sym}_report.json"
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    hit = _DECISION_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        dec = obj.get("decision") or {}
        out = {
            "label": dec.get("label"),
            "code": dec.get("code"),
            "why": dec.get("why") or [],
        }
    except Exception:
        out = {}
    _DECISION_CACHE[key] = out
    if len(_DECISION_CACHE) > 600:
        _DECISION_CACHE.clear()
    return out


def _resolve_research_timestamp(rep_root: Path, raw_root: Path, d_str: str, sym: str) -> Optional[str]:
    """Resolve and briefly cache dossier mtime so /api/watch-targets avoids repeated disk stats."""
    key = (d_str, sym)
    now_ts = time.time()
    cached = _RESEARCH_TS_CACHE.get(key)
    if cached and (now_ts - cached[0] < _RESEARCH_TS_CACHE_TTL):
        return cached[1]

    target_mtime = None
    rep_dir = rep_root / d_str
    for cand_name in [f"{sym}_arbitration.md", f"{sym}_summary.md", f"{sym}_independent.md"]:
        cand = rep_dir / cand_name
        if cand.exists():
            target_mtime = datetime.fromtimestamp(cand.stat().st_mtime).isoformat()
            break

    if not target_mtime and raw_root.exists():
        raw_dir = raw_root / d_str / sym
        for cand_name in [f"{sym}_arbitration.md", f"{sym}_independent_thesis.md", f"{sym}_gemini_thesis.md"]:
            cand = raw_dir / cand_name
            if cand.exists():
                target_mtime = datetime.fromtimestamp(cand.stat().st_mtime).isoformat()
                break

    _RESEARCH_TS_CACHE[key] = (now_ts, target_mtime)
    return target_mtime


class CreateAlertRequest(BaseModel):
    symbol: str
    threshold: float
    operator: str = "<"
    expires_at: Optional[str] = None


class ModifyAlertRequest(BaseModel):
    alert_id: str
    symbol: str
    threshold: float
    operator: str = "<"
    expires_at: Optional[str] = None


class SyncTickerAlertsRequest(BaseModel):
    ticker: str
    date: Optional[str] = None


class CreateWatchTargetRequest(BaseModel):
    ticker: str
    entry_zone_low: Optional[float] = None
    entry_zone_high: Optional[float] = None
    breakout_level: Optional[float] = None
    breakout_stop: Optional[float] = None
    tactical_stop: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    side: str = "LONG"
    verdict: str = "PASS"
    conviction: int = 5
    notes: Optional[str] = None
    create_cloud_alert: bool = True


def _build_wire_cache(res: Dict[str, Any]) -> tuple:
    """Pre-serialize and pre-compress watch-targets payload for fast ETag/gzip responses."""
    raw_bytes = json.dumps(res, separators=(",", ":"), default=str).encode("utf-8")
    etag = f'"{hashlib.sha1(raw_bytes).hexdigest()}"'
    gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) >= 1000 else None
    return (etag, raw_bytes, gz_bytes)


@router.get("/api/watch-targets")
def get_watch_targets_endpoint(request: Request, refresh: bool = False):
    """HTTP wrapper serving cached JSON/gzip bytes with ETag 304 support."""
    res = get_watch_targets(refresh=refresh)
    if res.get("error"):
        return res
    wire = _WATCH_TARGETS_CACHE.get("all_targets_wire")
    if not wire:
        wire = _build_wire_cache(res)
        _WATCH_TARGETS_CACHE["all_targets_wire"] = wire

    etag, raw_bytes, gz_bytes = wire
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and etag in [t.strip() for t in if_none_match.split(",")]:
        return Response(status_code=304, headers={"ETag": etag})

    accept_enc = request.headers.get("accept-encoding", "").lower()
    if gz_bytes is not None and "gzip" in accept_enc:
        return Response(
            content=gz_bytes,
            media_type="application/json",
            headers={"ETag": etag, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
        )
    return Response(content=raw_bytes, media_type="application/json", headers={"ETag": etag})


def get_watch_targets(refresh: bool = False):
    """Fetch active stalking targets and enrich with tactical trade ideas and real-time Schwab quotes."""
    now_ts = time.time()
    if not refresh:
        cached = _WATCH_TARGETS_CACHE.get("all_targets")
        if cached and (now_ts - cached[0] < _WATCH_TARGETS_CACHE_TTL):
            return cached[1]

    try:
        from src.logic.trade_ideas_generator import generate_trade_ideas_for_target

        rep_root = config.BASE_DIR / "reports"
        raw_root = config.BASE_DIR / "data" / "raw"

        from src.tracking.db_locks import get_readonly_connection
        from src.ui.state import db_path

        conn = get_readonly_connection(db_path(), timeout=2.0)
        primary_audit_map: Dict[tuple, Dict[str, Any]] = {}
        try:
            c = conn.cursor()
            rows = c.execute(
                "SELECT rowid as id, * FROM watch_targets "
                "WHERE (is_active IS NULL OR is_active = 1) "
                f"AND NOT ({placeholder_rows_sql(active_only=False)})"
            ).fetchall()
            raw_items = [dict(r) for r in rows]
            try:
                aud_rows = c.execute(
                    "SELECT ticker, date, trade_type, trade_structure, trade_label, entry_price, "
                    "status, r_multiple, dollar_pnl, roc_pct, outcome_notes "
                    "FROM suggested_trades_audit "
                    "WHERE COALESCE(status, '') != 'INVALID_GEOMETRY' AND COALESCE(trade_type, '') != 'NONE' "
                    "AND COALESCE(vehicle_tier, '') != 'shadow_short' "
                    "ORDER BY CASE WHEN trade_type = 'INCOME' THEN 1 ELSE 0 END ASC, "
                    "CASE WHEN status IN ('IN_TRADE','TARGET_HIT','COMPLETED','RECOVERY_EXIT','TIME_EXIT','STOP_BREACHED','STOPPED','GAP_STOP') THEN 0 ELSE 1 END ASC, "
                    "COALESCE(is_primary, 0) DESC, id ASC"
                ).fetchall()
                for ar in aud_rows:
                    ad = dict(ar)
                    ak = ((ad.get("ticker") or "").upper(), str(ad.get("date") or "")[:10])
                    if ak[0] and ak not in primary_audit_map:
                        primary_audit_map[ak] = ad
            except Exception:
                primary_audit_map = {}
        finally:
            conn.close()

        schwab_held: Dict[str, Dict[str, Any]] = {}
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map
            schwab_held = get_held_equity_map()
        except Exception:
            schwab_held = {}

        agent_by_id: Dict[int, Dict[str, Any]] = {}
        agent_by_sym: Dict[str, Dict[str, Any]] = {}
        try:
            from src.tracking import agent_trader
            agent_by_id = agent_trader.by_plan()
            agent_by_sym = agent_trader.by_ticker()
        except Exception:
            pass

        if True:
            targets = []

            for r in raw_items:
                item = dict(r)
                if item.get("raw_json"):
                    try:
                        item["parsed_json"] = json.loads(item["raw_json"])
                    except Exception:
                        item["parsed_json"] = {}

                # Lift strategy lane, action codes, ext_z, rev_zone, and thesis if missing on item
                pj = item.get("parsed_json") or {}
                if not item.get("setup_lane") and pj.get("setup_lane"):
                    item["setup_lane"] = pj.get("setup_lane")
                if item.get("action_long") is None and pj.get("action_long") is not None:
                    item["action_long"] = pj.get("action_long")
                if item.get("ext_z") is None and pj.get("ext_z") is not None:
                    item["ext_z"] = pj.get("ext_z")
                if item.get("rev_zone_long") is None and pj.get("rev_zone_long") is not None:
                    item["rev_zone_long"] = pj.get("rev_zone_long")
                if not item.get("thesis") and pj.get("thesis"):
                    item["thesis"] = pj.get("thesis")
                if pj.get("horizon_1m_conflict"):
                    item["horizon_1m_conflict"] = True
                if not item.get("verdict") and pj.get("judge_verdict"):
                    item["verdict"] = pj.get("judge_verdict")
                if not item.get("entry_max") and pj.get("shares_plan", {}).get("entry_max"):
                    item["entry_max"] = pj["shares_plan"]["entry_max"]

                sym = item.get("ticker", "").upper()

                # The armed level set for this row (plan/no-lost-movers): the level engine's
                # view of the stored plan — zone low/top, BREAKOUT (restored from a recorded
                # demotion, never zeroed), HIGH_20D, T1, T2, STOP, INVALIDATION.
                try:
                    from src.tracking.level_engine import build_armed_levels

                    plan_view = {
                        "entry_type": item.get("entry_type"),
                        "entry_zone_low": item.get("entry_zone_low"),
                        "entry_zone_high": item.get("entry_zone_high"),
                        "breakout_level": item.get("breakout_level"),
                        "breakout_stop": item.get("breakout_stop"),
                        "tactical_stop": item.get("tactical_stop"),
                        "target_1": item.get("target_1"),
                        "target_2": item.get("target_2"),
                        "invalidation_price": item.get("invalidation_price"),
                        "breakout_demoted_reason": (item.get("parsed_json") or {}).get("shares_plan", {}).get("breakout_demoted_reason"),
                        "targets_rebuilt": bool((item.get("parsed_json") or {}).get("shares_plan", {}).get("targets_rebuilt")),
                    }
                    high_20d = item.get("high_20d")
                    armed = build_armed_levels(plan_view, side=str(item.get("side") or "LONG"), high_20d=high_20d)
                    item["armed_levels"] = [
                        {"kind": lv.kind, "price": round(lv.price, 4), "direction": lv.direction}
                        for lv in armed
                    ]
                    item["armed_kinds"] = [lv.kind for lv in armed]
                except Exception as e:
                    logger.debug(f"[watch-targets] armed levels unavailable for {sym}: {e}")
                    item["armed_levels"] = []
                    item["armed_kinds"] = []

                d_str = item.get("date", "")
                dec = _report_decision(rep_root, d_str, sym)
                if dec:
                    item["decision_label"] = dec.get("label")
                    item["decision_code"] = dec.get("code")
                    item["decision_why"] = dec.get("why")
                target_mtime = _resolve_research_timestamp(rep_root, raw_root, d_str, sym)
                item["research_timestamp"] = target_mtime or item.get("updated_at") or d_str
                broker_pos = schwab_held.get(sym) or (schwab_held.get("GOOGL") if sym == "GOOG" else None)
                is_broker_held = bool(broker_pos)
                is_manual_taken = bool(item.get("user_taken") or item.get("taken"))
                item["broker_held"] = is_broker_held
                item["broker_qty"] = broker_pos["quantity"] if broker_pos else None
                item["broker_avg_price"] = broker_pos["avg_price"] if broker_pos else None
                item["is_taken"] = is_manual_taken or is_broker_held
                item["is_open_position"] = item["is_taken"]
                if is_broker_held and not is_manual_taken and broker_pos.get("avg_price"):
                    item["fill_price"] = broker_pos["avg_price"]
                if is_broker_held and not is_manual_taken:
                    item["quantity"] = broker_pos["quantity"]
                item["agent"] = agent_by_id.get(item.get("id")) or agent_by_sym.get(sym)
                cc_lots_fallback = int(float((broker_pos or {}).get("quantity") or 0) // 100)
                item["_pos_for_ideas"] = (
                    {
                        "has_position": True,
                        "quantity": broker_pos["quantity"],
                        "average_price": broker_pos["avg_price"],
                        "cc_lot_avg_price": broker_pos.get("cc_lot_avg_price") or broker_pos["avg_price"],
                        "portfolio_weight_pct": broker_pos.get("portfolio_weight_pct", 0.0),
                        "deliverable_cc_lots": broker_pos.get("deliverable_cc_lots", cc_lots_fallback),
                        "available_cc_lots": broker_pos.get("available_cc_lots", cc_lots_fallback),
                        "pmcc_lots": broker_pos.get("pmcc_lots", 0),
                        "pmcc_legs": broker_pos.get("pmcc_legs", []),
                        "options": broker_pos.get("options", []),
                        "accounts": broker_pos.get("accounts", []),
                        "side": "LONG",
                    }
                    if broker_pos else None
                )
                targets.append(item)

            # Only fetch live quotes for symbols that have actual research/setups (prevents blocking 983 HTTP batch queries)
            try:
                from src.clients.schwab_client import _QUOTE_CACHE
                for item in targets:
                    sym = item.get("ticker", "").upper()
                    cached_q = _QUOTE_CACHE.get(sym)
                    if cached_q and len(cached_q) > 1 and cached_q[1]:
                        q = cached_q[1]
                        if q.get("last_price"):
                            item["last_price"] = float(q["last_price"])
                            item["net_change"] = q.get("net_change", 0.0)
                            item["net_percent_change"] = q.get("net_percent_change", 0.0)
                            item["quote_source"] = "SCHWAB"
            except Exception as q_err:
                logger.debug(f"Error enriching watch targets with cached quotes: {q_err}")

            # Calculate Suggested Trade R-Multiples and performance summary
            won_r = []
            lost_r = []
            active_r = []
            actionable_count = 0

            PAPER_STATUSES = {"IN_TRADE", "TARGET_HIT", "COMPLETED", "RECOVERY_EXIT", "TIME_EXIT", "STOP_BREACHED", "STOPPED", "GAP_STOP"}
            PAPER_TERMINAL = {"TARGET_HIT", "COMPLETED", "RECOVERY_EXIT", "TIME_EXIT", "STOP_BREACHED", "STOPPED", "GAP_STOP"}

            for item in targets:
                sym = (item.get("ticker") or "").upper()
                d_key = str(item.get("date") or "")[:10]
                entry_low = item.get("entry_zone_low")
                entry_high = item.get("entry_zone_high")
                breakout_lvl = item.get("breakout_level")
                side = str(item.get("side") or "LONG").upper()
                tactical_stop = item.get("tactical_stop") or item.get("invalidation_price")
                target_1 = item.get("target_1")
                target_2 = item.get("target_2")
                live_px = item.get("last_price")
                status = (item.get("status") or "STALKING").upper()
                dist_pct = item.get("distance_to_entry_pct")
                if entry_low is not None and entry_high is not None and entry_low > 0 and entry_high > 0 and live_px and live_px > 0:
                    if side == "LONG":
                        dist_pct = round(((live_px - entry_high) / entry_high) * 100.0, 2) if live_px > entry_high else (
                            round(((live_px - entry_low) / entry_low) * 100.0, 2) if live_px < entry_low else 0.0
                        )
                    else:
                        dist_pct = round(((entry_low - live_px) / entry_low) * 100.0, 2) if live_px < entry_low else (
                            round(((live_px - entry_high) / entry_high) * 100.0, 2) if live_px > entry_high else 0.0
                        )
                    item["distance_to_entry_pct"] = dist_pct
                opt_act = bool(item.get("options_actionable"))

                raw = item.get("parsed_json") or {}
                sp = raw.get("shares_plan") or {}
                verdict_u = str(item.get("verdict") or raw.get("verdict") or "").upper().strip()
                kind_u = str(item.get("kind") or raw.get("kind") or "").upper().strip()
                entry_type_u = str(sp.get("entry_type") or item.get("entry_type") or "LIMIT").upper().strip()
                has_swing_entry = entry_type_u != "NO_ENTRY" and bool((float(entry_low or 0) > 0) or (float(entry_high or 0) > 0) or (float(breakout_lvl or 0) > 0))
                is_manage_only = (kind_u == "MANAGE" or verdict_u in ("HOLD", "TRIM")) and not has_swing_entry
                is_shadow = any(w in verdict_u for w in ("SKIP", "CUT", "REJECT", "STAND_ASIDE", "AVOID", "NO_TRADE", "EVENT RISK"))
                item["is_manage_holding"] = is_manage_only

                aud = primary_audit_map.get((sym, d_key)) if (not is_shadow and not is_manage_only) else None
                aud_st = str(aud.get("status") or "").upper() if aud else ""
                if aud_st in PAPER_TERMINAL:
                    status = "TARGET_HIT" if aud_st in ("TARGET_HIT", "COMPLETED", "RECOVERY_EXIT") else (
                        "STOP_BREACHED" if aud_st in ("STOP_BREACHED", "STOPPED", "GAP_STOP") else status
                    )
                    item["status"] = status
                elif aud_st == "IN_TRADE" and status in ("LONG_TERM_WATCH", "STALKING", "INVALIDATED"):
                    status = "IN_TRADE"
                    item["status"] = status
                if aud and aud.get("entry_price") and float(aud["entry_price"]) > 0 and aud_st in PAPER_STATUSES:
                    item["paper_fill"] = round(float(aud["entry_price"]), 2)
                    if not item.get("fill_price"):
                        item["fill_price"] = item["paper_fill"]

                is_paper_trade = (not is_shadow and not is_manage_only) and (
                    (aud_st in PAPER_STATUSES) or (status == "IN_TRADE" and has_swing_entry)
                )
                paper_status = aud_st if aud_st in PAPER_STATUSES else ("IN_TRADE" if is_paper_trade else None)

                op = raw.get("options_plan") or {}
                if isinstance(sp.get("layers"), dict):
                    item["layers"] = sp["layers"]
                if not op or str(op.get("structure") or "NONE").upper() in ("", "NONE"):
                    try:
                        from src.logic.options_menu import promote_primary_option

                        op = promote_primary_option(raw.get("options_menu") or {}, side=side) or op
                    except Exception:
                        pass

                struct = op.get("structure") or item.get("options_structure") or "NONE"
                max_prof = float(op.get("max_profit") or 0.0)
                max_loss = float(op.get("max_loss") or 0.0)
                is_options = bool(struct and struct != "NONE" and (max_prof > 0 or max_loss > 0))

                trade_type = str(aud.get("trade_type") or ("OPTIONS" if is_options else "SHARES")) if aud else ("OPTIONS" if is_options else "SHARES")
                use_options_math = trade_type.upper() == "OPTIONS"
                trade_label = (aud.get("trade_label") if (aud and aud.get("trade_label")) else (
                    struct.replace("_", " ").title() if is_options else f"Shares ({sp.get('entry_type', 'Limit')})"
                ))

                # Live quote stop-breach override on equity paper trades so Watchlist never displays stale positive R below stop
                if not use_options_math and not is_manage_only and status == "IN_TRADE" and live_px and tactical_stop and live_px > 0 and tactical_stop > 0:
                    if (side == "LONG" and live_px <= tactical_stop) or (side == "SHORT" and live_px >= tactical_stop):
                        status = "STOP_BREACHED"
                        paper_status = "STOP_BREACHED"
                        item["status"] = status

                item["is_paper_trade"] = is_paper_trade
                item["is_paper_open"] = bool(paper_status == "IN_TRADE")
                item["paper_status"] = paper_status

                entry_mid = None
                if entry_low is not None and entry_high is not None and (entry_low > 0 or entry_high > 0):
                    entry_mid = round((entry_low + entry_high) / 2.0, 2)
                elif entry_low and entry_low > 0:
                    entry_mid = entry_low
                elif entry_high and entry_high > 0:
                    entry_mid = entry_high
                item["entry_midpoint"] = entry_mid

                # 1. Underlying Stock Price Delta %
                pnl_pct = None
                ref_px = entry_mid or item.get("fill_price")
                if ref_px and live_px and ref_px > 0:
                    if side == "SHORT":
                        pnl_pct = round(((ref_px - live_px) / ref_px) * 100.0, 2)
                    else:
                        pnl_pct = round(((live_px - ref_px) / ref_px) * 100.0, 2)
                item["pnl_pct"] = pnl_pct

                # 2. SUGGESTED TRADE R-MULTIPLE (prefer persistent evaluated audit row when available)
                eff_entry = item.get("paper_fill") or (item.get("fill_price") if not item.get("broker_held") else None) or entry_mid or item.get("fill_price")
                aud_r_fresh = bool(aud and aud.get("r_multiple") is not None and (
                    aud_st in PAPER_TERMINAL or aud_st == status
                ))
                trade_r = float(aud["r_multiple"]) if aud_r_fresh else None
                risk_amt = abs(eff_entry - tactical_stop) if (eff_entry and tactical_stop) else 0.0

                if status in ("TARGET_HIT", "COMPLETED"):
                    if trade_r is None and not use_options_math:
                        t_exit = target_1
                        if t_exit and eff_entry and risk_amt > 0:
                            gain = (t_exit - eff_entry) if side == "LONG" else (eff_entry - t_exit)
                            trade_r = round(gain / risk_amt, 2)
                    if trade_r is not None:
                        won_r.append(trade_r)

                elif status in ("INVALIDATED", "STOP_BREACHED", "STOPPED"):
                    was_filled = bool(item.get("paper_fill") or (item.get("fill_price") and not item.get("broker_held")) or item.get("was_filled") or item.get("user_taken") or is_paper_trade)
                    if not was_filled:
                        trade_r = None
                    else:
                        if trade_r is None:
                            trade_r = -1.0
                        lost_r.append(trade_r)

                elif status in ("IN_TRADE", "IN_ZONE") and live_px and live_px > 0:
                    if trade_r is None and not use_options_math and eff_entry and risk_amt > 0:
                        unrealized_gain = (live_px - eff_entry) if side == "LONG" else (eff_entry - live_px)
                        trade_r = round(unrealized_gain / risk_amt, 2)
                    if trade_r is not None and not is_manage_only:
                        active_r.append(trade_r)

                # Calculate real dollar P&L and targets (per 100 shares or options contract, plus broker_pnl_dollar on held shares)
                qty_mult = float(item.get("quantity") or 100.0)
                if item.get("broker_held") and item.get("broker_avg_price") and live_px and live_px > 0:
                    item["broker_pnl_dollar"] = round(((live_px - float(item["broker_avg_price"])) if side == "LONG" else (float(item["broker_avg_price"]) - live_px)) * float(item.get("broker_qty") or qty_mult), 2)
                else:
                    item["broker_pnl_dollar"] = None
                trade_dollar_pnl = float(aud["dollar_pnl"]) if (aud_r_fresh and aud.get("dollar_pnl") is not None and not is_manage_only) else 0.0
                target_1_dollar = max_prof if (use_options_math and max_prof > 0) else None
                risk_dollar = max_loss if (use_options_math and max_loss > 0) else None
                if is_manage_only and item.get("broker_pnl_dollar") is not None:
                    trade_dollar_pnl = item["broker_pnl_dollar"]
                elif not use_options_math:
                    if entry_mid and target_1 and entry_mid > 0:
                        target_1_dollar = round(abs(target_1 - entry_mid) * 100.0, 2)
                    if entry_mid and tactical_stop and entry_mid > 0:
                        risk_dollar = round(abs(entry_mid - tactical_stop) * 100.0, 2)
                    if trade_dollar_pnl == 0.0 and eff_entry and live_px and eff_entry > 0:
                        exit_or_live = tactical_stop if status in ("STOP_BREACHED", "STOPPED") and tactical_stop else (target_1 if status in ("TARGET_HIT", "COMPLETED") and target_1 else live_px)
                        trade_dollar_pnl = round(((exit_or_live - eff_entry) if side == "LONG" else (eff_entry - exit_or_live)) * 100.0, 2)
                else:
                    if trade_dollar_pnl == 0.0 and trade_r is not None and max_loss > 0:
                        trade_dollar_pnl = round(max(-max_loss, min(max_prof, trade_r * max_loss)), 2)

                item["trade_type"] = trade_type
                item["trade_label"] = trade_label
                item["r_multiple"] = trade_r
                item["trade_dollar_pnl"] = trade_dollar_pnl
                item["target_1_dollar"] = target_1_dollar
                item["risk_dollar"] = risk_dollar
                item["trade_roc_pct"] = pnl_pct or 0.0
                item["modeled_dollar_pnl"] = trade_dollar_pnl
                item["modeled_roc_pct"] = pnl_pct or 0.0
                item["is_modeled"] = False
                item["accounting_mode"] = "R_MULTIPLE"
                item["trade_max_profit"] = max_prof or target_1_dollar
                item["trade_max_loss"] = max_loss or risk_dollar

                # Risk to Reward ratio
                rr_ratio = None
                if is_options and max_loss > 0:
                    rr_ratio = round(max_prof / max_loss, 2)
                elif entry_mid and target_1 and tactical_stop and entry_mid > 0:
                    r_risk = abs(entry_mid - tactical_stop)
                    r_rew = abs(target_1 - entry_mid)
                    if r_risk > 0:
                        rr_ratio = round(r_rew / r_risk, 2)
                item["rr_ratio"] = rr_ratio

                # Actionable flag: IN_ZONE, IN_TRADE, or distance <= 1.0%
                dead = status in ("TARGET_HIT", "COMPLETED", "INVALIDATED", "STOP_BREACHED", "STOPPED", "MISSED_RUNAWAY", "EXPIRED", "REJECTED_BY_GATE", "UNRESEARCHED")
                is_actionable = not dead and ((status in ("IN_ZONE", "IN_TRADE")) or (dist_pct is not None and abs(dist_pct) <= 1.0) or opt_act)
                item["is_actionable"] = is_actionable
                if is_actionable:
                    actionable_count += 1
                pos_for_ideas = item.pop("_pos_for_ideas", None)
                if pos_for_ideas and live_px and live_px > 0:
                    pos_for_ideas["current_price"] = live_px
                item["trade_ideas"] = generate_trade_ideas_for_target(item, position=pos_for_ideas)
                item.pop("raw_json", None)
                item.pop("parsed_json", None)

            total_resolved = len(won_r) + len(lost_r)
            win_rate = round((len(won_r) / total_resolved) * 100.0, 1) if total_resolved > 0 else 0.0
            total_r = round(sum(won_r) + sum(lost_r) + sum(active_r), 2)
            mean_r = round((sum(won_r) + sum(lost_r)) / total_resolved, 2) if total_resolved > 0 else 0.0

            performance_summary = {
                "total_targets": len(targets),
                "won_count": len(won_r),
                "lost_count": len(lost_r),
                "active_count": len(active_r),
                "actionable_count": actionable_count,
                "win_rate": win_rate,
                "total_r": total_r,
                "mean_r": mean_r,
                "net_dollar_profit": 0.0,
                "is_modeled": False,
                "accounting_mode": "R_MULTIPLE",
            }

            res = {"targets": targets, "count": len(targets), "performance": performance_summary}
            _WATCH_TARGETS_CACHE["all_targets"] = (now_ts, res)
            _WATCH_TARGETS_CACHE["all_targets_wire"] = _build_wire_cache(res)
            return res
    except Exception as e:
        logger.error(f"Error fetching watch targets: {e}")
        return {"targets": [], "count": 0, "error": str(e)}


@router.post("/api/watch-targets/sync-universe")
def sync_universe():
    """Explicitly pre-populate or refresh universe constituents and existing research."""
    from src.tracking.watch_manager import backfill_watch_target_identity, ensure_universe_prepopulated
    identity = backfill_watch_target_identity()
    total = ensure_universe_prepopulated()
    _WATCH_TARGETS_CACHE.clear()
    return {"status": "ok", "total_constituents": total, "identity_backfill": identity}


@router.post("/api/watch-targets/delete")
def delete_watch_target_post(data: dict):
    """Soft delete / Untrack a stalking target from the SQLite watch database."""
    _WATCH_TARGETS_CACHE.clear()
    try:
        row_id = data.get("id") or data.get("row_id")
        ticker = (data.get("ticker") or "").upper().strip()
        date = (data.get("date") or "").strip()
        if not ticker and not row_id:
            raise HTTPException(status_code=400, detail="Ticker symbol or row id required")

        with get_db() as conn:
            c = conn.cursor()
            if row_id:
                c.execute("UPDATE watch_targets SET is_active = 0 WHERE rowid = ?", (row_id,))
            elif date:
                c.execute("UPDATE watch_targets SET is_active = 0 WHERE ticker = ? AND date = ?", (ticker, date))
            else:
                c.execute("UPDATE watch_targets SET is_active = 0 WHERE ticker = ?", (ticker,))
            conn.commit()

        target_label = ticker or f"id {row_id}"
        append_log(f"🗑️ Soft deleted and untracked {target_label} ({date or 'all dates'}) from Watchlist.")
        return {"status": "ok", "deleted": target_label}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed soft-deleting watch target: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/watch-targets/poll")
def poll_watch_targets():
    """Trigger an immediate real-time price polling & trigger evaluation cycle."""
    try:
        from run_watch_alerts import evaluate_watch_cycle
        updated = evaluate_watch_cycle(sync_sheets=False)
        return {"status": "ok", "updated_count": len(updated)}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@router.post("/api/watch-targets/status")
def set_watch_target_status_endpoint(data: dict):
    """Manually update the status and user_taken of a watch target by row ID or ticker."""
    try:
        row_id = data.get("id") or data.get("row_id")
        ticker = (data.get("ticker") or "").upper().strip()
        new_status = (data.get("status") or "").upper().strip()
        user_taken = data.get("user_taken")
        if user_taken is None:
            if new_status == "IN_TRADE":
                user_taken = 1
            elif new_status == "STALKING":
                user_taken = 0

        if not ticker and not row_id:
            raise HTTPException(status_code=400, detail="Ticker or row ID required")
        if new_status and new_status not in ("STALKING", "IN_ZONE", "IN_TRADE", "TARGET_HIT", "INVALIDATED", "MISSED_RUNAWAY"):
            raise HTTPException(status_code=400, detail=f"Invalid status: {new_status}")

        from src.tracking.watch_manager import _get_connection, _db_lock, _now_iso
        with _db_lock:
            with _get_connection() as conn:
                c = conn.cursor()
                now_str = _now_iso()
                if row_id:
                    wt_row = c.execute("SELECT ticker, date, suggestion_id FROM watch_targets WHERE rowid = ?", (row_id,)).fetchone()
                    srow = dict(wt_row) if wt_row else {}
                    sugg_id = srow.get("suggestion_id")
                    t_sym = srow.get("ticker")
                    t_date = srow.get("date")

                    if new_status:
                        c.execute(
                            "UPDATE watch_targets SET status = ?, user_taken = COALESCE(?, user_taken), updated_at = ? WHERE rowid = ?",
                            (new_status, user_taken, now_str, row_id)
                        )
                    else:
                        c.execute(
                            "UPDATE watch_targets SET user_taken = ?, updated_at = ? WHERE rowid = ?",
                            (user_taken, now_str, row_id)
                        )
                    # Sync to suggestions ledger if exists and user_taken specified
                    if user_taken is not None:
                        try:
                            if sugg_id:
                                c.execute("UPDATE suggestions SET taken = ? WHERE id = ?", (user_taken, sugg_id))
                            elif t_sym and t_date:
                                c.execute(
                                    "UPDATE suggestions SET taken = ? WHERE ticker = ? AND date = ?",
                                    (user_taken, t_sym, t_date)
                                )
                        except Exception:
                            pass
                else:
                    wt_row = c.execute("SELECT date, suggestion_id FROM watch_targets WHERE ticker = ?", (ticker,)).fetchone()
                    srow = dict(wt_row) if wt_row else {}
                    sugg_id = srow.get("suggestion_id")
                    t_date = srow.get("date")

                    if new_status:
                        c.execute(
                            "UPDATE watch_targets SET status = ?, user_taken = COALESCE(?, user_taken), updated_at = ? WHERE ticker = ?",
                            (new_status, user_taken, now_str, ticker)
                        )
                    else:
                        c.execute(
                            "UPDATE watch_targets SET user_taken = ?, updated_at = ? WHERE ticker = ?",
                            (user_taken, now_str, ticker)
                        )
                    if user_taken is not None:
                        try:
                            if sugg_id:
                                c.execute("UPDATE suggestions SET taken = ? WHERE id = ?", (user_taken, sugg_id))
                            elif t_date:
                                c.execute("UPDATE suggestions SET taken = ? WHERE ticker = ? AND date = ?", (user_taken, ticker, t_date))
                        except Exception:
                            pass
                conn.commit()

        target_label = ticker or f"id {row_id}"
        append_log(f"⚡ Watchlist target {target_label} updated: status={new_status}, user_taken={user_taken}.")
        return {"status": "ok", "ticker": target_label, "new_status": new_status, "user_taken": user_taken}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed updating watch target status: {e}")
        raise HTTPException(status_code=500, detail=str(e))



@router.get("/api/watch-alerts")
def get_watch_alerts(limit: int = 50, ticker: Optional[str] = None):
    """Retrieve recent trigger alerts and daily alert events from SQLite."""
    with get_db() as conn:
        cursor = conn.cursor()
        if ticker:
            rows = cursor.execute(
                "SELECT id, ticker, date, trigger_type, message, spot_price, triggered_at FROM watch_alerts WHERE ticker = ? ORDER BY id DESC LIMIT ?",
                (ticker.upper(), limit),
            ).fetchall()
        else:
            rows = cursor.execute(
                "SELECT id, ticker, date, trigger_type, message, spot_price, triggered_at FROM watch_alerts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return {
            "alerts": [
                {
                    "id": r["id"],
                    "ticker": r["ticker"],
                    "date": r["date"],
                    "trigger_type": r["trigger_type"],
                    "message": r["message"],
                    "spot_price": r["spot_price"],
                    "triggered_at": r["triggered_at"],
                }
                for r in rows
            ]
        }


@router.post("/api/alerts/sync")
def trigger_alerts_sync():
    """Trigger 1-click sync of all reports into SQLite and Tastytrade."""
    def _sync():
        append_log("🔄 Syncing all research levels into SQLite, Google Sheets, and Tastytrade...")
        cmd = [sys.executable, "run_watch_alerts.py", "--sync", "--once"]
        proc = subprocess.Popen(cmd, cwd=str(config.BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        for line in proc.stdout:
            line_str = line.strip()
            if line_str:
                append_log(line_str)
        proc.wait()
        append_log("✅ Sync complete.")

    threading.Thread(target=_sync, daemon=True).start()
    return {"status": "sync_triggered"}


@router.get("/api/tastytrade-alerts")
def get_tastytrade_alerts():
    """Fetch live quote alerts from Tastytrade account."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        client = TastytradeClient()
        alerts = client.get_quote_alerts()
        return {"alerts": alerts, "count": len(alerts)}
    except Exception as e:
        return {"alerts": [], "count": 0, "error": str(e)}


@router.post("/api/tastytrade-alerts/sync-ticker")
def sync_ticker_tastytrade_alerts(req: SyncTickerAlertsRequest):
    """Sync a researched ticker's structured watch levels directly into Tastytrade cloud quote alerts on demand."""
    ticker_clean = req.ticker.strip().upper()
    if not ticker_clean:
        raise HTTPException(status_code=400, detail="Ticker is required")
    target_date = req.date.strip() if req.date and req.date.strip() else None
    try:
        from run_watch_alerts import sync_reports_to_watchlist
        result = sync_reports_to_watchlist(
            target_date=target_date,
            target_ticker=ticker_clean,
            sync_tastytrade=True,
        )
        count = int(result)
        if count == 0:
            return {
                "success": False,
                "ticker": ticker_clean,
                "date": target_date,
                "indexed_count": 0,
                "error": f"No research reports or watch levels found to index for {ticker_clean}",
                "message": f"No research reports or watch levels found to index for {ticker_clean}",
            }

        rejected_list = getattr(result, "rejected", [])
        ticker_rejected = next((r for r in rejected_list if r.get("ticker") == ticker_clean), None)
        if ticker_rejected:
            reasons = "; ".join(ticker_rejected.get("reasons", []))
            return {
                "success": False,
                "ticker": ticker_clean,
                "date": target_date,
                "indexed_count": count,
                "error": f"Levels rejected by validation gate: {reasons}. Tastytrade cloud alerts not registered.",
                "message": f"Levels rejected by validation gate: {reasons}. Tastytrade cloud alerts not registered.",
            }

        tt_count = getattr(result, "tt_alerts_count", 0)
        msg = (
            f"Successfully synced {tt_count} Tastytrade cloud quote alert(s) for {ticker_clean}"
            if tt_count > 0
            else f"Watch levels indexed for {ticker_clean}"
        )
        return {
            "success": True,
            "ticker": ticker_clean,
            "date": target_date,
            "indexed_count": count,
            "tt_alerts_count": tt_count,
            "message": msg,
        }
    except Exception as e:
        logger.error(f"Error syncing Tastytrade alerts for {ticker_clean}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/watchlist/sync-tt")
def sync_tt_alerts_endpoint(ticker: str, date: Optional[str] = None):
    """Sync a researched ticker's structured watch levels directly into Tastytrade cloud quote alerts."""
    req = SyncTickerAlertsRequest(ticker=ticker, date=date)
    return sync_ticker_tastytrade_alerts(req)


@router.post("/api/tastytrade-alerts/create")
def create_tastytrade_alert(req: CreateAlertRequest):
    """Create a new cloud price alert on Tastytrade."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        client = TastytradeClient()
        alert = client.create_quote_alert(
            symbol=req.symbol.strip().upper(),
            threshold=req.threshold,
            operator=req.operator,
            expires_at=req.expires_at,
        )
        if not alert:
            raise HTTPException(status_code=400, detail="Failed to create alert on Tastytrade")
        return {"success": True, "alert": alert}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/tastytrade-alerts/modify")
def modify_tastytrade_alert(req: ModifyAlertRequest):
    """Modify an existing cloud price alert on Tastytrade."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        client = TastytradeClient()
        alert = client.modify_quote_alert(
            alert_id=req.alert_id,
            symbol=req.symbol.strip().upper(),
            threshold=req.threshold,
            operator=req.operator,
            expires_at=req.expires_at,
        )
        if not alert:
            raise HTTPException(status_code=400, detail="Failed to modify alert on Tastytrade")
        return {"success": True, "alert": alert}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/tastytrade-alerts/all")
def delete_all_tastytrade_alerts():
    """Delete all quote alerts across all tickers from Tastytrade."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        client = TastytradeClient()
        deleted_count = client.delete_all_quote_alerts()
        return {"success": True, "deleted_count": deleted_count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/tastytrade-alerts/{alert_id}")
def delete_tastytrade_alert(alert_id: str):
    """Delete a cloud alert by external ID."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        client = TastytradeClient()
        ok = client.delete_quote_alert(alert_id)
        return {"success": ok}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/watch-targets/create")
def create_watch_target_endpoint(req: CreateWatchTargetRequest):
    """Create or upsert a tactical watch target into SQLite research_watch.db, and optionally register cloud quote alerts."""
    try:
        from src.tracking.watch_manager import upsert_watch_target
        sym = req.ticker.strip().upper()
        if not sym:
            raise HTTPException(status_code=400, detail="Ticker is required")

        today_str = datetime.now().strftime("%Y-%m-%d")
        ez_high = req.entry_zone_high
        ez_low = req.entry_zone_low if req.entry_zone_low is not None else (round(ez_high * 0.99, 2) if ez_high else None)
        stop = req.tactical_stop
        t1 = req.target_1
        t2 = req.target_2 if req.target_2 is not None else (round(t1 * 1.05, 2) if t1 else None)

        bo_level = req.breakout_level
        bo_stop = req.breakout_stop

        shares_plan = {
            "side": req.side.upper(),
            "entry_type": "BREAKOUT" if bo_level and not ez_high else "LIMIT",
            "entry_zone_low": ez_low,
            "entry_zone_high": ez_high,
            "breakout_level": bo_level or 0.0,
            "breakout_stop": bo_stop or 0.0,
            "tactical_stop": stop,
            "target_1": t1,
            "target_2": t2,
        }

        payload = {
            "ticker": sym,
            "date": today_str,
            "verdict": req.verdict,
            "conviction": req.conviction,
            "actionable": 1,
            "side": req.side.upper(),
            "breakout_level": bo_level or 0.0,
            "breakout_stop": bo_stop or 0.0,
            "shares_plan": shares_plan,
            "status": "STALKING",
            "force_update": True,
        }
        upsert_watch_target(payload)

        # Clear watch targets cache so dashboard updates immediately
        _WATCH_TARGETS_CACHE.clear()

        # If requested, also register Tastytrade cloud alert for entry
        cloud_alert = None
        alert_thresh = ez_high or bo_level
        if req.create_cloud_alert and alert_thresh:
            try:
                from src.clients.tastytrade_client import TastytradeClient
                tt = TastytradeClient()
                cloud_alert = tt.create_quote_alert(
                    symbol=sym,
                    threshold=alert_thresh,
                    operator="<=" if req.side.upper() == "LONG" else ">="
                )
            except Exception as te:
                logger.debug(f"Optional cloud alert creation note for {sym}: {te}")

        return {
            "success": True,
            "ticker": sym,
            "entry_zone_high": ez_high,
            "entry_zone_low": ez_low,
            "breakout_level": bo_level,
            "breakout_stop": bo_stop,
            "tactical_stop": stop,
            "target_1": t1,
            "cloud_alert_created": bool(cloud_alert),
            "message": f"Successfully registered watch target for {sym}"
        }
    except Exception as e:
        logger.error(f"Error creating watch target: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/etf-flow")
def api_get_etf_flow(force: bool = False):
    """Big 4 ETF Macro & Dealer Gamma Flow Matrix (SPY, QQQ, IWM, SMH)."""
    try:
        from src.data.etf_flow_engine import get_etf_matrix_with_fallback, get_etf_regime_summary
        matrix = get_etf_matrix_with_fallback(force_refresh=force)
        return {
            "status": "ok",
            "matrix": matrix,
            "summary": get_etf_regime_summary(matrix),
        }
    except Exception as e:
        logger.error(f"Error fetching ETF flow matrix: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

