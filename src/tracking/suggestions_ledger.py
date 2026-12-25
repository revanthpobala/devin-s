"""
suggestions_ledger.py — Append-only suggestions ledger + honest 21-bar R scorer.

Phase 1 & 4: Append-only suggestions table in data/research_watch.db,
levels validated before persist, honest 21-bar R scoring, per-source attribution.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import statistics
from datetime import datetime
from typing import Any, Dict, List, Optional

from src.tracking.watch_manager import _get_connection, _db_lock, _now_iso

logger = logging.getLogger(__name__)

_SCHEMA_READY: set[str] = set()


def _compute_hash(
    ticker: str,
    date: str,
    source: str,
    entry_low: float = 0.0,
    entry_high: float = 0.0,
    stop: float = 0.0,
    target_1: float = 0.0,
    target_2: float = 0.0,
) -> str:
    raw = f"{ticker.upper()}:{date}:{source}:{entry_low:.4f}:{entry_high:.4f}:{stop:.4f}:{target_1:.4f}:{target_2:.4f}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def ensure_rejected_plans_schema(conn) -> None:
    """Create the rejected_plans audit table.

    Extracted from log_rejected_plan so the test schema template and the writer agree. When this
    DDL lived only inside the writer, the table appeared lazily on first rejection -- which meant a
    fresh database had no `rejected_plans` at all, and anything that reads or cleans that table
    (the fixture-row purge) failed on a table it assumed existed.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rejected_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            side TEXT,
            plan_json TEXT,
            reasons TEXT,
            logged_at TEXT
        )
    """)


def log_rejected_plan(ticker: str, date_str: str, plan: Dict[str, Any], reasons: List[str]) -> None:
    """Log level validation failures to the rejected_plans audit table."""
    try:
        with _db_lock:
            with _get_connection() as conn:
                cursor = conn.cursor()
                ensure_rejected_plans_schema(conn)
                cursor.execute(
                    "INSERT INTO rejected_plans (ticker, date, side, plan_json, reasons, logged_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        ticker.upper(),
                        date_str,
                        plan.get("side", "LONG"),
                        json.dumps(plan),
                        "; ".join(reasons),
                        _now_iso(),
                    ),
                )
                conn.commit()
    except Exception as e:
        logger.error(f"Failed to log rejected plan for {ticker}: {e}")


def ensure_suggestions_schema(conn: sqlite3.Connection) -> None:
    """Ensure suggestions table and all schema migration columns exist."""
    try:
        db_id = str(conn.execute("PRAGMA database_list").fetchone()[2] or ":memory:")
    except Exception:
        db_id = ":memory:"
    # Once-per-process: the ~30 ALTERs + rebuild checks only need to run on first touch.
    # Re-verify the table exists so a DB recreated in-process still gets migrated.
    if db_id in _SCHEMA_READY and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='suggestions'"
    ).fetchone():
        return
    cursor = conn.cursor()

    # Check if table exists and has old UNIQUE constraint or legacy DEFAULT 'PASS'
    row = cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='suggestions'").fetchone()
    needs_rebuild = False
    if row and row[0]:
        sql_def = row[0]
        if "UNIQUE(ticker, date, source, report_hash)" in sql_def or "DEFAULT 'PASS'" in sql_def or 'DEFAULT "PASS"' in sql_def:
            needs_rebuild = True

    if needs_rebuild:
        logger.info("[ledger] Rebuilding suggestions table to migrate UNIQUE constraint to (ticker, date, source)...")
        cols_info = cursor.execute("PRAGMA table_info(suggestions)").fetchall()
        existing_cols = [c[1] for c in cols_info]

        # Coalesce user fields before dedupe
        try:
            cursor.execute(
                """
                UPDATE suggestions AS s
                SET
                    taken = COALESCE((SELECT MAX(s2.taken) FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source), s.taken),
                    your_fill = COALESCE((SELECT s2.your_fill FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source AND s2.your_fill IS NOT NULL ORDER BY s2.id DESC LIMIT 1), s.your_fill),
                    notes = COALESCE((SELECT s2.notes FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source AND s2.notes IS NOT NULL AND s2.notes != '' ORDER BY s2.id DESC LIMIT 1), s.notes)
                WHERE id IN (
                    SELECT MAX(id) FROM suggestions GROUP BY ticker, date, source HAVING COUNT(*) > 1
                )
                """
            )
        except Exception as e_c:
            logger.debug(f"[ledger] Coalesce before rebuild warning: {e_c}")

        cursor.execute(
            """
            CREATE TABLE suggestions_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                source TEXT NOT NULL,
                report_hash TEXT,
                side TEXT NOT NULL DEFAULT 'LONG',
                entry_type TEXT DEFAULT 'LIMIT',
                entry_low REAL,
                entry_high REAL,
                breakout_level REAL,
                stop REAL,
                target_1 REAL,
                target_2 REAL,
                planned_rr REAL,
                atr_at_signal REAL,
                taken INTEGER DEFAULT 0,
                your_fill REAL,
                notes TEXT,
                is_modeled INTEGER DEFAULT 0,
                gate_status TEXT,
                gate_reasons TEXT,
                verdict TEXT,
                setup_lane TEXT,
                kind TEXT,
                rr_at_market_at_signal REAL,
                spot_at_signal REAL,
                lane_prior_win REAL,
                lane_prior_ev REAL,
                pb_funnel INTEGER,
                signal_pack REAL,
                fade REAL,
                ext_z REAL,
                stop_width_atr REAL,
                live_spot REAL,
                move_since_bar_pct REAL,
                scorer_version INTEGER DEFAULT 1,
                fill_date TEXT,
                fill_price REAL,
                exit_date TEXT,
                exit_price REAL,
                exit_reason TEXT,
                bars_held INTEGER,
                gross_r REAL,
                r_net REAL,
                mae_r REAL,
                scored_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )

        target_cols = [
            "id", "ticker", "date", "source", "report_hash", "side", "entry_type",
            "entry_low", "entry_high", "breakout_level", "stop", "target_1", "target_2",
            "planned_rr", "atr_at_signal", "taken", "your_fill", "notes", "is_modeled",
            "gate_status", "gate_reasons", "verdict", "setup_lane", "kind",
            "rr_at_market_at_signal", "spot_at_signal", "lane_prior_win", "lane_prior_ev",
            "pb_funnel", "signal_pack", "fade", "ext_z", "stop_width_atr",
            "live_spot", "move_since_bar_pct",
            "scorer_version", "fill_date", "fill_price", "exit_date", "exit_price",
            "exit_reason", "bars_held", "gross_r", "r_net", "mae_r", "scored_at", "created_at"
        ]
        common_cols = [c for c in target_cols if c in existing_cols]
        cols_str = ", ".join(common_cols)
        select_cols = [
            "COALESCE(created_at, datetime('now')) AS created_at" if c == "created_at" else c
            for c in common_cols
        ]
        select_str = ", ".join(select_cols)

        cursor.execute(
            f"""
            INSERT INTO suggestions_v2 ({cols_str})
            SELECT {select_str} FROM suggestions
            WHERE id IN (
                SELECT MAX(id) FROM suggestions GROUP BY ticker, date, source
            )
            """
        )
        cursor.execute("DROP TABLE suggestions")
        cursor.execute("ALTER TABLE suggestions_v2 RENAME TO suggestions")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sugg ON suggestions(ticker, date, source)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_gate_date ON suggestions(gate_status, date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_date ON suggestions(date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_exit ON suggestions(exit_reason, exit_date)")
        conn.commit()
        logger.info("[ledger] Table rebuild completed successfully with ux_sugg index.")
    else:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                date TEXT NOT NULL,
                source TEXT NOT NULL,
                report_hash TEXT,
                side TEXT NOT NULL DEFAULT 'LONG',
                entry_type TEXT DEFAULT 'LIMIT',
                entry_low REAL,
                entry_high REAL,
                breakout_level REAL,
                stop REAL,
                target_1 REAL,
                target_2 REAL,
                planned_rr REAL,
                atr_at_signal REAL,
                taken INTEGER DEFAULT 0,
                your_fill REAL,
                notes TEXT,
                is_modeled INTEGER DEFAULT 0,
                gate_status TEXT,
                gate_reasons TEXT,
                verdict TEXT,
                setup_lane TEXT,
                kind TEXT,
                rr_at_market_at_signal REAL,
                spot_at_signal REAL,
                lane_prior_win REAL,
                lane_prior_ev REAL,
                pb_funnel INTEGER,
                signal_pack REAL,
                fade REAL,
                action_long INTEGER,
                ext_z REAL,
                stop_width_atr REAL,
                live_spot REAL,
                move_since_bar_pct REAL,
                scorer_version INTEGER DEFAULT 1,
                fill_date TEXT,
                fill_price REAL,
                exit_date TEXT,
                exit_price REAL,
                exit_reason TEXT,
                bars_held INTEGER,
                gross_r REAL,
                r_net REAL,
                mae_r REAL,
                scored_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )

        # In no-rebuild path, dedupe existing duplicates with coalesce before creating unique index
        try:
            cursor.execute(
                """
                UPDATE suggestions AS s
                SET
                    taken = COALESCE((SELECT MAX(s2.taken) FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source), s.taken),
                    your_fill = COALESCE((SELECT s2.your_fill FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source AND s2.your_fill IS NOT NULL ORDER BY s2.id DESC LIMIT 1), s.your_fill),
                    notes = COALESCE((SELECT s2.notes FROM suggestions s2 WHERE s2.ticker = s.ticker AND s2.date = s.date AND s2.source = s.source AND s2.notes IS NOT NULL AND s2.notes != '' ORDER BY s2.id DESC LIMIT 1), s.notes)
                WHERE id IN (
                    SELECT MAX(id) FROM suggestions GROUP BY ticker, date, source HAVING COUNT(*) > 1
                )
                """
            )
            cursor.execute(
                """
                DELETE FROM suggestions
                WHERE id NOT IN (
                    SELECT MAX(id) FROM suggestions GROUP BY ticker, date, source
                )
                """
            )
        except Exception as e_d:
            logger.debug(f"[ledger] Coalesce before unique index warning: {e_d}")

        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sugg ON suggestions(ticker, date, source)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_date ON suggestions(date)")

        for col_def in [
            ("gate_status", "TEXT"),
            ("gate_reasons", "TEXT"),
            ("verdict", "TEXT"),
            ("setup_lane", "TEXT"),
            ("kind", "TEXT"),
            ("atr_at_signal", "REAL"),
            ("rr_at_market_at_signal", "REAL"),
            ("spot_at_signal", "REAL"),
            ("lane_prior_win", "REAL"),
            ("lane_prior_ev", "REAL"),
            ("pb_funnel", "INTEGER"),
            ("signal_pack", "REAL"),
            ("fade", "REAL"),
            ("action_long", "INTEGER"),
            ("ext_z", "REAL"),
            ("stop_width_atr", "REAL"),
            ("scorer_version", "INTEGER DEFAULT 1"),
            ("fill_date", "TEXT"),
            ("fill_price", "REAL"),
            ("exit_date", "TEXT"),
            ("exit_price", "REAL"),
            ("exit_reason", "TEXT"),
            ("bars_held", "INTEGER"),
            ("gross_r", "REAL"),
            ("r_net", "REAL"),
            ("mae_r", "REAL"),
            ("scored_at", "TEXT"),
            ("live_spot", "REAL"),
            ("move_since_bar_pct", "REAL"),
            ("breakout_target_1", "REAL"),
            ("breakout_target_2", "REAL"),
            ("judge_verdict", "TEXT"),
            ("macro_regime", "TEXT"),
            ("intraday_regime", "TEXT"),
            ("spy_gex_regime", "TEXT"),
            ("spy_above_ema20", "INTEGER"),
            ("options_flow_sentiment", "TEXT"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE suggestions ADD COLUMN {col_def[0]} {col_def[1]}")
            except Exception:
                pass

        # Indexes on migrated columns must run after the ALTERs above: a legacy
        # table lacks gate_status/exit_reason/exit_date until they are added.
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_gate_date ON suggestions(gate_status, date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_exit ON suggestions(exit_reason, exit_date)")

    # One-time migration for legacy rows
    try:
        uv = cursor.execute("PRAGMA user_version").fetchone()[0]
        if uv < 2:
            cursor.execute(
                """
                UPDATE suggestions
                SET gate_status = 'LEGACY_UNGATED', verdict = NULL, kind = NULL
                WHERE scorer_version IS NULL OR scorer_version < 2
                """
            )
            cursor.execute("PRAGMA user_version = 2")
            conn.commit()
            logger.info("[ledger] Applied one-time legacy migration: user_version = 2.")
        if uv < 3:
            # Rows stamped PASS that were never tradeable: shadow lanes and skip/watch
            # verdicts. Scoped to gate_status='PASS' only -- REJECTED_BY_GATE rows keep
            # the gate's counterfactual record untouched.
            cursor.execute(
                """
                UPDATE suggestions
                SET gate_status = 'WATCH_SHADOW'
                WHERE gate_status = 'PASS'
                  AND (setup_lane = 'WATCH_SHADOW'
                       OR verdict IN ('CASH_SKIP', 'WATCH (EVENT RISK)'))
                """
            )
            cursor.execute("PRAGMA user_version = 3")
            conn.commit()
            logger.info("[ledger] Applied shadow/skip gate cleanup: user_version = 3.")
    except Exception as e:
        logger.debug(f"[ledger] Migration check error: {e}")

    _SCHEMA_READY.add(db_id)


def append_suggestion(data: Dict[str, Any]) -> int:
    """Append a suggestion row to data/research_watch.db suggestions table.
    
    Levels are frozen at insert.
    Deduplicates on (ticker, date, source) with last-write-wins semantics for plan fields only.
    Never overwrites taken, your_fill, notes.
    Clears outcome fields when levels change.
    """
    ticker = data.get("ticker", "").strip().upper()
    if not ticker:
        raise ValueError("ticker is required")

    date_str = data.get("date") or datetime.now().strftime("%Y-%m-%d")
    side = str(data.get("side", "LONG")).upper()
    source = data.get("source", "research")

    shares_plan = data.get("shares_plan") or {}
    entry_type = data.get("entry_type") or shares_plan.get("entry_type") or "LIMIT"

    def _to_num(val: Any, allow_negative: bool = False) -> Optional[float]:
        if val is None or val == "" or val == "N/A":
            return None
        try:
            f = float(val)
            if not allow_negative and f < 0:
                return None
            return f
        except (ValueError, TypeError):
            return None

    entry_low = _to_num(data.get("entry_low") or data.get("entry_zone_low") or shares_plan.get("entry_low") or shares_plan.get("entry_zone_low"))
    entry_high = _to_num(data.get("entry_high") or data.get("entry_zone_high") or shares_plan.get("entry_high") or shares_plan.get("entry_zone_high"))
    breakout_level = _to_num(data.get("breakout_level") or shares_plan.get("breakout_level"))
    stop = _to_num(data.get("stop") or data.get("tactical_stop") or shares_plan.get("stop") or shares_plan.get("tactical_stop"))
    target_1 = _to_num(data.get("target_1") or shares_plan.get("target_1"))
    target_2 = _to_num(data.get("target_2") or shares_plan.get("target_2"))
    planned_rr = _to_num(data.get("planned_rr") or shares_plan.get("rr_ratio"))
    atr_at_signal = _to_num(data.get("atr_at_signal"))
    taken = 1 if data.get("taken") else 0
    your_fill = _to_num(data.get("your_fill"))
    is_modeled = 1 if data.get("is_modeled") else 0

    verdict = data.get("verdict")
    setup_lane = data.get("setup_lane")
    kind = data.get("kind")
    spot_at_signal = _to_num(data.get("spot_at_signal") or data.get("spot") or data.get("price"))
    rr_at_market_at_signal = _to_num(data.get("rr_at_market_at_signal") or data.get("rr_at_market") or data.get("long_rr_at_market"))
    lane_prior_win = _to_num(data.get("lane_prior_win"))
    lane_prior_ev = _to_num(data.get("lane_prior_ev"), allow_negative=True)
    signal_pack = _to_num(data.get("signal_pack"))
    fade = _to_num(data.get("fade"))
    ext_z = _to_num(data.get("ext_z"), allow_negative=True)
    stop_width_atr = _to_num(data.get("stop_width_atr"))
    # Signal Pack PB-funnel bit. None stays NULL -- never backfilled, so a pre-PB row can never
    # masquerade as a measured no-PB row.
    pb_raw = data.get("pb_funnel")
    pb_funnel = None if pb_raw is None else (1 if pb_raw in (1, 1.0, True) else 0)
    gate_status = data.get("gate_status")
    gate_reasons = data.get("gate_reasons")
    notes = data.get("notes") or data.get("triage_reason") or ""

    live_spot = _to_num(data.get("live_spot"))
    move_since_bar_pct = _to_num(data.get("move_since_bar_pct"), allow_negative=True)
    report_hash = data.get("report_hash") or _compute_hash(
        ticker, date_str, source,
        entry_low or 0.0, entry_high or 0.0, stop or 0.0, target_1 or 0.0, target_2 or 0.0
    )

    # Snapshot regime/flow OUTSIDE _db_lock so live Schwab HTTP never stalls SQLite writers.
    _ctx = {"macro_regime": None, "intraday_regime": None, "spy_gex_regime": None,
            "spy_above_ema20": None, "options_flow_sentiment": None}
    try:
        from src.tracking.regime_snapshot import current_context
        _allow_live_flow = (
            source == "contract"
            and not data.get("options_flow_sentiment")
            and os.getenv("SUGGESTIONS_LIVE_FLOW", "1").lower() not in ("0", "false", "no")
        )
        _ctx.update(current_context(ticker, allow_live_flow=_allow_live_flow, date_str=date_str) or {})
    except Exception:
        pass
    _ctx = {k: (data[k] if data.get(k) is not None else v) for k, v in _ctx.items()}
    _spy_i = (1 if _ctx.get("spy_above_ema20") is True else (0 if _ctx.get("spy_above_ema20") is False else None))

    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            try:
                ensure_suggestions_schema(conn)

                sql = """
                INSERT INTO suggestions (
                    ticker, date, source, report_hash, side, entry_type,
                    entry_low, entry_high, breakout_level, stop,
                    target_1, target_2, planned_rr, atr_at_signal,
                    taken, your_fill, notes, is_modeled, gate_status, gate_reasons,
                    verdict, setup_lane, kind, rr_at_market_at_signal, spot_at_signal,
                    lane_prior_win, lane_prior_ev, pb_funnel,
                    signal_pack, fade, ext_z, stop_width_atr, live_spot, move_since_bar_pct, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker, date, source) DO UPDATE SET
                    report_hash=excluded.report_hash,
                    side=excluded.side,
                    entry_type=excluded.entry_type,
                    entry_low=excluded.entry_low,
                    entry_high=excluded.entry_high,
                    breakout_level=excluded.breakout_level,
                    stop=excluded.stop,
                    target_1=excluded.target_1,
                    target_2=excluded.target_2,
                    planned_rr=excluded.planned_rr,
                    atr_at_signal=excluded.atr_at_signal,
                    taken=CASE WHEN excluded.taken = 1 THEN 1 ELSE suggestions.taken END,
                    your_fill=COALESCE(excluded.your_fill, suggestions.your_fill),
                    notes=CASE WHEN excluded.notes IS NOT NULL AND excluded.notes != '' THEN excluded.notes ELSE suggestions.notes END,
                    is_modeled=excluded.is_modeled,
                    gate_status=excluded.gate_status,
                    gate_reasons=excluded.gate_reasons,
                    verdict=excluded.verdict,
                    setup_lane=COALESCE(excluded.setup_lane, suggestions.setup_lane),
                    kind=excluded.kind,
                    rr_at_market_at_signal=COALESCE(excluded.rr_at_market_at_signal, suggestions.rr_at_market_at_signal),
                    spot_at_signal=COALESCE(excluded.spot_at_signal, suggestions.spot_at_signal),
                    lane_prior_win=COALESCE(excluded.lane_prior_win, suggestions.lane_prior_win),
                    lane_prior_ev=COALESCE(excluded.lane_prior_ev, suggestions.lane_prior_ev),
                    pb_funnel=COALESCE(excluded.pb_funnel, suggestions.pb_funnel),
                    signal_pack=COALESCE(excluded.signal_pack, suggestions.signal_pack),
                    fade=COALESCE(excluded.fade, suggestions.fade),
                    ext_z=COALESCE(excluded.ext_z, suggestions.ext_z),
                    stop_width_atr=COALESCE(excluded.stop_width_atr, suggestions.stop_width_atr),
                    live_spot=COALESCE(excluded.live_spot, suggestions.live_spot),
                    move_since_bar_pct=COALESCE(excluded.move_since_bar_pct, suggestions.move_since_bar_pct),
                    fill_date=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.fill_date END,
                    fill_price=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.fill_price END,
                    exit_date=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.exit_date END,
                    exit_price=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.exit_price END,
                    exit_reason=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.exit_reason END,
                    bars_held=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.bars_held END,
                    gross_r=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.gross_r END,
                    r_net=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.r_net END,
                    mae_r=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.mae_r END,
                    scored_at=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.scored_at END,
                    scorer_version=CASE WHEN (suggestions.side IS NOT excluded.side OR suggestions.entry_type IS NOT excluded.entry_type OR suggestions.entry_low IS NOT excluded.entry_low OR suggestions.entry_high IS NOT excluded.entry_high OR suggestions.stop IS NOT excluded.stop OR suggestions.target_1 IS NOT excluded.target_1 OR suggestions.target_2 IS NOT excluded.target_2 OR suggestions.breakout_level IS NOT excluded.breakout_level) THEN NULL ELSE suggestions.scorer_version END
                """
                cursor.execute(
                    sql,
                    (
                        ticker, date_str, source, report_hash, side, entry_type,
                        entry_low, entry_high, breakout_level, stop,
                        target_1, target_2, planned_rr, atr_at_signal,
                        taken, your_fill, notes, is_modeled, gate_status, gate_reasons,
                        verdict, setup_lane, kind,
                        rr_at_market_at_signal, spot_at_signal,
                        lane_prior_win, lane_prior_ev, pb_funnel,
                        signal_pack, fade, ext_z, stop_width_atr,
                        live_spot, move_since_bar_pct, _now_iso(),
                    ),
                )
                # Market-context snapshot computed above (outside _db_lock). NULL-safe.
                cursor.execute(
                    """UPDATE suggestions SET breakout_target_1 = ?, breakout_target_2 = ?, judge_verdict = ?,
                       macro_regime = COALESCE(?, macro_regime),
                       intraday_regime = COALESCE(?, intraday_regime),
                       spy_gex_regime = COALESCE(?, spy_gex_regime),
                       spy_above_ema20 = COALESCE(?, spy_above_ema20),
                       options_flow_sentiment = COALESCE(?, options_flow_sentiment)
                       WHERE ticker = ? AND date = ? AND source = ?""",
                    (_to_num(shares_plan.get("breakout_target_1")), _to_num(shares_plan.get("breakout_target_2")),
                     data.get("judge_verdict"),
                     _ctx.get("macro_regime"), _ctx.get("intraday_regime"),
                     _ctx.get("spy_gex_regime"), _spy_i, _ctx.get("options_flow_sentiment"),
                     ticker, date_str, source),
                )
                conn.commit()

                row_id = cursor.execute(
                    "SELECT id FROM suggestions WHERE ticker = ? AND date = ? AND source = ?",
                    (ticker, date_str, source)
                ).fetchone()[0]
                logger.info(f"[ledger] Persisted suggestion {row_id}: {ticker} {date_str} source={source}")
                return row_id
            except Exception as e:
                logger.error(f"[ledger] Failed to insert/update suggestion: {e}")
                return -1


def update_suggestion_user_input(
    suggestion_id: int,
    taken: bool,
    your_fill: Optional[float] = None,
    notes: Optional[str] = None,
) -> bool:
    """Update human inputs (taken, your_fill, notes) for a suggestion row."""
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            updates = ["taken = ?"]
            params: List[Any] = [1 if taken else 0]
            if your_fill is not None:
                updates.append("your_fill = ?")
                params.append(your_fill)
            if notes is not None:
                updates.append("notes = ?")
                params.append(notes)
            params.append(suggestion_id)
            cursor.execute(f"UPDATE suggestions SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()
            return cursor.rowcount > 0


def get_ledger_summary(ticker: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
    """Query suggestions ledger for rows and summary stats."""
    with _db_lock:
        with _get_connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            where = ""
            params: List[Any] = []
            if ticker:
                where = "WHERE ticker = ?"
                params.append(ticker.strip().upper())

            total = cursor.execute(f"SELECT COUNT(*) as cnt FROM suggestions {where}", params).fetchone()["cnt"]
            rows = cursor.execute(
                f"SELECT * FROM suggestions {where} ORDER BY date DESC, id DESC LIMIT ?",
                params + [limit],
            ).fetchall()

            resolved = [dict(r) for r in rows if r["r_net"] is not None]
            if resolved:
                r_vals = [float(r["r_net"]) for r in resolved]
                avg_r = round(statistics.mean(r_vals), 4)
                win_count = sum(1 for r in r_vals if r > 0)
                win_rate = round(win_count / len(resolved) * 100, 1)
            else:
                avg_r = 0.0
                win_rate = 0.0

            return {
                "total": total,
                "avg_r": avg_r,
                "win_rate_pct": win_rate,
                "rows": [dict(r) for r in rows],
            }


def get_per_source_stats(since: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return performance aggregated per (source, setup_lane, gate_status)."""
    priors_map = {
        "RR_SETUP_STRONG": (25.0, 0.13),
        "RR_SETUP": (30.0, 0.08),
        "CODE20": (45.0, 0.08),
        "OVERSOLD": (51.0, 0.06),
        "RSI2": (61.0, 0.06),
    }

    with _db_lock:
        with _get_connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            try:
                where_clause = "WHERE date >= ?" if since else ""
                params = [since] if since else []
                group_rows = cursor.execute(
                    f"""
                    SELECT DISTINCT 
                        source, 
                        COALESCE(setup_lane, 'UNKNOWN') as setup_lane,
                        COALESCE(gate_status, 'UNKNOWN') as gate_status 
                    FROM suggestions 
                    {where_clause}
                    ORDER BY source, setup_lane, gate_status
                    """,
                    params,
                ).fetchall()
            except Exception:
                return []

            stats = []
            for g in group_rows:
                src = g["source"]
                lane = g["setup_lane"]
                gate_st = g["gate_status"]

                sql = "SELECT * FROM suggestions WHERE source = ? AND COALESCE(setup_lane, 'UNKNOWN') = ? AND COALESCE(gate_status, 'UNKNOWN') = ?"
                q_params = [src, lane, gate_st]
                if since:
                    sql += " AND date >= ?"
                    q_params.append(since)

                rows = cursor.execute(sql, q_params).fetchall()
                total = len(rows)
                taken_count = sum(1 for r in rows if r["taken"])
                filled_count = sum(1 for r in rows if (r["fill_price"] is not None and r["fill_price"] > 0) or (r["exit_reason"] and r["exit_reason"] != "NOT_FILLED"))
                fill_rate = round(filled_count / total * 100, 1) if total > 0 else 0.0

                scored_rows = [r for r in rows if r["r_net"] is not None]
                if scored_rows:
                    r_vals = [float(r["r_net"]) for r in scored_rows]
                    mean_r = round(statistics.mean(r_vals), 4)
                    median_r = round(statistics.median(r_vals), 4)
                    win_pct = round(sum(1 for r in r_vals if r > 0) / len(r_vals) * 100, 1)
                    stopped_pct = round(sum(1 for r in scored_rows if r["exit_reason"] == "STOP_BREACHED") / len(scored_rows) * 100, 1)
                else:
                    mean_r = None
                    median_r = None
                    win_pct = 0.0
                    stopped_pct = 0.0

                prior_win, prior_ev = priors_map.get(lane, (None, None))
                # Check if row recorded its own lane prior
                if prior_win is None and rows and rows[0]["lane_prior_win"] is not None:
                    prior_win = rows[0]["lane_prior_win"]
                    prior_ev = rows[0]["lane_prior_ev"]

                stats.append({
                    "source": src,
                    "setup_lane": lane,
                    "lane": lane,
                    "gate_status": gate_st,
                    "n": total,
                    "total": total,
                    "filled_count": filled_count,
                    "fill_rate": fill_rate,
                    "scored": len(scored_rows),
                    "scored_count": len(scored_rows),
                    "mean_r": mean_r,
                    "median_r": median_r,
                    "win": win_pct,
                    "win_rate_pct": win_pct,
                    "stop_out_pct": stopped_pct,
                    "lane_prior_win": prior_win,
                    "lane_prior_ev": prior_ev,
                    "taken_count": taken_count,
                    "not_taken_count": total - taken_count,
                    "flag_n30": len(scored_rows) >= 30,
                    "read": len(scored_rows) >= 30,
                })
            return stats


