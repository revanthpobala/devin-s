"""
src/ui/services/opportunity_service.py

Real-Time Opportunity Synthesis & Live Market Dynamics Engine.
Continuously integrates rolling deep research reports, live market quotes,
Schwab 1000 screener coils, and actionable TradingView alerts into a unified,
dynamic opportunity stream.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src import config
from src.clients.price_client import get_current_prices_batch
from src.logic.report_level_extractor import extract_watch_levels_from_report
from src.tracking.ops_alerts import is_test_ticker
from src.tracking.watch_manager import placeholder_rows_sql
from src.ui.state import get_db as _get_db

logger = logging.getLogger(__name__)

_OPPS_CACHE: Optional[List[Dict[str, Any]]] = None
_OPPS_CACHE_TIME: float = 0.0
_OPPS_CACHE_TTL: float = 20.0

_ALERTS_CACHE: Optional[List[Dict[str, Any]]] = None
_ALERTS_CACHE_TIME: float = 0.0
_ALERTS_CACHE_TTL: float = 10.0



def get_live_market_pulse() -> Dict[str, Any]:
    """Fetch live market phase, clocks, and quotes for SPY, QQQ, VIX."""
    now_et = datetime.now(ZoneInfo("America/New_York"))
    now_mt = datetime.now(ZoneInfo("America/Denver"))
    is_weekday = now_et.weekday() < 5

    rth_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    rth_close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    pre_open = now_et.replace(hour=4, minute=0, second=0, microsecond=0)
    post_close = now_et.replace(hour=20, minute=0, second=0, microsecond=0)

    if not is_weekday:
        market_phase = "WEEKEND_CLOSED"
        market_open = False
        market_status_text = "🔴 MARKET CLOSED (Weekend)"
    elif rth_open <= now_et <= rth_close:
        market_phase = "REGULAR_OPEN"
        market_open = True
        market_status_text = f"🟢 REGULAR MARKET OPEN ({now_mt.strftime('%I:%M %p').lstrip('0')} MT)"
    elif rth_close < now_et <= post_close:
        market_phase = "AFTER_HOURS"
        market_open = False
        market_status_text = f"🟡 AFTER-HOURS ({now_mt.strftime('%I:%M %p').lstrip('0')} MT)"
    elif pre_open <= now_et < rth_open:
        market_phase = "PRE_MARKET"
        market_open = False
        market_status_text = f"🟠 PRE-MARKET ({now_mt.strftime('%I:%M %p').lstrip('0')} MT)"
    else:
        market_phase = "OVERNIGHT_CLOSED"
        market_open = False
        market_status_text = f"🔴 MARKET CLOSED ({now_mt.strftime('%I:%M %p').lstrip('0')} MT)"

    pulse_tickers = ["SPY", "QQQ", "^VIX"]
    quotes: Dict[str, float] = {}
    try:
        quotes = get_current_prices_batch(pulse_tickers, context="pulse")
    except Exception as e:
        logger.debug(f"Failed fetching market pulse quotes: {e}")

    spy_px = quotes.get("SPY") or quotes.get("spy")
    qqq_px = quotes.get("QQQ") or quotes.get("qqq")
    vix_px = quotes.get("VIX") or quotes.get("^VIX") or quotes.get("^vix")

    return {
        "market_open": market_open,
        "market_phase": market_phase,
        "market_status_text": market_status_text,
        "time_et": now_et.strftime("%I:%M:%S %p ET"),
        "time_mt": now_mt.strftime("%I:%M:%S %p MT"),
        "spy": round(spy_px, 2) if spy_px else None,
        "qqq": round(qqq_px, 2) if qqq_px else None,
        "vix": round(vix_px, 2) if vix_px else None,
        "timestamp": now_et.isoformat(),
    }


def _determine_vintage(report_file: Path, report_date_str: str, now_mt: datetime) -> str:
    """Human-readable vintage badge for research freshness."""
    try:
        mtime = datetime.fromtimestamp(report_file.stat().st_mtime, tz=timezone.utc)
        mtime_mt = mtime.astimezone(ZoneInfo("America/Denver"))
        today_mt_str = now_mt.strftime("%Y-%m-%d")
        yesterday_mt_str = (now_mt - timedelta(days=1)).strftime("%Y-%m-%d")

        if report_date_str == today_mt_str or mtime_mt.strftime("%Y-%m-%d") == today_mt_str:
            return f"⚡ TODAY ({mtime_mt.strftime('%I:%M %p').lstrip('0')} MT)"
        elif report_date_str == yesterday_mt_str or mtime_mt.strftime("%Y-%m-%d") == yesterday_mt_str:
            return f"📅 Yesterday ({mtime_mt.strftime('%b %d')})"
        else:
            days_ago = (now_mt.date() - mtime_mt.date()).days
            return f"📅 {mtime_mt.strftime('%b %d')} ({days_ago}d ago)"
    except Exception:
        return f"📅 {report_date_str}"


def _extract_pm_takeaways(arbitration_path: Path, max_bullets: int = 2) -> List[str]:
    """Extract PM Arbitration key directives & catalyst takeaway bullets."""
    if not arbitration_path.exists():
        return []
    try:
        text = arbitration_path.read_text(encoding="utf-8")
        bullets = []

        case_for_match = re.search(r"##\s*🟢\s*THE CASE FOR[\s\S]*?(?=##|\Z)", text, re.IGNORECASE)
        if case_for_match:
            case_text = case_for_match.group(0)
            items = re.findall(r"^\d+\.\s*\*\*([^*]+)\*\*:?\s*([^\n]+)", case_text, re.MULTILINE)
            for title, desc in items:
                bullets.append(f"<b>{title.strip()}</b>: {desc.strip()}")
                if len(bullets) >= max_bullets:
                    return bullets

        ruling_match = re.search(r"##\s*⚖️\s*THE JUDGE'S FINAL RULING[\s\S]*?(?=##|\Z)", text, re.IGNORECASE)
        if ruling_match and len(bullets) < max_bullets:
            ruling_text = ruling_match.group(0)
            items = re.findall(r"^\*\s*\*\*([^*]+)\*\*:?\s*([^\n]+)", ruling_text, re.MULTILINE)
            for title, desc in items:
                bullets.append(f"<b>{title.strip()}</b>: {desc.strip()}")
                if len(bullets) >= max_bullets:
                    return bullets

        if not bullets:
            clean = re.sub(r"```[\s\S]*?```", "", text)
            for line in clean.splitlines():
                line = line.strip()
                if line.startswith(("#", ">", "---", "* **Final Verdict")):
                    continue
                if len(line) > 30:
                    bullets.append(line[:130] + ("..." if len(line) > 130 else ""))
                    if len(bullets) >= max_bullets:
                        break
        return bullets
    except Exception as e:
        logger.debug(f"Failed extracting PM bullets from {arbitration_path}: {e}")
        return []


_REL10_MAP: Dict[str, Dict[str, float]] = {}
_REL10_AT: float = 0.0
_REL10_TTL: float = 1800.0


def _rel10_closes() -> Dict[str, Dict[str, float]]:
    """{symbol: {date: close}} from the on-disk daily bar cache. One unpickle per 30 min.

    Reading bars per symbol through get_bars_since_date costs ~9s each on a network volume, which
    would blow the desk's 20s payload budget for ~200 setups. The cache file already holds every
    researched name, so this stays offline and bounded.
    """
    global _REL10_MAP, _REL10_AT
    now = time.time()
    if _REL10_MAP and (now - _REL10_AT) < _REL10_TTL:
        return _REL10_MAP
    out: Dict[str, Dict[str, float]] = {}
    try:
        from src.tracking.alert_setups import _tracking_dir, _unpickle_compat
        import pandas as _pd

        for name in ("alert_bars_v2.pkl", "alert_bars_cache.pkl"):
            p = _tracking_dir() / name
            if not p.exists():
                continue
            try:
                c = _unpickle_compat(p.read_bytes())
            except Exception:
                continue
            for sym, d in (c.get("bars") or {}).items():
                try:
                    df = d if hasattr(d, "sort_values") else _pd.DataFrame(d)
                    if "date" in df.columns and "close" in df.columns:
                        out[sym.upper()] = {str(x)[:10]: float(y) for x, y in zip(df["date"], df["close"]) if float(y or 0) > 0}
                except Exception:
                    continue
            if out:
                break
    except Exception as e:
        logger.debug(f"rel10 bar cache unavailable: {e}")
    _REL10_MAP, _REL10_AT = out, now
    return out


def _rel10_vs_spy(sym: str, d_str: str) -> Optional[float]:
    """10-session stock return minus SPY's over the same bars (None when the cache lacks the name)."""
    try:
        closes = _rel10_closes()
        me, spy = closes.get((sym or "").upper()), closes.get("SPY")
        if not me or not spy:
            return None
        cutoff = str(d_str)[:10]
        mine = [c for d, c in sorted(me.items()) if d <= cutoff][-11:]
        theirs = [c for d, c in sorted(spy.items()) if d <= cutoff][-11:]
        if len(mine) < 11 or len(theirs) < 11 or mine[0] <= 0 or theirs[0] <= 0:
            return None
        return round((mine[-1] / mine[0] - 1.0) - (theirs[-1] / theirs[0] - 1.0), 4)
    except Exception as e:
        logger.debug(f"[{sym}] rel10_pre unavailable: {e}")
        return None


def _spy_above_ema20() -> Optional[bool]:
    """Return True if SPY > 20d EMA, False if <= 20d EMA, or None when unavailable."""
    tide = (_REGIME_CACHE or {}).get("tide") or {}
    spy_px = float(tide.get("spy") or 0.0)
    ema20 = float(tide.get("ema20") or 0.0)
    if spy_px > 0 and ema20 > 0:
        return spy_px > ema20
    try:
        from src.tracking.execution_validator import get_bars_since_date
        start = (datetime.now(ZoneInfo("America/New_York")) - timedelta(days=50)).strftime("%Y-%m-%d")
        df = get_bars_since_date("SPY", start)
        if df is not None and len(df) >= 20:
            col = next((c for c in df.columns if str(c).lower() == "close"), None)
            if col is not None:
                closes = [float(x) for x in df[col].dropna().tolist()]
                if len(closes) >= 20:
                    ema = closes[0]
                    for c in closes[1:]:
                        ema = (c - ema) * (2.0 / 21.0) + ema
                    return closes[-1] > ema
    except Exception as e:
        logger.debug("SPY EMA20 check failed: %s", e)
    return None


def _report_age_days(report_date, now) -> int:
    try:
        return (now.date() - datetime.strptime(str(report_date)[:10], "%Y-%m-%d").date()).days
    except Exception:
        return 0


_DW_MAX_MEASUREMENT_AGE_DAYS = 1


def _dw_measurement_state(dw: Optional[Dict[str, Any]], plan_date: Any) -> Tuple[str, Optional[str], Optional[int], Optional[str]]:
    """(state, bar_date, age_days, rejection_reason) for execution measurement freshness.

    `load_datawindow()` deliberately falls back through historical folders for research context.
    Execution cannot use that fallback blindly: a today-dated screener row measured on a weeks-old
    bar is unmeasured today. Age is relative to the plan date, so a yesterday plan measured on its
    own bar remains valid; missing measurement dates fail closed.
    """
    if not isinstance(dw, dict) or not dw:
        return "MISSING", None, None, "no Data Window measurement"
    raw_bar = None
    for key in ("time", "date", "Date", "Time", "bar_date"):
        raw = str(dw.get(key) or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", raw):
            raw_bar = raw[:10]
            break
    if not raw_bar:
        return "UNKNOWN", None, None, "Data Window measurement date unknown"
    try:
        from src.utils.market_calendar import trading_days_between
        plan_d = datetime.strptime(str(plan_date)[:10], "%Y-%m-%d").date()
        bar_d = datetime.strptime(raw_bar, "%Y-%m-%d").date()
        if bar_d > plan_d:
            return "UNKNOWN", raw_bar, None, f"future Data Window measurement (bar {raw_bar}, plan date {str(plan_date)[:10]})"
        age = trading_days_between(bar_d, plan_d)
    except Exception:
        return "UNKNOWN", raw_bar, None, "Data Window measurement date unknown"
    if age > _DW_MAX_MEASUREMENT_AGE_DAYS:
        return (
            "STALE", raw_bar, age,
            f"stale Data Window measurement (bar {raw_bar}, {age}d older than plan date {str(plan_date)[:10]})",
        )
    return "FRESH", raw_bar, age, None


def _only_price_fixable_failures(reasons: Optional[List[str]]) -> bool:
    rs = list(reasons or [])
    return bool(rs) and all(str(r).startswith("RR@mkt") or str(r).startswith("not in the") for r in rs)


_OPPS_REFRESHING = threading.Lock()
_REPORT_ARTIFACT_CACHE: Dict[Tuple[str, float], Tuple[Optional[Dict[str, Any]], List[str], Optional[str]]] = {}


def _load_report_artifact(arb_file: Path, d_path: Path, ticker: str, date_str: str) -> Tuple[Optional[Dict[str, Any]], List[str], Optional[str]]:
    """Memoize immutable report JSON + PM bullets keyed by arbitration file mtime."""
    try:
        mtime = arb_file.stat().st_mtime
    except OSError:
        mtime = 0.0
    key = (str(arb_file), mtime)
    hit = _REPORT_ARTIFACT_CACHE.get(key)
    if hit is not None:
        return hit
    sum_file = d_path / f"{ticker}_summary.md"
    raw_watch = config.BASE_DIR / "data" / "raw" / date_str / ticker / f"{ticker}_watch_levels.json"
    rep_watch = d_path / f"{ticker}_watch_levels.json"
    watch_json_p = raw_watch if raw_watch.exists() else (rep_watch if rep_watch.exists() else None)
    watch_data = None
    if watch_json_p and watch_json_p.exists():
        try:
            watch_data = json.loads(watch_json_p.read_text(encoding="utf-8"))
        except Exception:
            pass
    if not watch_data:
        watch_data = extract_watch_levels_from_report(ticker, date_str)
    pm_bullets = _extract_pm_takeaways(arb_file, max_bullets=2) if watch_data else []
    sum_path = str(sum_file) if sum_file.exists() else None
    val = (watch_data, pm_bullets, sum_path)
    _REPORT_ARTIFACT_CACHE[key] = val
    return val


def collect_active_deep_research_opportunities(lookback_days: int = 3) -> List[Dict[str, Any]]:
    """Cached opportunities; an expired cache is served while a background thread rebuilds it."""
    if _OPPS_CACHE is None:
        return _collect_opportunities_uncached(lookback_days)
    if (time.time() - _OPPS_CACHE_TIME) >= _OPPS_CACHE_TTL and _OPPS_REFRESHING.acquire(blocking=False):
        def _run():
            try:
                _collect_opportunities_uncached(lookback_days)
            except Exception as e:
                logger.debug("background opportunities refresh failed: %s", e)
            finally:
                _OPPS_REFRESHING.release()
        threading.Thread(target=_run, daemon=True, name="OppsRefresh").start()
    return _OPPS_CACHE


def _collect_opportunities_uncached(lookback_days: int = 3) -> List[Dict[str, Any]]:
    """Scan reports/, parse watch_levels, enrich with live quotes, compute proximity and R:R."""
    global _OPPS_CACHE, _OPPS_CACHE_TIME

    reports_base = config.BASE_DIR / "reports"
    if not reports_base.exists():
        return []

    now_mt = datetime.now(ZoneInfo("America/Denver"))
    spy_bull = _spy_above_ema20()
    date_dirs: List[Tuple[datetime, Path]] = []
    for d in reports_base.iterdir():
        if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name):
            try:
                dt = datetime.strptime(d.name, "%Y-%m-%d")
                if dt.date() > now_mt.date() or d.name in {"2029-01-01", "2099-12-31"}:
                    continue
                date_dirs.append((dt, d))
            except Exception:
                continue

    date_dirs.sort(key=lambda x: x[0], reverse=True)
    seen_tickers = set()
    raw_setups: List[Dict[str, Any]] = []

    for dt, d_path in date_dirs[:lookback_days]:
        date_str = d_path.name
        for arb_file in d_path.glob("*_arbitration.md"):
            ticker = arb_file.name.replace("_arbitration.md", "").upper()
            if is_test_ticker(ticker) or ticker in seen_tickers:
                continue
            seen_tickers.add(ticker)

            watch_data, pm_bullets, sum_path = _load_report_artifact(arb_file, d_path, ticker, date_str)
            if not watch_data:
                continue

            verdict_raw = str(watch_data.get("verdict") or "").upper()
            if any(v in verdict_raw for v in ("CASH_SKIP", "GATE_ONLY", "CUT", "REJECTED_BY_GATE", "STAND_ASIDE")):
                continue

            shares_p = watch_data.get("shares_plan") or {}
            options_p = watch_data.get("options_plan") or {}
            side = str(watch_data.get("side") or shares_p.get("side") or "LONG").upper()
            if not options_p or str(options_p.get("structure") or "NONE").upper() in ("", "NONE"):
                try:
                    from src.logic.options_menu import promote_primary_option

                    options_p = promote_primary_option(watch_data.get("options_menu") or {}, side=side, spy_above_ema20=spy_bull) or options_p
                    if options_p and "actionable" not in (watch_data.get("options_plan") or {}):
                        r_t1 = float(options_p.get("r_at_t1") or 0.0)
                        options_p["actionable"] = bool(r_t1 >= 1.5 and float(options_p.get("max_loss") or 0.0) <= 750.0)
                except Exception:
                    pass
            entry_low = float(shares_p.get("entry_zone_low") or 0.0)
            entry_high = float(shares_p.get("entry_zone_high") or 0.0)
            stop = float(shares_p.get("tactical_stop") or 0.0)
            target_1 = float(shares_p.get("target_1") or 0.0)
            target_2 = float(shares_p.get("target_2") or 0.0)
            breakout_lvl = float(shares_p.get("breakout_level") or 0.0)

            if entry_low <= 0 and entry_high <= 0 and breakout_lvl <= 0 and not options_p.get("actionable"):
                continue

            # Determine execution vehicle. A defined-risk vertical survives intraday wicks that stop
            # shares out (56% of stopped equity longs bounced back); it is the vehicle of record when
            # volatility is cheap or the share stop sits inside 1.0 ATR of noise.
            opt_actionable = bool(options_p.get("actionable", False))
            opt_structure = str(options_p.get("structure") or "NONE")
            if spy_bull is False and opt_structure.upper() in ("CASH_SECURED_PUT", "BULL_PUT_SPREAD",
                                                               "PUT_CREDIT_SPREAD", "COVERED_CALL"):
                # Selling bullish premium into a confirmed downtrend measured 0W/12L (-12.81R).
                opt_actionable = False
            def _opt_meas_tag(struct_name: str) -> str:
                try:
                    from src.tracking.forward_log import get_lane_measurement
                    key_m = "CSP_THETA" if struct_name.upper() in ("CASH_SECURED_PUT", "BULL_PUT_SPREAD", "PUT_CREDIT_SPREAD") else struct_name.upper()
                    mb = get_lane_measurement(key_m)
                    return f" [{mb['badge']}]" if mb.get("badge") and mb["badge"] != "UNMEASURED" else ""
                except Exception:
                    return ""

            if opt_actionable and opt_structure != "NONE":
                v_type = "OPTIONS"
                v_label = f"{opt_structure} ({options_p.get('expiration', '')} Strike: ${options_p.get('long_strike', 0)}/${options_p.get('short_strike', 0)}){_opt_meas_tag(opt_structure)}"
            elif opt_structure.upper() in ("BULL_CALL_SPREAD", "BEAR_PUT_SPREAD"):
                # Measured +0.83R (bull call) / +1.11R (bear put) when IVR < 30, and a vertical is the
                # only short expression a cash account can take. Promote it over the share stop.
                ivr_v = watch_data.get("iv_rank")
                atr_v = float(watch_data.get("atr14") or 0.0)
                stop_dist = (stop - entry_low) if (side == "SHORT" and entry_low > 0) else (entry_high - stop)
                tight_stop = bool(atr_v > 0 and stop > 0 and stop_dist > 0 and stop_dist < 1.0 * atr_v)
                if (ivr_v is not None and float(ivr_v) < 35) or tight_stop:
                    v_type = "OPTIONS"
                    ivr_tag = f" · IVR {int(round(float(ivr_v)))}%" if ivr_v is not None else ""
                    v_label = (f"{opt_structure} ({options_p.get('expiration', '')} "
                               f"Strike: ${options_p.get('long_strike', 0)}/${options_p.get('short_strike', 0)}){ivr_tag}{_opt_meas_tag(opt_structure)}")
                    options_p = {**options_p, "actionable": True, "promoted_by": "iv_route"}
                else:
                    v_type = "SHARES"
                    v_label = f"EQUITY SHARES · Entry: ${entry_low:.2f}–${entry_high:.2f} · Stop: ${stop:.2f} · T1: ${target_1:.2f}"
            else:
                v_type = "SHARES"
                v_label = f"EQUITY SHARES · Entry: ${entry_low:.2f}–${entry_high:.2f} · Stop: ${stop:.2f} · T1: ${target_1:.2f}"

            layers_line = None
            if isinstance(shares_p.get("layers"), dict):
                try:
                    from src.logic.layered_entry import layers_line as _ll

                    layers_line = _ll(shares_p["layers"])
                    if watch_data.get("level_gate_rejected"):
                        layers_line += " (display only, level gate rejected)"
                except Exception:
                    layers_line = None
            invalidation = watch_data.get("invalidation") or {}
            conviction = int(watch_data.get("conviction") or 6)

            raw_setups.append({
                "ticker": ticker,
                "report_date": date_str,
                "vintage": _determine_vintage(arb_file, date_str, now_mt),
                "side": side,
                "verdict": watch_data.get("verdict") or "STALK",
                "conviction": conviction,
                "score": int(watch_data.get("score") or (conviction * 10 + 15)),
                "entry_low": entry_low,
                "entry_high": entry_high,
                "tactical_stop": stop,
                "target_1": target_1,
                "target_2": target_2,
                "breakout_level": breakout_lvl,
                "vehicle_type": v_type,
                "vehicle_label": v_label,
                "options_plan": options_p,
                "pm_bullets": pm_bullets,
                "layers_line": layers_line,
                "invalidation": invalidation,
                "summary_path": sum_path,
                "arbitration_path": str(arb_file),
                "setup_lane": str(watch_data.get("setup_lane") or ""),
                "b1_n": watch_data.get("b1_n"),
                "iv_rank": watch_data.get("iv_rank"),
                "stage": "DEEP_RESEARCH",
                "needs_deep_research": False,
            })

    # Also incorporate today's qualified Schwab 1000 screener coils that are coiling in zones
    today_mt_str = now_mt.strftime("%Y-%m-%d")
    yesterday_mt_str = (now_mt - timedelta(days=1)).strftime("%Y-%m-%d")
    for check_d in [today_mt_str, yesterday_mt_str]:
        raw_day_dir = config.BASE_DIR / "data" / "raw" / check_d
        screener_files = [raw_day_dir / "schwab_survivors.json", raw_day_dir / "survivors.json"]
        for sf in screener_files:
            if not sf.exists():
                continue
            try:
                candidates_data = json.loads(sf.read_text(encoding="utf-8"))
                if not isinstance(candidates_data, list):
                    continue
                for c in candidates_data:
                    sym = (c.get("Ticker") or c.get("Symbol") or c.get("symbol") or "").upper()
                    if not sym or sym in seen_tickers:
                        continue
                    seen_tickers.add(sym)

                    px = float(c.get("price") or 0.0)
                    sup = float(c.get("support_level") or 0.0)
                    stop_lvl = float(c.get("stop_level") or 0.0)
                    t1_lvl = float(c.get("target_level") or 0.0)
                    t2_lvl = float(c.get("ceiling_level") or 0.0)
                    stg = c.get("weinstein_stage")
                    setup_name = c.get("screener_setup") or "Trend Continuation (20 EMA Pullback)"
                    tt = c.get("tastytrade") or {}
                    ivr = tt.get("iv_rank")
                    ivr_str = f"{int(round(float(ivr)))}%" if ivr is not None else "N/A"
                    diff = tt.get("iv_hv_diff")
                    diff_str = f"{int(round(float(diff)))}%" if diff is not None else "N/A"

                    vintage_str = "⚡ TODAY (Screener)" if check_d == today_mt_str else "📅 Yesterday (Screener)"

                    # Validate coil levels with level_validation: stop below entry, stop width >= STOP_ATR_MIN
                    from src.logic.level_validation import check_geometry
                    from src.tracking.rr_config import STOP_ATR_MIN
                    atr_val = float(c.get("atr") or c.get("atr14") or c.get("ATR") or 0.0)
                    geo_errs = check_geometry("LONG", "LIMIT", entry_low=sup, entry_high=sup, breakout_level=0.0, stop=stop_lvl, t1=t1_lvl, t2=t2_lvl)
                    if geo_errs:
                        logger.debug(f"[{sym}] Screener coil dropped due to invalid geometry: {geo_errs}")
                        continue
                    if atr_val > 0 and stop_lvl > 0 and sup > 0:
                        stop_w_atr = (sup - stop_lvl) / atr_val
                        if stop_w_atr < STOP_ATR_MIN:
                            logger.debug(f"[{sym}] Screener coil dropped due to tight stop width {stop_w_atr:.2f} < {STOP_ATR_MIN:g} ATR")
                            continue

                    raw_setups.append({
                        "ticker": sym,
                        "report_date": check_d,
                        "vintage": vintage_str,
                        "side": "LONG",
                        "verdict": "COILED_BASE",
                        "conviction": 0,
                        "score": int(c.get("priority_score") or 75),
                        "entry_low": round(sup, 2) if sup > 0 else None,
                        "entry_high": round(sup, 2) if sup > 0 else None,
                        "tactical_stop": round(stop_lvl, 2) if stop_lvl > 0 else None,
                        "target_1": round(t1_lvl, 2) if t1_lvl > 0 else None,
                        "target_2": round(t2_lvl, 2) if t2_lvl > 0 else None,
                        "breakout_level": round(float(c.get("ceiling_level") or 0.0), 2) if c.get("ceiling_level") else None,
                        "vehicle_type": "SHARES",
                        "vehicle_label": f"EQUITY · Weinstein Stage {stg} · {setup_name} · IVR {ivr_str}",
                        "options_plan": {},
                        "pm_bullets": [
                            f"Screener: {setup_name} (Stage {stg} Advancing) · Support floor anchored at ${sup:.2f}",
                            f"Tastytrade: IV Rank {ivr_str} | IV-HV Spread: {diff_str} · Coiled base pullback",
                        ],
                        "invalidation": {
                            "level": round(stop_lvl, 2),
                            "rationale": f"Candle close below defended support ${stop_lvl:.2f}",
                        },
                        "summary_path": None,
                        "arbitration_path": None,
                        "stage": "SCREENER_COIL",
                        "pb_funnel": c.get("pb_funnel"),
                        "iv_rank": ivr,
                        "needs_deep_research": True,
                        "is_actionable": False,
                        "gate_reasons": ["Screener coil: awaiting Data Window measurement"],
                    })
            except Exception as e:
                logger.debug(f"Error reading screener file {sf}: {e}")

    # Prime SHORT setups (ceiling rejection at resistance). Measured on research_pattern_lab in
    # SPY <= 20 EMA tape: +0.74R/trade on the short limit rally (74.1% win, n=27) vs -0.55R for
    # long falling knives, so the bear side must actually reach the desk instead of being gated out.
    for check_d in [today_mt_str, yesterday_mt_str]:
        sf = config.BASE_DIR / "data" / "raw" / check_d / "short_survivors.json"
        if not sf.exists():
            continue
        try:
            short_data = json.loads(sf.read_text(encoding="utf-8"))
        except Exception as e:
            logger.debug(f"Error reading short screener file {sf}: {e}")
            continue
        if not isinstance(short_data, list):
            continue
        for c in short_data:
            sym = (c.get("Ticker") or c.get("Symbol") or c.get("symbol") or "").upper()
            if not sym or sym in seen_tickers:
                continue
            entry_lvl = float(c.get("ceiling_level") or 0.0)
            stop_lvl = float(c.get("stop_level") or 0.0)
            t1_lvl = float(c.get("target_level") or 0.0)
            if not (t1_lvl > 0 and entry_lvl > 0 and stop_lvl > entry_lvl > t1_lvl):
                logger.debug(f"[{sym}] short screener dropped: bad geometry entry={entry_lvl} stop={stop_lvl} t1={t1_lvl}")
                continue
            seen_tickers.add(sym)
            tt = c.get("tastytrade") or {}
            ivr = tt.get("iv_rank")
            ivr_str = f"{int(round(float(ivr)))}%" if ivr is not None else "N/A"
            # Daily vol from Tastytrade HV30 (annualized / sqrt(252)) so the gate's 0.7-ATR
            # stop-width floor is measured rather than invented; absent HV leaves it unmeasured.
            hv30 = float(tt.get("hv30") or 0.0)
            atr_proxy = round(entry_lvl * (hv30 / 100.0) / (252 ** 0.5), 2) if hv30 > 0 else 0.0
            setup_name = c.get("screener_setup") or "Prime Short (Ceiling Rejection)"
            vintage_str = "⚡ TODAY (Screener)" if check_d == today_mt_str else "📅 Yesterday (Screener)"
            raw_setups.append({
                "ticker": sym,
                "report_date": check_d,
                "vintage": vintage_str,
                "side": "SHORT",
                "verdict": "CEILING_REJECTION",
                "conviction": 0,
                "score": int(c.get("priority_score") or 65),
                "entry_low": round(entry_lvl, 2),
                "entry_high": round(entry_lvl, 2),
                "tactical_stop": round(stop_lvl, 2),
                "target_1": round(t1_lvl, 2),
                "target_2": None,
                "breakout_level": None,
                "atr": atr_proxy,
                "iv_rank": ivr,
                "vehicle_type": "SHARES",
                "vehicle_label": (
                    f"SHORT SHARES (BEAR PUT SPREAD in a cash account) · resistance ${entry_lvl:.2f} "
                    f"· stop ${stop_lvl:.2f} · target ${t1_lvl:.2f} · IVR {ivr_str}"
                ),
                "options_plan": {},
                "pm_bullets": [
                    f"Screener: {setup_name} · Weinstein Stage {c.get('weinstein_stage')} · ceiling ${entry_lvl:.2f}",
                    f"Tastytrade: IV Rank {ivr_str} · short R:R {c.get('short_rr')} · headroom {c.get('headroom_pct')}%",
                ],
                "invalidation": {
                    "level": round(stop_lvl, 2),
                    "rationale": f"Daily close above the ceiling ${stop_lvl:.2f}",
                },
                "summary_path": None,
                "arbitration_path": None,
                "stage": "SCREENER_SHORT",
                "needs_deep_research": True,
                "is_actionable": False,
                "gate_reasons": ["Screener short: awaiting Data Window measurement"],
            })

    # Incorporate recent PEAD / Day-0 Catalyst setups from suggestions (source='earnings_drift')
    try:
        import sqlite3 as _sq3
        _db_pead = config.research_watch_db_path()
        if _db_pead.exists():
            _pead_since = (now_mt - timedelta(days=5)).strftime("%Y-%m-%d")
            for _u in ("mode=ro", "immutable=1"):
                try:
                    _pc = _sq3.connect(f"file:{_db_pead}?{_u}", uri=True, timeout=0.5)
                    try:
                        _pc_rows = _pc.execute(
                            "SELECT ticker, date, side, setup_lane, entry_low, stop, target_1, notes "
                            "FROM suggestions WHERE source = 'earnings_drift' AND date >= ? ORDER BY date DESC",
                            (_pead_since,),
                        ).fetchall()
                    finally:
                        _pc.close()
                    for _tk, _dt, _sd, _ln, _el, _stp, _t1, _nt in _pc_rows:
                        _sym = str(_tk or "").upper().strip()
                        if not _sym or _sym in seen_tickers:
                            continue
                        _el_f, _stp_f = float(_el or 0.0), float(_stp or 0.0)
                        if _el_f <= 0 or _stp_f <= 0 or _el_f == _stp_f:
                            continue
                        seen_tickers.add(_sym)
                        _side_u = str(_sd or "LONG").upper()
                        _rk = abs(_el_f - _stp_f)
                        _t1_f = float(_t1) if (_t1 and float(_t1) > 0) else round(_el_f + (2.5 * _rk if _side_u == "LONG" else -2.5 * _rk), 2)
                        raw_setups.append({
                            "ticker": _sym, "report_date": str(_dt)[:10],
                            "vintage": "⚡ TODAY (PEAD 8-K)" if str(_dt)[:10] == today_mt_str else f"📅 {str(_dt)[5:10]} (PEAD 8-K)",
                            "side": _side_u, "verdict": "PEAD_STALK", "conviction": 0, "score": 80,
                            "entry_low": round(_el_f, 2), "entry_high": round(_el_f, 2),
                            "tactical_stop": round(_stp_f, 2), "target_1": _t1_f, "target_2": None, "breakout_level": None,
                            "vehicle_type": "SHARES",
                            "vehicle_label": f"PEAD ({_ln or 'EARNINGS_DRIFT'}) · Next-Open ~${_el_f:.2f} · Stop ${ _stp_f:.2f} · 21d Time Exit",
                            "options_plan": {}, "pm_bullets": [str(_nt or "SEC 8-K Item 2.02 gap held")],
                            "invalidation": {"level": round(_stp_f, 2), "rationale": f"Stop ${ _stp_f:.2f} (2 ATR below signal close)"},
                            "summary_path": None, "arbitration_path": None, "setup_lane": str(_ln or "EARNINGS_DRIFT"),
                            "stage": "PEAD_DRIFT", "needs_deep_research": True, "is_actionable": False,
                            "gate_reasons": ["PEAD 8-K gap: awaiting Deep Research catalyst verification"],
                        })
                    break
                except _sq3.OperationalError:
                    continue
    except Exception as _e_pead:
        logger.debug(f"PEAD suggestions load skipped: {_e_pead}")

    if not raw_setups:
        return []

    # Batch-fetch real-time spot quotes
    tickers = [s["ticker"] for s in raw_setups]
    live_quotes: Dict[str, float] = {}
    try:
        live_quotes = get_current_prices_batch(tickers, context="opportunities")
    except Exception as e:
        logger.warning(f"Batch price error for opportunities: {e}")

    # Evaluate gate for each setup
    from src.logic.actionable_gate import (
        MEAN_REVERSION_LANES,
        clamp_mean_reversion_t1,
        is_actionable as check_is_actionable,
        gate_inputs_from_datawindow,
        dw_long_levels,
        dw_rr_at_market,
        level_mismatch,
    )
    from src.data.datawindow_loader import load_datawindow
    import concurrent.futures as _cf

    # Prefetch Data Windows concurrently so SMB / cold disk latency does not stack sequentially.
    dw_map: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    dw_keys = list({(s["ticker"], str(s.get("report_date") or today_mt_str)) for s in raw_setups})
    if dw_keys:
        with _cf.ThreadPoolExecutor(max_workers=8) as _dw_pool:
            for k, val in zip(dw_keys, _dw_pool.map(lambda kv: load_datawindow(kv[0], kv[1]), dw_keys)):
                dw_map[k] = val
    processed: List[Dict[str, Any]] = []

    for s in raw_setups:
        sym = s["ticker"]
        spot = live_quotes.get(sym) or 0.0
        s["spot_price"] = spot

        e_low = s["entry_low"]
        e_high = s["entry_high"]
        stop = s["tactical_stop"]
        t1 = s["target_1"]
        side = s["side"]
        s_lane = str(s.get("setup_lane") or "").upper().strip()
        if s_lane in MEAN_REVERSION_LANES and t1 and stop:
            ref_entry = e_high or e_low or spot
            if ref_entry:
                t1 = clamp_mean_reversion_t1(ref_entry, stop, t1, side)
                s["target_1"] = t1
        d_str = s.get("report_date") or today_mt_str

        # 1. Authoritative Data Window Search across triage, raw, _DEEP_RESEARCH, and force dirs
        dw = dw_map.get((sym, str(d_str)))
        dw_state, dw_bar_date, dw_age_days, dw_reject_reason = _dw_measurement_state(dw, d_str)
        s["dw_bar_date"] = dw_bar_date
        s["dw_age_days"] = dw_age_days
        s["dw_measurement_state"] = dw_state
        if dw and dw_reject_reason:
            dw = None

        # 2. Calculate distance and in-zone status
        in_zone = False
        dist_pct = 0.0
        if spot > 0:
            if side == "LONG":
                if e_low is not None and e_high is not None and e_low > 0 and e_high > 0:
                    if e_low <= spot <= (e_high * 1.004):
                        in_zone = True
                        dist_pct = 0.0
                    elif spot > e_high:
                        dist_pct = round(((spot - e_high) / e_high) * 100.0, 2)
                    else:
                        dist_pct = round(((spot - e_low) / e_low) * 100.0, 2)
                elif e_high is not None and e_high > 0:
                    dist_pct = round(((spot - e_high) / e_high) * 100.0, 2)
                    in_zone = abs(dist_pct) <= 0.4
            else:  # SHORT
                if e_low is not None and e_high is not None and e_low > 0 and e_high > 0:
                    if (e_low * 0.996) <= spot <= e_high:
                        in_zone = True
                        dist_pct = 0.0
                    elif spot < e_low:
                        dist_pct = round(((spot - e_low) / e_low) * 100.0, 2)
                    else:
                        dist_pct = round(((spot - e_high) / e_high) * 100.0, 2)

        # 3. Check terminal conditions
        is_target_hit = False
        is_stop_breached = False
        if spot > 0:
            if side == "LONG":
                if t1 is not None and t1 > 0 and spot >= t1:
                    is_target_hit = True
                elif stop is not None and stop > 0 and spot <= stop:
                    is_stop_breached = True
            else:  # SHORT
                if t1 is not None and t1 > 0 and spot <= t1:
                    is_target_hit = True
                elif stop is not None and stop > 0 and spot >= stop:
                    is_stop_breached = True

        if is_target_hit or is_stop_breached:
            in_zone = False

        s["in_zone"] = in_zone
        s["dist_pct"] = dist_pct
        # Only deep-research rows can clear the gate, and they are a handful per day -- so the
        # relative-strength lookup (one memoized bar-cache load) never runs for 200 screener coils.
        s["rel10_pre"] = _rel10_vs_spy(sym, d_str) if (side == "LONG" and s.get("stage") == "DEEP_RESEARCH") else None

        # 4. Dynamic Live R:R (Guard against stop hugging spot artifact R:R)
        live_rr = 0.0
        if is_target_hit or is_stop_breached:
            live_rr = 0.0
        elif spot > 0 and stop is not None and stop > 0 and t1 is not None and t1 > 0:
            risk = (spot - stop) if side == "LONG" else (stop - spot)
            if risk > (0.005 * spot):
                if side == "LONG" and spot > stop and t1 > spot:
                    live_rr = round((t1 - spot) / risk, 2)
                elif side == "SHORT" and stop > spot and spot > t1:
                    live_rr = round((spot - t1) / risk, 2)
        elif spot <= 0 and e_high is not None and e_high > 0 and stop is not None and stop > 0 and t1 is not None and t1 > 0:
            if side == "LONG" and e_high > stop:
                live_rr = round((t1 - e_high) / (e_high - stop), 2)
            elif side == "SHORT" and stop > e_low:
                live_rr = round((e_low - t1) / (stop - e_low), 2)
        s["live_rr"] = live_rr

        # 5. Calculate exact Limit Price to reach active R:R floor (Task d6)
        from src.tracking import rr_config
        active_floor = rr_config.min_rr()
        limit_price = None
        s["limit_price"] = None
        s["wait_for"] = None
        
        # Only compute stalk limit for active, non-breached, geometrically valid stalking setups
        is_terminal = is_target_hit or is_stop_breached
        if side == "SHORT":
            is_geo_valid = (
                stop is not None and stop > 0
                and t1 is not None and 0 < t1 < stop
                and (e_high is None or e_high <= 0 or e_high < stop)
                and (e_low is None or e_low <= 0 or e_low < stop)
            )
        else:
            is_geo_valid = (
                stop is not None and stop > 0 
                and t1 is not None and t1 > stop 
                and (e_high is None or e_high > stop)
                and (e_low is None or e_low > stop)
            )
        
        atr_val = 0.0
        if dw:
            try:
                atr_val = float(dw.get("atr14") or dw.get("ATR") or dw.get("rsi2_atr14") or 0.0)
            except Exception:
                atr_val = 0.0
        if atr_val <= 0.0:
            try:
                atr_val = float(s.get("atr") or s.get("atr14") or 0.0)
            except Exception:
                atr_val = 0.0

        if not is_terminal and is_geo_valid and (live_rr < active_floor):
            from src.tracking.rr_config import STOP_ATR_MIN
            calc_limit = round((t1 + active_floor * stop) / (1.0 + active_floor), 2)
            if side == "SHORT":
                if calc_limit < stop and (spot <= 0 or calc_limit > spot):
                    if atr_val <= 0.0 or ((stop - calc_limit) / atr_val) >= STOP_ATR_MIN:
                        limit_price = calc_limit
                        s["limit_price"] = limit_price
                        s["wait_for"] = f"wait for ${limit_price:.2f}"
            else:
                # Limit buy must be below current spot price and above stop, and stop width >= STOP_ATR_MIN
                if calc_limit > stop and (spot <= 0 or calc_limit < spot):
                    if atr_val <= 0.0 or ((calc_limit - stop) / atr_val) >= STOP_ATR_MIN:
                        limit_price = calc_limit
                        s["limit_price"] = limit_price
                        s["wait_for"] = f"wait for ${limit_price:.2f}"

        # 6. Evaluate Canonical Gate on Data Window levels (or symmetric SHORT geometry)
        s["level_mismatch"] = None
        if side == "SHORT" and stop and t1:
            ref_px = spot if spot > 0 else (e_low or e_high or 0.0)
            is_act, fails = check_is_actionable(
                dw or {},
                {
                    "side": "short",
                    "entry": ref_px,
                    "stop": stop,
                    "t1": t1,
                    "atr": atr_val if atr_val > 0 else None,
                    "in_zone": 1.0 if in_zone else 0.0,
                    "spy_above_ema20": spy_bull,
                },
            )
            # Mechanical shorts are DISPLAY-ONLY. The 10-year verbatim run measured single-stock
            # shorting at PF 0.74 (70% IS) / 0.79 (30% OOS) across 9,112 trades, 75% stopped out in
            # 4-7 days. Shorts stay visible for inspection but never unlock a Take Trade button.
            s["is_actionable"] = False
            fails = list(fails)
            if is_act:
                fails.insert(0, "mechanical shorts are shadow-only (10y PF 0.74 IS / 0.79 OOS)")
            s["gate_reasons"] = fails
            s["wait_for"] = None
        elif dw:
            dw_lv = dw_long_levels(dw)
            ref_px = spot if spot > 0 else dw_lv["price"]
            eff_dw_target = dw_lv["target"]
            if s_lane in MEAN_REVERSION_LANES and eff_dw_target and dw_lv["stop"] and ref_px:
                eff_dw_target = clamp_mean_reversion_t1(dw_lv["entry"] or ref_px, dw_lv["stop"], eff_dw_target, "LONG")
                dw_lv = {**dw_lv, "target": eff_dw_target}
            dw_rr = dw_rr_at_market(dw_lv, ref_px)
            if s.get("stage") == "SCREENER_COIL":
                s["level_mismatch"] = level_mismatch(
                    dw_lv, {"entry": e_high, "stop": stop, "target": t1}, ref_px
                )
                if s["level_mismatch"]:
                    s["live_rr"] = round(dw_rr, 2) if dw_rr is not None else 0.0
                    s["limit_price"] = None
            gate_in = gate_inputs_from_datawindow(dw)
            gate_in["price"] = ref_px
            if s.get("pb_funnel") is not None:
                sp = int(round(float(gate_in.get("signal_pack") or 0)))
                gate_in["signal_pack"] = (sp | 32) if s["pb_funnel"] else (sp & ~32)
            gate_in["long_in_zone"] = 1.0 if in_zone else (0.0 if spot > 0 else gate_in.get("long_in_zone"))
            gate_in["long_rr_at_market"] = dw_rr
            gate_in["long_stop_loss"] = dw_lv["stop"]

            is_act, fails = check_is_actionable(
                gate_in,
                {
                    "side": side.lower(),
                    "entry": dw_lv["entry"] or ref_px,
                    "stop": dw_lv["stop"],
                    "t1": dw_lv["target"],
                    "rr": dw_rr,
                    "in_zone": 1.0 if in_zone else 0.0,
                    "spy_above_ema20": spy_bull,
                    "setup_lane": s_lane,
                    "rel10_pre": s.get("rel10_pre"),
                }
            )
            fails = list(fails)
            if dw_rr is None:
                is_act = False
                fails.append("R:R at market undefined from Data Window levels")
            if s["level_mismatch"]:
                is_act = False
                fails.append(s["level_mismatch"])
            s["is_actionable"] = is_act
            s["gate_reasons"] = fails

            # Honest PB messaging (Task f3): limit price only when RR/zone is sole blocker
            has_pb_fail = any("PB funnel" in f for f in fails)
            only_rr_or_zone_fail = _only_price_fixable_failures(fails)
            
            if has_pb_fail:
                s["pb_message"] = "needs PB; waiting for price will not fix it"
                s["limit_price"] = None
                s["wait_for"] = None
            elif not only_rr_or_zone_fail and not is_act:
                s["wait_for"] = None
        elif s.get("stage") == "SCREENER_COIL":
            s["is_actionable"] = False
            s["gate_reasons"] = [dw_reject_reason or "Awaiting Data Window measurement"]
            s["wait_for"] = None
        else:
            s["is_actionable"] = False
            s["gate_reasons"] = s.get("gate_reasons") or [dw_reject_reason or "No Data Window available to evaluate gate"]
            s["wait_for"] = None

        if dw_reject_reason and dw_state in ("STALE", "UNKNOWN"):
            reasons = list(s.get("gate_reasons") or [])
            if not any("Data Window measurement" in str(r) for r in reasons):
                reasons.insert(0, dw_reject_reason)
            s["gate_reasons"] = reasons

        # Execution policy is stricter than the technical measurement gate: screener/PEAD rows
        # are shadow candidates until deep research produces an arbitration artifact.
        requires_deep_research = bool(s.get("needs_deep_research")) or s.get("stage") != "DEEP_RESEARCH"
        if requires_deep_research:
            reasons = list(s.get("gate_reasons") or [])
            if not any("deep research" in str(r).lower() for r in reasons):
                reasons.insert(0, "deep research required before execution")
            s["is_actionable"] = False
            s["gate_reasons"] = reasons
            s["limit_price"] = None
            s["wait_for"] = None

        # Opportunity State classification
        if is_target_hit:
            s["opportunity_state"] = "TARGET_HIT"
            s["state_label"] = "🏁 TARGET HIT"
            s["priority_tier"] = 7
        elif is_stop_breached:
            s["opportunity_state"] = "STOP_BREACHED"
            s["state_label"] = "🛑 STOP BREACHED"
            s["priority_tier"] = 8
        elif s.get("level_mismatch"):
            s["opportunity_state"] = "WATCH"
            s["state_label"] = f"👀 WATCH, {s['level_mismatch']}"
            s["priority_tier"] = 5
            s["wait_for"] = None
        elif requires_deep_research:
            s["opportunity_state"] = "NEEDS_DEEP_RESEARCH"
            s["state_label"] = "🔬 NEEDS DEEP RESEARCH" + (" · in zone" if in_zone else "")
            s["priority_tier"] = 3 if in_zone else 5
        elif in_zone and s.get("is_actionable"):
            s["opportunity_state"] = "TAKE_NOW"
            s["state_label"] = "✅ TAKE NOW (gate passed)"
            s["priority_tier"] = 0
        elif in_zone:
            s["opportunity_state"] = "IN_ZONE"
            s["state_label"] = "🎯 IN ZONE, gate blocked"
            s["priority_tier"] = 1
        elif not is_geo_valid:
            s["opportunity_state"] = "NEEDS_LEVELS"
            s["state_label"] = "⚠️ no valid stop/target geometry"
            s["priority_tier"] = 6
        elif _report_age_days(s.get("report_date"), now_mt) > 2:
            s["opportunity_state"] = "STALE"
            s["state_label"] = "🕰️ stale plan, re-research"
            s["priority_tier"] = 6
        elif abs(dist_pct) <= 1.5 and spot > 0:
            s["opportunity_state"] = "COILED_TRIGGER"
            s["state_label"] = f"⚡ COILED TRIGGER ({'+' if dist_pct > 0 else ''}{dist_pct}%)"
            s["priority_tier"] = 2
        elif s.get("stage") == "SCREENER_COIL":
            try:
                from src.tracking.forward_log import measurement_badge
                _ivr_s = s.get("iv_rank")
                _mb_s = measurement_badge("BULL_CALL_SPREAD" if (_ivr_s is not None and float(_ivr_s) < 45) else "LAYERED_ENTRY")
            except Exception:
                _mb_s = "MEASURED"
            s["opportunity_state"] = "SCREENER_STAGED"
            s["state_label"] = f"⏳ screener coil ({_mb_s}) · awaiting Deep Research"
            s["priority_tier"] = 5
        else:
            s["opportunity_state"] = "ARMED" if s.get("wait_for") else "STALKING"
            s["state_label"] = (
                f"⏳ ARMED, {s['wait_for']}" if s.get("wait_for")
                else f"⏳ WAITING ({'+' if dist_pct > 0 else ''}{dist_pct}%)"
            )
            s["priority_tier"] = 4

        from src.logic.trade_state import trade_state

        # Surface exact +1.5R partial-scale price on swing share setups (mean-reversion exits full at <=2R/5d).
        s["scale_15r_price"] = None
        s["scale_plan"] = None
        if s.get("vehicle_type") != "OPTIONS" and s_lane not in MEAN_REVERSION_LANES and stop and stop > 0:
            ref_e = (e_high if side == "LONG" else e_low) or spot
            if ref_e and ref_e > 0:
                rk = (ref_e - stop) if side == "LONG" else (stop - ref_e)
                if rk > 0:
                    sc_px = round((ref_e + 1.5 * rk) if side == "LONG" else (ref_e - 1.5 * rk), 2)
                    if sc_px > 0 and (not t1 or (sc_px < t1 if side == "LONG" else sc_px > t1)):
                        s["scale_15r_price"] = sc_px
                        s["scale_plan"] = f"Scale 50% @ ${sc_px:.2f} (+1.5R) -> Move Stop to BE"

        if s.get("b1_n") is None and dw:
            try:
                _gi = gate_inputs_from_datawindow(dw)
                _cnt = 0
                if (_gi.get("long_rr_at_market") or 0) >= 3.0:
                    _cnt += 1
                if _gi.get("ext_z_self") is not None and _gi["ext_z_self"] < 0:
                    _cnt += 1
                if _gi.get("signal_pack") is not None and (int(round(float(_gi["signal_pack"]))) & 32):
                    _cnt += 1
                if float(dw.get("Energy IV Rank Pct") or dw.get("energy_iv_rank_pct") or 0) > 80.0:
                    _cnt += 1
                s["b1_n"] = _cnt
            except Exception:
                pass

        # High-volatility whipsaw shield (ATR >= 4%/day, e.g. NVDA/CRWV): steer to 30-45 DTE defined-risk spread
        # (1R capped debit, immune to intraday/overnight shakeouts) instead of tight-stop shares.
        if side == "LONG" and spot > 0 and atr_val > 0 and (atr_val / spot) >= 0.04:
            atr_pct = round(atr_val / spot * 100.0, 1)
            s["high_vol_whipsaw"] = True
            op_p = s.get("options_plan") or {}
            if op_p.get("actionable") and str(op_p.get("structure") or "").upper() in ("BULL_CALL_SPREAD", "LONG_CALL"):
                s["vehicle_type"] = "OPTIONS"
                s["vehicle_label"] = f"🛡️ VOL SHIELD ({atr_pct}% ATR) · {op_p.get('structure').replace('_', ' ')} (1R capped, no stop-hunt)"
            else:
                s["pm_bullets"] = list(s.get("pm_bullets") or []) + [
                    f"🛡️ High Vol ({atr_pct}% daily ATR): prefer 30-45 DTE Call Spread (1R max debit, immune to whipsaw stops) over shares"
                ]

        ts_reasons = list(s.get("gate_reasons") or [])
        ts_gate_rejected = bool(
            requires_deep_research
            or (ts_reasons and not _only_price_fixable_failures(ts_reasons))
            or (not s.get("is_actionable") and not ts_reasons)
        )
        s["trade_state"] = trade_state(
            spot, e_low, e_high, stop, t1, atr_val or None, side=s.get("side") or "LONG",
            gate_rejected=ts_gate_rejected, reasons=ts_reasons,
            fade=(dw or {}).get("fade_long") if dw else None, in_zone_now=in_zone, rr_min=active_floor,
        )
        processed.append(s)

    # Automatic Beta-Hedge Pairing when SPY <= 20 EMA: pair Long RS Leaders (+2.27% stock-selection alpha)
    # with a matched QQQ/SPY BEAR_PUT_SPREAD or top STAGE4_BEAR_PUT laggard to neutralize crash beta.
    if spy_bull is False and processed:
        top_short = next(
            (x for x in processed if str(x.get("side") or "").upper() == "SHORT"
             and str(x.get("setup_lane") or "").upper() in ("STAGE4_BEAR_PUT", "SHADOW_SHORT")
             and (x.get("live_rr") or 0) >= 1.5),
            None,
        )
        hedge_sym = top_short["ticker"] if top_short else "QQQ"
        try:
            from src.tracking.forward_log import get_lane_measurement
            _bh_m = get_lane_measurement("BETA_HEDGE_PAIR")
        except Exception:
            _bh_m = {"badge": "FWD LOG · n<200", "status": "FORWARD_LOG"}
        # Only attach beta_hedge when it is NOT empirically proven negative EV out-of-sample
        if _bh_m.get("status") != "MEASURED_NEGATIVE":
            hedge_note = (
                f"Pair with {hedge_sym} 30-45 DTE BEAR_PUT_SPREAD (1:1 risk budget) to neutralize SPY <= 20 EMA beta "
                f"and isolate stock-selection alpha [{_bh_m.get('badge')}]"
            )
            for x in processed:
                if str(x.get("side") or "LONG").upper() == "LONG" and not x.get("beta_hedge"):
                    x["beta_hedge"] = {
                        "active": True,
                        "hedge_ticker": hedge_sym,
                        "structure": "BEAR_PUT_SPREAD",
                        "ratio": "1:1 risk",
                        "verdict": _bh_m.get("status") or "FORWARD_LOG",
                        "badge": _bh_m.get("badge") or "FWD LOG · n<200",
                        "note": hedge_note,
                    }

    today_mt_str = now_mt.strftime("%Y-%m-%d")
    yesterday_mt_str = (now_mt - timedelta(days=1)).strftime("%Y-%m-%d")

    # Sort opportunities:
    # 1. Actionable first: an unlocked setup the gate actually passed must never sit below a locked
    #    row (in SPY <= 20 EMA tape that is where the only positive-expectancy shorts live).
    # 2. Date Freshness: TODAY's research ALWAYS first, then yesterday, etc.
    # 3. Priority tier: In-Zone (Tier 1) first, then Coiled (Tier 2), terminal states last
    # 4. RS Leader (rel10_pre >= +2%) + B1 >= 3 boost
    # 5. Distance to entry
    # 6. Score
    # 7. Live R:R
    processed.sort(key=lambda x: (
        0 if x.get("is_actionable") else 1,
        0 if x.get("report_date") == today_mt_str else (1 if x.get("report_date") == yesterday_mt_str else 2),
        x["priority_tier"],
        0 if ((x.get("rel10_pre") or 0.0) >= 0.02 and (x.get("b1_n") or 0) >= 3)
          else (1 if (x.get("rel10_pre") or 0.0) >= 0.02 or (x.get("b1_n") or 0) >= 3 else 2),
        abs(x["dist_pct"]),
        -x["score"],
        -(x.get("live_rr") or 0.0),
    ))

    _OPPS_CACHE = processed
    _OPPS_CACHE_TIME = time.time()
    return processed


def get_actionable_alerts_stream(limit: int = 40) -> List[Dict[str, Any]]:
    """
    Extract fresh actionable alerts from SQLite, enrich with live quotes,
    filter for actionable entries, and categorize into execution states.
    """
    global _ALERTS_CACHE, _ALERTS_CACHE_TIME
    now_ts = time.time()
    if _ALERTS_CACHE is not None and (now_ts - _ALERTS_CACHE_TIME) < _ALERTS_CACHE_TTL:
        return _ALERTS_CACHE

    import sqlite3
    from src.tracking.alert_db import DB_PATH

    alerts: List[Dict[str, Any]] = []
    if not DB_PATH.exists():
        return alerts

    try:
        with sqlite3.connect(str(DB_PATH), timeout=20.0) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("""
                SELECT message_id, date, timestamp, symbol, action, strategy, alert_price, market_price,
                       setup, verdict, llm_decision, llm_playbook, score
                FROM alerts
                WHERE (llm_decision IS NOT NULL AND llm_decision != '' AND UPPER(llm_decision) NOT LIKE '%CUT%')
                   OR action IN ('CALLS', 'PUTS', 'LONG', 'SHORT', 'ENTRY', 'BUY', 'SELL')
                ORDER BY rowid DESC
                LIMIT ?
            """, (limit * 2,))
            rows = cur.fetchall()
            for r in rows:
                alerts.append(dict(r))
    except Exception as e:
        logger.warning(f"Failed querying alerts for actionable stream: {e}")
        return []

    if not alerts:
        return []

    # Batch quotes
    symbols = list(set(a["symbol"].upper() for a in alerts if a.get("symbol")))
    live_quotes: Dict[str, float] = {}
    try:
        live_quotes = get_current_prices_batch(symbols, context="actionable_alerts")
    except Exception:
        pass

    actionable: List[Dict[str, Any]] = []

    for a in alerts:
        sym = a["symbol"].upper()
        spot = live_quotes.get(sym) or float(a.get("alert_price") or a.get("market_price") or 0.0)
        a["spot_price"] = spot

        action = str(a.get("action") or "").upper()
        side = "SHORT" if any(x in action for x in ("PUT", "SHORT", "SELL")) else "LONG"
        a["side"] = side

        # Extract tactical levels from playbook or alert price
        playbook = a.get("llm_playbook") or ""
        stop_match = re.search(r"\bStop(?:\s*Loss)?\b\s*[:=\s]\s*\$?(\d+(?:\.\d+)?)", playbook, re.IGNORECASE)
        target_match = re.search(r"\bTarget(?:\s*1)?\b\s*[:=\s]\s*\$?(\d+(?:\.\d+)?)", playbook, re.IGNORECASE)

        try:
            stop_val = float(stop_match.group(1)) if stop_match else 0.0
        except Exception:
            stop_val = 0.0

        try:
            target_val = float(target_match.group(1)) if target_match else 0.0
        except Exception:
            target_val = 0.0
        entry_val = float(a.get("alert_price") or spot)

        a["entry_price"] = round(entry_val, 2)
        a["stop_price"] = round(stop_val, 2)
        a["target_price"] = round(target_val, 2)

        # Distance % from entry
        dist = 0.0
        if spot > 0 and entry_val > 0:
            dist = round(((spot - entry_val) / entry_val) * 100.0, 2)
        a["dist_pct"] = dist

        # R:R
        rr = 0.0
        if spot > 0 and stop_val > 0 and target_val > 0:
            if side == "LONG" and spot > stop_val:
                rr = round((target_val - spot) / (spot - stop_val), 2)
            elif side == "SHORT" and stop_val > spot:
                rr = round((spot - target_val) / (stop_val - spot), 2)
        a["live_rr"] = max(rr, 0.0)

        # In Zone Check
        in_zone = abs(dist) <= 0.6
        a["in_zone"] = in_zone

        if str(a.get("strategy") or "") == "Index Engine":
            # Never surface an index plan whose levels did not parse (legacy corrupted rows)
            if target_val <= 0 or stop_val <= 0 or entry_val <= 0:
                continue
            a["source"] = "index_engine"
            a["measured_actionable"] = str(a.get("verdict") or "").upper() == "MEASURED"
            a["gate_reasons"] = ["index engine levels"]
            in_zone_lbl = "index engine trigger, measured" if a["measured_actionable"] else "index engine trigger, unmeasured"
        else:
            a["source"] = "tv_alert"
            a["measured_actionable"] = False
            a["gate_reasons"] = ["levels from alert text"]
            in_zone_lbl = "alert-text levels, unmeasured"

        if in_zone:
            a["alert_state"] = "IN_ZONE"
            a["state_label"] = in_zone_lbl
            a["urgency_rank"] = 1
        elif abs(dist) <= 1.8:
            a["alert_state"] = "COILING"
            a["state_label"] = f"⚡ COILING ({'+' if dist > 0 else ''}{dist}%)"
            a["urgency_rank"] = 2
        else:
            a["alert_state"] = "STALKING"
            a["state_label"] = f"⏳ WAITING ({'+' if dist > 0 else ''}{dist}%)"
            a["urgency_rank"] = 3

        actionable.append(a)

    res = actionable[:limit]
    _ALERTS_CACHE = res
    _ALERTS_CACHE_TIME = time.time()
    return res


# ─────────────────────────────────────────────────────────────────────────────
# MARKET REGIME ENGINE — Fear & Greed, VIX band, market tide, and dramatic
# intraday movers across the tracked universe (watch targets + holdings + today's setups).
# Powers the Today desk "Regime & Pulse" strip and the desk-scoped copilot context.
# ─────────────────────────────────────────────────────────────────────────────

_REGIME_CACHE: Dict[str, Any] = {}
_REGIME_CACHE_TIME: float = 0.0
_REGIME_TTL: float = 45.0  # 45 seconds for timely intraday regime/VIX/breadth updates

_REGIME_DROP_ALERT_PCT = 3.0
_REGIME_DRASTIC_PCT = 5.0


def _vix_band(vix_px: float) -> str:
    if vix_px > 40:
        return "🔥 CRISIS MODE (>40) — severe panic; asymmetric buy zone opening"
    if vix_px >= 30:
        return "🔴 EXTREME FEAR (30-40) — panic selling; watch for reversals"
    if vix_px >= 25:
        return "🔴 HIGH VOLATILITY (25-30) — corrections likely; discount buyers"
    if vix_px >= 20:
        return "🟠 CAUTION ZONE (20-25) — vol rising; dip-buy only strong setups"
    if vix_px >= 15:
        return "🟡 NORMAL MARKET (15-20) — typical behaviour; follow trend"
    if vix_px >= 12:
        return "🟢 LOW VOLATILITY (12-15) — stable; watch for mean reversion"
    return "🟢 TOO CALM (<12) — complacency; consider hedging into tops"


def _fg_flag(score: float) -> str:
    if score >= 75:
        return "⚠️ EXTREME GREED (>75) — TOPPING / COMPLACENCY DANGER"
    if score >= 55:
        return "🟢 GREED (55-75) — MOMENTUM EXPANSION"
    if score >= 45:
        return "⚪ NEUTRAL (45-55) — BALANCED"
    if score >= 25:
        return "🟢 FEAR (25-45) — VALUE ACCUMULATION ZONE"
    return "🟢 EXTREME FEAR (<25) — ASYMMETRIC REVERSAL BUYING OPPORTUNITY"


def _tracked_universe() -> List[str]:
    """Tickers worth watching intraday: watch targets, Schwab holdings, core indices."""
    syms: set[str] = {"SPY", "QQQ"}
    try:
        with _get_db() as conn:
            # Same placeholder predicate the watchlist, the copilot context and the migration use:
            # the 844 'UNRESEARCHED' constituent rows are universe storage, not intraday targets,
            # and leaving them in made this universe the entire Schwab 1000.
            rows = conn.cursor().execute(
                f"SELECT DISTINCT ticker FROM watch_targets "
                f"WHERE NOT ({placeholder_rows_sql(active_only=True)})"
            ).fetchall()
            syms.update((r["ticker"] or "").upper().strip() for r in rows if r["ticker"])
    except Exception as e:
        logger.debug(f"Regime universe watch_targets failed: {e}")
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions
        for p in get_portfolio_positions() or []:
            s = (p.get("underlying_symbol") or p.get("symbol") or "").upper().strip()
            if s:
                syms.add(s)
    except Exception as e:
        logger.debug(f"Regime universe holdings failed: {e}")
    return sorted(s for s in syms if s and len(s) <= 6)


def get_market_regime(force: bool = False) -> Dict[str, Any]:
    """
    Live market regime snapshot: Fear & Greed, VIX level + band, SPY market tide,
    breadth, and the biggest intraday movers (drops and spikes) in the tracked universe.
    """
    global _REGIME_CACHE, _REGIME_CACHE_TIME
    now_ts = time.time()
    if not force and _REGIME_CACHE and (now_ts - _REGIME_CACHE_TIME) < _REGIME_TTL:
        return _REGIME_CACHE

    regime: Dict[str, Any] = {"available": False, "as_of_et": datetime.now(ZoneInfo("America/New_York")).strftime("%I:%M %p ET")}

    # Fear & Greed + VIX regime text
    try:
        from src.clients.macro_client import get_fear_and_greed, get_vix
        fg_raw = get_fear_and_greed()
        m = re.search(r"Fear & Greed Index:\s*([\d.]+)/100\s*\(([^)]*)\)", fg_raw or "")
        if m:
            score = float(m.group(1))
            regime["fear_greed"] = {"score": score, "rating": (m.group(2) or "").upper(), "flag": _fg_flag(score)}
        vix_raw = get_vix()
        mv = re.search(r"VIX:\s*([\d.]+)", vix_raw or "")
        if mv:
            vix_px = float(mv.group(1))
            regime["vix"] = {"price": vix_px, "band": _vix_band(vix_px)}
    except Exception as e:
        logger.debug(f"Regime sentiment gauges failed: {e}")

    # Market tide (SPY 20 EMA vs 50 SMA) — sync network call, run off the event loop
    try:
        from concurrent.futures import ThreadPoolExecutor
        from src.screener.schwab_pre_move_scan import check_market_tide

        def _tide() -> Any:
            from src.clients.schwab_client import get_schwab_client
            return check_market_tide(get_schwab_client())

        with ThreadPoolExecutor(max_workers=1) as ex:
            tide = ex.submit(_tide).result(timeout=25)
        if tide and tide.get("available"):
            regime["tide"] = {
                "spy": round(float(tide.get("last_px") or 0.0), 2),
                "ema20": round(float(tide.get("ema20") or 0.0), 2),
                "sma50": round(float(tide.get("sma50") or 0.0), 2),
                "trend": tide.get("trend_str"),
                "is_bullish": bool(tide.get("is_bullish")),
                "spy_20d_return": round(float(tide.get("spy_20d_return") or 0.0) * 100.0, 2),
            }
    except Exception as e:
        logger.debug(f"Regime market tide failed: {e}")

    # Dramatic intraday movers across the tracked universe
    try:
        universe = _tracked_universe()
        if universe:
            from src.tracking.screener_gate import is_screener_busy
            screener_busy = is_screener_busy()

            raw: Dict[str, Dict[str, Any]] = {}
            if not screener_busy:
                # When screener is idle, pull from Schwab batch
                from concurrent.futures import ThreadPoolExecutor
                from src.clients.schwab_client import get_schwab_client

                def _quotes() -> Dict[str, Dict[str, Any]]:
                    client = get_schwab_client()
                    out: Dict[str, Dict[str, Any]] = {}
                    for i in range(0, min(len(universe), 400), 400):
                        resp = client.get_quotes(universe[i:i + 400])
                        if resp.status_code == 200:
                            for sym, val in resp.json().items():
                                if isinstance(val, dict):
                                    out[sym] = val
                    return out

                try:
                    with ThreadPoolExecutor(max_workers=1) as ex:
                        raw = ex.submit(_quotes).result(timeout=15)
                except Exception as e_sc:
                    logger.debug(f"Schwab regime quotes failed ({e_sc}); falling back to QuoteRouter/Tastytrade")
                    raw = {}

            if not raw:
                # Screener is active OR Schwab busy: intelligently route to Tastytrade DXLink
                from src.clients.quote_router import quote_router
                qr_batch = quote_router.get_watchlist_quotes_batch(universe[:120])
                for sym, qd in qr_batch.items():
                    if qd and qd.last_price > 0:
                        raw[sym] = {
                            "netPercentChange": qd.net_percent_change,
                            "quote": {
                                "netPercentChange": qd.net_percent_change,
                                "lastPrice": qd.last_price,
                                "totalVolume": qd.volume,
                            }
                        }

            held: set[str] = set()
            try:
                from src.tracking.schwab_portfolio_manager import get_portfolio_positions
                for p in get_portfolio_positions() or []:
                    s = (p.get("underlying_symbol") or p.get("symbol") or "").upper().strip()
                    if s:
                        held.add(s)
            except Exception:
                pass

            advancing = declining = flat = 0
            drops: List[Dict[str, Any]] = []
            spikes: List[Dict[str, Any]] = []
            for sym, val in raw.items():
                clean = sym.replace("/", ".").upper()
                quote = val.get("quote") or {}
                chg = quote.get("netPercentChange")
                if chg is None:
                    chg = val.get("netPercentChange")
                if chg is None:
                    continue
                chg_f = float(chg)
                if chg_f > 0.05:
                    advancing += 1
                elif chg_f < -0.05:
                    declining += 1
                else:
                    flat += 1
                if abs(chg_f) < _REGIME_DROP_ALERT_PCT:
                    continue
                row = {
                    "ticker": clean,
                    "chg_pct": round(chg_f, 2),
                    "price": round(float(quote.get("mark") or quote.get("lastPrice") or val.get("mark") or 0.0), 2),
                    "volume": int(quote.get("totalVolume") or val.get("totalVolume") or 0),
                    "drastic": abs(chg_f) >= _REGIME_DRASTIC_PCT,
                    "held": clean in held,
                }
                (drops if chg_f < 0 else spikes).append(row)

            drops.sort(key=lambda r: r["chg_pct"])
            spikes.sort(key=lambda r: -r["chg_pct"])
            regime["movers"] = {
                "universe_size": len(raw),
                "drops": drops[:8],
                "spikes": spikes[:8],
                "alerts": [r for r in (drops + spikes) if r["drastic"]][:10],
            }
            regime["breadth"] = {"advancing": advancing, "declining": declining, "flat": flat,
                                 "universe": advancing + declining + flat}
            regime["available"] = True
    except Exception as e:
        logger.debug(f"Regime movers scan failed: {e}")

    _REGIME_CACHE = regime
    _REGIME_CACHE_TIME = time.time()
    return regime
