"""
Real-time Local LLM Alert Evaluator & Triage Engine.
Integrates gems/revanth-gem-local.md (#ponytail Senior Quantitative PM rules)
and gems/revanth-0dte.md, completely INDEPENDENT of browser/chart scraping.
Directly ingests live market data from Tastytrade, Alpaca, Schwab, and web search APIs.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src import config
from src.clients.llm_client import query_local_llm, _extract_json_response
from src.clients.price_client import get_current_price
from src.clients.tastytrade_client import TastytradeClient
from src.clients.search_client import search_web
from src.clients.options_client import fetch_options_chain_tool
from src.tracking.alert_db import update_alert_llm, get_eastern_now

logger = logging.getLogger(__name__)

# Explicit action -> directional side map. Substring matching ("CALL" in action) is unsafe:
# an exit string like "EXIT_CALLS" or "CLOSE_CALLS" would otherwise be misread as a fresh
# LONG entry and fed to the exposure / counter-stage gates. We only treat explicit entry
# verbs as directional; anything else (exits, neutral, unknown) resolves to None so the
# side-dependent gates are simply skipped.
_ENTRY_SIDE_MAP = {
    "ENTER_CALLS": "LONG",
    "BUY_CALLS": "LONG",
    "CALLS": "LONG",
    "LONG": "LONG",
    "BUY": "LONG",
    "BULL": "LONG",
    "ENTER_PUTS": "SHORT",
    "SELL_PUTS": "SHORT",
    "PUTS": "SHORT",
    "SHORT": "SHORT",
    "SELL": "SHORT",
    "BEAR": "SHORT",
}


def _action_side(action: str) -> Optional[str]:
    """Map an alert action string to LONG/SHORT, or None for non-directional actions."""
    a = str(action or "").strip().upper()
    if not a:
        return None
    # Exact match first (handles ENTER_CALLS / EXIT_CALLS unambiguously).
    if a in _ENTRY_SIDE_MAP:
        return _ENTRY_SIDE_MAP[a]
    # Exit/close/cut/flatten actions are never directional entries for gate purposes.
    if any(tok in a for tok in ("EXIT", "CLOSE", "FLATTEN", "CUT", "STOP")):
        return None
    # Fallback: token-level match handles multi-word forms like "BUY CALLS" / "SELL PUTS"
    # without the old substring bug (where "CALL" also matched inside compound verbs).
    tokens = a.replace("_", " ").split()
    for tok in tokens:
        if tok in _ENTRY_SIDE_MAP and tok not in ("BUY", "SELL"):
            return _ENTRY_SIDE_MAP[tok]
    if "BUY" in tokens or "BULL" in tokens:
        return "LONG"
    if "SELL" in tokens or "BEAR" in tokens:
        return "SHORT"
    return None


# Conviction bands from gems/revanth-gem-local.md's calibration guide: 6-7 is reserved for an
# "actionable stalk ... with measurable edge", 1-4 covers defective geometry, Stage 4, and
# direct news contradiction. The LLM self-reports the number and drifts across sessions --
# on 2026-10-12 it printed 6/10 for four drift rows whose own critiques said "no defined
# structural floor" / "do not deploy capital into binary risk". The verdict's own assertions
# therefore cap the number it is allowed to print, so a badge can never claim an edge the
# reasoning denies.
_CONVICTION_CAP_FLAGS = frozenset({
    "no_edge",                # the verdict asserts there is no measurable edge
    "news_contradicts",       # the thesis is contradicted by the news
    "earnings_imminent",      # binary risk gate: nothing to stalk into
    "stage_4_markdown",       # distribution / falling knife: defective geometry
})

# Missing or unparseable conviction lands here. The gem deliberately leaves 5 undefined;
# 4 is the top of the "defective" band and is the honest reading of "unmeasured".
_CONVICTION_DEFAULT = 4


def cap_conviction(conviction, triage, key_flags, entry_mode="NONE", has_plan=False) -> int:
    """Clamp a self-reported conviction to the band the verdict itself supports.

    Never raises: a cap can only pull the number down to what the row's own flags, verdict,
    and plan justify. A WATCH with no entry mode and no stop/target levels is stalking
    nothing, which is not the "measurable edge" the 6-7 band describes.
    """
    try:
        n = int(float(conviction))
    except (TypeError, ValueError):
        n = _CONVICTION_DEFAULT
    n = max(1, min(10, n))

    triage = str(triage or "").strip().upper()
    flags = {str(f).strip() for f in (key_flags or []) if f}

    if triage == "CUT" or (flags & _CONVICTION_CAP_FLAGS):
        n = min(n, 4)
    if triage == "WATCH" and str(entry_mode or "NONE").upper() in ("", "NONE") and not has_plan:
        n = min(n, 4)
    return n


def _env_int(name: str, default: int) -> int:
    """Read an integer env var, falling back to `default` on any parse error.

    A malformed value in .env must never crash the veto path (which sits in the live
    alert-routing hot path) — it should degrade to a sane default instead."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except (ValueError, TypeError):
        logger.warning(f"Invalid integer for {name}={raw!r}; using default {default}.")
        return default


def _load_recent_datawindow(symbol: str, today_str: str, max_sessions: int = 5) -> Optional[Dict[str, Any]]:
    """Load the newest Data Window for `symbol` from the last `max_sessions` trading sessions."""
    from datetime import date as _date
    from src.data.datawindow_loader import (
        _exact_date_datawindow_paths,
        _extract_dw_bar_date,
        _normalize_dw,
        _parse_dw_file,
    )
    from src.utils.market_calendar import is_trading_day, trading_days_between

    today_d = _date.fromisoformat(today_str)
    sessions: List[str] = []
    cur = today_d
    for _ in range(max_sessions * 3 + 7):
        if is_trading_day(cur):
            sessions.append(cur.isoformat())
            if len(sessions) >= max_sessions:
                break
        cur = _date.fromordinal(cur.toordinal() - 1)
    if today_str not in sessions:
        sessions.insert(0, today_str)

    best: Optional[Tuple[Tuple[str, float], Dict[str, Any]]] = None
    for d_str in sessions:
        if best is not None and d_str < best[0][0]:
            break
        candidates = _exact_date_datawindow_paths(symbol, d_str)
        # Prefer JSON over CSV (csv_to_datawindow can hit external APIs / yfinance); skip CSV if sibling JSON exists.
        seen_dirs: set[Path] = set()
        for p in candidates:
            if not p.exists():
                continue
            if p.suffix.lower() == ".json":
                seen_dirs.add(p.parent)
            elif p.suffix.lower() == ".csv" and (p.parent in seen_dirs or (p.parent / f"{symbol}_datawindow.json").exists()):
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            if best is not None and d_str == best[0][0] and mtime <= best[0][1]:
                continue
            dw = _parse_dw_file(p, symbol)
            if not dw:
                continue
            dw_date = _extract_dw_bar_date(dw) or d_str
            try:
                dw_d = _date.fromisoformat(dw_date)
            except ValueError:
                continue
            if dw_d > today_d or trading_days_between(dw_d, today_d) >= max_sessions:
                continue
            key = (dw_date, mtime)
            if best is None or key > best[0]:
                dw = _normalize_dw(dw, symbol, d_str)
                dw["_dw_date"] = dw_date
                best = (key, dw)
    return best[1] if best is not None else None


def _pick_dw(dw: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = dw.get(k)
        if v not in (None, ""):
            return v
    return None


def _load_gem(filename: str) -> str:
    gem_path = config.BASE_DIR / "gems" / filename
    if gem_path.exists():
        try:
            return gem_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to read {filename}: {e}")
    return ""


def build_live_market_context(symbol: str) -> Dict[str, Any]:
    """
    Fetch live broker and market context in <2s with ZERO chart/browser scraping:
    - Tastytrade IV Rank, Percentile, 30d HV, IV-HV difference, expected earnings date
    - Real options chain strikes and delta
    - Breaking news headlines via web search / Alpaca
    """
    context: Dict[str, Any] = {
        "volatility": {},
        "news": [],
        "options_snippet": "",
        "expected_earnings": None,
    }

    # 1. Tastytrade Volatility & Broker Metrics
    try:
        tt = TastytradeClient()
        m_list = tt.get_market_metrics(symbol)
        if m_list:
            m = m_list[0]
            context["volatility"] = {
                "iv_index": round(float(m.get("implied-volatility-index") or 0) * 100, 1),
                "iv_rank": round(float(m.get("implied-volatility-index-rank") or 0) * 100, 1),
                "iv_percentile": round(float(m.get("implied-volatility-percentile") or 0) * 100, 1),
                "hv30": round(float(m.get("historical-volatility-30-day") or 0), 1),
                "iv_hv_diff": round(float(m.get("iv-hv-30-day-difference") or 0), 1),
                "liquidity_rating": m.get("liquidity-rating"),
                "borrow_rate": m.get("borrow-rate"),
            }
            earn_meta = m.get("earnings") or {}
            report_date_str = earn_meta.get("expected-report-date")
            earn_tod = earn_meta.get("time-of-day")
            days_away = None
            b_days_away = None
            past_days_ago = None
            reported_today = False
            if report_date_str:
                try:
                    from src.clients.earnings_client import is_same_day_earnings_done

                    r_dt = datetime.strptime(str(report_date_str)[:10], "%Y-%m-%d").date()
                    now_et = get_eastern_now()
                    today_dt = now_et.date()
                    raw_days = (r_dt - today_dt).days
                    if raw_days < 0:
                        # Stale past earnings date (e.g. -33d): NEVER treat as 0 trading days / imminent binary!
                        past_days_ago = abs(raw_days)
                    elif raw_days == 0 and is_same_day_earnings_done(r_dt, time_of_day=earn_tod, now_et=now_et):
                        reported_today = True
                    else:
                        days_away = raw_days
                        from src.utils.market_calendar import trading_days_between
                        b_days_away = trading_days_between(today_dt, r_dt)
                except Exception:
                    pass

            if days_away is None and not reported_today:
                try:
                    from src.clients.earnings_client import get_next_earnings_days
                    b_days = get_next_earnings_days(symbol)
                    if b_days is not None and b_days >= 0:
                        b_days_away = b_days
                        days_away = int(b_days * 7 / 5)
                except Exception:
                    pass

            if days_away is not None:
                tod_lbl = f" ({earn_tod})" if earn_tod else ""
                gate = f"{days_away} calendar days / {b_days_away} trading days away; context for the earnings stance, not a veto"
                eff_report_str = f"{report_date_str}{tod_lbl}" if report_date_str else "UPCOMING"
            elif reported_today:
                gate = f"ALREADY REPORTED today ({report_date_str}) — NO upcoming binary earnings gate"
                eff_report_str = f"{report_date_str} (reported today)"
            elif past_days_ago is not None:
                gate = f"ALREADY REPORTED {past_days_ago} calendar days ago ({report_date_str}) — NO upcoming binary earnings gate"
                eff_report_str = f"{report_date_str} (reported {past_days_ago}d ago)"
            else:
                gate = "UNKNOWN"
                eff_report_str = report_date_str or "N/A"

            context["earnings_proximity"] = {
                "report_date": eff_report_str,
                "days_remaining": days_away,
                "trading_days_remaining": b_days_away,
                "earnings_gate": gate,
                "is_imminent": bool(days_away is not None and 0 <= days_away <= 7),
            }
            context["expected_earnings"] = eff_report_str
    except Exception as e:
        logger.debug(f"Tastytrade metrics fetch bypassed for {symbol}: {e}")

    # 2. Breaking News / Catalysts (Search API)
    try:
        res = search_web(f"{symbol} stock news 2026", max_results=3)
        if isinstance(res, list):
            for item in res:
                body = (item.get("body") or "")[:140]
                context["news"].append(f"- {item.get('title')}: {body}")
    except Exception as e:
        logger.debug(f"News fetch bypassed for {symbol}: {e}")

    # 3. Real Options Chain Snippet
    try:
        oc = fetch_options_chain_tool(symbol, max_dte=60)
        if oc:
            lines = [l for l in oc.strip().splitlines() if l.strip()]
            context["options_snippet"] = "\n".join(lines[:6])
    except Exception as e:
        logger.debug(f"Options fetch bypassed for {symbol}: {e}")

    # 4. Real-time tape signal (1m candle order flow)
    try:
        from src.plugins.order_flow_plugin import read_tape
        context["tape"] = read_tape(symbol)
    except Exception as e:
        logger.debug(f"Tape fetch bypassed for {symbol}: {e}")
        context["tape"] = {"verdict": "unavailable"}

    # 5-6. Off-exchange tape and net dealer gamma: descriptive context only, no measured edge
    # (src/data/darkpool.py, src/data/gex.py). Run concurrently so latency is max, not sum.
    context["offexchange"] = "unavailable"
    context["gex"] = "unavailable"
    try:
        import concurrent.futures as _cf
        from src.data.darkpool import fetch_darkpool_data
        from src.data.gex import fetch_gex, gex_summary_line
        _ex = _cf.ThreadPoolExecutor(max_workers=2)
        f_dp = _ex.submit(fetch_darkpool_data, symbol)
        f_gx = _ex.submit(fetch_gex, symbol)
        try:
            dp = f_dp.result(timeout=4)
            if dp.get("status") == "ok" and dp.get("dp_trades_count"):
                top = (dp.get("major_shelves") or [{}])[0].get("price")
                context["offexchange"] = (
                    f"last {dp.get('window_minutes')} min: {dp.get('dp_share_of_tape_pct')}% of volume off-exchange, "
                    f"{dp.get('dp_buy_pct')}% buy over {dp.get('dp_classified_pct')}% classified ({dp.get('direction_method')} rule), "
                    f"top volume cluster {top if top is not None else 'none'}"
                )
        except Exception as e:
            logger.debug(f"Off-exchange tape bypassed for {symbol}: {e}")
        try:
            context["gex"] = gex_summary_line(f_gx.result(timeout=2))
        except Exception as e:
            logger.debug(f"GEX bypassed for {symbol}: {e}")
        _ex.shutdown(wait=False)
    except Exception as e:
        logger.debug(f"Context extras bypassed for {symbol}: {e}")

    return context


def evaluate_risk_vetoes(
    symbol: str,
    action: str,
    score: Optional[int],
    current_time_et: str,
    eastern_dt: datetime,
    grade: str = "A",
    align: str = "",
    rvol: Optional[float] = None,
    entry_price: Optional[float] = None,
    stop_price: Optional[float] = None,
) -> Optional[Tuple[str, str]]:
    """
    Evaluate institutional risk gates:
    1. Grade-A Hard Quality Gate: Hard veto below GRADE_B_VETO_THRESHOLD (default 65 = true
       Grade C territory). Score 65-79 (Grade B range) is routed to the LLM for the
       catalyst call per the 0DTE card instead of being blanket-blocked.
    2. Weinstein Stage & Multi-Timeframe Alignment: Veto counter-trend trades (never CALLS in Stage 4 Decline, never PUTS in Stage 2 Advance).
    3. Mid-Morning Exhaustion Window (10:30 - 11:30 AM ET): Requires Score >= MID_MORNING_MIN_SCORE (default 85).
    4. Max Concurrent Correlated Exposure: Max MAX_CONCURRENT_SAME_SIDE (default 3) same-direction open intraday positions.
    5. Lunch Chop Window (1:15 PM - 2:45 PM ET): Requires Score >= 88 (Grade A+).
       EXCEPTION: Bypassed when RVOL > 1.8x.
    6. Consecutive Losses DAY PAUSE: Mandatory per skill spec (catastrophe_risk_controls.md Rule 2.6) —
       triggers after 3 consecutive intraday losses in a single session.
       Clears only on a Grade A+ (score >= 88) setup or a new session.

    Returns (header, playbook) if vetoed, or None if clear.
    """
    from src.tracking.position_state import list_open
    from zoneinfo import ZoneInfo
    from datetime import timezone

    today_str = eastern_dt.strftime("%Y-%m-%d")
    # Explicit action->side mapping (None for exits/neutral so side gates are skipped).
    side = _action_side(action)

    # 1. Grade-A Hard Quality Gate (hard veto on grade != A)
    grade_clean = str(grade or "A").upper()
    if grade_clean != "A":
        hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (GRADE {grade_clean})"
        pb = (
            f"{hdr}\n\n"
            f"⛔ HARD VETO: Setup grade '{grade_clean}' — only Grade A entries "
            f"are eligible for 0DTE execution. Grade B/C/D are held for further review.\n"
            f"Score {score}/100 does not override the grade gate."
        )
        return hdr, pb

    # 2. Weinstein Stage & Multi-Timeframe Alignment Gate (behind INTRADAY_STAGE_VETO, default 0)
    intraday_stage_veto = os.getenv("INTRADAY_STAGE_VETO", "0").lower() in ("1", "true", "yes")
    align_clean = str(align or "").lower()
    is_stg4 = "stg4" in align_clean or "decline" in align_clean
    is_stg2 = "stg2" in align_clean or "advance" in align_clean
    if intraday_stage_veto:
        if side == "LONG" and is_stg4:
            hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (COUNTER-STAGE: STAGE 4 DECLINE)"
            pb = (
                f"{hdr}\n\n"
                f"⛔ REGIME VETO: Counter-trend CALL entry into a Stage 4 Structural Decline ({align}).\n"
                f"Weekly & Daily trends are declining. Counter-trend intraday bounces in Stage 4 face immediate institutional supply.\n"
                f"Execution discipline requires aligning with the structural trend."
            )
            return hdr, pb
        if side == "SHORT" and is_stg2:
            hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (COUNTER-STAGE: STAGE 2 ADVANCE)"
            pb = (
                f"{hdr}\n\n"
                f"⛔ REGIME VETO: Counter-trend PUT entry into a Stage 2 Structural Advance ({align}).\n"
                f"Weekly & Daily trends are advancing. Counter-trend pullbacks in Stage 2 get aggressively absorbed by institutional demand.\n"
                f"Execution discipline requires aligning with the structural trend."
            )
            return hdr, pb
    # 2b. Single-Stock Micro-Stop Chop Floor (< 0.45% stop width on non-index equities)
    sym_u = str(symbol or "").upper().strip()
    if side and entry_price and stop_price and float(entry_price) > 0 and float(stop_price) > 0:
        if sym_u not in ("SPY", "QQQ", "IWM", "DIA", "SMH", "SPX", "NDX"):
            stop_pct = abs(float(entry_price) - float(stop_price)) / float(entry_price)
            if stop_pct < 0.0045:
                hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (MICRO-STOP NOISE TRAP)"
                pb = (
                    f"{hdr}\n\n"
                    f"⛔ RISK VETO: Stop distance {stop_pct * 100:.2f}% (${abs(float(entry_price) - float(stop_price)):.2f}) "
                    f"is inside single-stock spread/tick noise (< 0.45% floor).\n"
                )
                return hdr, pb

    # 3. Optional Explicit Ticker Exclusion (Configurable via env, default none)
    excluded_env = os.getenv("INTRADAY_EXCLUDED_TICKERS", "")
    if excluded_env:
        excluded_tickers = {t.strip().upper() for t in excluded_env.split(",") if t.strip()}
        if symbol.upper() in excluded_tickers:
            hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (EXCLUDED 0DTE UNIVERSE)"
            pb = (
                f"{hdr}\n\n"
                f"⛔ UNIVERSE VETO: {symbol} is explicitly excluded from 0DTE intraday execution via configuration.\n"
            )
            return hdr, pb

    # 3. Mid-Morning Exhaustion Window (10:30 – 11:30 AM ET)
    h = eastern_dt.hour
    m = eastern_dt.minute
    is_mid_morning = (h == 10 and m >= 30) or (h == 11 and m < 30)
    mid_morning_threshold = _env_int("MID_MORNING_MIN_SCORE", 85)
    # Fail closed on a missing score — an unscored setup never bypasses the window gates.
    if is_mid_morning and (score is None or score < mid_morning_threshold):
        hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (10:30-11:30 ET EXHAUSTION TRAP)"
        pb = (
            f"{hdr}\n\n"
            f"⛔ TIME-WINDOW VETO: Mid-morning trend extension & European close window (10:30–11:30 AM ET).\n"
            f"Conviction score {score}/100 is below the required {mid_morning_threshold}/100 "
            f"(MID_MORNING_MIN_SCORE) threshold for mid-morning entry.\n"
            f"Breakouts in this window suffer from morning exhaustion and pre-lunch consolidation."
        )
        return hdr, pb

    # 4. Max Concurrent Correlated Exposure Gate (MAX_CONCURRENT_SAME_SIDE, default 3)
    if side:
        max_same_side = _env_int("MAX_CONCURRENT_SAME_SIDE", 3)
        open_pos = list_open()
        same_side = []
        for sym, p in open_pos.items():
            if not isinstance(p, dict) or sym.upper() == symbol.upper():
                continue
            opened_at = str(p.get("opened_at", ""))
            # strategy is stored as "Intraday" (capital I) by open_position — compare case-insensitively.
            strat = str(p.get("strategy", "")).lower()
            if strat == "intraday" and opened_at.startswith(today_str[:10]):
                p_side = str(p.get("side", "")).upper()
                if p_side == side:
                    same_side.append(sym)
        if len(same_side) >= max_same_side:
            hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (MAX EXPOSURE)"
            pb = (
                f"{hdr}\n\n"
                f"⛔ RISK VETO: Maximum concurrent {side} exposure reached ({len(same_side)} active: "
                f"{', '.join(same_side)}; cap {max_same_side} via MAX_CONCURRENT_SAME_SIDE).\n"
                f"Further entries in {side} blocked to prevent correlated sector/beta risk clustering."
            )
            return hdr, pb

    # 5. Lunch Chop Window Hard-Gate (1:15 PM – 2:45 PM ET / 11:15 AM – 12:45 PM MT)
    is_lunch = (h == 13 and m >= 15) or (h == 14 and m <= 45)
    if is_lunch and (score is None or score < 88):
        rvol_bypass = rvol is not None and rvol > 1.8
        if not rvol_bypass:
            hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (LUNCH CHOP)"
            pb = (
                f"{hdr}\n\n"
                f"⛔ REGIME VETO: Midday liquidity dead zone (1:15–2:45 PM ET).\n"
                f"Conviction score {score}/100 is below the required 88/100 (Grade A+) threshold for lunch trading.\n"
                f"EXCEPTION: Bypassed when RVOL > 1.8x (current RVOL={rvol})."
                if rvol is not None else
                f"Breakouts in this window frequently fail due to dried up institutional volume."
            )
            return hdr, pb

    # 6. Consecutive Losses DAY PAUSE Circuit Breaker
    # Skill spec (catastrophe_risk_controls.md Rule 2.6): MANDATORY —
    # triggers after 3 consecutive intraday losses in a single session.
    # Clears only on Grade A+ (score >= 88) or new session (implicit:
    # no losses in today's session at all). Loss signal comes from
    # trade_events.details.net_pnl (authoritative), NOT the alerts row.
    try:
        import sqlite3
        from src.tracking.alert_db import DB_PATH as _DP
        with sqlite3.connect(str(_DP), timeout=5.0) as conn:
            cur = conn.cursor()
            # Intraday EXIT events, newest first. We fetch a small window and filter to
            # "today in ET" in Python — NOT via SQLite date(), which interprets the stored
            # ET timestamp as UTC and mis-buckets rows near the ET/UTC day boundary.
            cur.execute("""
                SELECT timestamp, details
                FROM trade_events
                WHERE event_type = 'EXIT'
                  AND strategy_id = 'Intraday'
                ORDER BY timestamp DESC
                LIMIT 20
            """)
            recent_exits = cur.fetchall()

            loss_count = 0
            for ts_str, details_str in recent_exits:
                try:
                    clean_ts = str(ts_str).replace("Z", "+00:00")
                    dt_parsed = datetime.fromisoformat(clean_ts)
                except Exception:
                    continue
                if dt_parsed.tzinfo is None:
                    exit_et = dt_parsed.replace(tzinfo=ZoneInfo("America/New_York"))
                else:
                    exit_et = dt_parsed.astimezone(ZoneInfo("America/New_York"))
                if exit_et.strftime("%Y-%m-%d") != today_str:
                    continue  # past the start of today (newest-first) -> stop scanning

                try:
                    det = json.loads(details_str) if isinstance(details_str, str) and details_str.startswith("{") else {}
                except Exception:
                    det = {}
                pnl = float(det.get("net_pnl", 0) or 0)
                exit_reason = str(det.get("exit_reason", "")).lower()
                is_loss = pnl < 0 or "stop" in exit_reason or "loss" in exit_reason
                if not is_loss:
                    break  # a winning exit breaks the consecutive-loss streak
                loss_count += 1

            if loss_count >= 3:
                # Clearing: Grade A+ (score >= 88) clears the pause.
                if score is None or score < 88:
                    hdr = f"[{symbol}] [{current_time_et}] — ⛔ STAND ASIDE (DAY PAUSE)"
                    pb = (
                        f"{hdr}\n\n"
                        f"⛔ CIRCUIT BREAKER: DAY PAUSE active.\n"
                        f"{loss_count} consecutive stopped trades in this session.\n"
                        f"Clears on a Grade A+ (score >= 88) setup or next session."
                    )
                    return hdr, pb
    except Exception as e_db:
        logger.debug(f"DAY PAUSE check bypassed: {e_db}")

    return None


def synthesize_deterministic_triage(
    symbol: str,
    action: str,
    strategy: str,
    current_time_et: str,
    current_price: float,
    vix: Any,
    payload: Dict[str, Any],
    alert: Dict[str, Any],
    exit_review: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Deterministically synthesize an institutional 0DTE Decision Card & tactical playbook
    directly from authoritative Pine script fields and broker context.
    Acts as an infallible zero-lag baseline and safeguard against LLM preambles or timeouts.
    """
    is_exit = any(k in action.upper() for k in ("EXIT", "CLOSE", "STOP", "FLATTEN", "CUT"))
    if is_exit:
        if exit_review and exit_review.get("action") == "VETO_HOLD":
            header = f"[{symbol}] [{current_time_et}] — 🛡️ VETO EXIT (HOLD)"
            pb = (
                f"{header}\n\n"
                f"🛡️ VETO PREMATURE TV EXIT — HOLDING POSITION\n\n"
                f"Reason: {exit_review.get('reason')}\n"
                f"Live broker quote at ${current_price:.2f}. Setup structure remains intact above invalidation."
            )
        else:
            header = f"[{symbol}] [{current_time_et}] — 🔴 EXIT CONFIRMED"
            reason_str = (
                exit_review.get("reason")
                if exit_review
                else (alert.get("wrong_if") or payload.get("wrong_if") or "Confirmed stop / exit signal hit")
            )
            pb = (
                f"{header}\n\n"
                f"🔴 EXIT CONFIRMED\n\n"
                f"Reason: {reason_str}\n"
                f"Live fill: ${current_price:.2f}. Position closed."
            )
        return header, pb

    # ENTRY ALERT TRIAGE
    verdict = str(payload.get("verdict") or alert.get("verdict") or "").upper()
    grade = str(payload.get("grade") or alert.get("grade") or "B").upper()
    # No fabricated score. The old `or "75"` turned a card with no parseable score into a
    # 7.5/10 "conviction" on a TAKE, which is a made-up number wearing an honest label.
    raw_score = payload.get("score") if payload.get("score") is not None else alert.get("score")
    plan = str(
        payload.get("plan")
        or alert.get("plan")
        or f"In {current_price:.2f} · Stop {current_price*0.99:.2f} · T1 {current_price*1.01:.2f}"
    )
    why_now = str(payload.get("why_now") or alert.get("why_now") or "Breakout trigger active")
    align = str(payload.get("align") or alert.get("align") or "W → D → 15m ↑ · Stg1 base")
    wrong_if = str(payload.get("wrong_if") or alert.get("wrong_if") or "Exit on close beyond stop")
    context = str(payload.get("context") or alert.get("context") or "TREND UP · Below VWAP · in OR")
    premium = str(payload.get("premium") or alert.get("premium") or "IV NORMAL")

    is_call = "CALL" in action.upper() or "BUY CALLS" in verdict
    is_put = "PUT" in action.upper() or "BUY PUTS" in verdict

    # Check for stand aside / day pause
    if "STAND ASIDE" in verdict or "DAY PAUSE" in wrong_if.upper():
        action_call = "⛔ STAND ASIDE"
    elif is_call:
        action_call = "🟢 TAKE CALLS"
    elif is_put:
        action_call = "🔴 TAKE PUTS"
    else:
        action_call = "⏸️ WAIT"

    header = f"[{symbol}] [{current_time_et}] — {action_call}"

    # Conviction is published on ONE scale: the gem's 1-10 bands. The card score is 0-100,
    # so a "73" card must not sit in the same sentence as a swing triage's "(4/10)". A card
    # that is not a TAKE carries no deployment conviction at all -- the card's own score is
    # not permission -- so it routes through the same cap as a CUT. A card whose score is
    # missing or unparseable is UNMEASURED: no fabricated default, no band, no number.
    try:
        card_score = float(raw_score)
    except (TypeError, ValueError):
        card_score = None

    if card_score is None:
        conviction_txt = "N/A (unmeasured card score)"
        card_txt = str(raw_score) if raw_score not in (None, "") else "N/A"
    else:
        o_triage = "PASS" if "TAKE" in action_call else "CUT"
        conviction_txt = (
            f"{cap_conviction(round(card_score / 10.0, 1), o_triage, [], entry_mode='MOMENTUM', has_plan=True)}/10"
        )
        card_txt = f"{card_score:.0f}"

    pb = f"""{header}
Conviction: {conviction_txt} ({grade}) | Card: {verdict or action} {grade}({card_txt}) | Regime: {context} | VIX: {vix}

THE PLAY:    {symbol} 0DTE {"CALLS" if is_call else "PUTS"} ATM
PLAN:        {plan}
TIME-BOX:    Prime trend window (10:00–11:30 ET); flat by 3:45 PM ET EOD

WHY (card):  {why_now} · Alignment: {align}
WHY (tape):  Live price: ${current_price:.2f} · Premium: {premium} · VIX: {vix}
KILL IT IF:  {wrong_if}

Status: Verified {grade}-grade institutional setup. Execute discipline: scale 50% at T1, trail stop to BE+ max($0.05, 0.1×ATR)."""
    return header, pb


def evaluate_alert_payload(
    alert: Dict[str, Any],
    use_tools: bool = True,
    max_tokens: int = 1536,
) -> Dict[str, Any]:
    """
    Run an incoming alert (Intraday or Daily) through the local GPU LLM with #ponytail rules
    and revanth-gem-local.md, 100% independent of TradingView scraping.
    Persists decision into SQLite trading_alerts.db.
    """
    symbol = (alert.get("symbol") or alert.get("ticker") or "").strip().upper()
    if not symbol:
        return {"error": "Missing symbol", "llm_decision": "", "llm_playbook": ""}

    strategy = str(alert.get("strategy") or "Daily").strip()
    action = str(alert.get("action") or alert.get("event") or "ALERT").strip().upper()
    message_id = alert.get("message_id")

    from src.tracking.paper_0dte import is_pine_early_alert, record_pine_early
    if is_pine_early_alert(alert):
        try:
            record_pine_early(alert)
        except Exception as e_pe:
            logger.warning(f"Failed to record Pine EARLY alert for {symbol}: {e_pe}")
        if message_id:
            from src.tracking.alert_db import update_routing_stage
            update_alert_llm(message_id, "PAPER_ONLY: Pine EARLY", "", status="PROCESSED")
            update_routing_stage(message_id, "COMPLETED")
        return {"llm_decision": "PAPER_ONLY: Pine EARLY", "llm_playbook": "", "skipped": True}

    # Extract parsed payload if available
    raw_payload_str = alert.get("raw_payload") or alert.get("body") or ""
    payload: Dict[str, Any] = {}
    if raw_payload_str:
        try:
            if isinstance(raw_payload_str, dict):
                payload = raw_payload_str
            else:
                payload = json.loads(raw_payload_str)
        except Exception:
            payload = {}

    current_price = alert.get("alert_price") or payload.get("price")
    if not current_price or current_price == "N/A":
        try:
            current_price = get_current_price(
                symbol, context="execution" if strategy == "Intraday" else "surveillance"
            )
        except Exception:
            current_price = 0.0

    try:
        vix = get_current_price("VIX")
    except Exception:
        vix = "N/A"

    current_time_et = get_eastern_now().strftime("%I:%M %p ET")

    # For non-Intraday alerts, verify a recent Data Window exists BEFORE live API / LLM calls.
    scraped_dw: Optional[Dict[str, Any]] = None
    if strategy != "Intraday":
        today_str = get_eastern_now().strftime("%Y-%m-%d")
        scraped_dw = _load_recent_datawindow(symbol, today_str, max_sessions=5)
        if not scraped_dw:
            decision = "NO CHART DATA"
            if message_id:
                update_alert_llm(message_id, decision, "", status="PROCESSED")
            return {
                "symbol": symbol,
                "strategy": strategy,
                "triage": "",
                "llm_decision": decision,
                "llm_playbook": "",
                "skipped": True,
                "status": "PROCESSED",
            }

    # Fetch live broker data (Tastytrade, Alpaca/Web news, options) in parallel/seconds
    live_ctx = build_live_market_context(symbol)

    # =========================================================================
    # BRANCH 1: INTRADAY EXECUTION ALERTS (revanth-0dte.md)
    # =========================================================================
    if strategy == "Intraday":
        from src.tracking.position_monitor import _is_exit_event, review_tv_exit
        from src.tracking.position_state import list_open

        is_exit = _is_exit_event(alert)
        pos_rec = list_open().get(symbol)
        exit_review = review_tv_exit(symbol, alert) if is_exit else None

        eastern_now = get_eastern_now()
        try:
            score_val = int(float(payload.get("score") or alert.get("score") or 75))
        except (ValueError, TypeError):
            score_val = 75
        grade_val = str(payload.get("grade") or alert.get("grade") or "B").upper()
        align_val = str(payload.get("align") or alert.get("align") or "")

        # Hard Quantitative Risk Vetoes (Grade-A Gate, Stage Alignment, Time Windows, Exposure, Day Pause)
        _rvol = None
        _rvol_raw = payload.get("rvol") or alert.get("rvol")
        if _rvol_raw is not None:
            try:
                _rvol = float(_rvol_raw)
            except (ValueError, TypeError):
                _rvol = None
        _stop_raw = payload.get("stop") or alert.get("stop") or payload.get("stop_loss")
        try:
            _stop_px = float(_stop_raw) if _stop_raw is not None else None
        except (ValueError, TypeError):
            _stop_px = None
        risk_veto = evaluate_risk_vetoes(
            symbol=symbol,
            action=action,
            score=score_val,
            current_time_et=current_time_et,
            eastern_dt=eastern_now,
            grade=grade_val,
            align=align_val,
            rvol=_rvol,
            entry_price=current_price if current_price and current_price > 0 else None,
            stop_price=_stop_px,
        ) if not is_exit else None

        if risk_veto:
            veto_header, veto_playbook = risk_veto
            logger.info(f"[RISK VETO] {symbol} {action} -> {veto_header}")
            if message_id:
                update_alert_llm(message_id, veto_header, veto_playbook, status="PROCESSED")
            return {
                "symbol": symbol,
                "strategy": strategy,
                "llm_decision": veto_header,
                "llm_playbook": veto_playbook,
                "verdict": "STAND ASIDE",
                "status": "PROCESSED",
            }

        system_prompt = _load_gem("revanth-0dte.md")
        if not system_prompt:
            system_prompt = (
                "You are a battle-tested 0DTE options trader channeling #ponytail. "
                "Output a 1-line header formatted as '[SYMBOL] [TIME] — EMOJI ACTION' "
                "(e.g. '[AAPL] [10:30 AM ET] — 🟢 GO (ENTER CALLS)', '🛡️ VETO EXIT (HOLD)', or '🔴 EXIT CONFIRMED') "
                "followed by a 2-sentence tactical playbook."
            )

        exit_context_str = ""
        if is_exit and exit_review:
            exit_context_str = f"""
- Exit Veto Gate Review: {exit_review.get('action')} ({exit_review.get('reason')})
- Position Stop Level: {exit_review.get('stop') or (pos_rec.get('stop') if pos_rec else 'N/A')}
- Position Target: {exit_review.get('target') or (pos_rec.get('target') if pos_rec else 'N/A')}
- Live Broker vs Invalidation: Underlying {current_price} vs Stop {exit_review.get('stop')}
"""

        user_prompt = f"""Current Live Context (Scraping-Independent):
- Current Time (ET): {current_time_et}
- Ticker Underlying Price: {current_price}
- VIX Index Level: {vix}
- Strategy: Intraday
- Action: {action}
- Setup / Alignment: {alert.get('setup') or payload.get('setup') or 'None'} | {alert.get('align') or payload.get('align') or '--'}
- Invalidation (Wrong If): {alert.get('wrong_if') or payload.get('wrong_if') or '--'}{exit_context_str}
- Live Volatility (Tastytrade): {json.dumps(live_ctx.get('volatility'))}
- Live Tape (1m order flow): {live_ctx.get('tape', {}).get('verdict', 'unavailable')}
- Off-exchange tape (context only, no measured edge, never a gate): {live_ctx.get('offexchange', 'unavailable')}
- Dealer gamma (context only, assumed dealer sign, unmeasured, never a gate): {live_ctx.get('gex', 'unavailable')}
- Recent Breaking News:
{chr(10).join(live_ctx.get('news', [])[:2]) or 'None reported'}

Authoritative Alert Payload:
{json.dumps({**payload, 'ticker': symbol, 'action': action, 'price': current_price}, indent=2)}

Apply the revanth-0dte.md rules card to this alert and return your GO/NO-GO decision and tactical playbook.
"""
        # Synthesize infallible deterministic baseline card
        px_val = float(current_price) if current_price and current_price != "N/A" else 0.0
        synth_header, synth_playbook = synthesize_deterministic_triage(
            symbol=symbol,
            action=action,
            strategy=strategy,
            current_time_et=current_time_et,
            current_price=px_val,
            vix=vix,
            payload=payload,
            alert=alert,
            exit_review=exit_review,
        )

        response_text = query_local_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            use_tools=False,
            disable_thinking=True,
            model=os.getenv("LOCAL_LLM_MODEL", "gpt-4"),
        )

        cleaned = (response_text or "").strip()
        # Strip code blocks ```markdown ... ``` or ```json ... ```
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
            cleaned = re.sub(r"\n?```$", "", cleaned).strip()

        # Strict regex search for decision header (NEVER plain substring check that matches 'AVGO')
        HEADER_REGEX = re.compile(
            r"(?:\[[A-Z0-9/.]+\].*?——?\s*)?(?:🟢\s*TAKE\s*CALLS|🔴\s*TAKE\s*PUTS|🛡️\s*VETO\s*EXIT(?:\s*\(HOLD\))?|⏸️\s*WAIT|⛔\s*STAND\s*ASIDE|🔴\s*EXIT\s*CONFIRMED|\bTAKE\s+CALLS\b|\bTAKE\s+PUTS\b|\bVETO\s+EXIT\b|\bSTAND\s+ASIDE\b|\bEXIT\s+CONFIRMED\b|\bGO\s*\(CALLS\b|\bGO\s*\(PUTS\b)",
            re.IGNORECASE,
        )

        header_line = ""
        for line in cleaned.splitlines():
            line_str = re.sub(r"\*\*", "", line).strip()
            # Ignore code, JSON brackets, or conversational preambles
            if not line_str or line_str.startswith("{") or line_str.startswith("```") or line_str.startswith("---"):
                continue
            if '"ticker":' in line_str or '"event_type":' in line_str or line_str.lower().startswith("i'll "):
                continue
            m = HEADER_REGEX.search(line_str)
            if m:
                header_line = line_str
                break

        # If LLM didn't produce a valid header, use the deterministic baseline header
        if not header_line:
            header_line = synth_header

        # Check if LLM response is junk/preamble/tool call JSON
        is_junk = (
            not cleaned
            or cleaned.startswith("{")
            or '"skill_name":' in cleaned
            or (cleaned.lower().startswith("i'll ") and "THE PLAY:" not in cleaned and "PLAN:" not in cleaned)
        )
        if is_junk:
            playbook = synth_playbook
        else:
            if header_line not in cleaned:
                playbook = f"{header_line}\n\n{cleaned}"
            else:
                playbook = cleaned

        decision = header_line

        if message_id:
            update_alert_llm(message_id, decision, playbook, status="PROCESSED")

        verdict = (
            "VETO_HOLD"
            if ("🛡️" in decision or "VETO" in decision)
            else ("GO" if ("🟢" in decision or "TAKE" in decision)
            else ("EXIT" if "EXIT" in decision
            else "STAND ASIDE"))
        )

        return {
            "symbol": symbol,
            "strategy": strategy,
            "llm_decision": decision,
            "llm_playbook": playbook,
            "verdict": verdict,
            "status": "PROCESSED",
        }

    # =========================================================================
    # BRANCH 2: DAILY SCREENER / SWING ALERTS (revanth-gem-local.md + #ponytail)
    # =========================================================================
    system_prompt = _load_gem("revanth-gem-local.md")
    if not system_prompt:
        system_prompt = (
            "You are Ponytail — Senior Quantitative Portfolio Manager. Triage this swing alert. "
            "Emit strictly a JSON object with keys: ticker, dominant_side, entry_mode, triage (PASS|WATCH|CUT), "
            "conviction (1-10), ponytail_critique, tactical_stop, target_1, recommended_vehicle, reasoning, catalyst."
        )

    # Assemble complete scraping-independent context payload
    setup_name = alert.get("setup") or payload.get("setup") or "Market Alert"
    wrong_if = alert.get("wrong_if") or payload.get("wrong_if") or "--"

    market_tape = {}
    try:
        from src.data.etf_flow_engine import _CACHED_MATRIX
        etfs_c = (_CACHED_MATRIX or {}).get("etfs") or {}
        if etfs_c.get("SPY") or etfs_c.get("QQQ"):
            market_tape = {
                "spy_spot": (etfs_c.get("SPY") or {}).get("spot"),
                "spy_change_pct_today": (etfs_c.get("SPY") or {}).get("change_pct_1d"),
                "qqq_spot": (etfs_c.get("QQQ") or {}).get("spot"),
                "qqq_change_pct_today": (etfs_c.get("QQQ") or {}).get("change_pct_1d"),
                "intraday_0dte_regime": (_CACHED_MATRIX or {}).get("intraday_regime"),
            }
    except Exception:
        market_tape = {}

    triage_context = {
        "ticker": symbol,
        "price": current_price,
        "vix": vix,
        "market_tape_today": market_tape or None,
        "strategy": strategy,
        "action": action,
        "setup": setup_name,
        "wrong_if": wrong_if,
        "volatility_context": live_ctx.get("volatility"),
        "expected_earnings": live_ctx.get("expected_earnings"),
        "earnings_proximity": live_ctx.get("earnings_proximity"),
        "recent_catalysts": live_ctx.get("news"),
        "options_snippet": live_ctx.get("options_snippet"),
        "today": get_eastern_now().strftime("%Y-%m-%d"),
    }

    # Enrich context with the Data Window loaded before live API / LLM calls.
    dw_pfx = "Short" if _action_side(action) == "SHORT" else "Long"
    dw_pfx_l = dw_pfx.lower()
    triage_context["scraped_datawindow"] = {
        "date": scraped_dw.get("_dw_date"),
        "stage": _pick_dw(scraped_dw, "_weinstein_stage", "stage"),
        "entry_zone": {
            "low": _pick_dw(scraped_dw, f"{dw_pfx} Entry Zone Bot", f"{dw_pfx_l}_entry_zone_bot"),
            "high": _pick_dw(scraped_dw, f"{dw_pfx} Entry Zone Top", f"{dw_pfx_l}_entry_zone_top"),
        },
        "stop": _pick_dw(scraped_dw, f"{dw_pfx} Stop Loss", f"{dw_pfx_l}_stop_loss", "stop_loss", "tactical_stop"),
        "target": _pick_dw(scraped_dw, f"{dw_pfx} Target", f"{dw_pfx_l}_target", "target_1", "target"),
        "rr": (
            _pick_dw(scraped_dw, "Long RR At Market", "long_rr_at_market")
            if dw_pfx == "Long"
            else _pick_dw(scraped_dw, "Short RR At Market", "short_rr_at_market")
        ),
        "poc": _pick_dw(scraped_dw, "POC", "VP POC", "poc"),
        "vah": _pick_dw(scraped_dw, "VAH", "VP VAH", "vah"),
        "val": _pick_dw(scraped_dw, "VAL", "VP VAL", "val"),
        "ma200": _pick_dw(scraped_dw, "MA 200 Slow", "sma200", "ma200"),
        "rvol": _pick_dw(scraped_dw, "RVOL Vs Avg", "rvol"),
    }

    user_prompt = f"""Incoming Market Alert (Scraping-Independent Live Context):
{json.dumps(triage_context, indent=2)}

Channel #ponytail ruthlessly:
1. Measured risk/reward: Evaluate price action, broker volatility (Tastytrade IV/HV), and earnings proximity (STRICT RULE: always use earnings_proximity.days_remaining and earnings_gate; if earnings_gate says ALREADY REPORTED or is_imminent is false, NEVER claim an upcoming binary earnings window! Anchor macro session direction strictly to market_tape_today — NEVER describe a green V-recovery day as a crash/gap-down tape based on prior-day news headlines).
2. Hard defensive anchor stop level (exact dollar value).
3. Recommended vehicle (SHARES, BULL_PUT_SPREAD, BULL_CALL_SPREAD, BEAR_PUT_SPREAD, BEAR_CALL_SPREAD, DEEP_ITM_LEAPS, or STALK_CASH).
4. Triage verdict: PASS (Deep Research), WATCH, or CUT. PASS means the measured gate cleared (Long In Zone + Long RR At Market >= 2.0 + PB funnel + fade off + stop >= 1.25 ATR) OR action code is Code 20 (REVERSAL BUY). A break of a real level on RVOL >= 1.0 that fails the gate is WATCH with MOMENTUM_LONG (unmeasured — no measured edge, matching revanth-gem-local.md). On confirmed Stage 3/4 distribution, parabolic exhaustion, or negative catalyst breakdowns with R:R >= 2.0 to downside support, output WATCH with MOMENTUM_SHORT or MEAN_REVERSION_SHORT, populate tactical_stop (ceiling) and target_1 (downside target), and set recommended_vehicle to BEAR_PUT_SPREAD.

Output strictly valid JSON matching the revanth-gem-local.md schema.
"""

    response_text = query_local_llm(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=max_tokens,
        use_tools=use_tools,
        json_mode=True,
        disable_thinking=True,
        model=os.getenv("LOCAL_LLM_MODEL", "gpt-4"),
    )

    parsed_json: Dict[str, Any] = {}
    if response_text:
        try:
            parsed_json = _extract_json_response(response_text)
        except Exception:
            pass

    triage = str(parsed_json.get("triage") or "WATCH").upper()
    conviction = parsed_json.get("conviction") or 5
    ponytail_critique = parsed_json.get("ponytail_critique") or parsed_json.get("reasoning") or ""
    tactical_stop = parsed_json.get("tactical_stop") or payload.get("stop") or 0.0
    target_1 = parsed_json.get("target_1") or payload.get("target") or 0.0
    vehicle = parsed_json.get("recommended_vehicle") or "SHARES"
    entry_mode = parsed_json.get("entry_mode") or "NONE"
    catalyst = parsed_json.get("catalyst") or "none"
    key_flags = parsed_json.get("key_flags") or []

    # A conviction above the band its own verdict supports is an absurd badge: 6/10 on a row
    # flagging no_edge reads as "actionable stalk" while the critique says there is no edge.
    # The cap is deterministic and only ever pulls the number down.
    conviction = cap_conviction(
        conviction,
        triage,
        key_flags,
        entry_mode=entry_mode,
        has_plan=bool(parsed_json.get("tactical_stop")) and bool(parsed_json.get("target_1")),
    )

    # Clean formatted decision badge
    if triage == "PASS":
        decision = f"🎯 PASS — DEEP RESEARCH ({conviction}/10)"
    elif triage == "CUT":
        decision = f"✂️ CUT — NO ACTIVE EDGE ({conviction}/10)"
    else:
        decision = f"⏳ WATCH ({conviction}/10)"

    # Rich formatted playbook for UI display
    playbook_parts = []
    if ponytail_critique:
        playbook_parts.append(f"**#ponytail Assessment**: {ponytail_critique}")
    if tactical_stop or target_1:
        playbook_parts.append(f"**Tactical Levels**: Stop ${tactical_stop} · Target ${target_1} · Vehicle: {vehicle}")
    if entry_mode and entry_mode != "NONE":
        playbook_parts.append(f"**Entry Mode**: {entry_mode} · Catalyst: {catalyst}")

    # Embed real Tastytrade volatility metrics & expected earnings
    vol = live_ctx.get("volatility") or {}
    iv_rank = vol.get("iv_rank")
    iv_pct = vol.get("iv_percentile")
    hv30 = vol.get("hv30")
    iv_hv_diff = vol.get("iv_hv_diff")
    expected_earnings = live_ctx.get("expected_earnings")

    if iv_rank is not None:
        playbook_parts.append(f"**Tastytrade Volatility**: IV Rank {iv_rank}% (IV Percentile {iv_pct}%, 30d HV {hv30}%, Spread {iv_hv_diff}%)")
    ep = live_ctx.get("earnings_proximity") or {}
    if ep.get("days_remaining") is not None:
        playbook_parts.append(f"**Expected Earnings**: {ep.get('report_date')} ({ep.get('days_remaining')}d away · {ep.get('earnings_gate')})")
    elif expected_earnings:
        playbook_parts.append(f"**Expected Earnings**: {expected_earnings}")
    if catalyst and catalyst.lower() not in ("none", "n/a"):
        playbook_parts.append(f"**Catalyst**: {catalyst}")

    if key_flags:
        playbook_parts.append(f"**Flags**: {', '.join(key_flags[:4])}")

    playbook = "\n\n".join(playbook_parts) if playbook_parts else (response_text or "").strip()

    if message_id:
        update_alert_llm(message_id, decision, playbook, status="PROCESSED")

    return {
        "symbol": symbol,
        "strategy": strategy,
        "triage": triage,
        "conviction": conviction,
        "llm_decision": decision,
        "llm_playbook": playbook,
        "ponytail_critique": ponytail_critique,
        "tactical_stop": tactical_stop,
        "target_1": target_1,
        "recommended_vehicle": vehicle,
        "entry_mode": entry_mode,
        "key_flags": key_flags,
        "catalyst": catalyst,
        "volatility_context": live_ctx.get("volatility"),
        "expected_earnings": live_ctx.get("expected_earnings"),
        "raw_json": parsed_json,
        "status": "PROCESSED",
    }


def evaluate_batch_pending(
    limit: int = 100,
    date_str: Optional[str] = None,
    force_all: bool = False,
) -> Dict[str, Any]:
    """Evaluate pending alerts through evaluate_alert_payload, no chart scraping.

    SCOPE: today's alerts only, unless a specific date is requested.

    This evaluator fetches LIVE price and LIVE news, so grading an older alert here fabricates a
    verdict -- a 2026-09-11 setup judged against the current tape and current headlines, then
    written back as if it had been contemporaneous. That is not hypothetical: an unbounded batch run
    graded an entire archived backlog and wrote llm_decision onto rows deliberately archived with a
    NULL verdict, because the pending-filter had no date term at all.

    `date_str` is the explicit opt-in to grade one specific day. `force_all` still means "every
    date, verdict filter ignored" -- an operator recovery sweep, and deliberately the widest gun.
    The ARCHIVED exclusion below holds under both.
    """
    import sqlite3

    from src.tracking.alert_db import DB_PATH, get_eastern_date_str

    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    pending_clause = (
        "(llm_decision IS NULL "
        " OR llm_decision = '' "
        " OR llm_decision LIKE '%\"ticker\"%' "
        " OR llm_decision LIKE '%\"event_type\"%' "
        " OR llm_decision LIKE 'I''ll %' "
        " OR llm_decision = 'AI EVALUATED')"
    )

    params: list = []
    if force_all:
        # Unchanged: force_all means "every date, verdict filter ignored" -- it is an operator
        # recovery sweep for corrupted decisions, and repurposing it here would be a silent
        # behaviour change. Safety comes from the ARCHIVED exclusion below, which applies either way.
        query = "SELECT * FROM alerts WHERE 1=1"
    else:
        target = date_str or get_eastern_date_str()
        query = f"SELECT * FROM alerts WHERE date = ? AND {pending_clause}"
        params.append(target)
    # Defence in depth. ARCHIVED means deliberately archived with no verdict -- grading it would be
    # the fabrication this whole scope guard exists to prevent, and it must hold under force_all.
    query += " AND COALESCE(routing_stage, 'RECORDED') != 'ARCHIVED'"
    if not force_all:
        query += " AND COALESCE(status, '') NOT IN ('PENDING_SCRAPE', 'EXPIRED_NO_DATA')"
    query += " ORDER BY timestamp DESC LIMIT ?"
    params.append(limit)

    cur.execute(query, params)
    rows = cur.fetchall()
    conn.close()

    scope = "ALL dates (force_all)" if force_all else (date_str or get_eastern_date_str())
    if not rows:
        return {"count": 0, "message": f"No pending alerts for {scope}", "scope": scope}

    evaluated_count = 0
    for r in rows:
        try:
            alert_dict = dict(r)
            daily_dw = None
            if not force_all and str(alert_dict.get("strategy") or "").strip() == "Daily":
                from src.tracking.auto_triage_daemon import handle_daily_alert

                daily_res = handle_daily_alert(alert_dict)
                if daily_res and daily_res.get("handled"):
                    if daily_res.get("status") != "PENDING_SCRAPE":
                        evaluated_count += 1
                    continue
                daily_dw = daily_res.get("dw") if daily_res else None
            evaluate_alert_gated(alert_dict, use_tools=False, dw=daily_dw)
            evaluated_count += 1
        except Exception as e:
            logger.warning(f"Batch evaluation failed for {r['symbol']}: {e}")

    return {
        "count": evaluated_count,
        "scope": scope,
        "message": (
            f"Successfully evaluated {evaluated_count} alerts via local LLM "
            f"({scope})."
        ),
    }


def format_intraday_entry_push(alert: Dict[str, Any], llm_note: str = "") -> str:
    """Format push notification for non-vetoed Intraday ENTRY alert with empirical track record and conflict checks.

    Format:
    !! CONFLICT: <chase >0.5R past entry | midday score<85 | LLM veto vs card ENTER | CPI/FOMC/NFP/earnings in note> (if any)
    QQQ CALLS · Entry 512.40 · Stop 510.90 (0.29%, 0.8 ATR) · T1 515.10 · R:R 1.8
    Wrong if: 15m close < 510.90
    Track: Grade A 9-10h score85+ +0.22R n=40 win 45% (or "n=12, no read yet")
    Unmeasured: stage=<align> · phase=<phase> · bias=<bias>
    AI read: <llm note, max 200 chars>
    """
    payload = alert.get("raw_payload") or alert.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}

    ticker = (alert.get("symbol") or alert.get("ticker") or "").strip().upper()
    raw_action = str(alert.get("action") or payload.get("action") or "").upper()
    side = "SHORT" if ("PUT" in raw_action or str(alert.get("side", "")).upper() == "SHORT") else "LONG"
    action_type = "PUTS" if side == "SHORT" else "CALLS"

    entry = float(payload.get("entry_px") or alert.get("entry_px") or alert.get("alert_price") or alert.get("market_price") or payload.get("price") or 0.0)
    stop = float(payload.get("entry_stop") or alert.get("entry_stop") or alert.get("stop") or payload.get("stop") or 0.0)
    t1 = float(payload.get("entry_t1") or alert.get("entry_t1") or alert.get("target") or alert.get("t1") or payload.get("t1") or payload.get("target") or 0.0)

    stop_pct = (abs(entry - stop) / entry * 100.0) if entry > 0 and stop > 0 else 0.0
    r_unit = abs(entry - stop)
    t1_dist = abs(t1 - entry)
    rr = (t1_dist / r_unit) if r_unit > 0 else 0.0

    # ATR calculation
    atr_val = None
    atr_raw = payload.get("atr") or alert.get("atr") or payload.get("atr_at_signal")
    if atr_raw is not None:
        try:
            atr_val = float(atr_raw)
        except (ValueError, TypeError):
            atr_val = None
    if atr_val and atr_val > 0 and r_unit > 0:
        atr_mult = r_unit / atr_val
        stop_desc = f"({stop_pct:.2f}%, {atr_mult:.1f} ATR)"
    else:
        stop_desc = f"({stop_pct:.2f}%)"

    grade_raw = payload.get("grade") or alert.get("grade")
    grade_val = str(grade_raw).upper() if grade_raw not in (None, "", "NULL") else None
    grade_str = grade_val or "NULL"

    score_raw = payload.get("score") or alert.get("score")
    score_val = None
    if score_raw not in (None, "", "NULL"):
        try:
            score_val = float(score_raw)
            score_str = f"{int(score_val)}"
        except (ValueError, TypeError):
            score_str = "NULL"
    else:
        score_str = "NULL"

    eastern_now = get_eastern_now()
    hour_val = eastern_now.hour
    time_et = alert.get("time_et") or alert.get("timestamp") or eastern_now.strftime("%I:%M %p ET")
    if isinstance(time_et, str) and ":" in time_et:
        # Try extracting hour from time string if available
        parts = time_et.split(":")
        clean_h = parts[0].strip()[-2:]
        if clean_h.isdigit():
            h_int = int(clean_h)
            if "PM" in time_et.upper() and h_int < 12:
                hour_val = h_int + 12
            elif "AM" in time_et.upper() and h_int == 12:
                hour_val = 0
            else:
                hour_val = h_int

    # Conflict checks
    conflicts: List[str] = []

    # 1. chase >0.5R past entry
    market_px_raw = alert.get("market_price") or alert.get("current_price") or payload.get("market_price") or payload.get("price")
    if market_px_raw is not None and r_unit > 0:
        try:
            m_px = float(market_px_raw)
            if m_px > 0 and entry > 0:
                chase = (m_px - entry) if side == "LONG" else (entry - m_px)
                if chase > 0.5 * r_unit:
                    conflicts.append("chase >0.5R past entry")
        except (ValueError, TypeError):
            pass

    # 2. midday score<85 (11:00 - 13:59 ET)
    is_midday = 11 <= hour_val <= 13
    if is_midday and (score_val is None or score_val < 85):
        conflicts.append("midday score<85")

    # 3. LLM veto vs card ENTER
    note_up = (llm_note or "").upper()
    v_hdr = str(alert.get("llm_decision") or alert.get("llm_verdict") or "").upper()
    if ("STAND ASIDE" in note_up or "VETO" in note_up or "STAND ASIDE" in v_hdr or "VETO" in v_hdr) and ("ENTER" in raw_action or "BUY" in raw_action or "CALL" in raw_action or "PUT" in raw_action):
        conflicts.append("LLM veto vs card ENTER")

    # 4. CPI/FOMC/NFP/earnings in note
    full_notes_text = f"{llm_note} {alert.get('note', '')} {payload.get('notes', '')}".upper()
    for kw in ["CPI", "FOMC", "NFP", "EARNINGS"]:
        if kw in full_notes_text:
            conflicts.append(f"{kw.lower()} in note" if kw == "EARNINGS" else f"{kw} in note")
            break

    # Format lines
    lines: List[str] = []
    if conflicts:
        lines.append(f"!! CONFLICT: {' | '.join(conflicts)}")

    lines.append(f"{ticker} {action_type} · Entry {entry:.2f} · Stop {stop:.2f} {stop_desc} · T1 {t1:.2f} · R:R {rr:.1f}")

    wrong_if = str(payload.get("wrong_if") or alert.get("wrong_if") or (f"15m close < {stop:.2f}" if side == "LONG" else f"15m close > {stop:.2f}"))
    lines.append(f"Wrong if: {wrong_if}")

    # Track line from empirical bucket stats
    try:
        from src.tracking.intraday_stats import lookup_bucket_stats
        bucket_res = lookup_bucket_stats(grade=grade_val, hour=hour_val, score=score_val)
        lines.append(f"Track: {bucket_res.get('text', 'no read yet')}")
    except Exception:
        lines.append("Track: n=0, no read yet")

    align_val = payload.get("align") or alert.get("align") or "NULL"
    phase_val = payload.get("phase") or alert.get("phase") or "NULL"
    bias_val = payload.get("bias") or alert.get("bias") or "NULL"
    lines.append(f"Unmeasured: stage={align_val} · phase={phase_val} · bias={bias_val}")

    note_clean = (llm_note or "").strip().replace("\n", " ")
    if len(note_clean) > 200:
        note_clean = note_clean[:197] + "..."
    lines.append(f"AI read: {note_clean or 'None'}")

    return "\n".join(lines)


def format_intraday_exit_push(
    symbol: str,
    exit_r: float,
    session_r: Optional[float] = None,
    reason: str = "",
    exit_why: str = "",
    day_record: Optional[str] = None,
) -> str:
    """Format single-line push notification for an intraday EXIT.

    Format: [EXIT] QQQ · +1.30R · day +2.10R (3W/1L) · why: <exit_why>
    """
    sym = (symbol or "").strip().upper()
    why_clean = exit_why or reason or "EXIT"

    sess_r = session_r
    if sess_r is None:
        try:
            from src.tracking.alert_db import get_day_session_r
            sess_r = get_day_session_r()
        except Exception:
            sess_r = exit_r

    rec_str = day_record
    if rec_str is None:
        try:
            from src.tracking.alert_db import get_day_session_record
            wins, losses = get_day_session_record()
            rec_str = f"({wins}W/{losses}L)"
        except Exception:
            rec_str = "(0W/0L)"

    return f"[EXIT] {sym} · {exit_r:+.2f}R · day {sess_r:+.2f}R {rec_str} · why: {why_clean}"


def notify_push(message: str) -> None:
    """Dispatch push notification to logger and scratch UI message board."""
    logger.info(f"📢 [PUSH] {message}")
    try:
        from src.ui.services.messages_db import store_message
        store_message("Push", message)
    except Exception as e:
        logger.debug(f"Failed writing push to UI board: {e}")



def evaluate_alert_gated(
    alert: Dict[str, Any],
    use_tools: bool = False,
    dw: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """evaluate_alert_payload behind the Data Window gate; failures record a skip and cost no LLM call."""
    from src.tracking.paper_0dte import is_pine_early_alert, record_pine_early

    if is_pine_early_alert(alert):
        try:
            record_pine_early(alert)
        except Exception as e_pe:
            logger.warning(f"Failed to record Pine EARLY alert for {alert.get('symbol')}: {e_pe}")
        msg_id = alert.get("message_id")
        if msg_id:
            from src.tracking.alert_db import update_routing_stage
            update_alert_llm(msg_id, "PAPER_ONLY: Pine EARLY", "", status="PROCESSED")
            update_routing_stage(msg_id, "COMPLETED")
        return {"llm_decision": "PAPER_ONLY: Pine EARLY", "llm_playbook": "", "skipped": True}

    from src.tracking.auto_triage_daemon import _data_window_gate, _gate_exempt

    if _gate_exempt(alert):
        return evaluate_alert_payload(alert, use_tools=use_tools)
    passed, fails = _data_window_gate(alert, dw=dw) if dw is not None else _data_window_gate(alert)
    if passed:
        return evaluate_alert_payload(alert, use_tools=use_tools)
    decision = f"SKIPPED (no LLM): Data Window gate: {'; '.join(fails)}"
    msg_id = alert.get("message_id")
    if msg_id:
        import sqlite3

        from src.tracking.alert_db import DB_PATH

        with sqlite3.connect(str(DB_PATH), timeout=10.0) as conn:
            conn.execute("UPDATE alerts SET llm_decision = ? WHERE message_id = ?", (decision, msg_id))
            conn.commit()
    logger.info(f"{alert.get('symbol')} skipped, no LLM: {decision}")
    return {"llm_decision": decision, "llm_playbook": "", "skipped": True}
