"""
Watchlist & Trigger Alert State Manager (SQLite-backed).
Manages active stalking targets, tactical levels, live price states, and alert logs.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import config

logger = logging.getLogger(__name__)
from src.tracking.db_locks import watch_db_lock as _db_lock, get_readonly_connection

DB_PATH = config.research_watch_db_path()


def _get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        if str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL;")
    except sqlite3.OperationalError:
        pass
    conn.row_factory = sqlite3.Row
    return conn


def init_watch_db():
    """Initialize database tables if they do not exist."""
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS watch_targets (
                    ticker TEXT PRIMARY KEY,
                    date TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    conviction INTEGER DEFAULT 5,
                    actionable BOOLEAN DEFAULT 1,
                    side TEXT DEFAULT 'LONG',
                    entry_type TEXT DEFAULT 'LIMIT',
                    entry_zone_low REAL,
                    entry_zone_high REAL,
                    breakout_level REAL,
                    breakout_stop REAL,
                    tactical_stop REAL,
                    target_1 REAL,
                    target_2 REAL,
                    options_structure TEXT,
                    options_summary TEXT,
                    options_actionable BOOLEAN DEFAULT 0,
                    options_entry_trigger TEXT,
                    invalidation_price REAL,
                    invalidation_condition TEXT,
                    invalidation_rationale TEXT,
                    last_price REAL,
                    distance_to_entry_pct REAL,
                    status TEXT DEFAULT 'STALKING',
                    last_alert_type TEXT,
                    last_alert_at TEXT,
                    updated_at TEXT NOT NULL,
                    raw_json TEXT,
                    signal_pack INTEGER,
                    fade REAL,
                    action_long INTEGER,
                    ext_z REAL,
                    atr_at_signal REAL,
                    zone_rr_flags INTEGER,
                    rr_at_market_at_signal REAL
                )
                """
            )
            # Automatic column migrations for existing databases
            existing_cols = {col[1] for col in cursor.execute("PRAGMA table_info(watch_targets)").fetchall()}
            if "side" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN side TEXT DEFAULT 'LONG'")
            if "breakout_level" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN breakout_level REAL")
            if "breakout_stop" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN breakout_stop REAL")
            if "options_actionable" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN options_actionable BOOLEAN DEFAULT 0")
            if "options_entry_trigger" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN options_entry_trigger TEXT")
            if "is_active" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN is_active INTEGER DEFAULT 1")
            if "user_taken" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN user_taken INTEGER DEFAULT 0")
            if "suggestion_id" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN suggestion_id INTEGER")
            if "fill_price" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN fill_price REAL")
            if "quantity" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN quantity REAL DEFAULT 100")
            if "evaluation_verdict" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN evaluation_verdict TEXT")
            if "evaluation_playbook" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN evaluation_playbook TEXT")
            if "evaluation_time" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN evaluation_time TEXT")
            if "is_actionable_now" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN is_actionable_now INTEGER DEFAULT 0")
            if "thesis_id" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN thesis_id TEXT")
            if "created_date" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN created_date TEXT")
            if "expires_on" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN expires_on TEXT")
            if "signal_pack" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN signal_pack INTEGER")
            if "fade" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN fade REAL")
            if "action_long" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN action_long INTEGER")
            if "ext_z" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN ext_z REAL")
            if "atr_at_signal" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN atr_at_signal REAL")
            if "zone_rr_flags" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN zone_rr_flags INTEGER")
            if "rr_at_market_at_signal" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN rr_at_market_at_signal REAL")
            # Present in data/research_watch.db but not in the CREATE above: a writer that no
            # longer exists in the tree added them, and nothing reads them. They are carried here
            # so the ladder can actually restore every column of a legacy database -- without
            # these two branches, dropping one of them leaves the DB permanently short of its
            # schema and init_watch_db() silently succeeds.
            if "history_key" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN history_key TEXT")
            if "bars_in_status" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN bars_in_status INTEGER")
            if "breakout_target_1" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN breakout_target_1 REAL")
            if "breakout_target_2" not in existing_cols:
                cursor.execute("ALTER TABLE watch_targets ADD COLUMN breakout_target_2 REAL")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS last_researched (
                    ticker TEXT PRIMARY KEY,
                    last_researched_date TEXT NOT NULL,
                    action_code INTEGER,
                    in_zone INTEGER,
                    rr_at_market REAL,
                    stop REAL,
                    target REAL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS watch_targets_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticker TEXT NOT NULL,
                    date TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    conviction INTEGER DEFAULT 5,
                    actionable BOOLEAN DEFAULT 1,
                    side TEXT DEFAULT 'LONG',
                    entry_type TEXT DEFAULT 'LIMIT',
                    entry_zone_low REAL,
                    entry_zone_high REAL,
                    breakout_level REAL,
                    breakout_stop REAL,
                    tactical_stop REAL,
                    target_1 REAL,
                    target_2 REAL,
                    options_structure TEXT,
                    options_summary TEXT,
                    options_actionable BOOLEAN DEFAULT 0,
                    options_entry_trigger TEXT,
                    invalidation_price REAL,
                    invalidation_condition TEXT,
                    invalidation_rationale TEXT,
                    status TEXT DEFAULT 'STALKING',
                    updated_at TEXT NOT NULL,
                    raw_json TEXT,
                    signal_pack INTEGER,
                    fade REAL,
                    action_long INTEGER,
                    ext_z REAL,
                    atr_at_signal REAL,
                    zone_rr_flags INTEGER,
                    rr_at_market_at_signal REAL
                )
                """
            )
            # Separate concern from watch_targets. That table is the THESIS LEDGER: rows keyed
            # by ticker+date with levels, verdict and provenance. This one is the UNIVERSE the
            # poller walks. Conflating them is what put 844 'UNRESEARCHED' constituents into
            # watch_targets, where every reader (watchlist, copilot context, coverage Gaps,
            # trades view) presented them as research results.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_universe (
                    ticker TEXT PRIMARY KEY,
                    name TEXT,
                    sector TEXT,
                    source TEXT,
                    added_at TEXT
                )
                """
            )
            # The archive for those placeholder rows, so the migration is a move, not a delete.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS watch_targets_backup_placeholders (
                    ticker TEXT PRIMARY KEY,
                    archived_at TEXT,
                    snapshot_json TEXT
                )
                """
            )
            existing_hist_cols = {col[1] for col in cursor.execute("PRAGMA table_info(watch_targets_history)").fetchall()}
            for col_name, col_type in [
                ("signal_pack", "INTEGER"),
                ("fade", "REAL"),
                ("action_long", "INTEGER"),
                ("ext_z", "REAL"),
                ("atr_at_signal", "REAL"),
                ("zone_rr_flags", "INTEGER"),
                ("rr_at_market_at_signal", "REAL"),
                ("breakout_target_1", "REAL"),
                ("breakout_target_2", "REAL"),
            ]:
                if col_name not in existing_hist_cols:
                    cursor.execute(f"ALTER TABLE watch_targets_history ADD COLUMN {col_name} {col_type}")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS watch_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticker TEXT NOT NULL,
                    date TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    spot_price REAL NOT NULL,
                    triggered_at TEXT NOT NULL
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS superforecasting_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticker TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    model_type TEXT NOT NULL,
                    horizon_days INTEGER NOT NULL,
                    target_date TEXT NOT NULL,
                    event_description TEXT NOT NULL,
                    predicted_probability REAL NOT NULL,
                    actual_outcome INTEGER,
                    brier_score REAL,
                    evaluation_price REAL,
                    evaluated_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(ticker, report_date, model_type, horizon_days, event_description)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS suggested_trades_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticker TEXT NOT NULL,
                    date TEXT NOT NULL,
                    side TEXT NOT NULL DEFAULT 'LONG',
                    trade_type TEXT NOT NULL,
                    trade_structure TEXT NOT NULL,
                    trade_label TEXT NOT NULL,
                    entry_type TEXT DEFAULT 'LIMIT',
                    entry_price REAL,
                    entry_zone_low REAL,
                    entry_zone_high REAL,
                    tactical_stop REAL,
                    target_1 REAL,
                    target_2 REAL,
                    options_expiration TEXT,
                    long_strike REAL,
                    short_strike REAL,
                    target_debit REAL,
                    max_profit REAL,
                    max_loss REAL,
                    last_price REAL,
                    distance_to_entry_pct REAL,
                    status TEXT NOT NULL DEFAULT 'STALKING',
                    dollar_pnl REAL DEFAULT 0.0,
                    roc_pct REAL DEFAULT 0.0,
                    r_multiple REAL,
                    is_primary INTEGER DEFAULT 1,
                    outcome_notes TEXT,
                    fill_date TEXT,
                    fill_price REAL,
                    evaluated_at TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(ticker, date, trade_type, trade_structure)
                )
                """
            )
            existing_audit_cols = {col[1] for col in cursor.execute("PRAGMA table_info(suggested_trades_audit)").fetchall()}
            if "is_primary" not in existing_audit_cols:
                cursor.execute("ALTER TABLE suggested_trades_audit ADD COLUMN is_primary INTEGER DEFAULT 1")
            if "r_multiple" not in existing_audit_cols:
                cursor.execute("ALTER TABLE suggested_trades_audit ADD COLUMN r_multiple REAL")
            # Multi-vehicle ledger: the menu tier a row came from, and the frozen exit mark so a
            # closed option never re-prices at a later day's chain quote.
            for _col, _decl in (("vehicle_tier", "TEXT"), ("exit_date", "TEXT"),
                                ("exit_option_mid", "REAL"), ("mark_provider", "TEXT"),
                                ("fill_date", "TEXT"), ("fill_price", "REAL")):
                if _col not in existing_audit_cols:
                    cursor.execute(f"ALTER TABLE suggested_trades_audit ADD COLUMN {_col} {_decl}")

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS research_timings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT,
                    ticker TEXT NOT NULL,
                    target_date TEXT NOT NULL,
                    tier TEXT NOT NULL DEFAULT 'MID',
                    stage TEXT NOT NULL,
                    seconds REAL NOT NULL DEFAULT 0.0,
                    tool_rounds INTEGER DEFAULT 0,
                    tool_calls INTEGER DEFAULT 0,
                    tokens INTEGER DEFAULT 0,
                    details TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_research_timings_ticker ON research_timings(ticker, target_date)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_research_timings_job_id ON research_timings(job_id)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_watch_alerts_ticker ON watch_alerts(ticker, triggered_at)"
            )
            conn.commit()


def record_research_timing(
    ticker: str,
    target_date: str,
    stage: str,
    seconds: float,
    tier: str = "MID",
    job_id: Optional[str] = None,
    tool_rounds: int = 0,
    tool_calls: int = 0,
    tokens: int = 0,
    details: str = "",
) -> None:
    """Record stage duration and LLM tool/token metrics into SQLite research_timings table."""
    now_iso = datetime.now(timezone.utc).isoformat()
    ticker_u = (ticker or "").strip().upper()
    try:
        with _db_lock:
            with _get_connection() as conn:
                conn.cursor().execute(
                    """
                    INSERT INTO research_timings (
                        job_id, ticker, target_date, tier, stage, seconds, tool_rounds, tool_calls, tokens, details, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        ticker_u,
                        target_date,
                        tier.upper(),
                        stage.upper(),
                        round(float(seconds), 3),
                        int(tool_rounds),
                        int(tool_calls),
                        int(tokens),
                        details,
                        now_iso,
                    ),
                )
                conn.commit()
    except Exception as e:
        logger.debug(f"Failed to record research timing for {ticker_u} [{stage}]: {e}")


def get_research_timings(
    ticker: Optional[str] = None,
    job_id: Optional[str] = None,
    target_date: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """Retrieve stage timings recorded for deep research jobs."""
    try:
        with _db_lock:
            with _get_connection() as conn:
                cur = conn.cursor()
                query = "SELECT * FROM research_timings WHERE 1=1"
                params: list = []
                if ticker:
                    query += " AND ticker = ?"
                    params.append(ticker.strip().upper())
                if job_id:
                    query += " AND job_id = ?"
                    params.append(job_id.strip())
                if target_date:
                    query += " AND target_date = ?"
                    params.append(target_date.strip())
                query += " ORDER BY id DESC LIMIT ?"
                params.append(int(limit))
                rows = cur.execute(query, params).fetchall()
                return [dict(r) for r in rows]
    except Exception as e:
        logger.debug(f"Failed to retrieve research timings: {e}")
        return []


# Auto-initialize on import
init_watch_db()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def upsert_watch_target(data: Dict[str, Any]) -> None:
    """Insert or update a watch target from an extracted watch payload."""
    ticker = data.get("ticker", "").strip().upper()
    if not ticker:
        return

    shares_plan = data.get("shares_plan", {}) or {}
    options_plan = data.get("options_plan", {}) or {}
    invalidation = data.get("invalidation", {}) or {}

    side = str(data.get("side") or shares_plan.get("side") or "LONG").upper()
    # The contract writes options_menu; legacy callers write options_plan. Promote the best
    # defined-risk tier onto the flat plan so options_structure/options_summary are never "NONE"
    # while a real spread sits inside raw_json.
    if not options_plan or str(options_plan.get("structure") or "NONE").upper() in ("", "NONE"):
        try:
            from src.logic.options_menu import promote_primary_option

            options_plan = promote_primary_option(data.get("options_menu") or {}, side=side) or options_plan
        except Exception as e_promo:
            logger.debug(f"[{ticker}] options promotion skipped: {e_promo}")
    breakout_level = shares_plan.get("breakout_level")
    breakout_stop = shares_plan.get("breakout_stop")

    date_str = data.get("date", datetime.now().strftime("%Y-%m-%d"))

    geometry_reasons: List[str] = []
    try:
        from src.logic.level_validation import check_geometry

        entry_type = str(shares_plan.get("entry_type") or "LIMIT").upper()
        entry_low = float(shares_plan.get("entry_zone_low") or 0.0)
        entry_high = float(shares_plan.get("entry_zone_high") or 0.0)
        stop = float(shares_plan.get("tactical_stop") or 0.0)
        target_1 = float(shares_plan.get("target_1") or 0.0)
        target_2 = float(shares_plan.get("target_2") or 0.0)
        req_status = str(data.get("status") or "").upper()
        if req_status == "SKIPPED_NO_PLAN":
            geometry_reasons = []
        elif (entry_type == "NO_ENTRY" or (entry_low <= 0 and entry_high <= 0 and float(breakout_level or 0) <= 0)) \
                and (str(data.get("kind") or "").upper() == "MANAGE" or req_status == "LONG_TERM_WATCH"):
            # Held positions and long-term compounders without a swing zone store protective stop < target_1.
            geometry_reasons = ([] if (stop > 0 and target_1 > stop and (not target_2 or target_2 > target_1))
                                else ["plan needs stop > 0, target_1 > stop, target_2 > target_1"])
        else:
            geometry_reasons = check_geometry(
                side=side,
                entry_type=entry_type,
                entry_low=entry_low,
                entry_high=entry_high,
                breakout_level=float(breakout_level or 0.0),
                stop=stop,
                t1=target_1,
                t2=target_2,
            )
    except Exception as e:
        logger.debug(f"[WATCH_GATE] {ticker} geometry pre-check raised: {e}")
        geometry_reasons.append(f"geometry pre-check exception: {e}")

    if geometry_reasons:
        failure_msg = "; ".join(geometry_reasons)
        logger.warning(
            f"[WATCH_GATE] {ticker} FAILED underlying geometry: {failure_msg} — NOT persisting to watch_targets."
        )
        try:
            from src.tracking.suggestions_ledger import log_rejected_plan

            log_rejected_plan(ticker, date_str, data, geometry_reasons)
        except Exception as e_log:
            logger.debug(f"[WATCH_GATE] Failed to log rejected plan for {ticker}: {e_log}")
        # A plan that fails geometry must never leave a previously armed row in the live Stalking tab.
        try:
            with _db_lock, _get_connection() as conn:
                conn.execute(
                    "UPDATE watch_targets SET status = 'SKIPPED_NO_PLAN', updated_at = ?"
                    " WHERE UPPER(ticker) = ? AND status IN ('STALKING', 'IN_ZONE')",
                    (_now_iso(), ticker.upper()))
                conn.commit()
        except Exception as e_dem:
            logger.debug(f"[WATCH_GATE] status demote skipped for {ticker}: {e_dem}")
        return

    date_str = data.get("date", datetime.now().strftime("%Y-%m-%d"))
    created_date = str(data.get("created_date") or date_str)
    
    # 5 trading days expiry calculation
    try:
        cur_dt = datetime.strptime(created_date[:10], "%Y-%m-%d").date()
    except Exception:
        cur_dt = datetime.now().date()
    added_td = 0
    exp_cur = cur_dt
    while added_td < 5:
        exp_cur += timedelta(days=1)
        if exp_cur.weekday() < 5:
            added_td += 1
    expires_on = str(data.get("expires_on") or exp_cur.strftime("%Y-%m-%d"))
    thesis_id = str(data.get("thesis_id") or f"{ticker}_{created_date}")

    now = _now_iso()

    # D2 defence in depth: cap the persisted conviction to the band the row's own
    # verdict supports, so even a caller that skipped the arbitration-time cap
    # cannot store an uncapped LLM number. Missing stays at the schema default.
    conviction = data.get("conviction", 5)
    if conviction is not None:
        from src.tracking.alert_evaluator import cap_conviction

        _verdict_txt = str(data.get("verdict") or "STALK").upper()
        _cap_triage = (
            "PASS" if "ENTER" in _verdict_txt
            else ("CUT" if "CASH_SKIP" in _verdict_txt else "WATCH")
        )
        conviction = cap_conviction(
            conviction,
            _cap_triage,
            [],
            has_plan=bool(shares_plan.get("tactical_stop")),
        )

    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()

            # Check if active unexpired thesis already exists: do not overwrite an EARLIER open thesis
            # unless force_update or new breakout_level. A same-day rerun always overwrites its own levels.
            existing = cursor.execute(
                "SELECT date, thesis_id, expires_on, status, side, tactical_stop, target_1, entry_zone_low, entry_zone_high, breakout_level, raw_json FROM watch_targets WHERE ticker = ?",
                (ticker,)
            ).fetchone()
            if existing and not data.get("force_update"):
                ex_dict = dict(existing)
                ex_thesis_id = ex_dict.get("thesis_id") or f"{ticker}_{ex_dict.get('date')}"
                ex_expires = ex_dict.get("expires_on") or ""
                ex_status = str(ex_dict.get("status") or "").upper()
                ex_side = str(ex_dict.get("side") or "LONG").upper()
                if ex_status == "IN_TRADE" and ex_side != side:
                    logger.info(f"[watch_manager] Active IN_TRADE {ex_side} for {ticker}; skipping opposite-side ({side}) overwrite.")
                    return
                same_day = str(ex_dict.get("date") or "")[:10] == date_str[:10]
                # Preserve live stateful tranche progress (filled_shares > 0 or recalibrated_at) across same-date, same-side syncs
                if same_day and ex_side == side and ex_dict.get("raw_json"):
                    try:
                        ex_raw = json.loads(ex_dict["raw_json"]) if isinstance(ex_dict["raw_json"], str) else (ex_dict["raw_json"] or {})
                        ex_lay = (ex_raw.get("shares_plan") or {}).get("layers") or {}
                        if ex_lay and (int(ex_lay.get("filled_shares") or 0) > 0 or ex_lay.get("recalibrated_at")):
                            shares_plan["layers"] = ex_lay
                            if ex_lay.get("stop"):
                                shares_plan["tactical_stop"] = float(ex_lay["stop"])
                            if ex_lay.get("target_1"):
                                shares_plan["target_1"] = float(ex_lay["target_1"])
                            data["shares_plan"] = shares_plan
                    except Exception:
                        pass
                if ex_status in ("IN_TRADE", "IN_ZONE", "STALKING", "WATCH") and not same_day:
                    has_new_bo = float(breakout_level or 0.0) > 0 and float(ex_dict.get("breakout_level") or 0.0) <= 0
                    if not has_new_bo:
                        stop_val = float(shares_plan.get("tactical_stop") or 0.0)
                        ex_stop_val = float(ex_dict.get("tactical_stop") or 0.0)
                        if ex_thesis_id == thesis_id or (ex_expires and date_str <= ex_expires and abs(stop_val - ex_stop_val) < 0.05):
                            logger.info(f"[watch_manager] Open thesis {ex_thesis_id} for {ticker} still active (expires {ex_expires}). Skipping overwrite.")
                            return

            from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow
            dw_candidate = data.get("datawindow") or data.get("dw") or data.get("_datawindow") or {}
            gw = gate_inputs_from_datawindow(dw_candidate) if dw_candidate else {}

            def _get_val(k, gw_k=None, conv=float):
                v = data.get(k)
                if v is None and gw_k:
                    v = gw.get(gw_k)
                if v is None:
                    return None
                try:
                    return conv(v)
                except (ValueError, TypeError):
                    return None

            sig_pack = _get_val("signal_pack", "signal_pack", int)
            fade_val = _get_val("fade", "fade_long", float)
            if fade_val is None and data.get("fade_long") is not None:
                try:
                    fade_val = float(data["fade_long"])
                except Exception:
                    pass
            act_long = _get_val("action_long", "action_long", int)
            ext_z_val = _get_val("ext_z", "ext_z_self", float)
            atr_sig = _get_val("atr_at_signal", "atr14", float)
            z_flags = _get_val("zone_rr_flags", None, int)
            if z_flags is None and dw_candidate:
                try:
                    z_raw = dw_candidate.get("Zone RR Flags Pack") or dw_candidate.get("zone_rr_flags")
                    z_flags = int(round(float(z_raw))) if z_raw is not None else None
                except Exception:
                    pass
            rr_mkt_sig = _get_val("rr_at_market_at_signal", "long_rr_at_market", float)

            # Re-verify gate actionability deterministically
            e_high_val = shares_plan.get("entry_zone_high") or shares_plan.get("entry_zone_low")
            gate_in = {
                "atr14": atr_sig,
                "fade_long": fade_val,
                "long_in_zone": 1.0 if (data.get("status") == "IN_ZONE" or data.get("in_zone")) else 0.0,
                "signal_pack": sig_pack,
                "action_long": act_long,
                "ext_z_self": ext_z_val,
                "price": data.get("spot") or data.get("last_price") or e_high_val,
                "long_rr_at_market": rr_mkt_sig,
                "long_stop_loss": shares_plan.get("tactical_stop"),
            }
            gate_ok, gate_fails = is_actionable(gate_in, {"side": side.lower(), "entry": e_high_val})
            is_no_entry = str(shares_plan.get("entry_type") or "").upper() == "NO_ENTRY"
            is_rejected = bool(data.get("level_gate_rejected"))
            is_quarantined_lt = str(data.get("status") or "").upper() in ("LONG_TERM_WATCH", "SKIPPED_NO_PLAN")
            db_actionable = 1 if (gate_ok and not is_no_entry and not is_rejected and not is_quarantined_lt) else 0

            # Store compact datawindow subset in raw_json
            raw_payload = dict(data)
            raw_payload["signal_pack"] = sig_pack
            raw_payload["fade"] = fade_val
            raw_payload["action_long"] = act_long
            raw_payload["ext_z"] = ext_z_val
            raw_payload["atr_at_signal"] = atr_sig
            raw_payload["zone_rr_flags"] = z_flags
            raw_payload["rr_at_market_at_signal"] = rr_mkt_sig
            compact_dw = {
                "signal_pack": sig_pack,
                "fade_long": fade_val,
                "action_long": act_long,
                "ext_z_self": ext_z_val,
                "atr14": atr_sig,
                "zone_rr_flags": z_flags,
                "long_rr_at_market": rr_mkt_sig,
                "long_in_zone": gate_in["long_in_zone"],
            }
            if "datawindow" not in raw_payload:
                raw_payload["datawindow"] = compact_dw
            raw_json_str = json.dumps(raw_payload, default=str)

            cursor.execute(
                """
                INSERT INTO watch_targets (
                    ticker, date, verdict, conviction, actionable, side,
                    entry_type, entry_zone_low, entry_zone_high, breakout_level, breakout_stop,
                    tactical_stop, target_1, target_2, options_structure, options_summary,
                    options_actionable, options_entry_trigger,
                    invalidation_price, invalidation_condition, invalidation_rationale,
                    status, updated_at, raw_json, is_active, user_taken, suggestion_id,
                    thesis_id, created_date, expires_on,
                    signal_pack, fade, action_long, ext_z, atr_at_signal, zone_rr_flags, rr_at_market_at_signal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    date=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.date ELSE excluded.date END,
                    verdict=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.verdict ELSE excluded.verdict END,
                    conviction=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.conviction ELSE excluded.conviction END,
                    actionable=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.actionable ELSE excluded.actionable END,
                    side=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.side ELSE excluded.side END,
                    entry_type=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.entry_type ELSE excluded.entry_type END,
                    entry_zone_low=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.entry_zone_low ELSE excluded.entry_zone_low END,
                    entry_zone_high=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.entry_zone_high ELSE excluded.entry_zone_high END,
                    breakout_level=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.breakout_level ELSE excluded.breakout_level END,
                    breakout_stop=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.breakout_stop ELSE excluded.breakout_stop END,
                    tactical_stop=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.tactical_stop ELSE excluded.tactical_stop END,
                    target_1=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.target_1 ELSE excluded.target_1 END,
                    target_2=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.target_2 ELSE excluded.target_2 END,
                    options_structure=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.options_structure ELSE excluded.options_structure END,
                    options_summary=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.options_summary ELSE excluded.options_summary END,
                    options_actionable=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.options_actionable ELSE excluded.options_actionable END,
                    options_entry_trigger=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.options_entry_trigger ELSE excluded.options_entry_trigger END,
                    invalidation_price=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.invalidation_price ELSE excluded.invalidation_price END,
                    invalidation_condition=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.invalidation_condition ELSE excluded.invalidation_condition END,
                    invalidation_rationale=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.invalidation_rationale ELSE excluded.invalidation_rationale END,
                    status=CASE 
                        WHEN watch_targets.status = 'IN_TRADE' AND (
                            watch_targets.user_taken = 1
                            OR (
                                UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%SKIP%'
                                AND UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%CUT%'
                                AND UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%REJECT%'
                            )
                        ) THEN watch_targets.status 
                        ELSE excluded.status 
                    END,
                    is_active=CASE
                        WHEN watch_targets.date != excluded.date OR (excluded.suggestion_id IS NOT NULL AND excluded.suggestion_id IS NOT watch_targets.suggestion_id) THEN 1
                        ELSE watch_targets.is_active
                    END,
                    user_taken=CASE
                        WHEN watch_targets.date != excluded.date OR (excluded.suggestion_id IS NOT NULL AND excluded.suggestion_id IS NOT watch_targets.suggestion_id) THEN 0
                        ELSE watch_targets.user_taken
                    END,
                    fill_price=CASE
                        WHEN watch_targets.date != excluded.date AND COALESCE(watch_targets.user_taken, 0) = 0 AND excluded.status != 'IN_TRADE' THEN NULL
                        ELSE watch_targets.fill_price
                    END,
                    suggestion_id=COALESCE(excluded.suggestion_id, watch_targets.suggestion_id),
                    thesis_id=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.thesis_id ELSE excluded.thesis_id END,
                    created_date=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.created_date ELSE excluded.created_date END,
                    expires_on=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.expires_on ELSE excluded.expires_on END,
                    evaluation_verdict=CASE WHEN watch_targets.date != excluded.date AND NOT (watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN')) THEN NULL ELSE watch_targets.evaluation_verdict END,
                    evaluation_playbook=CASE WHEN watch_targets.date != excluded.date AND NOT (watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN')) THEN NULL ELSE watch_targets.evaluation_playbook END,
                    evaluation_time=CASE WHEN watch_targets.date != excluded.date AND NOT (watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN')) THEN NULL ELSE watch_targets.evaluation_time END,
                    updated_at=excluded.updated_at,
                    raw_json=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.raw_json ELSE excluded.raw_json END,
                    signal_pack=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.signal_pack ELSE excluded.signal_pack END,
                    fade=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.fade ELSE excluded.fade END,
                    action_long=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.action_long ELSE excluded.action_long END,
                    ext_z=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.ext_z ELSE excluded.ext_z END,
                    atr_at_signal=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.atr_at_signal ELSE excluded.atr_at_signal END,
                    zone_rr_flags=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.zone_rr_flags ELSE excluded.zone_rr_flags END,
                    rr_at_market_at_signal=CASE WHEN watch_targets.status = 'IN_TRADE' AND excluded.status IN ('LONG_TERM_WATCH', 'SKIPPED_NO_PLAN') THEN watch_targets.rr_at_market_at_signal ELSE excluded.rr_at_market_at_signal END
                """,
                (
                    ticker,
                    date_str,
                    data.get("verdict", "STALK"),
                    conviction,
                    db_actionable,
                    side,
                    shares_plan.get("entry_type", "LIMIT"),
                    shares_plan.get("entry_zone_low"),
                    shares_plan.get("entry_zone_high"),
                    breakout_level,
                    breakout_stop,
                    shares_plan.get("tactical_stop"),
                    shares_plan.get("target_1"),
                    shares_plan.get("target_2"),
                    options_plan.get("structure", "NONE"),
                    options_plan.get("summary", ""),
                    1 if (options_plan.get("actionable") is True or (
                        "actionable" not in options_plan
                        and options_plan.get("structure") not in ("NONE", "", None)
                        and (options_plan.get("target_debit", 0) > 0 or options_plan.get("max_profit", 0) > 0))) else 0,
                    str(options_plan.get("entry_trigger") or "AT_FLOOR_LIMIT"),
                    invalidation.get("price_level"),
                    invalidation.get("condition", "DAILY_CLOSE_BELOW"),
                    invalidation.get("rationale", ""),
                    data.get("status") or "STALKING",
                    now,
                    raw_json_str,
                    data.get("suggestion_id"),
                    thesis_id,
                    created_date,
                    expires_on,
                    sig_pack,
                    fade_val,
                    act_long,
                    ext_z_val,
                    atr_sig,
                    z_flags,
                    rr_mkt_sig,
                ),
            )
            # Append to history table for immutable audit tracking
            cursor.execute(
                """
                INSERT INTO watch_targets_history (
                    ticker, date, verdict, conviction, actionable, side,
                    entry_type, entry_zone_low, entry_zone_high, breakout_level,
                    breakout_stop, tactical_stop, target_1, target_2,
                    options_structure, options_summary, options_actionable,
                    options_entry_trigger, invalidation_price, invalidation_condition,
                    invalidation_rationale, status, updated_at, raw_json,
                    signal_pack, fade, action_long, ext_z, atr_at_signal, zone_rr_flags, rr_at_market_at_signal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticker,
                    data.get("date", datetime.now().strftime("%Y-%m-%d")),
                    data.get("verdict", "STALK"),
                    conviction,
                    db_actionable,
                    side,
                    shares_plan.get("entry_type", "LIMIT"),
                    shares_plan.get("entry_zone_low"),
                    shares_plan.get("entry_zone_high"),
                    breakout_level,
                    breakout_stop,
                    shares_plan.get("tactical_stop"),
                    shares_plan.get("target_1"),
                    shares_plan.get("target_2"),
                    options_plan.get("structure", "NONE"),
                    options_plan.get("summary", ""),
                    1 if (options_plan.get("actionable") is True or (
                        "actionable" not in options_plan
                        and options_plan.get("structure") not in ("NONE", "", None)
                        and (options_plan.get("target_debit", 0) > 0 or options_plan.get("max_profit", 0) > 0))) else 0,
                    str(options_plan.get("entry_trigger") or "AT_FLOOR_LIMIT"),
                    invalidation.get("price_level"),
                    invalidation.get("condition", "DAILY_CLOSE_BELOW"),
                    invalidation.get("rationale", ""),
                    data.get("status", "STALKING"),
                    now,
                    raw_json_str,
                    sig_pack,
                    fade_val,
                    act_long,
                    ext_z_val,
                    atr_sig,
                    z_flags,
                    rr_mkt_sig,
                ),
            )
            _bt = tuple(float(shares_plan.get(k)) if shares_plan.get(k) not in (None, "", 0, 0.0) else None
                        for k in ("breakout_target_1", "breakout_target_2"))
            cursor.execute("UPDATE watch_targets SET breakout_target_1 = ?, breakout_target_2 = ? WHERE ticker = ?", (*_bt, ticker))
            cursor.execute(
                "UPDATE watch_targets_history SET breakout_target_1 = ?, breakout_target_2 = ? "
                "WHERE id = (SELECT MAX(id) FROM watch_targets_history WHERE ticker = ?)", (*_bt, ticker))
            conn.commit()
            try:
                from src.ui.routes.watchlist import _WATCH_TARGETS_CACHE
                _WATCH_TARGETS_CACHE.clear()
            except Exception:
                pass
            logger.info(f"[{ticker}] Registered in Watchlist DB (Side: {side}, Verdict: {data.get('verdict')}, Status: {data.get('status')})")

        # Freeze the thesis: capture the spot price at generation time and open the
        # 100-share paper position that lets the thesis be scored against the tape later.
        # NOTE: this runs AFTER the lock block is released on purpose. The capture takes a
        # live quote, and holding the DB lock across that network call stalled every other
        # consumer of the watch DB (desk API, watch daemon, position monitor) behind it.
        try:
            from src.tracking.thesis_evaluator import record_thesis_paper_trade
            paper = record_thesis_paper_trade(data)
            if paper:
                logger.info(
                    f"[PAPER] {ticker} paper position opened at ${float(paper.get('thesis_spot') or 0):.2f}"
                )
        except Exception as e_paper:
            logger.debug(f"[PAPER] capture failed for {ticker}: {e_paper}")


def backfill_watch_targets_gate_inputs() -> int:
    """Re-derive gate inputs for active/unexpired rows in watch_targets from on-disk Data Windows.
    Rows with no Data Window stay unmeasured (None, never defaulted).
    Ensures actionable flag is derived from the deterministic gate, not LLM verdict.
    """
    import glob
    from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow

    updated = 0
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(
                """
                SELECT ticker, date, side, entry_type, entry_zone_low, entry_zone_high, tactical_stop,
                       target_1, signal_pack, fade, action_long, ext_z, atr_at_signal, zone_rr_flags,
                       rr_at_market_at_signal, actionable, status, last_alert_type, raw_json
                FROM watch_targets
                """
            ).fetchall()

            for r in rows:
                ticker = r["ticker"]
                date_str = r["date"]
                raw = {}
                if r["raw_json"]:
                    try:
                        raw = json.loads(r["raw_json"])
                    except Exception:
                        raw = {}

                # Look for datawindow in raw_json or on disk using config.BASE_DIR
                dw = raw.get("datawindow") or raw.get("_datawindow")
                if not dw:
                    # Check disk
                    candidates = list(
                        (config.BASE_DIR / "data" / "triage" / str(date_str)).glob(f"**/{ticker}*datawindow*.json")
                    ) + list(
                        (config.BASE_DIR / "data" / "raw" / str(date_str) / ticker).glob(f"*datawindow*.json")
                    ) + list(
                        (config.BASE_DIR / "data" / "triage").glob(f"**/{ticker}*datawindow*.json")
                    ) + list(
                        (config.BASE_DIR / "data" / "raw").glob(f"**/{ticker}/*datawindow*.json")
                    )
                    if candidates:
                        try:
                            with open(candidates[0], "r", encoding="utf-8") as f:
                                dw = json.load(f)
                        except Exception:
                            dw = None

                gw = gate_inputs_from_datawindow(dw) if dw else {}

                # Re-derive or keep existing (never default a missing value)
                sig_pack = gw.get("signal_pack") if gw.get("signal_pack") is not None else r["signal_pack"]
                fade_val = gw.get("fade_long") if gw.get("fade_long") is not None else r["fade"]
                act_long = gw.get("action_long") if gw.get("action_long") is not None else r["action_long"]
                ext_z_val = gw.get("ext_z_self") if gw.get("ext_z_self") is not None else r["ext_z"]
                atr_sig = gw.get("atr14") if gw.get("atr14") is not None else r["atr_at_signal"]
                z_flags = r["zone_rr_flags"]
                if dw:
                    try:
                        z_raw = dw.get("Zone RR Flags Pack") or dw.get("zone_rr_flags")
                        z_flags = int(round(float(z_raw))) if z_raw is not None else z_flags
                    except Exception:
                        pass
                rr_mkt = gw.get("long_rr_at_market") if gw.get("long_rr_at_market") is not None else r["rr_at_market_at_signal"]

                # Single shared gate evaluation
                side = str(r["side"] or "LONG").upper()
                e_px = r["entry_zone_high"] or r["entry_zone_low"]
                gate_in = {
                    "atr14": atr_sig,
                    "fade_long": fade_val,
                    "long_in_zone": 1.0 if (r["status"] == "IN_ZONE") else 0.0,
                    "signal_pack": sig_pack,
                    "action_long": act_long,
                    "ext_z_self": ext_z_val,
                    "price": e_px,
                    "long_rr_at_market": rr_mkt,
                    "long_stop_loss": r["tactical_stop"],
                }
                gate_ok, _fails = is_actionable(gate_in, {"side": side.lower(), "entry": e_px})
                is_no_entry = str(r["entry_type"] or "").upper() == "NO_ENTRY"
                is_rejected = bool(raw.get("level_gate_rejected"))
                target_act = 1 if (gate_ok and not is_no_entry and not is_rejected) else 0

                # Fix invalid last_alert_type if fired without gate clearance
                last_alert = r["last_alert_type"]
                if not gate_ok and last_alert == "ENTRY_ACTIONABLE_BUY":
                    last_alert = "ENTRY_TRIGGERED"

                curr_status = r["status"]
                if not dw and curr_status in ("STALKING", "WATCH", "UNMEASURED"):
                    curr_status = "AWAITING_MEASUREMENT"

                # Update raw_json
                raw["signal_pack"] = sig_pack
                raw["fade"] = fade_val
                raw["action_long"] = act_long
                raw["ext_z"] = ext_z_val
                raw["atr_at_signal"] = atr_sig
                raw["zone_rr_flags"] = z_flags
                raw["rr_at_market_at_signal"] = rr_mkt
                if dw:
                    raw["datawindow"] = {
                        "signal_pack": sig_pack,
                        "fade_long": fade_val,
                        "action_long": act_long,
                        "ext_z_self": ext_z_val,
                        "atr14": atr_sig,
                        "zone_rr_flags": z_flags,
                        "long_rr_at_market": rr_mkt,
                        "long_in_zone": gate_in["long_in_zone"],
                    }

                cursor.execute(
                    """
                    UPDATE watch_targets SET
                        signal_pack = ?,
                        fade = ?,
                        action_long = ?,
                        ext_z = ?,
                        atr_at_signal = ?,
                        zone_rr_flags = ?,
                        rr_at_market_at_signal = ?,
                        actionable = ?,
                        status = ?,
                        last_alert_type = ?,
                        raw_json = ?
                    WHERE ticker = ?
                    """,
                    (
                        sig_pack, fade_val, act_long, ext_z_val, atr_sig, z_flags,
                        rr_mkt, target_act, curr_status, last_alert, json.dumps(raw, default=str), ticker
                    )
                )

                # Also sync gate inputs into suggestions table if row exists
                cursor.execute(
                    """
                    UPDATE suggestions SET
                        signal_pack = ?,
                        fade = ?,
                        action_long = ?,
                        ext_z = ?,
                        atr_at_signal = ?,
                        rr_at_market_at_signal = ?
                    WHERE ticker = ? AND (date = ? OR date IS NULL)
                    """,
                    (sig_pack, fade_val, act_long, ext_z_val, atr_sig, rr_mkt, ticker, str(date_str)[:10])
                )
                updated += 1
            conn.commit()
    logger.info(f"[watch_manager] Backfilled gate inputs and re-evaluated actionability for {updated} watch targets.")
    return updated


def sync_active_suggestions_to_watch_targets(lookback_days: int = 21) -> int:
    """Automatically ensure all active PASS suggestions from the screener/cascade are registered in watch_targets
    (never the source='rule' triage baseline, which is written before deep research and is a control arm only)

    so the background WatchAlerts daemon continuously pulls live data, distances, and trigger states for them.
    """
    now = _now_iso()
    synced_count = 0
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            _sugg_cols = {c[1] for c in cursor.execute("PRAGMA table_info(suggestions)").fetchall()}
            bt_cols = ", s.breakout_target_1, s.breakout_target_2" if "breakout_target_1" in _sugg_cols else ""
            cursor.execute(
                f"""
                SELECT s.ticker, s.date, s.side, s.entry_low, s.entry_high, s.stop, s.target_1, s.target_2,
                       s.signal_pack, s.fade, s.action_long, s.ext_z, s.atr_at_signal, s.rr_at_market_at_signal,
                       s.verdict, s.setup_lane, s.source{bt_cols}
                FROM suggestions s
                WHERE s.gate_status = 'PASS' AND COALESCE(s.source, '') != 'rule'
                  AND s.date >= date('now', '-' || ? || ' days')
                  AND s.id = (
                      SELECT MAX(s2.id) FROM suggestions s2
                      WHERE s2.gate_status = 'PASS' AND COALESCE(s2.source, '') != 'rule' AND LOWER(s2.ticker) = LOWER(s.ticker)
                        AND s2.date >= date('now', '-' || ? || ' days')
                  )
                ORDER BY s.id DESC
                """,
                (lookback_days, lookback_days),
            )
            suggestions = [dict(r) for r in cursor.fetchall()]
            newer = "excluded.date > COALESCE(watch_targets.date, '')"
            # A same-date re-arbitration that FIXES the geometry (e.g. INVALIDATED -> valid RR_FLOOR_STOP
            # below the live price) must be able to revive the row; the last_price > stop guard below
            # still refuses to revive a genuinely breached plan.
            same_or_newer = "excluded.date >= COALESCE(watch_targets.date, '')"
            revived = (
                f"(watch_targets.status = 'EXPIRED' AND {newer}) OR (watch_targets.status = 'INVALIDATED' AND {same_or_newer} "
                "AND (watch_targets.last_price IS NULL OR watch_targets.last_price > excluded.tactical_stop))"
            )
            roll_identity = (
                f"(watch_targets.status != 'IN_TRADE' OR watch_targets.status IS NULL) AND ("
                f"({revived}) OR ({newer}) OR watch_targets.status IN ('UNRESEARCHED', 'WATCH') OR watch_targets.status IS NULL)"
            )

            for s in suggestions:
                t = s["ticker"].upper().strip()
                if not t:
                    continue
                verdict = s.get("verdict") or "PASS"
                side = str(s.get("side") or "LONG").upper()
                e_low = s.get("entry_low")
                e_high = s.get("entry_high")
                stop_val = s.get("stop")
                t1 = s.get("target_1")
                t2 = s.get("target_2")
                rsi2 = s.get("source") == "rsi2_scan"
                if rsi2:
                    if verdict != "ENTER" or stop_val is None:
                        continue
                    # Never place entry_zone_low $0.01 above stop (created 80 0.00-ATR stop traps like BLK/BRK.B/LIN):
                    # enforce >= 1.0x ATR (or >= 2%) buffer above stop, clamped <= entry_high.
                    _atr_s = float(s.get("atr_at_signal") or 0.0)
                    _eh_f = float(e_high or 0.0)
                    _st_f = float(stop_val)
                    _buf = max(_atr_s * 1.0, (_eh_f or _st_f) * 0.02)
                    if _eh_f > _st_f:
                        e_low = round(min(_eh_f, max(_st_f + _buf, _eh_f * 0.985)), 2)
                    else:
                        e_low = round(_st_f + _buf, 2)

                # Only an actionable verdict arms levels; a CASH_SKIP / WATCH (EVENT RISK) dossier is
                # explicitly NOT an order and must never be stored (or left) as an armed STALKING plan.
                # 'PASS' is the actionable gate marker on `suggestions.verdict`, so it arms like STALK.
                _v_up = str(verdict).upper()
                _st_new = ("IN_ZONE" if _v_up.startswith("ENTER") else
                           "STALKING" if _v_up in ("STALK", "ARMED", "PASS", "OK", "") else
                           "WATCH" if _v_up.startswith("WATCH") else
                           "SKIPPED_NO_PLAN")

                _c_date = str(s.get("date") or now[:10])[:10]
                _t_id = f"{t}_{_c_date}"
                try:
                    _exp_on = _add_trading_days(datetime.strptime(_c_date, "%Y-%m-%d").date())
                except ValueError:
                    _exp_on = None

                cursor.execute(
                    f"""
                    INSERT INTO watch_targets (
                        ticker, date, verdict, side, entry_zone_low, entry_zone_high, tactical_stop,
                        target_1, target_2, status, updated_at,
                        signal_pack, fade, action_long, ext_z, atr_at_signal, rr_at_market_at_signal,
                        thesis_id, created_date, expires_on
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        verdict = CASE WHEN watch_targets.verdict IS NULL OR watch_targets.verdict IN ('UNRESEARCHED', 'EXPIRED') THEN excluded.verdict ELSE watch_targets.verdict END,
                        entry_zone_low = CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.entry_zone_low ELSE COALESCE(excluded.entry_zone_low, watch_targets.entry_zone_low) END,
                        entry_zone_high = CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.entry_zone_high ELSE COALESCE(excluded.entry_zone_high, watch_targets.entry_zone_high) END,
                        tactical_stop = CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.tactical_stop ELSE COALESCE(excluded.tactical_stop, watch_targets.tactical_stop) END,
                        target_1 = CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.target_1 ELSE COALESCE(excluded.target_1, watch_targets.target_1) END,
                        target_2 = CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.target_2 ELSE COALESCE(excluded.target_2, watch_targets.target_2) END,
                        status = CASE 
                            WHEN watch_targets.status = 'IN_TRADE' THEN 'IN_TRADE'
                            WHEN watch_targets.status = 'EXPIRED' THEN CASE WHEN excluded.date > COALESCE(watch_targets.date, '') THEN excluded.status ELSE 'EXPIRED' END
                            WHEN watch_targets.status IN ('UNRESEARCHED', 'WATCH') OR watch_targets.status IS NULL THEN excluded.status
                            WHEN watch_targets.status = 'INVALIDATED' AND {same_or_newer} AND (watch_targets.last_price IS NULL OR watch_targets.last_price > excluded.tactical_stop) THEN excluded.status
                            WHEN watch_targets.status IN ('STALKING', 'IN_ZONE') AND excluded.status IN ('SKIPPED_NO_PLAN', 'WATCH') THEN excluded.status
                            ELSE watch_targets.status 
                        END,
                        thesis_id = CASE WHEN {roll_identity} THEN excluded.thesis_id ELSE COALESCE(NULLIF(watch_targets.thesis_id, ''), excluded.thesis_id) END,
                        created_date = CASE WHEN {roll_identity} THEN excluded.created_date ELSE COALESCE(NULLIF(watch_targets.created_date, ''), excluded.created_date) END,
                        expires_on = CASE WHEN {roll_identity} THEN excluded.expires_on ELSE COALESCE(NULLIF(watch_targets.expires_on, ''), excluded.expires_on) END,
                        is_active = CASE WHEN {revived} THEN 1 ELSE watch_targets.is_active END,
                        date = CASE WHEN excluded.date > COALESCE(watch_targets.date, '') THEN excluded.date ELSE watch_targets.date END,
                        signal_pack = COALESCE(excluded.signal_pack, watch_targets.signal_pack),
                        fade = COALESCE(excluded.fade, watch_targets.fade),
                        action_long = COALESCE(excluded.action_long, watch_targets.action_long),
                        ext_z = COALESCE(excluded.ext_z, watch_targets.ext_z),
                        atr_at_signal = COALESCE(excluded.atr_at_signal, watch_targets.atr_at_signal),
                        rr_at_market_at_signal = COALESCE(excluded.rr_at_market_at_signal, watch_targets.rr_at_market_at_signal),
                        updated_at = excluded.updated_at
                    """,
                    (
                        t, s.get("date"), verdict, side, e_low, e_high, stop_val,
                        t1, t2, _st_new, now,
                        s.get("signal_pack"), s.get("fade"), s.get("action_long"), s.get("ext_z"), s.get("atr_at_signal"), s.get("rr_at_market_at_signal"),
                        _t_id, _c_date, _exp_on
                    ),
                )
                if s.get("breakout_target_1"):
                    cursor.execute(
                        "UPDATE watch_targets SET breakout_target_1 = ?, breakout_target_2 = ? "
                        "WHERE ticker = ? AND date = ? AND status != 'IN_TRADE'",
                        (s.get("breakout_target_1"), s.get("breakout_target_2"), t, s["date"]),
                    )
                if rsi2:
                    d = date.fromisoformat(str(s["date"])[:10]) + timedelta(days=1)
                    while d.weekday() >= 5:
                        d += timedelta(days=1)
                    cursor.execute(
                        "UPDATE watch_targets SET expires_on = ? WHERE ticker = ? AND date = ? AND status != 'IN_TRADE'",
                        (d.isoformat(), t, s["date"]),
                    )
                synced_count += 1
            conn.commit()
    return synced_count


def sweep_expired_watch_targets(days: int = 21, as_of_date: Optional[str] = None) -> int:
    """Expire STALKING and IN_ZONE targets older than `days` trading days or past `expires_on`."""
    now = _now_iso()
    today_dt = datetime.strptime(as_of_date[:10], "%Y-%m-%d").date() if as_of_date else datetime.now().date()
    today_str = today_dt.strftime("%Y-%m-%d")

    expired_count = 0
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT ticker, date, created_date, expires_on, status 
                FROM watch_targets 
                WHERE status IN ('STALKING', 'IN_ZONE', 'WATCH')
                """
            )
            rows = cursor.fetchall()
            for r in rows:
                ticker = r["ticker"]
                exp_on = r["expires_on"]
                created_d_str = r["created_date"] or r["date"]
                is_expired = False

                if exp_on and today_str > str(exp_on)[:10]:
                    is_expired = True
                elif created_d_str:
                    try:
                        c_dt = datetime.strptime(str(created_d_str)[:10], "%Y-%m-%d").date()
                        t_days = 0
                        cur = c_dt
                        while cur < today_dt:
                            cur += timedelta(days=1)
                            if cur.weekday() < 5:
                                t_days += 1
                        if t_days >= days:
                            is_expired = True
                    except Exception:
                        pass

                if is_expired:
                    # A NEXT_OPEN / RSI2 setup whose order already filled in suggested_trades_audit
                    # is IN_TRADE, not expired: promote it instead of killing a live position.
                    aud_fill = None
                    filled_aud = False
                    try:
                        aud_row = cursor.execute(
                            "SELECT entry_price FROM suggested_trades_audit WHERE ticker = ? AND date = ? AND status = 'IN_TRADE' ORDER BY is_primary DESC LIMIT 1",
                            (ticker, r["date"]),
                        ).fetchone()
                        if aud_row is not None:
                            filled_aud = True
                            aud_fill = float(aud_row[0]) if aud_row[0] and float(aud_row[0]) > 0 else None
                    except Exception:
                        filled_aud = False
                    if filled_aud:
                        cursor.execute(
                            "UPDATE watch_targets SET status = 'IN_TRADE', fill_price = COALESCE(fill_price, ?), expires_on = NULL, updated_at = ? WHERE ticker = ? AND date = ?",
                            (aud_fill, now, ticker, r["date"]),
                        )
                        continue
                    cursor.execute(
                        """
                        UPDATE watch_targets 
                        SET status = 'EXPIRED', is_active = 0, is_actionable_now = 0, updated_at = ?
                        WHERE ticker = ? AND date = ? AND status IN ('STALKING', 'IN_ZONE', 'WATCH')
                        """,
                        (now, ticker, r["date"]),
                    )
                    cursor.execute(
                        """
                        INSERT INTO watch_alerts (ticker, date, trigger_type, message, spot_price, triggered_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ticker.upper(),
                            today_str,
                            "THESIS_EXPIRED",
                            f"[{ticker}] Stalking/In-Zone thesis expired after {days} trading days.",
                            0.0,
                            now,
                        ),
                    )
                    expired_count += 1
            # Terminal rows keep their status but leave the live ledger once their window passes;
            # update_target_live_state sets a terminal status without clearing is_active.
            cutoff = today_dt
            for _ in range(days):
                cutoff -= timedelta(days=1)
                while cutoff.weekday() >= 5:
                    cutoff -= timedelta(days=1)
            cursor.execute(
                """
                UPDATE watch_targets SET is_active = 0, is_actionable_now = 0, updated_at = ?
                WHERE is_active = 1 AND status IN (
                    'TARGET_HIT', 'COMPLETED', 'INVALIDATED', 'STOP_BREACHED', 'STOPPED', 'EXPIRED', 'REJECTED_BY_GATE')
                  AND COALESCE(NULLIF(created_date, ''), date) <= ?
                """,
                (now, cutoff.isoformat()),
            )
            deactivated = cursor.rowcount
            if expired_count > 0 or deactivated > 0:
                conn.commit()
                try:
                    from src.ui.routes.watchlist import _WATCH_TARGETS_CACHE

                    _WATCH_TARGETS_CACHE.clear()
                except Exception:
                    pass
                logger.info(f"[watch_manager] Swept and marked {expired_count} watch targets as EXPIRED.")
    return expired_count


def get_active_watch_targets() -> List[Dict[str, Any]]:
    """Return all active watch targets that are not terminated.

    MISSED_RUNAWAY is NOT terminal (plan/no-lost-movers, B3): a name that ran away is
    re-scored at market and re-queued, so rows still carrying that legacy status must
    come back into the armed set instead of sitting dead until the 21-day sweep.
    """
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """
                    SELECT * FROM watch_targets 
                    WHERE status IN ('STALKING', 'IN_ZONE', 'IN_TRADE', 'TESTING_SUPPORT', 'MISSED_RUNAWAY', 'WATCH')
                      AND (verdict IS NULL OR verdict != 'REJECTED_BY_GATE')
                    ORDER BY date DESC,
                             CASE status WHEN 'IN_TRADE' THEN 1 WHEN 'IN_ZONE' THEN 2 ELSE 3 END,
                             distance_to_entry_pct
                    """
                )
            except sqlite3.OperationalError as e:
                if "no such table" in str(e).lower():
                    init_watch_db()
                    cursor.execute(
                        """
                        SELECT * FROM watch_targets 
                        WHERE status IN ('STALKING', 'IN_ZONE', 'IN_TRADE', 'TESTING_SUPPORT', 'MISSED_RUNAWAY', 'WATCH')
                          AND (verdict IS NULL OR verdict != 'REJECTED_BY_GATE')
                        ORDER BY date DESC,
                                 CASE status WHEN 'IN_TRADE' THEN 1 WHEN 'IN_ZONE' THEN 2 ELSE 3 END,
                                 distance_to_entry_pct
                        """
                    )
                else:
                    raise
            rows = cursor.fetchall()
            return [dict(r) for r in rows]


def get_all_watch_targets() -> List[Dict[str, Any]]:
    """Return all watch targets."""
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT * FROM watch_targets ORDER BY date DESC")
            except sqlite3.OperationalError as e:
                if "no such table" in str(e).lower():
                    init_watch_db()
                    cursor.execute("SELECT * FROM watch_targets ORDER BY date DESC")
                else:
                    raise
            rows = cursor.fetchall()
            return [dict(r) for r in rows]


def update_target_live_state(
    ticker: str,
    live_price: float,
    status: str,
    distance_to_entry_pct: Optional[float] = None,
    alert_type: Optional[str] = None,
    is_actionable_now: Optional[int] = None,
    evaluation_verdict: Optional[str] = None,
    fill_price: Optional[float] = None,
) -> None:
    """Update live price, distance, status, alert state, and actionability for a ticker."""
    now = _now_iso()
    status_upper = (status or "").upper()
    # B3: MISSED_RUNAWAY is no longer terminal. A name that ran away from its zone
    # is re-scored at market (RUNNING_ACTIONABLE / RUNNING_NO_ROOM) and re-queued
    # for local triage, so it must stay a live, armed row.
    terminal_statuses = (
        "TARGET_HIT", "COMPLETED", "INVALIDATED", "STOP_BREACHED",
        "STOPPED", "EXPIRED", "REJECTED_BY_GATE"
    )
    if status_upper in terminal_statuses:
        if is_actionable_now is None:
            is_actionable_now = 0
        if evaluation_verdict is None:
            evaluation_verdict = "TARGET_HIT" if "TARGET" in status_upper else "STAND_ASIDE"

    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            query_parts = ["last_price = ?", "status = ?", "distance_to_entry_pct = ?", "updated_at = ?"]
            params: list = [live_price, status, distance_to_entry_pct, now]
            eff_fill = fill_price if (fill_price is not None and float(fill_price) > 0) else (live_price if (status_upper == "IN_TRADE" and live_price and float(live_price) > 0) else None)
            if eff_fill is not None:
                query_parts.append("fill_price = COALESCE(fill_price, ?)")
                params.append(round(float(eff_fill), 2))
            if alert_type:
                query_parts.extend(["last_alert_type = ?", "last_alert_at = ?"])
                params.extend([alert_type, now])
            if is_actionable_now is not None:
                query_parts.append("is_actionable_now = ?")
                params.append(is_actionable_now)
            if evaluation_verdict is not None:
                query_parts.append("evaluation_verdict = ?")
                params.append(evaluation_verdict)
            params.append(ticker.upper())
            # An evaluation that is not itself terminal must not revive an EXPIRED row: coverage
            # names are evaluated whether or not their thesis row is live, and reviving it made
            # the sweep re-expire it (and re-emit THESIS_EXPIRED) every cycle.
            guard = "" if status_upper in terminal_statuses else " AND status != 'EXPIRED'"
            cursor.execute(
                f"UPDATE watch_targets SET {', '.join(query_parts)} WHERE ticker = ?{guard}",
                params,
            )
            conn.commit()


def persist_recalibrated_layers(
    ticker: str,
    layers: Dict[str, Any],
    *,
    tactical_stop: Optional[float] = None,
    target_1: Optional[float] = None,
    fill_price: Optional[float] = None,
    quantity: Optional[float] = None,
    status: Optional[str] = None,
) -> bool:
    """Atomically persist recalibrated tranche state, ratcheted stop, blended target, and fill basis."""
    sym = str(ticker or "").strip().upper()
    if not sym or not isinstance(layers, dict):
        return False
    now = _now_iso()
    with _db_lock:
        with _get_connection() as conn:
            cur = conn.cursor()
            row = cur.execute("SELECT raw_json, tactical_stop, target_1 FROM watch_targets WHERE ticker = ?", (sym,)).fetchone()
            if not row:
                return False
            try:
                raw = json.loads(row["raw_json"]) if row["raw_json"] else {}
            except Exception:
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            sp = raw.get("shares_plan") if isinstance(raw.get("shares_plan"), dict) else {}
            sp["layers"] = layers
            eff_stop = float(tactical_stop) if tactical_stop and float(tactical_stop) > 0 else float(layers.get("stop") or row["tactical_stop"] or 0.0)
            eff_t1 = float(target_1) if target_1 and float(target_1) > 0 else float(layers.get("target_1") or row["target_1"] or 0.0)
            if eff_stop > 0:
                sp["tactical_stop"] = round(eff_stop, 2)
            if eff_t1 > 0:
                sp["target_1"] = round(eff_t1, 2)
            raw["shares_plan"] = sp
            parts = ["raw_json = ?", "updated_at = ?"]
            params: list = [json.dumps(raw, default=str), now]
            if eff_stop > 0:
                parts.extend(["tactical_stop = ?", "invalidation_price = ?"])
                params.extend([round(eff_stop, 2), round(eff_stop, 2)])
            if eff_t1 > 0:
                parts.append("target_1 = ?")
                params.append(round(eff_t1, 2))
            if fill_price is not None and float(fill_price) > 0:
                parts.append("fill_price = ?")
                params.append(round(float(fill_price), 2))
            if quantity is not None and float(quantity) > 0:
                parts.append("quantity = ?")
                params.append(float(quantity))
            if status:
                parts.append("status = ?")
                params.append(str(status).upper())
            params.append(sym)
            cur.execute(f"UPDATE watch_targets SET {', '.join(parts)} WHERE ticker = ?", params)
            conn.commit()
            return True


def log_trigger_alert(ticker: str, trigger_type: str, message: str, spot_price: float) -> None:
    """Log an alert event to the watch_alerts audit log."""
    init_watch_db()
    now = _now_iso()
    date_str = datetime.now().strftime("%Y-%m-%d")
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO watch_alerts (ticker, date, trigger_type, message, spot_price, triggered_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ticker.upper(), date_str, trigger_type, message, spot_price, now),
            )
            conn.commit()
    logger.info(f"🚨 [WATCH ALERT] [{ticker}] {trigger_type}: {message} (Price: ${spot_price:.2f})")


def has_level_alert_today(ticker: str, trigger_type: str, date_str: str) -> bool:
    """Per-(ticker, level, day) dedupe for the level engine (plan/no-lost-movers, A4).

    One alert per level per day. Level trigger types are ``LEVEL_<KIND>`` plus the
    B re-score outcomes (RUNNING_ACTIONABLE / RUNNING_NO_ROOM / TARGET_HIT_NO_FILL) —
    kept distinct from the entry triggers so the existing COUNT queries and the
    missed-moves desk rows stay parseable.
    """
    init_watch_db()
    with _db_lock:
        with _get_connection() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM watch_alerts WHERE ticker = ? AND trigger_type = ? AND date = ?",
                (ticker.upper(), trigger_type, str(date_str)[:10]),
            ).fetchone()[0] > 0


def get_last_alerts_for(tickers: List[str]) -> Dict[str, Dict[str, Any]]:
    """The most recent watch alert per ticker, in one query.

    The missed-moves scorecard shows the root-cause reason PLUS whether an alert was
    actually sent for that name (plan/no-lost-movers, Live verification); one batched
    query keeps that off the per-row path.
    """
    syms = [t.upper() for t in tickers if t]
    if not syms:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    init_watch_db()
    with _db_lock:
        with _get_connection() as conn:
            for sym in syms:
                row = conn.execute(
                    "SELECT ticker, date, trigger_type, message, spot_price, triggered_at "
                    "FROM watch_alerts WHERE ticker = ? ORDER BY triggered_at DESC, rowid DESC LIMIT 1",
                    (sym,),
                ).fetchone()
                if row:
                    out[sym] = dict(row)
    return out


def get_last_alert_for(ticker: str) -> Optional[Dict[str, Any]]:
    """The most recent watch alert logged for a ticker, or None."""
    return get_last_alerts_for([ticker]).get(ticker.upper())


def get_recent_alerts(limit: int = 50) -> List[Dict[str, Any]]:
    """Return the most recent alert events."""
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM watch_alerts ORDER BY id DESC LIMIT ?", (limit,)
            )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]


def upsert_superforecasting_prediction(p: Dict[str, Any]) -> None:
    """Insert or update a superforecasting prediction."""
    now = _now_iso()
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO superforecasting_audits (
                    ticker, report_date, model_type, horizon_days, target_date,
                    event_description, predicted_probability, actual_outcome,
                    brier_score, evaluation_price, evaluated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, report_date, model_type, horizon_days, event_description) DO UPDATE SET
                    predicted_probability = excluded.predicted_probability,
                    actual_outcome = COALESCE(superforecasting_audits.actual_outcome, excluded.actual_outcome),
                    brier_score = COALESCE(superforecasting_audits.brier_score, excluded.brier_score),
                    evaluation_price = COALESCE(superforecasting_audits.evaluation_price, excluded.evaluation_price),
                    evaluated_at = COALESCE(superforecasting_audits.evaluated_at, excluded.evaluated_at)
                """,
                (
                    p["ticker"].upper(),
                    p["report_date"],
                    p["model_type"],
                    int(p["horizon_days"]),
                    p["target_date"],
                    p["event_description"],
                    float(p["predicted_probability"]),
                    p.get("actual_outcome"),
                    p.get("brier_score"),
                    p.get("evaluation_price"),
                    p.get("evaluated_at"),
                    now,
                ),
            )
            conn.commit()


def get_superforecasting_stats() -> Dict[str, Any]:
    """Calculate aggregate calibration stats and Brier scores by model type."""
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()

            # Model A (Proprietary Pine) stats
            cursor.execute(
                """
                SELECT 
                    COUNT(*) as total_predictions,
                    COUNT(CASE WHEN actual_outcome IS NOT NULL THEN 1 END) as resolved_predictions,
                    AVG(brier_score) as mean_brier_score,
                    AVG(CASE WHEN actual_outcome IS NOT NULL THEN (CASE WHEN (predicted_probability >= 0.5 AND actual_outcome = 1) OR (predicted_probability < 0.5 AND actual_outcome = 0) THEN 1.0 ELSE 0.0 END) ELSE NULL END) as directional_accuracy,
                    AVG(CASE WHEN actual_outcome IS NOT NULL THEN (CASE WHEN actual_outcome = 1 THEN 1.0 ELSE 0.0 END) ELSE NULL END) as actual_hit_rate
                FROM superforecasting_audits
                WHERE model_type = 'MODEL_A_PINE'
                """
            )
            row_a = cursor.fetchone()
            model_a_stats = {
                "total": row_a["total_predictions"] if row_a else 0,
                "resolved": row_a["resolved_predictions"] if row_a else 0,
                "brier_score": round(row_a["mean_brier_score"], 4) if row_a and row_a["mean_brier_score"] is not None else 0.0,
                "accuracy_pct": round((row_a["actual_hit_rate"] if row_a and row_a["actual_hit_rate"] is not None else (row_a["directional_accuracy"] or 0.0)) * 100, 1) if row_a else 0.0,
                "directional_pct": round((row_a["directional_accuracy"] or 0.0) * 100, 1) if row_a else 0.0,
            }

            # Model B (Independent Quant) stats
            cursor.execute(
                """
                SELECT 
                    COUNT(*) as total_predictions,
                    COUNT(CASE WHEN actual_outcome IS NOT NULL THEN 1 END) as resolved_predictions,
                    AVG(brier_score) as mean_brier_score,
                    AVG(CASE WHEN actual_outcome IS NOT NULL THEN (CASE WHEN (predicted_probability >= 0.5 AND actual_outcome = 1) OR (predicted_probability < 0.5 AND actual_outcome = 0) THEN 1.0 ELSE 0.0 END) ELSE NULL END) as directional_accuracy,
                    AVG(CASE WHEN actual_outcome IS NOT NULL THEN (CASE WHEN actual_outcome = 1 THEN 1.0 ELSE 0.0 END) ELSE NULL END) as actual_hit_rate
                FROM superforecasting_audits
                WHERE model_type = 'MODEL_B_INDEPENDENT'
                """
            )
            row_b = cursor.fetchone()
            model_b_stats = {
                "total": row_b["total_predictions"] if row_b else 0,
                "resolved": row_b["resolved_predictions"] if row_b else 0,
                "brier_score": round(row_b["mean_brier_score"], 4) if row_b and row_b["mean_brier_score"] is not None else 0.0,
                "accuracy_pct": round((row_b["actual_hit_rate"] if row_b and row_b["actual_hit_rate"] is not None else (row_b["directional_accuracy"] or 0.0)) * 100, 1) if row_b else 0.0,
                "directional_pct": round((row_b["directional_accuracy"] or 0.0) * 100, 1) if row_b else 0.0,
            }

            # Brier skill vs the base rate. Raw Brier comparisons across the two models are invalid
            # when their outcome base rates differ (verified 2026-12-04: A events hit 78%, B events 84%,
            # and both models score WORSE than always predicting the base rate). Skill 0 = no better
            # than predicting the base rate constantly; positive = real calibration.
            for stats, model in ((model_a_stats, "MODEL_A_PINE"), (model_b_stats, "MODEL_B_INDEPENDENT")):
                row_br = cursor.execute(
                    "SELECT AVG(actual_outcome) FROM superforecasting_audits"
                    " WHERE model_type = ? AND actual_outcome IS NOT NULL", (model,)).fetchone()
                q = row_br[0] if row_br and row_br[0] is not None else None
                if q is not None and 0.0 < q < 1.0:
                    brier_base = q * (1.0 - q)
                    stats["base_rate"] = round(q, 4)
                    stats["brier_base_rate"] = round(brier_base, 4)
                    stats["brier_skill"] = round(1.0 - stats["brier_score"] / brier_base, 4) if brier_base else None
                else:
                    stats["base_rate"] = stats["brier_base_rate"] = stats["brier_skill"] = None

            # Paired comparison: only items BOTH models predicted and both resolved. As of 2026-12-04
            # this set is empty, which is itself the finding — the stats must say so rather than
            # letting readers compare raw Briers across disjoint event sets.
            cursor.execute(
                """
                SELECT a.ticker, a.report_date, a.horizon_days, a.target_date, a.event_description,
                       a.brier_score AS a_brier, b.brier_score AS b_brier
                FROM superforecasting_audits a
                JOIN superforecasting_audits b
                  ON a.ticker = b.ticker AND a.target_date = b.target_date
                 AND a.event_description = b.event_description AND a.model_type != b.model_type
                WHERE a.model_type = 'MODEL_A_PINE'
                  AND a.actual_outcome IS NOT NULL AND b.actual_outcome IS NOT NULL
                """
            )
            paired_rows = [dict(r) for r in cursor.fetchall()]
            if paired_rows:
                paired = {"n": len(paired_rows),
                          "a_mean_brier": round(sum(r["a_brier"] for r in paired_rows) / len(paired_rows), 4),
                          "b_mean_brier": round(sum(r["b_brier"] for r in paired_rows) / len(paired_rows), 4)}
            else:
                paired = {"n": 0, "note": "no shared resolved items; raw cross-model Brier comparison is invalid"}

            # Recent predictions list
            cursor.execute(
                """
                SELECT id, ticker, report_date, model_type, horizon_days, target_date,
                       event_description, predicted_probability, actual_outcome, brier_score, evaluated_at
                FROM superforecasting_audits
                ORDER BY id DESC LIMIT 20
                """
            )
            recent_rows = [dict(r) for r in cursor.fetchall()]

            return {
                "model_a": model_a_stats,
                "model_b": model_b_stats,
                "paired": paired,
                "recent_audits": recent_rows,
            }


def get_last_researched(ticker: str) -> Optional[Dict[str, Any]]:
    """Get last researched metrics for a ticker from last_researched table."""
    sym = ticker.strip().upper()
    if not sym:
        return None
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT * FROM last_researched WHERE ticker = ?", (sym,)
            ).fetchone()
            return dict(row) if row else None


def record_last_researched(
    ticker: str,
    date_str: str,
    action_code: int = 0,
    in_zone: int = 0,
    rr_at_market: float = 0.0,
    stop: float = 0.0,
    target: float = 0.0,
) -> None:
    """Record or update research state in last_researched table."""
    sym = ticker.strip().upper()
    if not sym:
        return
    now = _now_iso()
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO last_researched (
                    ticker, last_researched_date, action_code, in_zone, rr_at_market, stop, target, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    last_researched_date = excluded.last_researched_date,
                    action_code = excluded.action_code,
                    in_zone = excluded.in_zone,
                    rr_at_market = excluded.rr_at_market,
                    stop = excluded.stop,
                    target = excluded.target,
                    updated_at = excluded.updated_at
                """,
                (sym, date_str, int(action_code or 0), int(in_zone or 0), float(rr_at_market or 0.0), float(stop or 0.0), float(target or 0.0), now),
            )
            conn.commit()


def ensure_universe_prepopulated() -> int:
    """Pre-populate the tracked universe with the full Schwab 1000 constituents (~983 tickers).

    1. Loads the screener universe (Schwab 1000 + S&P 400/600 holdings, src/screener/universe.py) into
       `tracked_universe` -- universe storage, NOT `watch_targets`.
    2. Syncs any existing deep research reports from reports/ so researched tickers have their
       latest research timestamp, levels, verdict, conviction, and status, in `watch_targets`.
    3. Does NOT insert placeholder rows. Unresearched constituents belong to `tracked_universe`;
       `watch_targets` only holds rows with a real thesis.

    Returns the number of constituents tracked.
    """
    from src.screener.universe import load_constituents

    constituents = {
        sym: {"name": v["name"], "sector": ""} for sym, v in load_constituents().items()
    }
    if not constituents:
        logger.warning("Screener universe is empty")
        return 0

    # Extract all latest deep research reports from disk
    rep_root = config.BASE_DIR / "reports"
    reports_on_disk = {}
    if rep_root.exists():
        for d in sorted(rep_root.iterdir()):
            if not d.is_dir():
                continue
            d_str = d.name
            for f in d.glob("*_summary.md"):
                sym = f.name.replace("_summary.md", "").upper()
                mtime = f.stat().st_mtime
                if sym not in reports_on_disk or mtime > reports_on_disk[sym]["mtime"]:
                    reports_on_disk[sym] = {"date": d_str, "mtime": mtime}

    extracted_cards = {}
    if reports_on_disk:
        try:
            from src.ui.routes.research import extract_report_card
            for sym, meta in reports_on_disk.items():
                card = extract_report_card(meta["date"], sym)
                if card:
                    extracted_cards[sym] = card
        except Exception as e:
            logger.warning(f"Error extracting report cards for universe prepopulation: {e}")

    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            existing_rows = {r["ticker"]: dict(r) for r in cursor.execute("SELECT * FROM watch_targets").fetchall()}

            # Upsert all researched cards
            for sym, card in extracted_cards.items():
                date_str = card.get("date") or ""
                verdict = (card.get("verdict") or "STALK").upper()
                conviction = card.get("conviction") or 5
                ez = card.get("entry_zone") or [None, None]
                ez_low = ez[0] if len(ez) > 0 else None
                ez_high = ez[1] if len(ez) > 1 else None
                stop = card.get("tactical_stop")
                t1 = card.get("target_1")
                t2 = card.get("target_2")
                opt = card.get("options_summary") or ""
                res_time = card.get("researched_at") or f"{date_str}T12:00:00"
                # Only an actionable verdict arms levels: a CASH_SKIP / WATCH (EVENT RISK) dossier is
                # explicitly NOT an order and must never appear as an armed STALKING plan.
                _v_up = str(verdict).upper()
                status = ("IN_ZONE" if _v_up.startswith("ENTER") else
                          "STALKING" if _v_up in ("STALK", "ARMED") else
                          "WATCH" if _v_up.startswith("WATCH") else
                          "SKIPPED_NO_PLAN")

                if sym in existing_rows:
                    old_st = existing_rows[sym].get("status")
                    if old_st in ("IN_TRADE", "TARGET_HIT", "MISSED_RUNAWAY", "STOP_BREACHED"):
                        status = old_st

                # Never insert a bare card: embed the contract payload from disk when it exists, so
                # options_menu / shares_plan survive pre-population instead of leaving raw_json NULL.
                raw_payload = None
                for cand in (rep_root / date_str / f"{sym}_watch_levels.json",
                             rep_root / date_str / f"{sym}_report.json"):
                    if cand.exists():
                        try:
                            raw_payload = json.loads(cand.read_text(encoding="utf-8"))
                            break
                        except Exception:
                            continue
                raw_str = json.dumps(raw_payload, default=str) if isinstance(raw_payload, dict) else None
                if not opt and isinstance(raw_payload, dict):
                    try:
                        from src.logic.options_menu import promote_primary_option

                        opt = (promote_primary_option(raw_payload.get("options_menu") or {},
                                                      side=str(raw_payload.get("side") or "LONG")).get("summary") or "")
                    except Exception:
                        pass

                card_side = str(card.get("side") or (raw_payload or {}).get("side") or "LONG").upper()
                if card_side not in ("LONG", "SHORT"):
                    card_side = "LONG"
                cursor.execute(
                    """
                    INSERT INTO watch_targets (
                        ticker, date, verdict, conviction, actionable, side,
                        entry_type, entry_zone_low, entry_zone_high, tactical_stop,
                        target_1, target_2, options_summary, status, updated_at, is_active, raw_json
                    ) VALUES (?, ?, ?, ?, 1, ?, 'LIMIT', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        date=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.date ELSE excluded.date END,
                        verdict=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.verdict ELSE excluded.verdict END,
                        conviction=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.conviction ELSE excluded.conviction END,
                        side=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.side ELSE excluded.side END,
                        entry_zone_low=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.entry_zone_low ELSE COALESCE(excluded.entry_zone_low, watch_targets.entry_zone_low) END,
                        entry_zone_high=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.entry_zone_high ELSE COALESCE(excluded.entry_zone_high, watch_targets.entry_zone_high) END,
                        tactical_stop=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.tactical_stop ELSE COALESCE(excluded.tactical_stop, watch_targets.tactical_stop) END,
                        target_1=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.target_1 ELSE COALESCE(excluded.target_1, watch_targets.target_1) END,
                        target_2=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.target_2 ELSE COALESCE(excluded.target_2, watch_targets.target_2) END,
                        options_summary=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.options_summary WHEN watch_targets.date != excluded.date THEN excluded.options_summary ELSE COALESCE(NULLIF(excluded.options_summary, ''), watch_targets.options_summary) END,
                        options_structure=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.options_structure WHEN watch_targets.date != excluded.date THEN NULL ELSE watch_targets.options_structure END,
                        options_actionable=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.options_actionable WHEN watch_targets.date != excluded.date THEN 0 ELSE watch_targets.options_actionable END,
                        evaluation_verdict=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.evaluation_verdict WHEN watch_targets.date != excluded.date THEN NULL ELSE watch_targets.evaluation_verdict END,
                        evaluation_playbook=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.evaluation_playbook WHEN watch_targets.date != excluded.date THEN NULL ELSE watch_targets.evaluation_playbook END,
                        evaluation_time=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.evaluation_time WHEN watch_targets.date != excluded.date THEN NULL ELSE watch_targets.evaluation_time END,
                        updated_at=excluded.updated_at,
                        raw_json=CASE WHEN watch_targets.status = 'IN_TRADE' THEN watch_targets.raw_json ELSE COALESCE(excluded.raw_json, watch_targets.raw_json) END,
                        is_active=1
                    """,
                    (sym, date_str, verdict, conviction, card_side, ez_low, ez_high, stop, t1, t2, opt, status, res_time, raw_str),
                )

            # Insert the constituents into the universe table. Nothing here touches
            # watch_targets, so a poller walking the universe can never create a thesis row.
            for sym, meta in constituents.items():
                cursor.execute(
                    """
                    INSERT INTO tracked_universe (ticker, name, sector, source, added_at)
                    VALUES (?, ?, ?, 'SCHWAB_1000', ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        name=excluded.name,
                        sector=excluded.sector,
                        source=excluded.source
                    """,
                    (sym, meta.get("name") or sym, meta.get("sector") or "", _now_iso()),
                )

            conn.commit()
            total = cursor.execute("SELECT count(1) FROM tracked_universe").fetchone()[0]
            logger.info(f"[WATCHLIST] Universe pre-populated. Total constituents tracked: {total}")
            return total


# One definition of "this row is universe storage, not a thesis". It was spelled four different
# ways: the migration predicate below (three fields, case-sensitive), the three read filters on
# status alone, and a Python `.upper()` check in the identity backfill. A row with
# status='UNRESEARCHED' but a real date therefore fell through all of them -- hidden from every
# read path, archived by nobody, backfilled by nobody -- and `count_placeholder_rows()` reported 0
# for a 'Unresearched' status the backfill still skipped. Everything below shares this one helper.
#
# `upper()` on both sides so the SQL and the Python check agree on case, and both spellings of the
# verdict ('UNMEASURED' from the old writer, 'UNRESEARCHED' from the production rows) match.
def placeholder_rows_sql(active_only: bool = True) -> str:
    """SQL fragment matching watch_targets rows that carry no thesis.

    Args:
        active_only: also require is_active. Read filters want it (an inactive row is excluded from
            the ledger either way); the archive wants every matching row regardless of is_active,
            so that a deactivated placeholder is still archived rather than stranded.
    """
    parts = [
        "(status IS NULL OR upper(status) = 'UNRESEARCHED')",
        "(verdict IS NULL OR upper(verdict) IN ('UNRESEARCHED', 'UNMEASURED'))",
        "(date IS NULL OR date = '')",
    ]
    if active_only:
        parts.append("(is_active IS NULL OR is_active = 1)")
    return " AND ".join(parts)


def is_placeholder_row(row: dict) -> bool:
    """Python mirror of placeholder_rows_sql(): same three fields, same case handling."""
    status = str(row.get("status") or "").strip().upper()
    verdict = str(row.get("verdict") or "").strip().upper()
    date = str(row.get("date") or "").strip()
    return (
        status in ("", "UNRESEARCHED")
        and verdict in ("", "UNRESEARCHED", "UNMEASURED")
        and date == ""
    )


PLACEHOLDER_ROW_PREDICATE = placeholder_rows_sql(active_only=False)


def count_placeholder_rows() -> int:
    """How many placeholder rows are in watch_targets right now (dry-run helper)."""
    init_watch_db()
    with _db_lock:
        with _get_connection() as conn:
            return conn.execute(
                f"SELECT count(1) FROM watch_targets WHERE {PLACEHOLDER_ROW_PREDICATE}"
            ).fetchone()[0]


def migrate_watch_target_placeholders(dry_run: bool = False) -> dict:
    """Move the 'UNRESEARCHED' constituent placeholders out of watch_targets.

    They were universe storage written into the thesis ledger: 844 rows, 85% of the row count on
    the Watchlist tab, one 1s job invocation per constituent per cycle, and no artifact produced.
    The universe itself is safe in `tracked_universe` (see `ensure_universe_prepopulated`); this
    clears the rows that predate that separation.

    Archive before delete, and idempotent: a ticker already present in the archive is never
    overwritten and never re-archived, so a second run reports zeros and touches nothing.
    """
    init_watch_db()
    now = _now_iso()
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(
                f"SELECT rowid AS id, * FROM watch_targets WHERE {PLACEHOLDER_ROW_PREDICATE}"
            ).fetchall()
            planned = [dict(r) for r in rows]
            if dry_run:
                return {
                    "planned": len(planned),
                    "archived": 0,
                    "deleted": 0,
                    "already_archived": 0,
                    "tickers": sorted(r["ticker"] for r in planned)[:20],
                }

            archived = 0
            already = 0
            for row in planned:
                cur = cursor.execute(
                    """
                    INSERT INTO watch_targets_backup_placeholders (ticker, archived_at, snapshot_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(ticker) DO NOTHING
                    """,
                    (row["ticker"], now, json.dumps(row, default=str)),
                )
                if cur.rowcount:
                    archived += 1
                else:
                    already += 1

            cursor.execute(f"DELETE FROM watch_targets WHERE {PLACEHOLDER_ROW_PREDICATE}")
            deleted = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else len(planned)
            conn.commit()

            remaining = cursor.execute(
                f"SELECT count(1) FROM watch_targets WHERE {PLACEHOLDER_ROW_PREDICATE}"
            ).fetchone()[0]
            ledger = cursor.execute("SELECT count(1) FROM watch_targets").fetchone()[0]

    result = {
        "planned": len(planned),
        "archived": archived,
        "already_archived": already,
        "deleted": deleted,
        "remaining_placeholders": remaining,
        "watch_targets_rows": ledger,
    }
    logger.info(f"[WATCHLIST] Placeholder migration: {result}")
    return result


def _add_trading_days(start_date) -> str:
    added = 0
    exp_cur = start_date
    while added < 5:
        exp_cur += timedelta(days=1)
        if exp_cur.weekday() < 5:
            added += 1
    return str(exp_cur.strftime("%Y-%m-%d"))


def backfill_watch_target_identity(dry_run: bool = False) -> dict:
    """Populate thesis_id / created_date / expires_on for rows written before those columns existed.

    watch_targets.thesis_id is the dedupe key -- the paper ledger and run_watch_alerts both join on
    (ticker, thesis_id) -- and in production it is 0/993 populated. A row without one therefore
    reads as a brand-new thesis on every pass, which is how one fresh thesis gets booked twice
    with conflicting outcomes, and why 856 rows look live-active while only 239 have ever had a
    filled paper trade.

    Derivation mirrors upsert_watch_target exactly, so a backfilled row and a freshly written row
    agree on identity:
        created_date = COALESCE(created_date, date, date(updated_at))
        thesis_id    = {TICKER}_{created_date}
        expires_on   = created_date + 5 trading days

    Idempotent: a row that already carries an identity is left untouched, so re-running changes
    nothing. Placeholder rows are skipped -- they are owned by migrate_watch_target_placeholders.
    """
    init_watch_db()
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            rows = cursor.execute(
                """
                SELECT rowid AS id, ticker, date, created_date, expires_on, thesis_id, updated_at, status
                FROM watch_targets
                """
            ).fetchall()

            updates = []
            skipped_placeholder = 0
            for r in rows:
                row = dict(r)
                # Same definition the migration and the read filters use, so a row cannot be
                # claimed as a placeholder by one pass and as a thesis by another.
                if is_placeholder_row(row):
                    skipped_placeholder += 1
                    continue
                if row.get("thesis_id"):
                    continue  # already identified; never churn an existing identity

                ticker = str(row.get("ticker") or "").strip().upper()
                if not ticker:
                    continue

                created = str(row.get("created_date") or "").strip()
                if not created:
                    created = str(row.get("date") or "").strip()
                if not created:
                    updated = str(row.get("updated_at") or "")
                    if updated.startswith("1970-01-01"):
                        updated = ""  # the placeholder sentinel, not a real thesis date
                    created = updated[:10]
                created = created[:10]
                if not created:
                    created = datetime.now().strftime("%Y-%m-%d")

                try:
                    start = datetime.strptime(created, "%Y-%m-%d").date()
                except ValueError:
                    continue
                expires = str(row.get("expires_on") or "") or _add_trading_days(start)

                updates.append((f"{ticker}_{created}", created, expires, row["id"]))

            if dry_run:
                return {
                    "planned": len(updates),
                    "updated": 0,
                    "skipped_placeholders": skipped_placeholder,
                    "sample": [u[0] for u in updates[:20]],
                }

            cursor.executemany(
                """
                UPDATE watch_targets
                SET thesis_id = ?, created_date = ?, expires_on = ?
                WHERE rowid = ?
                """,
                updates,
            )
            conn.commit()

            missing_after = cursor.execute(
                f"SELECT count(1) FROM watch_targets "
                f"WHERE (thesis_id IS NULL OR thesis_id = '') "
                f"AND NOT ({placeholder_rows_sql(active_only=False)})"
            ).fetchone()[0]
            identified = cursor.execute(
                "SELECT count(1) FROM watch_targets WHERE thesis_id IS NOT NULL AND thesis_id != ''"
            ).fetchone()[0]

    result = {
        "planned": len(updates),
        "updated": len(updates),
        "skipped_placeholders": skipped_placeholder,
        "missing_after": missing_after,
        "identified_rows": identified,
    }
    logger.info(f"[WATCHLIST] Identity backfill: {result}")
    return result


if __name__ == "__main__":
    import sys

    init_watch_db()
    if "--migrate-placeholders" in sys.argv:
        dry = "--dry-run" in sys.argv
        print(json.dumps(migrate_watch_target_placeholders(dry_run=dry), indent=2))
    elif "--backfill-identity" in sys.argv:
        dry = "--dry-run" in sys.argv
        print(json.dumps(backfill_watch_target_identity(dry_run=dry), indent=2))
    else:
        print(f"Universe constituents tracked: {ensure_universe_prepopulated()}")


