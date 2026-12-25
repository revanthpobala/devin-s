"""regime_snapshot.py — macro regime / GEX / options-flow context snapshot.

Every research suggestion gets stamped with the market context that existed
the moment it was written, so the scorecard can answer "does the Upside
Volatility Squeeze (ACCELERATION_BULLISH) actually predict outperformance?"
and "does BULLISH_SWEEPS flow on the ticker lead the entry?"

Also owns the daily etf_regime_daily log — one row per (date, etf) so regime
history survives process restarts and cache TTLs.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Dict, Optional

from src.tracking.watch_manager import _get_connection, _db_lock, _now_iso

logger = logging.getLogger(__name__)


def _parse_cached_flow_sentiment(ticker: str, date_str: Optional[str] = None) -> Optional[str]:
    """Read newest cached *_schwab_flow_*.json for (ticker, date_str) — zero HTTP calls."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src import config

    tk_u = str(ticker).upper().strip()
    day = (date_str or "").strip()[:10] or datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    raw_dir = config.BASE_DIR / "data" / "raw" / day / tk_u
    if not raw_dir.is_dir():
        return None
    sent_re = re.compile(r"Chain-Wide Sentiment[^:\n]*:\*?\*?\s*([^\n(]+)", re.I)
    files = sorted(raw_dir.glob(f"{tk_u}_schwab_flow_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for fp in files:
        try:
            raw_text = str(json.loads(fp.read_text(encoding="utf-8", errors="replace")).get("data") or "")
        except Exception:
            continue
        m = sent_re.search(raw_text)
        label = (m.group(1) if m else raw_text).strip().lower()
        if m:
            if "bullish call activity" in label:
                return "BULLISH_SWEEPS"
            if "heavy put activity" in label:
                return "BEARISH_SWEEPS"
            if "balanced / two-way chain" in label:
                return "MIXED"
            if "no unusual flow" in label:
                return "NEUTRAL"
        elif "no unusual options flow detected" in label:
            return "NEUTRAL"
    return None


def current_context(
    ticker: Optional[str] = None,
    allow_live_flow: bool = False,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """Snapshot macro regime + intraday 0DTE regime + SPY GEX + SPY>20EMA (+ cached flow sentiment).

    Uses a 24h disk-cache tolerance + etf_regime_daily fallback so CLI/subprocess suggestion writes
    never stamp NULL macro_regime (previously 98.6% NULL due to 45s TTL). Never blocks on live HTTP.
    """
    ctx: Dict[str, Any] = {
        "macro_regime": None,
        "intraday_regime": None,
        "spy_gex_regime": None,
        "spy_above_ema20": None,
        "options_flow_sentiment": None,
    }
    try:
        from src.data.etf_flow_engine import _load_disk_cache, _CACHED_MATRIX

        mat = _CACHED_MATRIX or _load_disk_cache(max_age=86400.0) or {}
        ctx["macro_regime"] = mat.get("master_regime") or None
        ctx["intraday_regime"] = mat.get("intraday_regime") or None
        spy = (mat.get("etfs") or {}).get("SPY") or {}
        ctx["spy_gex_regime"] = (spy.get("gex") or {}).get("regime") or None
        if ticker:
            tk_u = str(ticker).upper().strip()
            tk_rec = (mat.get("etfs") or {}).get(tk_u) or {}
            of = tk_rec.get("options_flow") or {}
            if of.get("sentiment"):
                ctx["options_flow_sentiment"] = of.get("sentiment")
    except Exception as e:
        logger.debug(f"[regime_snapshot] matrix read failed: {e}")

    if ticker and not ctx["options_flow_sentiment"]:
        ctx["options_flow_sentiment"] = _parse_cached_flow_sentiment(ticker, date_str=date_str)

    # Fallback to persisted etf_regime_daily if disk cache wasn't present (e.g. cold CLI worker)
    if not ctx["macro_regime"]:
        try:
            with _db_lock:
                with _get_connection() as conn:
                    ensure_regime_daily_schema(conn)
                    r = conn.cursor().execute(
                        "SELECT master_regime, gex_regime FROM etf_regime_daily WHERE symbol IN ('MASTER', 'SPY') "
                        "ORDER BY date DESC, CASE WHEN symbol='SPY' THEN 0 ELSE 1 END LIMIT 1"
                    ).fetchone()
                    if r:
                        ctx["macro_regime"] = r["master_regime"] or ctx["macro_regime"]
                        ctx["spy_gex_regime"] = r["gex_regime"] or ctx["spy_gex_regime"]
        except Exception:
            pass

    try:
        from src.ui.services.opportunity_service import _spy_above_ema20
        ctx["spy_above_ema20"] = _spy_above_ema20()
    except Exception:
        pass

    if ticker and allow_live_flow and not ctx["options_flow_sentiment"]:
        try:
            from src.clients.schwab_client import get_unusual_options_flow_data

            flow = get_unusual_options_flow_data(ticker) or {}
            if flow.get("status") == "ok":
                ctx["options_flow_sentiment"] = flow.get("sentiment") or None
        except Exception as e:
            logger.debug(f"[regime_snapshot] flow read failed for {ticker}: {e}")
    return ctx


def ensure_regime_daily_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS etf_regime_daily (
            date TEXT NOT NULL,
            symbol TEXT NOT NULL,
            master_regime TEXT,
            gex_regime TEXT,
            net_gex_usd_per_1pct REAL,
            gamma_flip REAL,
            spot REAL,
            change_pct_1d REAL,
            flow_sentiment TEXT,
            semi_lead_spread REAL,
            breadth_lead_spread REAL,
            payload_json TEXT,
            logged_at TEXT,
            PRIMARY KEY (date, symbol)
        )
    """)


def log_daily_regime(date_str: Optional[str] = None, force_refresh: bool = False) -> int:
    """Write one etf_regime_daily row per Big-4 ETF + a MASTER row. Returns rows written."""
    from datetime import datetime

    from src.data.etf_flow_engine import get_etf_matrix

    day = date_str or datetime.now().strftime("%Y-%m-%d")
    mat = get_etf_matrix(force_refresh=force_refresh) or {}
    etfs = mat.get("etfs") or {}
    if not etfs:
        return 0

    rows = 0
    with _db_lock:
        with _get_connection() as conn:
            ensure_regime_daily_schema(conn)
            for sym, rec in etfs.items():
                gex = rec.get("gex") or {}
                flow = rec.get("options_flow") or {}
                conn.execute("""
                    INSERT OR REPLACE INTO etf_regime_daily
                    (date, symbol, master_regime, gex_regime, net_gex_usd_per_1pct, gamma_flip,
                     spot, change_pct_1d, flow_sentiment, semi_lead_spread, breadth_lead_spread,
                     payload_json, logged_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    day, sym, mat.get("master_regime"), gex.get("regime"),
                    gex.get("net_gex_usd_per_1pct"), gex.get("gamma_flip"),
                    rec.get("spot"), rec.get("change_pct_1d"),
                    flow.get("sentiment") or rec.get("flow_pressure"),
                    mat.get("semi_lead_spread"), mat.get("breadth_lead_spread"),
                    json.dumps({"master_summary": mat.get("master_summary"),
                                "regime_config": mat.get("regime_config")}),
                    _now_iso(),
                ))
                rows += 1
            # MASTER row carries the regime code under symbol='MASTER' so
            # by_regime joins can stay on one table.
            spy_gex = ((mat.get("etfs") or {}).get("SPY") or {}).get("gex") or {}
            conn.execute("""
                INSERT OR REPLACE INTO etf_regime_daily
                (date, symbol, master_regime, gex_regime, semi_lead_spread, breadth_lead_spread,
                 payload_json, logged_at)
                VALUES (?, 'MASTER', ?, ?, ?, ?, ?, ?)
            """, (
                day, mat.get("master_regime"), spy_gex.get("regime"),
                mat.get("semi_lead_spread"), mat.get("breadth_lead_spread"),
                json.dumps({"master_summary": mat.get("master_summary")}),
                _now_iso(),
            ))
            rows += 1
            conn.commit()
    logger.info(f"[regime_snapshot] Logged {rows} etf_regime_daily rows for {day}")
    return rows
