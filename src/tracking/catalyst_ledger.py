"""Catalyst calendar and mover postmortem.

Scheduled catalysts (earnings, ex-dividend) are knowable in advance; their timing is the only part of a dramatic
move we can see coming. Measured on full_v4_av2 (mover_anatomy.py, 4,168 +15% five-bar moves, 414 names): 82% were
multi-day runs, not one gap, and the best price-state flag caught 6% of them at 0.69% precision. So price patterns
do not predict movers. What this module does instead, all deterministic:

  calendar   yfinance dates for held names, names with a short call, open positions, watch targets and zone plans.
  events     earnings T-5 and T-1 on held names; WARN when any catalyst falls before a short call's expiry
             (the call caps the gap) and when ex-dividend precedes expiry with the call in the money.
  movers     after the close, every tracked name with a >=10% five-bar move gets a row: gap or run, was it tracked
             before the window, did it have a plan zone, did the calendar know a catalyst. Over time these rows
             measure what we actually miss and why.
Nothing here predicts direction.
"""

from __future__ import annotations

import concurrent.futures
import logging
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from src import config

logger = logging.getLogger(__name__)

MOVE_PCT = 10.0
WINDOW = 5
EARNINGS_ALERT_DAYS = (5, 1)


def db_path():
    return config.BASE_DIR / "data" / "catalyst_ledger.db"


def _init(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    conn.execute("CREATE TABLE IF NOT EXISTS catalyst (ticker TEXT, kind TEXT, date TEXT, first_seen TEXT, last_seen TEXT,"
                 " PRIMARY KEY (ticker, kind, date))")
    conn.execute("CREATE TABLE IF NOT EXISTS mover (ticker TEXT, date TEXT, dir TEXT, move_pct REAL, gap_pct REAL, gap_driven INTEGER,"
                 " tracked_before INTEGER, catalyst TEXT, logged_at TEXT, PRIMARY KEY (ticker, date, dir))")


def held_book() -> Dict[str, Any]:
    """Held equity underlyings and open short calls from the synced Schwab positions."""
    from src.tracking.schwab_portfolio_manager import get_portfolio_positions

    eq, calls = {}, []
    for p in get_portfolio_positions() or []:
        und = (p.get("underlying_symbol") or p.get("symbol") or "").upper()
        if p.get("asset_type") == "EQUITY" and (p.get("quantity") or 0) > 0:
            eq[und] = float(p.get("current_price") or 0.0)
        elif p.get("asset_type") == "OPTION" and (p.get("quantity") or 0) < 0 and p.get("option_type") == "CALL":
            calls.append({"ticker": und, "strike": float(p.get("option_strike") or 0.0), "expiry": p.get("option_expiration"),
                          "qty": int(-(p.get("quantity") or 0))})
    return {"equity": eq, "short_calls": calls}


def universe(today: str, book: Optional[Dict[str, Any]] = None) -> List[str]:
    from src.tracking import zone_ledger
    from src.tracking.position_state import list_open
    from src.tracking.watch_manager import get_active_watch_targets

    book = book or held_book()
    names = set(book["equity"]) | {c["ticker"] for c in book["short_calls"]} | set(list_open())
    names |= {str(t["ticker"]).upper() for t in get_active_watch_targets() if t.get("ticker")}
    names |= set(zone_ledger.load_plans(today))
    try:
        from src.tracking import thesis_ledger

        names |= set(thesis_ledger.tickers())
    except Exception as e:
        logger.debug("thesis ledger universe failed: %s", e)
    return sorted(n for n in names if n and n.replace(".", "").isalnum())


def _fetch_calendar(ticker: str) -> List[Dict[str, str]]:
    import yfinance as yf

    cal = yf.Ticker(ticker.replace(".", "-")).calendar
    out = []
    if isinstance(cal, dict):
        for kind, key in (("EARNINGS", "Earnings Date"), ("EX_DIV", "Ex-Dividend Date")):
            v = cal.get(key)
            for d in (v if isinstance(v, (list, tuple)) else [v]):
                if hasattr(d, "isoformat"):
                    out.append({"kind": kind, "date": d.isoformat()[:10]})
    return out


def refresh_calendar(today: str, tickers: Iterable[str], fetch=_fetch_calendar) -> int:
    tickers = list(tickers)
    stored = 0

    def one(t: str):
        try:
            return t, fetch(t)
        except Exception as e:
            logger.debug("calendar %s failed: %s", t, e)
            return t, []

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(one, tickers))
    with sqlite3.connect(str(db_path()), timeout=30) as conn:
        _init(conn)
        for t, items in results:
            for it in items:
                if it["date"] < today:
                    continue
                conn.execute("INSERT INTO catalyst VALUES (?,?,?,?,?) ON CONFLICT(ticker,kind,date) DO UPDATE SET last_seen=excluded.last_seen",
                             (t, it["kind"], it["date"], today, today))
                stored += 1
    return stored


def load_catalysts(today: str) -> List[Dict[str, Any]]:
    if not db_path().exists():
        return []
    with sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=5) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT ticker, kind, date FROM catalyst WHERE date >= ? AND last_seen >= ?",
                                              (today, (date.fromisoformat(today) - timedelta(days=10)).isoformat()))]


def catalyst_events(today: str, book: Dict[str, Any], catalysts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    t0 = date.fromisoformat(today)
    for c in catalysts:
        days = (date.fromisoformat(c["date"]) - t0).days
        t = c["ticker"]
        if c["kind"] == "EARNINGS" and t in book["equity"] and days in EARNINGS_ALERT_DAYS:
            out.append({"kind": "CATALYST", "severity": "WARN" if days == 1 else "INFO", "ticker": t,
                        "key": f"CAT:{t}:EARNINGS:{c['date']}:T{days}",
                        "title": f"{t}: earnings in {days} day{'s' if days != 1 else ''} ({c['date']})",
                        "body": f"You hold {t}. Earnings are the one scheduled event that moves a stock in one gap. Direction is not predictable; "
                                "decide now whether to hold through it, trim, or leave any short call uncovered by it."})
    for sc in book["short_calls"]:
        for c in catalysts:
            if c["ticker"] != sc["ticker"] or not sc["expiry"] or not (today <= c["date"] <= sc["expiry"]):
                continue
            spot = book["equity"].get(sc["ticker"], 0.0)
            if c["kind"] == "EX_DIV" and not (spot and spot > sc["strike"]):
                continue
            what = ("earnings" if c["kind"] == "EARNINGS" else "ex-dividend")
            tail = ("A gap through the strike hands the stock over at the strike; your upside past it is gone." if c["kind"] == "EARNINGS"
                    else f"Call is in the money (spot ${spot:.2f}): early assignment risk the day before ex-dividend.")
            out.append({"kind": "CATALYST", "severity": "WARN", "ticker": sc["ticker"],
                        "key": f"CAT:{sc['ticker']}:{c['kind']}:{c['date']}:CC{sc['strike']:g}:{sc['expiry']}",
                        "title": f"{sc['ticker']}: {what} {c['date']} is before your ${sc['strike']:g} call expires {sc['expiry']}",
                        "body": tail})
    return out


def classify_move(bars: List[Dict[str, float]]) -> Optional[Dict[str, Any]]:
    """Last WINDOW bars vs the close before them. None unless the move is MOVE_PCT or more."""
    if len(bars) < WINDOW + 1:
        return None
    w = bars[-(WINDOW + 1):]
    ret = 100 * (w[-1]["close"] / w[0]["close"] - 1)
    if abs(ret) < MOVE_PCT:
        return None
    up = ret > 0
    gaps = [100 * (w[i]["open"] / w[i - 1]["close"] - 1) for i in range(1, len(w))]
    gap = max(gaps) if up else min(gaps)
    return {"dir": "UP" if up else "DOWN", "move_pct": round(ret, 2), "gap_pct": round(gap, 2),
            "gap_driven": int(abs(gap) >= 0.5 * abs(ret)), "start": w[1]["date"], "end": w[-1]["date"]}


MOVER_SIGMAS = (1.5, 3.0)
MOVER_MIN_PCT = 3.0
MARKET = ('SPY', 'QQQ', 'IWM')
MARKET_MIN_PCT = 1.5


def min_move(t: str) -> float:
    return MARKET_MIN_PCT if t in MARKET else MOVER_MIN_PCT


def daily_sigma(bars: List[Dict[str, float]], n: int = 20) -> Optional[float]:
    """Typical daily move in percent: stdev of the last n close-to-close returns."""
    closes = [b["close"] for b in bars if b.get("close")]
    if len(closes) < n + 1:
        return None
    r = [100 * (closes[i] / closes[i - 1] - 1) for i in range(len(closes) - n, len(closes))]
    m = sum(r) / n
    return (sum((x - m) ** 2 for x in r) / (n - 1)) ** 0.5


def mover_events(today: str, quotes: Dict[str, float], sigmas: Dict[str, float], book: Dict[str, Any],
                 catalysts: List[Dict[str, Any]], plans: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Live drastic-move alerts: today's move at least MOVER_SIGMAS[0] times the name's normal daily move and
    MOVER_MIN_PCT. Information, never ACT: no price state predicts movers (82% are multi-day runs)."""
    out = []
    for t, pct in quotes.items():
        sg = sigmas.get(t)
        if pct is None or not sg or abs(pct) < min_move(t) or abs(pct) / sg < MOVER_SIGMAS[0]:
            continue
        mult = abs(pct) / sg
        tier = sum(mult >= m for m in MOVER_SIGMAS)
        held = t in book["equity"]
        calls = [c for c in book["short_calls"] if c["ticker"] == t]
        known = sorted({c["kind"] for c in catalysts if c["ticker"] == t and abs((date.fromisoformat(c["date"]) - date.fromisoformat(today)).days) <= 1})
        lines = []
        if t in MARKET:
            lines.append("MARKET move: check the Risk tab. Index options, short premium and beta-heavy holdings move with it.")
        elif calls:
            spot = book["equity"].get(t, 0.0)
            c0 = min(calls, key=lambda c: c["strike"])
            lines.append(f"HELD with a short ${c0['strike']:g} call ({c0['expiry']}): " +
                         (f"{pct:+.1f}% moves spot toward/through the strike, review roll or assignment." if pct > 0 else
                          "a drop cheapens the call; shares carry the loss, review the stop."))
        elif held:
            lines.append("HELD: review the stop and whether the plan still stands.")
        else:
            lines.append("NOT HELD: not an entry signal, no measured edge on a move. Chase nothing; wait for a zone with R:R 2.0+.")
        lines.append("Catalyst: " + (", ".join(known) + " within a day of today." if known else "none on the calendar, so unexplained (news, sector or a run)."))
        lines.append("Tracked plan: " + ("yes, a zone plan exists." if t in plans else "none."))
        lines.append("UNMEASURED: direction after a move this size is not predictable.")
        out.append({"kind": "MOVER", "severity": "WARN" if (held or calls or t in MARKET) else "INFO", "ticker": t,
                    "key": f"MOVER:{t}:{today}:{'UP' if pct > 0 else 'DOWN'}:{tier}",
                    "title": f"{'MARKET' if t in MARKET else 'REVIEW' if held or calls else 'WATCH'} {t}: {pct:+.1f}% today, {mult:.1f}x its normal daily move",
                    "body": "\n".join(lines)})
    return out


def _batch_bars(names: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """One Alpaca batch for the whole mover universe; {} on failure (per-name Schwab fallback runs instead)."""
    from src.tracking.bars_store import fetch_daily

    try:
        return fetch_daily(names, 30)
    except Exception as e:
        logger.warning("mover batch bars failed: %s", e)
        return {}


def log_movers(today: str, tickers: Iterable[str], bars_for=None) -> int:
    from src.tracking import zone_ledger
    from src.tracking.candle_service import _schwab_daily_candles

    names = list(tickers)
    if bars_for is None:
        batch = _batch_bars(names)

        def bars_for(t: str):
            return batch.get(t, []) if batch else _schwab_daily_candles(t, 30)
    plans = zone_ledger.load_plans(today)
    cats: Dict[str, List[Dict[str, Any]]] = {}
    if db_path().exists():
        with sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=5) as conn:
            for t, k, d in conn.execute("SELECT ticker, kind, date FROM catalyst"):
                cats.setdefault(t, []).append({"kind": k, "date": d})
    n = 0
    missing = 0
    # Fetch all bars & classify BEFORE opening the SQLite write connection (never hold DB lock during HTTP calls).
    pending_rows = []
    now_iso = datetime.now().isoformat(timespec="seconds")
    for t in names:
        try:
            bars = bars_for(t)
        except Exception as e:
            logger.warning("mover bars %s failed: %s", t, e)
            bars = []
        if not bars:
            missing += 1
            continue
        m = classify_move(bars)
        if not m:
            continue
        tracked = any(p["date"] < m["start"] for p in plans.get(t, []))
        known = sorted({c["kind"] for c in cats.get(t, []) if m["start"] <= c["date"] <= m["end"]})
        pending_rows.append((t, m["end"], m["dir"], m["move_pct"], m["gap_pct"], m["gap_driven"], int(tracked),
                             ",".join(known), now_iso))
    with sqlite3.connect(str(db_path()), timeout=30) as conn:
        _init(conn)
        for row in pending_rows:
            cur = conn.execute("INSERT OR IGNORE INTO mover VALUES (?,?,?,?,?,?,?,?,?)", row)
            n += cur.rowcount
    if missing:
        logger.warning("mover scan: no bars for %d of %d names, %d new movers", missing, len(names), n)
    return n


def run_daily(today: str) -> Dict[str, int]:
    from src.screener.universe import load_constituents

    book = held_book()
    names = universe(today, book)
    movers = sorted(set(names) | {t.replace("/", ".") for t in load_constituents()})
    out = {"names": len(names), "catalysts": refresh_calendar(today, names), "movers": log_movers(today, movers)}
    try:
        from src.tracking import earnings_drift_scan

        out["drift"] = len(earnings_drift_scan.run_daily(today, movers).get("written", []))
    except Exception as e:
        logger.warning("earnings drift scan failed: %s", e)
        out["drift"] = -1
    # Bellwether ripple: an 8-K gap in a leader -> queue unmoved Stage-2 suppliers/peers (lead-lag).
    try:
        from src.logic.ecosystem_discovery import bellwether_ripple

        rip = bellwether_ripple(today, max_queue=2)
        out["ripple"] = len(rip.get("queued") or [])
    except Exception as e:
        logger.debug("bellwether ripple skipped: %s", e)
        out["ripple"] = 0
    return out


def mover_summary() -> Dict[str, Any]:
    if not db_path().exists():
        return {"n": 0}
    with sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=5) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM mover")]
    n = len(rows)
    if not n:
        return {"n": 0, "note": "no 10%+ five-bar moves among tracked names yet"}
    pct = lambda k: round(100 * sum(1 for r in rows if k(r)) / n, 1)
    return {"n": n, "up": sum(r["dir"] == "UP" for r in rows), "gap_driven_pct": pct(lambda r: r["gap_driven"]),
            "tracked_before_pct": pct(lambda r: r["tracked_before"]), "catalyst_known_pct": pct(lambda r: r["catalyst"]),
            "note": "tracked names only; moves in names never tracked are not seen. UNMEASURED until n>=200."}


# ---------------------------------------------------------------- anticipatory catalyst queues
WEEKLY_LIQUID_20 = ("SPY", "QQQ", "IWM", "DIA", "SMH", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL",
                    "META", "TSLA", "AMD", "NFLX", "AVGO", "JPM", "XOM", "COST", "WMT", "UNH")
INDEX_LIQUID = ("SPY", "QQQ", "IWM", "DIA", "SMH")
_WATCH_CACHE: Dict[str, Any] = {}
_DAY0_CACHE: Dict[str, Any] = {}
_0DTE_CACHE: Dict[str, Any] = {}
PEER_SYMPATHY_MAP = {
    "NVDA": ("AVGO", "AMD", "MRVL", "ANET"),
    "WMT": ("COST", "TGT"),
    "JPM": ("BAC", "GS", "MS"),
    "META": ("TTD", "PINS"),
    "GOOGL": ("TTD", "PINS"),
    "AAPL": ("AVGO", "QCOM"),
}
PRE_EVENT_DAYS = (5, 4, 3, 2, 1)
UNDERPRICED_MULT = 0.85
OVERPRICED_MULT = 1.25


def _atm_straddle_pct(ticker: str) -> Optional[float]:
    """ATM straddle as % of spot on the nearest 7-45 DTE expiry (live 4-provider legs)."""
    try:
        from src.clients.options_client import get_option_expiries, get_option_legs

        exps = [e for e in (get_option_expiries(ticker, 7, 45) or [])]
        if not exps:
            return None
        legs = get_option_legs(ticker, sorted(exps)[0])
        if not legs or not legs.get("legs"):
            return None
        spot = float(legs.get("spot") or 0.0)
        if spot <= 0:
            return None
        ks = sorted({k for (_cp, k) in legs["legs"]})
        if not ks:
            return None
        atm = min(ks, key=lambda k: abs(k - spot))
        cm = float((legs["legs"].get(("C", atm)) or {}).get("mid") or 0.0)
        pm = float((legs["legs"].get(("P", atm)) or {}).get("mid") or 0.0)
        if cm <= 0 or pm <= 0:
            return None
        return round(100.0 * (cm + pm) / spot, 2)
    except Exception as e:
        logger.debug("[%s] ATM straddle read failed: %s", ticker, e)
        return None


def scan_catalyst_watchlist(today: str) -> Dict[str, Any]:
    """Pre-event implied-vs-historical vol, Day-0 reactions and peer sympathy for the liquid 20."""
    import time as _t

    hit = _WATCH_CACHE.get(today)
    if hit and _t.time() - hit[0] < 60.0:
        return hit[1]
    out: Dict[str, Any] = {"pre_event": [], "day0_reactions": [], "peer_sympathy": [], "as_of": today}
    try:
        from src.clients.earnings_client import get_earnings_date
    except Exception:
        get_earnings_date = None
    cats = {(c["ticker"], c["kind"]): c["date"] for c in load_catalysts(today)}
    t0 = date.fromisoformat(today)
    for t in WEEKLY_LIQUID_20:
        ed = cats.get((t, "EARNINGS"))
        if not ed:
            continue
        days = (date.fromisoformat(ed) - t0).days
        if days not in PRE_EVENT_DAYS:
            continue
        straddle = _atm_straddle_pct(t)
        med = _median_move(t)
        if straddle is None or not med:
            out["pre_event"].append({"ticker": t, "earnings": ed, "days": days, "straddle_pct": straddle,
                                     "median_move_pct": med, "read": "UNPRICED"})
            continue
        if straddle < UNDERPRICED_MULT * med:
            read = "UNDERPRICED_VOL"
        elif straddle > OVERPRICED_MULT * med:
            read = "OVERPRICED_VOL_WAIT_POST_PRINT"
        else:
            read = "FAIRLY_PRICED"
        out["pre_event"].append({"ticker": t, "earnings": ed, "days": days, "straddle_pct": straddle,
                                 "median_move_pct": med, "read": read})
    for ev in day0_reactions(today):
        out["day0_reactions"].append(ev)
        for peer in PEER_SYMPATHY_MAP.get(ev["ticker"], ()):
            out["peer_sympathy"].append({"ticker": peer, "from": ev["ticker"], "side": ev["side"],
                                         "note": f"{ev['ticker']} catalyst read-through (no IV crush)"})
    # Auto-queue top unresearched Day-0 or T<=3 catalyst tickers into alerts.research_queue (MID tier).
    try:
        from src.tracking.alert_db import _db_lock as _al_lock, _get_connection as _al_conn
        cand_syms = [x["ticker"] for x in out["day0_reactions"][:3]] + [x["ticker"] for x in out["pre_event"] if x.get("days", 9) <= 3][:2]
        if cand_syms:
            with _al_lock, _al_conn() as ac:
                for sym in dict.fromkeys(cand_syms):
                    if not ac.execute("SELECT 1 FROM research_queue WHERE UPPER(symbol)=? AND date=?", (sym, today)).fetchone():
                        ac.execute("INSERT INTO research_queue (symbol, date, setup, source, status, reason) VALUES (?, ?, 'CATALYST_1W', 'catalyst_ledger', 'QUEUED', 'Pre-market / T-3 catalyst dispatch')",
                                   (sym, today))
                ac.commit()
    except Exception as e:
        logger.debug("catalyst research_queue insert skipped: %s", e)
    _WATCH_CACHE[today] = (_t.time(), out)
    return out


def _median_move(ticker: str) -> Optional[float]:
    """16-quarter median |earnings reaction| from the latest dossier's quant block."""
    import glob
    import json as _json

    from src import config

    fps = sorted(glob.glob(str(config.BASE_DIR / "reports" / "*" / f"{ticker}_report.json")))
    for fp in reversed(fps):
        try:
            q = (_json.loads(open(fp, encoding="utf-8").read()) or {}).get("quant") or {}
            v = q.get("earnings_move_median")
            if v is not None:
                return float(v)
        except Exception:
            continue
    return None


def day0_reactions(today: str) -> List[Dict[str, Any]]:
    """Overnight / same-day >= 4% gap on the liquid 20 (both directions), from the last daily bars."""
    import time as _t

    hit = _DAY0_CACHE.get(today)
    if hit and _t.time() - hit[0] < 120.0:
        return hit[1]
    out: List[Dict[str, Any]] = []
    try:
        from src.tracking.bars_store import fetch_daily

        bars = fetch_daily(list(WEEKLY_LIQUID_20), 30)
    except Exception as e:
        logger.debug("day0 reaction bars failed: %s", e)
        return out
    for t, b in (bars or {}).items():
        try:
            if len(b) < 21 or str(b[-1]["date"])[:10] != today:
                continue
            o, c = float(b[-1]["open"]), float(b[-1]["close"])
            pc = float(b[-2]["close"])
            if pc <= 0:
                continue
            gap = o / pc - 1.0
            if abs(gap) < 0.04:
                continue
            vols = [float(x["volume"]) for x in b[-21:-1]]
            avg = sum(vols) / len(vols) if vols else 0.0
            vx = float(b[-1]["volume"]) / avg if avg > 0 else 0.0
            out.append({"ticker": str(t).upper(), "side": "LONG" if gap > 0 else "SHORT",
                        "gap_pct": round(100 * gap, 2), "vol_x": round(vx, 2), "close": round(c, 2)})
        except Exception:
            continue
    _DAY0_CACHE[today] = (_t.time(), out)
    return out


def _one_week_bias(ticker: str) -> Optional[str]:
    """Latest dossier 1W stance mapped to a trade side (FAVORABLE -> LONG, UNFAVORABLE -> SHORT)."""
    import glob
    import json as _json

    from src import config

    fps = sorted(glob.glob(str(config.BASE_DIR / "reports" / "*" / f"{ticker}_report.json")))
    if not fps:
        return None
    try:
        hz = (_json.loads(open(fps[-1], encoding="utf-8").read()) or {}).get("horizons") or {}
        st = (hz.get("1W") or {}).get("stance")
        return "LONG" if st == "FAVORABLE" else ("SHORT" if st == "UNFAVORABLE" else None)
    except Exception:
        return None


def evaluate_catalyst_0dte(now_et: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """0DTE confluence: catalyst/1W-research side must agree with the 5m OR + VWAP + RVOL side.

    Read-only over index_trade_engine helpers: this module never edits or re-derives the engine's
    levels. A setup without both halves is reported as context, never as a triggered trade.
    """
    from zoneinfo import ZoneInfo

    from src.logic import index_trade_engine as eng

    now_et = now_et or datetime.now(ZoneInfo("America/New_York"))
    import time as _t

    _ck = now_et.strftime("%Y-%m-%d %H:%M")
    hit = _0DTE_CACHE.get("v")
    if hit and hit[0] == _ck and _t.time() - hit[1] < 30.0:
        return hit[2]
    out: List[Dict[str, Any]] = []
    macro = {}
    try:
        from src.tracking.macro_calendar import fetch_events, macro_surprise

        macro = macro_surprise(now_et, fetch_events(now_et))
    except Exception as e:
        logger.debug("macro surprise unavailable: %s", e)
    macro_side = {"BULLISH_NDX": "LONG", "BEARISH_NDX": "SHORT"}.get(str(macro.get("bias") or ""))
    day0 = {d["ticker"]: d for d in day0_reactions(now_et.strftime("%Y-%m-%d"))}
    for sym in WEEKLY_LIQUID_20:
        if sym in INDEX_LIQUID:
            want = macro_side or _one_week_bias(sym)
        else:
            want = _one_week_bias(sym) or (day0.get(sym) or {}).get("side")
        if not want:
            continue
        try:
            spot = _spot(sym)
            if spot <= 0:
                continue
            st = eng._structure(sym, now_et, spot)
            gate = eng.timing_gate(now_et, st.get("trend_15m"), bool(st.get("vol_expanding")), st.get("range_pos_pct"))
            plan = eng._intraday_plan(sym, spot, st, gate, None, iv_rank=eng._ivr(sym),
                                      swing={"state": "FLAT"}, rth_open=True)
        except Exception as e:
            logger.debug("[%s] 0DTE structure unavailable: %s", sym, e)
            continue
        tape_side = str(plan.get("side") or plan.get("armed_side") or "").upper()
        state = str(plan.get("state") or "")
        agree = bool(tape_side and tape_side == want)
        status_0dte = "CONFLUENCE_TRIGGERED" if (agree and state == "TRIGGERED") else (
            "CONFLUENCE_ARMED" if agree else "CONFLICT")
        row_0dte = {
            "ticker": sym, "research_side": want, "tape_side": tape_side or None, "state": state,
            "agree": agree, "status": status_0dte,
            "entry": plan.get("entry") or plan.get("armed_entry"),
            "stop": plan.get("stop"), "target_1": plan.get("target_1"), "rr": plan.get("rr"),
            "trigger": plan.get("trigger"), "gex_bias": plan.get("gex_bias"),
            "why": plan.get("why"), "macro_bias": macro.get("bias"),
        }
        out.append(row_0dte)
        if status_0dte == "CONFLUENCE_TRIGGERED" and row_0dte.get("entry") and row_0dte.get("stop") and row_0dte.get("target_1"):
            try:
                from src.tracking.forward_log import record_forward_observation
                from src.tracking.watch_manager import _db_lock as _wlock, _get_connection as _wconn
                d_iso = now_et.strftime("%Y-%m-%d")
                record_forward_observation("CATALYST_0DTE", sym, {"date": d_iso, "side": want, "entry": row_0dte["entry"]})
                with _wlock, _wconn() as wc:
                    wc.execute(
                        "INSERT OR IGNORE INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure,"
                        " trade_label, entry_type, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,"
                        " last_price, status, is_primary, vehicle_tier, created_at) "
                        "VALUES (?, ?, ?, 'OPTIONS', 'CATALYST_0DTE', ?, 'MARKET', ?, ?, ?, ?, ?, ?, 'IN_TRADE', 0, '0dte_catalyst', ?)",
                        (sym, d_iso, want, f"0DTE CONFLUENCE {want}", row_0dte["entry"], row_0dte["entry"],
                         row_0dte["entry"], row_0dte["stop"], row_0dte["target_1"], spot, now_et.isoformat()),
                    )
                    wc.commit()
            except Exception as e:
                logger.debug("0dte audit log skipped: %s", e)
    _0DTE_CACHE["v"] = (_ck, _t.time(), out)
    return out


def _spot(sym: str) -> float:
    try:
        from src.clients.price_client import get_current_price

        px = get_current_price(sym, context="execution")
        return float(px) if px and float(px) > 0 else 0.0
    except Exception:
        return 0.0


_EXHAUSTION_CACHE: Dict[tuple, Any] = {}


def analyze_exhaustion_playbook(ticker: str = "QQQ", target_profit_usd: Optional[float] = None) -> Dict[str, Any]:
    """Deterministic crash/exhaustion desk read:
    1) 3-pillar selling exhaustion + OpEx gamma-flush & Put-Wall / air-pocket floors,
    2) 20-year historical analog odds on matching 2-day drops,
    3) Live option structure stress-test matrix (points needed for +$target_profit_usd with -1.5pt IV
       cool-off, plus P&L after a 2-week -5% dip and Day-25 recovery). Defaults target to 1R budget.
    """
    import statistics as _st
    import time as _t
    from zoneinfo import ZoneInfo
    from src.tracking import trade_rules as _tr

    sym = (ticker or "QQQ").strip().upper()
    default_1r = float(getattr(_tr, "DEFAULT_RISK_BUDGET_USD", 500.0) or 500.0)
    tgt_usd = max(50.0, float(target_profit_usd) if target_profit_usd and float(target_profit_usd) > 0 else default_1r)
    ck = (sym, round(tgt_usd, 0))
    hit = _EXHAUSTION_CACHE.get(ck)
    if hit and (_t.time() - hit[0]) < 60.0:
        return hit[1]

    now_et = datetime.now(ZoneInfo("America/New_York"))
    import yfinance as yf
    yf_sym = {"SPX": "^SPX", "NDX": "^NDX", "VIX": "^VIX", "RUT": "^RUT"}.get(sym.upper(), sym.replace(".", "-"))
    df = yf.Ticker(yf_sym).history(period="20y", interval="1d")
    if df is None or df.empty or len(df) < 60:
        return {"success": False, "ticker": sym, "error": "insufficient daily history"}

    cl = [float(x) for x in df["Close"].dropna()]
    lo_s = df["Low"].dropna()
    hi_s = df["High"].dropna()
    vo_s = df["Volume"].dropna()
    dts = [str(i)[:10] for i in df["Close"].dropna().index]

    live_px = _spot(sym)
    spot = live_px if live_px > 0 else cl[-1]
    if abs(spot - cl[-1]) / max(1.0, cl[-1]) > 0.003 and dts[-1] != now_et.strftime("%Y-%m-%d"):
        cl.append(spot)
        dts.append(now_et.strftime("%Y-%m-%d"))
    else:
        cl[-1] = spot

    # 1. Reuse index_trade_engine's RSI, timing_gate & _capitulation_state (single source of truth)
    from src.logic import index_trade_engine as _eng
    sma20 = sum(cl[-20:]) / 20.0
    sma200 = sum(cl[-200:]) / 200.0 if len(cl) >= 200 else sma20
    std20 = (sum((x - sma20) ** 2 for x in cl[-20:]) / 20.0) ** 0.5
    z20 = round((spot - sma20) / std20, 2) if std20 > 0 else 0.0
    ret2d = round((spot / cl[-3] - 1.0) * 100.0, 2) if len(cl) >= 3 else 0.0
    rsi2 = round(_eng._rsi(cl, 2) or 50.0, 1)
    rsi14 = round(_eng._rsi(cl, 14) or 50.0, 1)

    hod, lod, vwap, rvol, trend_15m, vol_exp = float(hi_s.iloc[-1]), float(lo_s.iloc[-1]), None, None, "FLAT", False
    try:
        st_i = _eng._structure(sym, now_et, spot)
        hod = float(st_i.get("hod") or hod)
        lod = float(st_i.get("lod") or min(lod, spot))
        vwap, rvol = st_i.get("vwap"), st_i.get("rvol")
        trend_15m = st_i.get("trend_15m") or "FLAT"
        vol_exp = bool(st_i.get("vol_expanding"))
    except Exception:
        pass
    if rvol is None and sym.upper() not in ("SPX", "NDX", "VIX", "RUT") and len(vo_s) >= 21:
        avg_v = float(vo_s.iloc[-21:-1].mean())
        rvol = round(float(vo_s.iloc[-1]) / avg_v, 2) if avg_v > 0 else 1.0
    range_pos_pct = round(max(0.0, min(100.0, (spot - lod) / max(0.01, hod - lod) * 100.0)), 1)

    put_wall, call_wall, gex_regime = None, None, None
    try:
        from src.data.gex import fetch_gex
        from src.data.etf_flow_engine import _resolve_gex_profile
        gex_regime, _, call_wall, put_wall, _ = _resolve_gex_profile(fetch_gex(sym), prefer_intraday=True)
    except Exception:
        pass

    gate_i = _eng.timing_gate(now_et, trend_15m, vol_exp, range_pos_pct)
    cap = _eng._capitulation_state(
        sym, {"rvol": rvol, "range_pos_pct": range_pos_pct, "trend_15m": trend_15m, "vwap": vwap, "lod": round(lod, 2)},
        {"rsi2": rsi2}, gate_i, {"put_wall": put_wall}, now=now_et,
    )
    verdict, action_note = cap["verdict"], f"{cap['why']} Next: {cap['next_trigger']}."
    is_opex_day = bool(gate_i.get("is_monthly_opex"))

    lo_tail = [(str(idx)[:10], round(float(v), 2)) for idx, v in lo_s.tail(252).items()]
    pivots = sorted({lo_tail[i][1] for i in range(2, len(lo_tail) - 2)
                     if lo_tail[i][1] < spot * 0.995
                     and lo_tail[i][1] <= min(x[1] for x in lo_tail[i - 2:i] + lo_tail[i + 1:i + 3])}, reverse=True)[:4]

    # 2. 20-year historical analog odds on matching 2-day drops
    thresh = min(-3.5, max(-9.0, ret2d + 0.5)) if ret2d <= -3.5 else -5.0
    events = []
    last_idx = -10
    for i in range(200, len(cl) - 2):
        r2 = (cl[i] / cl[i - 2] - 1.0) * 100.0
        if r2 <= thresh and (i - last_idx) >= 5:
            last_idx = i
            ev = {f"f{h}": (cl[i + h] / cl[i] - 1.0) * 100.0 for h in (1, 5, 21, 252) if (i + h) < len(cl)}
            if (i + 5) < len(cl):
                ev["mae21"] = (min(cl[i:min(len(cl), i + 22)]) / cl[i] - 1.0) * 100.0
            events.append(ev)
    analogs: Dict[str, Any] = {"threshold_2d_pct": round(thresh, 1), "n_events": len(events), "horizons": {}}
    for h in (1, 5, 21, 252):
        vs = [e[f"f{h}"] for e in events if f"f{h}" in e]
        if vs:
            analogs["horizons"][f"{h}d"] = {
                "n": len(vs), "win_pct": round(100.0 * sum(1 for x in vs if x > 0) / len(vs), 1),
                "median_pct": round(_st.median(vs), 2), "mean_pct": round(_st.mean(vs), 2),
            }
    maes = [e["mae21"] for e in events if "mae21" in e]
    if maes:
        analogs["median_21d_further_dip_pct"] = round(_st.median(maes), 2)

    # 3. Live option structure stress-test matrix for +$target_profit_usd
    structures: List[Dict[str, Any]] = []
    try:
        from src.clients.options_client import get_option_expiries, get_option_legs
        from src.logic.options_menu import _bs_call, _implied_vol

        all_exps = get_option_expiries(sym, 7, 400) or []
        chosen_exps = []
        for td in (28, 100, 300):
            if all_exps:
                e_pick = min(all_exps, key=lambda e: abs((date.fromisoformat(e) - now_et.date()).days - td))
                if e_pick not in chosen_exps:
                    chosen_exps.append(e_pick)
        for exp in chosen_exps:
            lg = get_option_legs(sym, exp)
            if not lg or not lg.get("legs"):
                continue
            dte = max(1, int(lg.get("dte") or (date.fromisoformat(exp) - now_et.date()).days))
            cs = sorted(k for (cp, k) in lg["legs"] if cp == "C")
            if not cs:
                continue
            cand_ks = [spot * 0.975, spot] + ([spot * 1.12] if dte >= 220 else [])
            seen_k = set()
            for tk_raw in cand_ks:
                k = min(cs, key=lambda x: abs(x - tk_raw))
                if k in seen_k:
                    continue
                seen_k.add(k)
                row = lg["legs"].get(("C", k)) or {}
                mid = float(row.get("mid") or 0)
                if mid <= 0:
                    continue
                iv0 = _implied_vol(spot, k, mid, dte / 365.0) or 0.24
                pnl_2pct = round((_bs_call(spot * 1.02, k, max(0.10, iv0 - 0.015), max(1, dte - 2) / 365.0) - mid) * 100, 0)
                pnl_rec = round((_bs_call(spot * 1.022, k, max(0.10, iv0 - 0.015), max(1, dte - 25) / 365.0) - mid) * 100, 0) if dte > 26 else round((max(0.0, spot * 1.022 - k) - mid) * 100, 0)
                theta_d = round((mid - _bs_call(spot, k, iv0, max(1, dte - 1) / 365.0)) * 100, 1)
                pts_need = None
                step_p = max(0.5, round(spot * 0.002, 2))
                for mult in range(1, 80):
                    dp = round(mult * step_p, 2)
                    if (_bs_call(spot + dp, k, max(0.10, iv0 - 0.015), max(1, dte - 2) / 365.0) - mid) * 100 >= tgt_usd:
                        pts_need = dp
                        break
                tag = ("SWEET_SPOT_TIME_AND_DELTA" if (60 <= dte <= 160 and k <= spot * 1.01)
                       else ("THETA_DECAY_RISK_IF_DIPS" if dte <= 35
                             else ("OTM_VEGA_DRAG" if k > spot * 1.06 else "DEEP_LEAPS")))
                structures.append({
                    "label": f"{exp} ({dte}d) ${k:g}C", "expiry": exp, "dte": dte, "strike": k,
                    "cost_usd": round(mid * 100, 0), "delta": row.get("delta"),
                    "theta_per_day_usd": -abs(theta_d),
                    "pts_for_target": pts_need,
                    "pct_move_for_target": round(pts_need / spot * 100, 2) if pts_need else None,
                    "pnl_on_2pct_bounce_usd": pnl_2pct,
                    "pnl_after_dip_and_day25_recover_usd": pnl_rec,
                    "tag": tag,
                })
    except Exception as e:
        logger.debug("[%s] exhaustion option matrix skipped: %s", sym, e)

    res = {
        "success": True,
        "ticker": sym,
        "as_of_et": now_et.strftime("%Y-%m-%d %H:%M ET"),
        "spot": round(spot, 2),
        "target_profit_usd": tgt_usd,
        "exhaustion": {
            "verdict": verdict,
            "action_note": action_note,
            "ret_2d_pct": ret2d,
            "rsi2": rsi2, "rsi14": rsi14, "z_sma20": z20,
            "pct_vs_sma20": round((spot / sma20 - 1.0) * 100.0, 2),
            "pct_vs_sma200": round((spot / sma200 - 1.0) * 100.0, 2),
            "rvol": rvol, "hod": round(hod, 2), "lod": round(lod, 2),
            "vwap": round(float(vwap), 2) if vwap else None,
            "close_in_range_pct": range_pos_pct,
            "is_monthly_opex": is_opex_day,
            "gex_regime": gex_regime, "put_wall": put_wall, "call_wall": call_wall,
            "air_pocket_supports_below": pivots,
        },
        "analogs_20y": analogs,
        "structures": structures,
    }
    _EXHAUSTION_CACHE[ck] = (_t.time(), res)
    return res
