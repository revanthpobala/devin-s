"""NYSE trading-day calendar — the single source for holiday-aware day counts.

NYSE_HOLIDAYS lists full-day closures; NYSE_EARLY_CLOSES lists 13:00 ET sessions. Extend before each new year.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

NYSE_HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
    "2026-09-07", "2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}

NYSE_EARLY_CLOSES = {
    "2026-11-27", "2026-12-24", "2027-11-26",
}


def to_et(dt: Optional[datetime] = None) -> datetime:
    """Convert *dt* to US Eastern Time (naive datetimes are treated as ET)."""
    if dt is None:
        return datetime.now(ET)
    return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in NYSE_HOLIDAYS


def session_close_hm(d: date) -> Tuple[int, int]:
    """NYSE regular-equity close time in ET: (13, 0) on early-close sessions, else (16, 0)."""
    return (13, 0) if d.isoformat() in NYSE_EARLY_CLOSES else (16, 0)


def bar_final_time_et(d: date) -> datetime:
    """Earliest ET timestamp at which a Daily bar for session *d* is final (exchange close + 1 minute)."""
    h, m = session_close_hm(d)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET) + timedelta(minutes=1)


def next_trading_day(d: date) -> date:
    nd = d + timedelta(days=1)
    while not is_trading_day(nd):
        nd += timedelta(days=1)
    return nd


def next_session_open_et(d: date) -> datetime:
    """09:30 ET open of the next NYSE trading day strictly after *d*."""
    nd = next_trading_day(d)
    return datetime(nd.year, nd.month, nd.day, 9, 30, tzinfo=ET)


def last_completed_session(now_et: Optional[datetime] = None) -> date:
    """Most recent NYSE trading day whose Daily bar is final as of *now_et*."""
    cur = to_et(now_et)
    d = cur.date()
    if is_trading_day(d) and cur >= bar_final_time_et(d):
        return d
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def daily_alert_window_open(alert_date_str: str, now_et: Optional[datetime] = None) -> bool:
    """True while a Daily alert from *alert_date_str* may still be processed (from last completed session until next open)."""
    try:
        alert_d = date.fromisoformat(str(alert_date_str or "")[:10])
    except ValueError:
        return False
    cur = to_et(now_et)
    return alert_d >= last_completed_session(cur) and cur < next_session_open_et(alert_d)


def market_phase_et(now_et: Optional[datetime] = None) -> dict:
    """Holiday- and early-close-aware NYSE session phase in Eastern Time."""
    cur = to_et(now_et)
    if cur.weekday() >= 5:
        return {"market_open": False, "market_phase": "WEEKEND_CLOSED", "early_close": False, "rth_close_hm": None}
    if not is_trading_day(cur.date()):
        return {"market_open": False, "market_phase": "HOLIDAY_CLOSED", "early_close": False, "rth_close_hm": None}
    ch, cm = session_close_hm(cur.date())
    rth_open = cur.replace(hour=9, minute=30, second=0, microsecond=0)
    rth_close = cur.replace(hour=ch, minute=cm, second=0, microsecond=0)
    pre_open = cur.replace(hour=4, minute=0, second=0, microsecond=0)
    post_close = cur.replace(hour=20, minute=0, second=0, microsecond=0)
    early = (ch, cm) != (16, 0)
    if rth_open <= cur <= rth_close:
        phase, is_open = "REGULAR_OPEN", True
    elif rth_close < cur <= post_close:
        phase, is_open = "AFTER_HOURS", False
    elif pre_open <= cur < rth_open:
        phase, is_open = "PRE_MARKET", False
    else:
        phase, is_open = "OVERNIGHT_CLOSED", False
    return {"market_open": is_open, "market_phase": phase, "early_close": early, "rth_close_hm": (ch, cm)}


def in_configured_market_hours(
    now_mt: Optional[datetime],
    open_hour: int,
    open_minute: int,
    close_hour: int,
    close_minute: int,
) -> bool:
    """True on NYSE trading days (excluding weekends and holidays) within configured MT extended hours."""
    mt = ZoneInfo("America/Denver")
    cur_mt = datetime.now(mt) if now_mt is None else (now_mt.replace(tzinfo=mt) if now_mt.tzinfo is None else now_mt.astimezone(mt))
    if not is_trading_day(cur_mt.astimezone(ET).date()):
        return False
    start = cur_mt.replace(hour=open_hour, minute=open_minute, second=0, microsecond=0)
    end = cur_mt.replace(hour=close_hour, minute=close_minute, second=0, microsecond=0)
    return start <= cur_mt <= end


def is_rth_et(
    now_et: Optional[datetime] = None,
    *,
    start_hm: Tuple[int, int] = (9, 30),
    end_pad_min: int = 0,
    include_close: bool = False,
) -> bool:
    """True during NYSE regular session on a trading day (holiday- and early-close-aware)."""
    cur = to_et(now_et)
    if not is_trading_day(cur.date()):
        return False
    ch, cm = session_close_hm(cur.date())
    cur_m = cur.hour * 60 + cur.minute
    start_m = start_hm[0] * 60 + start_hm[1]
    end_m = ch * 60 + cm + end_pad_min
    return start_m <= cur_m <= end_m if include_close else start_m <= cur_m < end_m


def last_closed_session(now_et: Optional[datetime] = None, *, close_pad_min: int = 10) -> date:
    """Most recent completed NYSE session (today once past close + pad on a trading day, else prior trading day)."""
    cur = to_et(now_et)
    d = cur.date()
    if is_trading_day(d):
        ch, cm = session_close_hm(d)
        if (cur.hour * 60 + cur.minute) >= (ch * 60 + cm + close_pad_min):
            return d
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def add_sessions(start: date, n: int) -> date:
    """Advance *start* by *n* NYSE trading days (skipping weekends and holidays)."""
    d = start
    while n > 0:
        d += timedelta(days=1)
        if is_trading_day(d):
            n -= 1
    return d


def trading_days_between(start: date, end: date) -> int:
    """Trading days from *start* to *end*, exclusive of start (``bdate_range`` len - 1 semantics, holiday-aware)."""
    if end <= start:
        return 0
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        n += 1 if is_trading_day(d) else 0
    return n
