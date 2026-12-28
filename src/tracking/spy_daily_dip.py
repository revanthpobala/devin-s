"""Notification-only SPY daily RSI(2) dip tracker.

Never opens positions, never creates Intraday signals, and never calls AI triage.
Runs once per completed NYSE session (holiday- and early-close-aware) through the
existing notifier (`run_notifier.py` -> `notification_center` + `notify`).

Rules:
  BUY    : SPY close > SMA(200) and Wilder RSI(2) < 10 (no active dip trade).
           Message: "SPY DAILY DIP: buy shares at the next open"
  STRONG : same, plus RSI(2) < 5 OR RSI(2) < 10 on all four of SPX, NDX, RUT, DJI.
           If any index is missing or stale, uses only the RSI(2) < 5 test.
           Message: "SPY STRONG DAILY DIP"
  SELL   : after a daily close > EMA(5), OR after 10 trading days held.
           Message: "SPY DAILY DIP: sell at the next open"
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src import config
from src.tracking.rsi2_scan import _ema, _rma
from src.utils.market_calendar import last_completed_session, next_session_open_et, next_trading_day, to_et

logger = logging.getLogger(__name__)

MSG_BUY = "SPY DAILY DIP: buy shares at the next open"
MSG_STRONG = "SPY STRONG DAILY DIP"
MSG_SELL = "SPY DAILY DIP: sell at the next open"

INDICES = ("SPX", "NDX", "RUT", "DJI")
SMA_PERIOD = 200
EMA_PERIOD = 5
RSI_PERIOD = 2
RSI_BUY = 10.0
RSI_STRONG = 5.0
MAX_HOLD_DAYS = 10
LOOKBACK_DAYS = 300
MIN_BARS = SMA_PERIOD


def state_path() -> Path:
    return config.BASE_DIR / "data" / "spy_daily_dip_state.json"


def _empty_state() -> Dict[str, Any]:
    return {"active": None, "history": [], "last_checked_session": None, "last_notified_key": None}


def load_state(path: Optional[Path] = None) -> Dict[str, Any]:
    p = Path(path) if path is not None else state_path()
    if not p.exists():
        return _empty_state()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            base = _empty_state()
            base.update(data)
            if not isinstance(base.get("history"), list):
                base["history"] = []
            return base
    except Exception as e:
        logger.warning("[spy_daily_dip] failed reading state %s: %s", p, e)
    return _empty_state()


def save_state(state: Dict[str, Any], path: Optional[Path] = None) -> None:
    p = Path(path) if path is not None else state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def wilder_rsi(closes: List[float], n: int = RSI_PERIOD) -> List[Optional[float]]:
    """Wilder RSI using rsi2_scan._rma."""
    if len(closes) <= n:
        return [None] * len(closes)
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    up = _rma([max(x, 0.0) for x in diffs], n)
    dn = _rma([max(-x, 0.0) for x in diffs], n)
    return [None] + [
        None if u is None else (100.0 if v == 0 else 100.0 - 100.0 / (1.0 + u / v))
        for u, v in zip(up, dn)
    ]


def _normalize_bars(bars: List[Dict[str, Any]], as_of: str) -> List[Dict[str, Any]]:
    by_date: Dict[str, Dict[str, Any]] = {}
    for b in bars or []:
        d = str(b.get("date") or "")[:10]
        if not d or d > as_of:
            continue
        try:
            o, cl = float(b["open"]), float(b["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if o > 0 and cl > 0:
            by_date[d] = {"date": d, "open": o, "close": cl}
    return [by_date[d] for d in sorted(by_date)]


def _fetch_daily_schwab(sym: str, days: int = LOOKBACK_DAYS) -> List[Dict[str, Any]]:
    from src.clients.schwab_client import to_schwab_symbol
    from src.tracking.candle_service import _schwab_daily_candles

    return _schwab_daily_candles(to_schwab_symbol(sym), days)


def due_session(now_et=None) -> Optional[str]:
    """Completed NYSE session eligible for processing/catch-up, or None if past next session open."""
    cur = to_et(now_et)
    sess = last_completed_session(cur)
    if cur >= next_session_open_et(sess):
        return None
    return sess.isoformat()


def _fill_pending_opens(state: Dict[str, Any], spy_bars: List[Dict[str, Any]]) -> None:
    """Backfill entry_open on active trade and exit_open on exited history rows once next bar exists."""
    active = state.get("active")
    if isinstance(active, dict) and active.get("entry_open") is None and active.get("signal_date"):
        nxt = next((b for b in spy_bars if b["date"] > active["signal_date"]), None)
        if nxt:
            active["entry_date"] = nxt["date"]
            active["entry_open"] = round(nxt["open"], 4)
    for h in state.get("history") or []:
        if h.get("exit_open") is None and h.get("exit_signal_date"):
            nxt = next((b for b in spy_bars if b["date"] > h["exit_signal_date"]), None)
            if nxt:
                h["exit_date"] = nxt["date"]
                h["exit_open"] = round(nxt["open"], 4)
                if h.get("entry_open") and h["entry_open"] > 0:
                    h["return_pct"] = round((nxt["open"] / h["entry_open"] - 1.0) * 100.0, 3)


def _index_rsi2_snapshot(
    session_str: str,
    fetch_fn: Callable[[str, int], List[Dict[str, Any]]],
) -> Tuple[Optional[Dict[str, float]], bool]:
    """Return ({idx: rsi2}, all_four_present) for SPX/NDX/RUT/DJI on `session_str`."""
    out: Dict[str, float] = {}
    for sym in INDICES:
        bars = _normalize_bars(fetch_fn(sym, LOOKBACK_DAYS), session_str)
        if not bars or bars[-1]["date"] != session_str:
            return out or None, False
        r_val = wilder_rsi([b["close"] for b in bars])[-1]
        if r_val is None:
            return out or None, False
        out[sym] = round(r_val, 2)
    return out, len(out) == len(INDICES)


def check_and_notify(
    *,
    now_et=None,
    fetch_daily: Optional[Callable[[str, int], List[Dict[str, Any]]]] = None,
    emit_fn: Optional[Callable[[Dict[str, Any]], None]] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate today's completed session once and emit a notification event if BUY/STRONG/SELL fires."""
    cur = to_et(now_et)
    session_str = due_session(cur)
    if session_str is None:
        return {"status": "past_next_open", "event": None}

    state = load_state(path)
    if state.get("last_checked_session") == session_str:
        return {"status": "already_checked", "session": session_str, "event": None}

    fetch_fn = fetch_daily or _fetch_daily_schwab
    spy_bars = _normalize_bars(fetch_fn("SPY", LOOKBACK_DAYS), session_str)
    if not spy_bars or spy_bars[-1]["date"] != session_str:
        last_bar = spy_bars[-1]["date"] if spy_bars else None
        logger.info("[spy_daily_dip] Waiting for SPY daily candle %s (latest=%s)", session_str, last_bar)
        return {"status": "waiting_candle", "session": session_str, "last_bar": last_bar, "event": None}
    if len(spy_bars) < MIN_BARS:
        logger.warning("[spy_daily_dip] Insufficient SPY bars (%d < %d)", len(spy_bars), MIN_BARS)
        return {"status": "insufficient_bars", "session": session_str, "event": None}

    _fill_pending_opens(state, spy_bars)

    closes = [b["close"] for b in spy_bars]
    close_now = closes[-1]
    sma200_now = sum(closes[-SMA_PERIOD:]) / float(SMA_PERIOD)
    ema5_now = _ema(closes, EMA_PERIOD)[-1]
    rsi2_now = wilder_rsi(closes)[-1]

    event: Optional[Dict[str, Any]] = None
    active = state.get("active")

    if isinstance(active, dict):
        sig_date = str(active.get("signal_date") or "")
        days_held = sum(1 for b in spy_bars if sig_date < b["date"] <= session_str)
        active["days_held"] = days_held
        if days_held >= 1:
            sell_ema5 = ema5_now is not None and close_now > ema5_now
            sell_day10 = days_held >= MAX_HOLD_DAYS
            if sell_ema5 or sell_day10:
                reason = "EMA5" if sell_ema5 else "DAY10"
                key = f"SPY_DAILY_DIP:SELL:{session_str}"
                nxt_day = next_trading_day(date.fromisoformat(session_str)).isoformat()
                entry_open = active.get("entry_open")
                body = (
                    f"Session {session_str}: SPY close {close_now:.2f} "
                    f"(EMA5 {ema5_now:.2f}, days held {days_held}, trigger={reason}). "
                    f"Signal from {sig_date}" + (f" (entry open {entry_open:.2f})." if entry_open else ".")
                    + " Notification only."
                )
                event = {
                    "kind": "SPY_DAILY_DIP",
                    "severity": "WARN",
                    "ticker": "SPY",
                    "key": key,
                    "push": "ENTRY",
                    "title": MSG_SELL,
                    "body": body,
                }
                state["history"].append({
                    **active,
                    "exit_signal_date": session_str,
                    "exit_date": nxt_day,
                    "exit_open": None,
                    "exit_reason": reason,
                    "days_held": days_held,
                })
                state["active"] = None
                state["last_notified_key"] = key
    elif rsi2_now is not None and close_now > sma200_now and rsi2_now < RSI_BUY:
        idx_map: Optional[Dict[str, float]] = None
        all_four_ok = False
        strong = rsi2_now < RSI_STRONG
        if not strong:
            idx_map, all_four_ok = _index_rsi2_snapshot(session_str, fetch_fn)
            if all_four_ok and idx_map is not None:
                strong = all(idx_map[k] < RSI_BUY for k in INDICES)
        kind = "STRONG" if strong else "BUY"
        title = MSG_STRONG if strong else MSG_BUY
        key = f"SPY_DAILY_DIP:{kind}:{session_str}"
        idx_txt = (
            ", ".join(f"{k}={idx_map[k]:.1f}" for k in INDICES)
            if all_four_ok and idx_map
            else ("indices incomplete (using RSI(2)<5 only)" if rsi2_now >= RSI_STRONG else "RSI(2)<5 trigger")
        )
        body = (
            f"Session {session_str}: SPY close {close_now:.2f} > SMA200 {sma200_now:.2f}, "
            f"RSI(2) {rsi2_now:.2f}. {idx_txt}. Notification only."
        )
        event = {
            "kind": "SPY_DAILY_DIP",
            "severity": "WARN",
            "ticker": "SPY",
            "key": key,
            "push": "ENTRY",
            "title": title,
            "body": body,
        }
        state["active"] = {
            "signal_date": session_str,
            "kind": kind,
            "entry_date": None,
            "entry_open": None,
            "days_held": 0,
            "signal_close": round(close_now, 4),
            "sma200": round(sma200_now, 4),
            "rsi2": round(rsi2_now, 4),
            "index_rsi2": idx_map,
        }
        state["last_notified_key"] = key

    if event is not None and emit_fn is not None:
        emit_fn(event)

    state["last_checked_session"] = session_str
    save_state(state, path)
    return {"status": "notified" if event else "checked_no_signal", "session": session_str, "event": event}


def replay_spy_dip(bars: List[Dict[str, Any]], start_date: str = "2020-07-01") -> Dict[str, Any]:
    """Pure replay of the BUY/SELL SPY daily dip rule (next-open entry/exit, 10-day max hold)."""
    rows = _normalize_bars(bars, "9999-12-31")
    closes = [r["close"] for r in rows]
    rsi = wilder_rsi(closes)
    e5 = _ema(closes, EMA_PERIOD)

    trades: List[Dict[str, Any]] = []
    pos: Optional[Dict[str, Any]] = None
    for i in range(SMA_PERIOD, len(rows) - 1):
        d = rows[i]["date"]
        if d < start_date:
            continue
        sma200 = sum(closes[i - SMA_PERIOD + 1 : i + 1]) / float(SMA_PERIOD)
        if pos is None:
            if rsi[i] is not None and closes[i] > sma200 and rsi[i] < RSI_BUY:
                pos = {
                    "signal_date": d,
                    "entry_i": i + 1,
                    "entry_date": rows[i + 1]["date"],
                    "entry_open": rows[i + 1]["open"],
                }
        else:
            if i < pos["entry_i"]:
                continue
            held = i - pos["entry_i"] + 1
            sell_ema5 = e5[i] is not None and closes[i] > e5[i]
            if sell_ema5 or held >= MAX_HOLD_DAYS:
                exit_open = rows[i + 1]["open"]
                ret_pct = (exit_open / pos["entry_open"] - 1.0) * 100.0
                trades.append({
                    "signal_date": pos["signal_date"],
                    "entry_date": pos["entry_date"],
                    "entry_open": pos["entry_open"],
                    "exit_signal_date": d,
                    "exit_date": rows[i + 1]["date"],
                    "exit_open": exit_open,
                    "days_held": held,
                    "exit_reason": "EMA5" if sell_ema5 else "DAY10",
                    "return_pct": ret_pct,
                })
                pos = None

    n = len(trades)
    win_rate = round(sum(1 for t in trades if t["return_pct"] > 0) / n * 100.0, 2) if n else 0.0
    avg_pct = round(sum(t["return_pct"] for t in trades) / n, 3) if n else 0.0
    return {"trades": trades, "count": n, "win_rate_pct": win_rate, "avg_return_pct": avg_pct}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", action="store_true", help="Replay SPY daily dip since July 2020")
    ap.add_argument("--start", default="2020-07-01")
    args = ap.parse_args()
    if args.replay:
        raw = _fetch_daily_schwab("SPY", 2200)
        res = replay_spy_dip(raw, start_date=args.start)
        print(
            f"SPY daily dip replay since {args.start} "
            f"({raw[0]['date']}..{raw[-1]['date']}): "
            f"n={res['count']} win_rate={res['win_rate_pct']:.1f}% avg={res['avg_return_pct']:+.3f}%"
        )
    else:
        from src.tracking import notification_center as nc

        def _cli_emit(ev: Dict[str, Any]) -> None:
            nc.add(ev["kind"], ev["severity"], ev["title"], ev.get("body", ""), ev.get("ticker"), ev["key"])
            from src.tracking.notify import is_quiet_hours, notify
            if not is_quiet_hours():
                notify(ev["push"], ev["title"], ev.get("body", ""), dedupe_key=ev["key"])

        print(check_and_notify(emit_fn=_cli_emit))
