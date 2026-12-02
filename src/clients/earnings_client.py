from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 12 * 3600
_NEG_TTL_S = 1800
_cache_lock = threading.Lock()
BEFORE_OPEN_PRINT_DONE_ET = (9, 30)
AFTER_CLOSE_PRINT_DONE_ET = (16, 30)


def _cache_path():
    from src import config

    return config.BASE_DIR / "data" / "cache" / "earnings_dates.json"


def _cache_read() -> dict:
    try:
        return json.loads(_cache_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _cache_write(sym: str, entry: dict) -> None:
    with _cache_lock:
        data = _cache_read()
        data[sym] = entry
        try:
            p = _cache_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data), encoding="utf-8")
        except Exception as e:
            logger.debug(f"earnings cache write failed: {e}")


def _to_date(v: Any) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if hasattr(v, "date"):
        try:
            return v.date()
        except Exception:
            return None
    if isinstance(v, str) and len(v) >= 10:
        try:
            return datetime.strptime(v[:10], "%Y-%m-%d").date()
        except Exception:
            return None
    return None


def _normalize_tod(raw: Optional[str]) -> Optional[str]:
    s = str(raw or "").strip().upper()
    if s in ("BTO", "BMO", "PRE", "PRE-MKT", "BEFORE_OPEN", "BEFORE OPEN"):
        return "BTO"
    if s in ("AMC", "AFT", "AFTER_CLOSE", "AFTER CLOSE", "AFTER-MKT"):
        return "AMC"
    return None


def _dw_reported_on(dw: Optional[Dict[str, Any]], day_iso: str) -> bool:
    for ev in (dw or {}).get("_earnings_reaction_events") or []:
        if isinstance(ev, dict) and ev.get("eps_reported") is not None and str(ev.get("date"))[:10] == day_iso:
            return True
    return False


def is_same_day_earnings_done(
    report_date: Optional[date],
    *,
    time_of_day: Optional[str] = None,
    dw: Optional[Dict[str, Any]] = None,
    sec_events: Optional[list] = None,
    now_et: Optional[datetime] = None,
    as_of_date: Optional[date] = None,
) -> bool:
    """True once an earnings print scheduled on `report_date` has already landed.

    Clears immediately on: past date, reported EPS for that date in Data Window,
    same-day SEC 8-K Item 2.02 filing, or Eastern Time clock past the session
    cutoff (09:30 ET for BTO/BMO; 16:30 ET for AMC or unknown time-of-day).
    """
    if report_date is None:
        return False
    now = now_et or datetime.now(ZoneInfo("America/New_York"))
    ref = as_of_date or now.date()
    if report_date < ref:
        return True
    if report_date > ref:
        return False
    day_iso = report_date.isoformat()
    if _dw_reported_on(dw, day_iso):
        return True
    for ev in sec_events or []:
        s = str(ev)
        if s.startswith(day_iso) and "8-K" in s and "2.02" in s:
            return True
    if ref == now.date():
        cutoff = BEFORE_OPEN_PRINT_DONE_ET if _normalize_tod(time_of_day) == "BTO" else AFTER_CLOSE_PRINT_DONE_ET
        if (now.hour, now.minute) >= cutoff:
            return True
    return False


def cached_earnings_time_of_day(ticker: str, for_date: Optional[date] = None) -> Optional[str]:
    """Return cached BTO/AMC time-of-day without network I/O (only if date matches when given)."""
    sym = (ticker or "").strip().upper()
    cached = _cache_read().get(sym) if sym else None
    if not isinstance(cached, dict):
        return None
    if for_date is not None and str(cached.get("date") or "")[:10] != for_date.isoformat():
        return None
    return _normalize_tod(cached.get("time_of_day"))


def _tasty_earnings(sym: str) -> tuple[Optional[date], Optional[str]]:
    from src.clients.tastytrade_client import get_tastytrade_client

    for m in get_tastytrade_client().get_market_metrics(sym) or []:
        if str(m.get("symbol", "")).upper() == sym:
            earn = m.get("earnings") or {}
            return _to_date(earn.get("expected-report-date")), _normalize_tod(earn.get("time-of-day"))
    return None, None


def _yf_dates(sym: str) -> tuple[Optional[date], Optional[date], Optional[str]]:
    """(next future earnings date, last reported date, time_of_day) from yfinance."""
    import yfinance as yf

    t = yf.Ticker(sym.replace(".", "-").replace("/", "-"))
    today = date.today()
    nxt = last = None
    tod: Optional[str] = None
    try:
        cal = t.calendar
        raw = cal.get("Earnings Date") if hasattr(cal, "get") else None
        for v in raw or []:
            d = _to_date(v)
            if d and d >= today and (nxt is None or d < nxt):
                nxt = d
    except Exception:
        pass
    try:
        ed = t.get_earnings_dates(limit=12)
        if ed is not None and not ed.empty:
            for idx, row in ed.iterrows():
                d = _to_date(idx)
                if d is None:
                    continue
                if d >= today and (nxt is None or d == nxt):
                    if nxt is None:
                        nxt = d
                    hr = getattr(idx, "hour", None)
                    if isinstance(hr, int) and tod is None:
                        if 0 < hr < 12:
                            tod = "BTO"
                        elif hr >= 16:
                            tod = "AMC"
                elif d < today and str(row.get("Reported EPS")) not in ("nan", "None") and (last is None or d > last):
                    last = d
    except Exception:
        pass
    return nxt, last, tod


def _grounded_date(sym: str, last_report: Optional[date]) -> Optional[date]:
    """Last resort. Accepts a Google-grounded date only if it fits the ~quarterly cadence."""
    from src.clients.google_grounding_client import ask_grounded

    res = ask_grounded(
        f"What is the next quarterly earnings report date for {sym}? "
        f"Answer with only the date as YYYY-MM-DD, or UNKNOWN if not announced or confirmed."
    )
    m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", res.get("text") or "")
    d = _to_date(m.group(1)) if m else None
    today = date.today()
    if d is None or d < today or (d - today).days > 120:
        return None
    if last_report is not None and not 60 <= (d - last_report).days <= 125:
        logger.warning(f"[{sym}] grounded earnings date {d} rejected: breaks quarterly cadence after {last_report}")
        return None
    return d


def _resolve_next_earnings_info(
    ticker: str,
    allow_network: bool = True,
    *,
    dw: Optional[Dict[str, Any]] = None,
    sec_events: Optional[list] = None,
    now_et: Optional[datetime] = None,
) -> tuple[Optional[date], str, Optional[str], Optional[date]]:
    """Return (next_date, source, time_of_day, reported_today_date).

    When a print scheduled for today is already done (per BTO/AMC time-of-day,
    reported EPS in `dw`, or SEC 8-K Item 2.02), returns
    `(None, "reported_today", time_of_day, today_date)`.
    """
    sym = (ticker or "").strip().upper()
    if not sym or sym in ("UNKNOWN", "NONE"):
        return None, "none", None, None
    now = now_et or datetime.now(ZoneInfo("America/New_York"))
    today = now.date()
    cached = _cache_read().get(sym)
    if cached:
        try:
            age = (datetime.now() - datetime.fromisoformat(cached["fetched"])).total_seconds()
            d = _to_date(cached.get("date"))
            tod = _normalize_tod(cached.get("time_of_day"))
            if d is None and age < _NEG_TTL_S:
                return None, "none", None, None
            needs_tod_refresh = (
                d == today
                and "time_of_day" not in cached
                and allow_network
                and (now.hour, now.minute) < AFTER_CLOSE_PRINT_DONE_ET
            )
            if d is not None and d >= today and age < _CACHE_TTL_S and not needs_tod_refresh:
                if is_same_day_earnings_done(d, time_of_day=tod, dw=dw, sec_events=sec_events, now_et=now):
                    return None, "reported_today", tod, d
                return d, cached.get("source", "cache"), tod, None
        except Exception:
            pass

    if not allow_network:
        return None, "none", None, None

    last_report: Optional[date] = None
    found: Optional[date] = None
    found_tod: Optional[str] = None
    source = "none"

    try:
        d_tt, tod_tt = _tasty_earnings(sym)
        if d_tt and d_tt >= today:
            found, found_tod, source = d_tt, tod_tt, "tastytrade"
    except Exception as e:
        logger.debug(f"[{sym}] earnings via tastytrade failed: {e}")

    if found is None:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_yf_dates, sym)
        try:
            nxt, last_report, tod_yf = fut.result(timeout=8.0)
            if nxt and nxt >= today:
                found, found_tod, source = nxt, tod_yf, "yfinance"
        except Exception as e:
            logger.debug(f"[{sym}] earnings via yfinance failed: {e}")
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    if found is None:
        try:
            d_g = _grounded_date(sym, last_report)
            if d_g and d_g >= today:
                found, source = d_g, "google-grounding (cadence-checked)"
        except Exception as e:
            logger.debug(f"[{sym}] earnings via google-grounding failed: {e}")

    # Network miss: keep the last known good date rather than clobbering the
    # cache with a negative entry that locks lookups out for _NEG_TTL_S.
    fetched_at = datetime.now()
    if found is None and isinstance(cached, dict):
        try:
            d_prev = _to_date(cached.get("date"))
            if d_prev is not None and d_prev >= today:
                found = d_prev
                found_tod = _normalize_tod(cached.get("time_of_day"))
                source = cached.get("source", "cache")
                # Restored, not re-verified: valid for one negative-TTL window only, so a stale
                # date cannot outlive an outage by another full 12h.
                fetched_at -= timedelta(seconds=_CACHE_TTL_S - _NEG_TTL_S)
        except Exception:
            pass

    _cache_write(sym, {
        "date": found.isoformat() if found else None,
        "source": source,
        "time_of_day": found_tod,
        "fetched": fetched_at.isoformat(timespec="seconds"),
    })
    if found is not None and is_same_day_earnings_done(found, time_of_day=found_tod, dw=dw, sec_events=sec_events, now_et=now):
        return None, "reported_today", found_tod, found
    return found, source, found_tod, None


def resolve_next_earnings_date(ticker: str, allow_network: bool = True) -> tuple[Optional[date], str]:
    """Next earnings date and the source that supplied it, cached 12h on disk.

    Order: Tastytrade expected-report-date, yfinance, Google grounding (cadence-checked).
    Clears automatically once a same-day print is done (BTO >= 09:30 ET, AMC >= 16:30 ET).
    When allow_network=False, only returns the result if already present in disk cache.
    """
    d, src, _tod, _rep = _resolve_next_earnings_info(ticker, allow_network=allow_network)
    return d, src


def _bdays_between(start: date, end: date) -> int:
    from src.utils.market_calendar import trading_days_between

    return trading_days_between(start, end)



def get_next_earnings_days(
    ticker: str, as_of_date: Optional[Any] = None, allow_network: bool = True
) -> int | None:
    """Deterministic next-earnings-date lookup (tastytrade, then yfinance, then cadence-checked grounding).
    None if unavailable - should be the rare exception for S&P 500 large-caps, not the common case, but
    callers MUST handle it gracefully (see format_earnings_fact_block). None also once a print dated the
    reference day is already out (BTO past 09:30 ET, AMC past 16:30 ET, reported EPS or a same-day 8-K 2.02).
    When allow_network=False, skips external network requests and only uses disk cache.
    """
    try:
        from datetime import date, datetime
        import pandas as pd
        import yfinance as yf

        today_et = datetime.now(ZoneInfo("America/New_York")).date()
        ref_date = today_et
        is_past = False
        if as_of_date is not None:
            if isinstance(as_of_date, datetime):
                ref_date = as_of_date.date()
            elif isinstance(as_of_date, date):
                ref_date = as_of_date
            elif isinstance(as_of_date, str) and len(as_of_date) >= 10:
                try:
                    ref_date = datetime.strptime(as_of_date[:10], "%Y-%m-%d").date()
                except Exception:
                    ref_date = today_et
            if ref_date < today_et:
                is_past = True

        if not is_past:
            nd, _src = resolve_next_earnings_date(ticker, allow_network=allow_network)
            return _bdays_between(ref_date, nd) if nd else None

        if not allow_network:
            return None

        import concurrent.futures

        def _fetch_yf_dates():
            t = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
            if is_past:
                ed = t.get_earnings_dates(limit=12)
                if ed is not None and not ed.empty:
                    ref_str = ref_date.strftime("%Y-%m-%d")
                    future_dates = []
                    for dt_idx in ed.index:
                        d_str = str(dt_idx)[:10]
                        if d_str >= ref_str:
                            future_dates.append(d_str)
                    future_dates.sort()
                    if future_dates:
                        next_earn_str = future_dates[0]
                        from src.utils.market_calendar import trading_days_between

                        b_days = trading_days_between(ref_date, _to_date(next_earn_str))
                        return b_days, None
            cal = t.calendar
            dates = None
            if isinstance(cal, dict):
                dates = cal.get("Earnings Date")
            elif hasattr(cal, "get"):
                dates = cal.get("Earnings Date")
            elif hasattr(cal, "loc") and "Earnings Date" in getattr(cal, "index", []):
                dates = cal.loc["Earnings Date"]
            return None, dates

        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_fetch_yf_dates)
        try:
            past_days, dates = fut.result(timeout=2.0)
            if past_days is not None:
                ex.shutdown(wait=False)
                return past_days
        except Exception:
            dates = None
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

        if dates is not None:
            if hasattr(dates, "tolist"):
                dates = dates.tolist()
            nxt = dates[0] if isinstance(dates, (list, tuple)) and len(dates) > 0 else dates

            nxt_date = None
            if isinstance(nxt, datetime):
                nxt_date = nxt.date()
            elif hasattr(nxt, "date"):
                nxt_date = nxt.date()
            elif isinstance(nxt, date):
                nxt_date = nxt
            elif isinstance(nxt, str) and len(nxt) >= 10:
                try:
                    nxt_date = datetime.strptime(nxt[:10], "%Y-%m-%d").date()
                except Exception:
                    nxt_date = None

            if nxt_date:
                from src.utils.market_calendar import trading_days_between

                if nxt_date < ref_date:
                    return None   # stale past date — not "earnings today"
                return trading_days_between(ref_date, nxt_date)
    except Exception as e:
        logger.warning(f"[{ticker}] earnings date lookup failed: {e}")
        return None
    return None


def format_earnings_fact_block(ticker: str, dw: Optional[Dict[str, Any]] = None, now_et: Optional[datetime] = None) -> str:
    """Formats deterministic earnings date, gate status, and historical reactions/PEAD table."""
    now = now_et or datetime.now(ZoneInfo("America/New_York"))
    today = now.date()
    nd, src, tod, reported_today = _resolve_next_earnings_info(ticker, dw=dw, now_et=now)
    if nd == today:
        try:
            from src.logic.prefetch_facts import _recent_sec_material_events

            sec_events = _recent_sec_material_events(ticker)
            if is_same_day_earnings_done(nd, time_of_day=tod, dw=dw, sec_events=sec_events, now_et=now):
                reported_today, nd, src = nd, None, "reported_today"
        except Exception:
            pass
    days = _bdays_between(today, nd) if nd else None
    lines = [f"--- DETERMINISTIC EARNINGS DATE & CATALYST HISTORY ({src}) ---"]

    if reported_today is not None and nd is None:
        tod_tag = f" {tod}" if tod else ""
        lines.append(
            f"Earnings ALREADY REPORTED today ({reported_today:%Y-%m-%d}{tod_tag}) — "
            f"NO upcoming binary earnings gate (next quarter's report date is not yet scheduled)."
        )
    elif nd is not None:
        gate_status = "FAIL (<3d)" if days < 3 else "WARNING (<7d)" if days < 7 else "CLEAR (>=7d)"
        tod_tag = f" {tod}" if tod else ""
        trust = (
            "Trust this over anything found via search for this ticker's earnings date."
            if not src.startswith("google")
            else "Date comes from Google grounding and passed a quarterly-cadence check; call it 'unconfirmed'."
        )
        lines.append(
            f"Next earnings: {nd:%Y-%m-%d}{tod_tag} ({days} trading day(s) away, {(nd - today).days} calendar day(s); source: {src}). "
            f"Earnings Gate: {gate_status}.\n{trust}"
        )
    else:
        lines.append(
            "Next earnings date: UNAVAILABLE (Tastytrade, yfinance, Finnhub and grounding all failed). "
            "State 'earnings date unverified'; do NOT infer a date from the gate's trading-bar count."
        )

    # 1. Pull historical quarterly reaction events from dw if enriched
    events = (dw.get("_earnings_reaction_events") if isinstance(dw, dict) else None)
    median_move = (dw.get("_historical_median_catalyst_move_pct") if isinstance(dw, dict) else None)
    summary = (dw.get("_catalyst_move_summary") if isinstance(dw, dict) else None)

    # 2. Fallback: query yfinance directly if events not present in dw
    if not events and ticker and ticker.upper() not in ("UNKNOWN", "NONE", ""):
        try:
            import pandas as pd
            import yfinance as yf

            t = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
            ed = t.get_earnings_dates(limit=8)
            if ed is not None and not ed.empty:
                reported = ed.dropna(subset=["Reported EPS"]).head(4)
                events = []
                for dt_idx, row in reported.iterrows():
                    ed_str = str(dt_idx)[:10]
                    surp = round(float(row["Surprise(%)"]), 2) if pd.notna(row.get("Surprise(%)")) else None
                    est = round(float(row["EPS Estimate"]), 2) if pd.notna(row.get("EPS Estimate")) else None
                    act = round(float(row["Reported EPS"]), 2) if pd.notna(row.get("Reported EPS")) else None
                    events.append({
                        "date": ed_str,
                        "eps_reported": act,
                        "eps_estimate": est,
                        "surprise_pct": surp,
                    })
        except Exception:
            pass

    # 3. Format historical reaction table
    if events:
        lines.append("\n📊 HISTORICAL EARNINGS REACTIONS & POST-EARNINGS DRIFT (Trailing Quarters):")
        has_drift = any("fwd_5d_drift_pct" in e for e in events)
        if has_drift:
            lines.append("| Date | EPS Est | Reported EPS | Surprise (%) | 1-Day Reaction | 5-Day PEAD |")
            lines.append("|---|---|---|---|---|---|")
            # If events were ordered chronologically in plugin, show latest first
            display_events = list(reversed(events)) if len(events) >= 2 and events[0].get("date", "") < events[-1].get("date", "") else events
            for ev in display_events:
                d_str = ev.get("date", "N/A")
                est_str = f"${ev['eps_estimate']:.2f}" if ev.get("eps_estimate") is not None else "—"
                act_str = f"${ev['eps_reported']:.2f}" if ev.get("eps_reported") is not None else "—"
                surp = ev.get("surprise_pct")
                surp_str = (
                    f"{'+' if surp > 0 else ''}{surp:.1f}% {'🟢' if surp > 0 else '🔴'}"
                    if surp is not None
                    else "—"
                )
                day_ret = ev.get("day_ret_pct")
                day_str = f"{'+' if day_ret > 0 else ''}{day_ret:.2f}%" if day_ret is not None else "—"
                drift = ev.get("fwd_5d_drift_pct")
                drift_str = f"{'+' if drift > 0 else ''}{drift:.2f}%" if drift is not None else "—"
                lines.append(f"| {d_str} | {est_str} | {act_str} | {surp_str} | {day_str} | {drift_str} |")
        else:
            lines.append("| Date | EPS Est | Reported EPS | Surprise (%) |")
            lines.append("|---|---|---|---|")
            for ev in events:
                d_str = ev.get("date", "N/A")
                est_str = f"${ev['eps_estimate']:.2f}" if ev.get("eps_estimate") is not None else "—"
                act_str = f"${ev['eps_reported']:.2f}" if ev.get("eps_reported") is not None else "—"
                surp = ev.get("surprise_pct")
                surp_str = (
                    f"{'+' if surp > 0 else ''}{surp:.1f}% {'🟢' if surp > 0 else '🔴'}"
                    if surp is not None
                    else "—"
                )
                lines.append(f"| {d_str} | {est_str} | {act_str} | {surp_str} |")

        if summary:
            lines.append(f"\n{summary}")
        elif median_move:
            lines.append(f"\nHistorical median 1-day earnings reaction: ±{median_move}%")

    return "\n".join(lines)

