"""
src/ui/services/premarket_service.py

Compact Pre-Market Game Plan payload for `/today` (`/api/desk/premarket`).
Reuses existing caches and clients only (zero duplicate fetchers):
  - Index walls / gamma flip / PDH / PDL / PDC / 1d expected move: `data/cache/etf_flow_matrix.json`
  - Index 20 EMA / 50 SMA / 200 SMA: `src.tracking.bars_store.fetch_daily`
  - Live / pre-market quotes & gaps: `src.clients.quote_router.get_watchlist_quotes_batch`
  - Active watch targets & next earnings dates: `data/research_watch.db` (`watch_targets.raw_json`)
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

_INDEX_SYMBOLS = ("SPY", "QQQ", "IWM", "SMH", "SPX")
_MATRIX_PATH = config.BASE_DIR / "data" / "cache" / "etf_flow_matrix.json"
_MEMO_PATH = config.BASE_DIR / "data" / "cache" / "premarket_memo.json"
_WATCH_DB = config.BASE_DIR / "data" / "research_watch.db"
_ET = ZoneInfo("America/New_York")

_PAYLOAD_TTL_S = 120.0
_MA_TTL_S = 3600.0
_MEMO_TTL_S = 900.0
_CACHE_LOCK = threading.Lock()
_PAYLOAD_CACHE: tuple[float, Dict[str, Any]] | None = None
_MA_CACHE: tuple[float, Dict[str, Dict[str, Optional[float]]]] | None = None
_CROSS_ASSETS = (
    ("/ES", "ES=F", "pct"),
    ("/NQ", "NQ=F", "pct"),
    ("/RTY", "RTY=F", "pct"),
    ("Oil", "CL=F", "pct"),
    ("Gold", "GC=F", "pct"),
    ("10Y", "^TNX", "bps"),
    ("DXY", "DX-Y.NYB", "pct"),
    ("VIX", "^VIX", "pct"),
)
_CROSS_TTL_S = 120.0
_CROSS_CACHE: tuple[float, List[Dict[str, Any]]] | None = None


def _ema(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
    return round(ema, 2)


def _sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    return round(sum(values[-period:]) / period, 2)


def _get_index_mas() -> Dict[str, Dict[str, Optional[float]]]:
    global _MA_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _MA_CACHE and (now - _MA_CACHE[0]) < _MA_TTL_S:
            return _MA_CACHE[1]
    out: Dict[str, Dict[str, Optional[float]]] = {}
    try:
        from src.tracking.bars_store import fetch_daily

        daily = fetch_daily(_INDEX_SYMBOLS, days=340)
        for sym in _INDEX_SYMBOLS:
            bars = daily.get(sym) or []
            valid = [b for b in bars if b.get("close") is not None and float(b["close"]) > 0]
            closes = [float(b["close"]) for b in valid]
            out[sym] = {
                "ema20": _ema(closes, 20),
                "sma50": _sma(closes, 50),
                "sma200": _sma(closes, 200),
                "last_bar_date": str(valid[-1].get("date") or "")[:10] if valid else "",
                "last_bar_close": round(float(valid[-1]["close"]), 2) if valid else None,
                "prev_bar_close": round(float(valid[-2]["close"]), 2) if len(valid) >= 2 else None,
            }
    except Exception as e:
        logger.debug(f"[premarket] index MA fetch failed: {e}")
    if out:
        with _CACHE_LOCK:
            _MA_CACHE = (now, out)
    return out


def _load_etf_matrix() -> Dict[str, Any]:
    if not _MATRIX_PATH.exists():
        return {}
    try:
        data = json.loads(_MATRIX_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.debug(f"[premarket] matrix read failed: {e}")
        return {}


def _load_active_rows() -> List[Dict[str, Any]]:
    if not _WATCH_DB.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{_WATCH_DB}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT ticker, date, side, verdict, status, entry_zone_low, entry_zone_high,
                   tactical_stop, target_1, target_2, last_price, raw_json
            FROM watch_targets
            WHERE is_active = 1 AND status IN ('IN_TRADE', 'IN_ZONE', 'STALKING')
            ORDER BY CASE status WHEN 'IN_TRADE' THEN 0 WHEN 'IN_ZONE' THEN 1 ELSE 2 END, ticker
            """
        ).fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.debug(f"[premarket] watch_targets read failed: {e}")
        return []


def _f(v: Any) -> Optional[float]:
    try:
        fv = float(v)
        return fv if fv == fv and fv > 0 else None
    except (TypeError, ValueError):
        return None


def _quote_reliable(q: Any) -> bool:
    """Reject empty or wide/zero-sided off-hours prints (e.g. bid=0/ask=0 Sunday Tastytrade ticks)."""
    if q is None:
        return False
    px = _f(getattr(q, "last_price", None))
    if not px:
        return False
    if bool(getattr(q, "is_extended_hours", False)):
        bid = _f(getattr(q, "bid", None))
        ask = _f(getattr(q, "ask", None))
        if not (bid and ask and ask >= bid):
            return False
        mid = (bid + ask) / 2.0
        if mid > 0 and ((ask - bid) / mid) > 0.02:
            return False
    return True


def _session_mode(now_et: datetime) -> str:
    if now_et.weekday() >= 5:
        return "CLOSED"
    mins = now_et.hour * 60 + now_et.minute
    if 240 <= mins < 570:  # 04:00-09:29 ET
        return "PREMARKET"
    if 570 <= mins < 960:  # 09:30-15:59 ET
        return "RTH"
    return "CLOSED"


def _gap_flag(
    row: Dict[str, Any],
    price: float,
    prev_close: Optional[float],
    *,
    held_symbols: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    side = str(row.get("side") or "LONG").upper()
    el = _f(row.get("entry_zone_low"))
    eh = _f(row.get("entry_zone_high")) or el
    stop = _f(row.get("tactical_stop"))
    t1 = _f(row.get("target_1"))
    status = str(row.get("status") or "").upper()
    gap_pct = round(((price - prev_close) / prev_close) * 100.0, 2) if (prev_close and prev_close > 0) else None
    gap_to_zone_pct: Optional[float] = None
    if el and eh:
        if price > eh:
            gap_to_zone_pct = round(((price - eh) / eh) * 100.0, 2)
        elif price < el:
            gap_to_zone_pct = round(((price - el) / el) * 100.0, 2)
        else:
            gap_to_zone_pct = 0.0

    flag: Optional[str] = None
    severity = 9
    if stop and ((side == "LONG" and price <= stop) or (side == "SHORT" and price >= stop)):
        flag, severity = "GAP_THROUGH_STOP", 0
    elif t1 and status == "IN_TRADE" and ((side == "LONG" and price >= t1) or (side == "SHORT" and price <= t1)):
        flag, severity = "GAP_THROUGH_T1", 1
    elif status == "STALKING" and el and eh and el <= price <= eh:
        flag, severity = "GAPPING_INTO_ZONE", 2
    elif status == "STALKING" and el and eh and (
        (side == "LONG" and price < el and (not stop or price > stop))
        or (side == "SHORT" and price > eh and (not stop or price < stop))
    ):
        flag, severity = "GAP_PAST_ZONE", 2
    elif gap_pct is not None and abs(gap_pct) >= 2.0:
        flag, severity = "BIG_GAP", 3

    if not flag:
        return None
    sym_u = str(row["ticker"]).upper()
    return {
        "ticker": row["ticker"],
        "side": side,
        "status": status,
        "held": bool(held_symbols and sym_u in held_symbols),
        "flag": flag,
        "severity": severity,
        "price": round(price, 2),
        "prev_close": round(prev_close, 2) if prev_close else None,
        "gap_pct": gap_pct,
        "gap_to_zone_pct": gap_to_zone_pct,
        "zone": [round(el, 2), round(eh, 2)] if (el and eh) else None,
        "stop": round(stop, 2) if stop else None,
        "target_1": round(t1, 2) if t1 else None,
    }


_MEMO_GENERATING = False


def _prev_close_from_bars(last_px: float, closes: List[float]) -> Optional[float]:
    if not closes:
        return None
    if len(closes) >= 2 and last_px > 0 and abs(closes[-1] - last_px) / last_px < 0.002:
        return closes[-2]
    return closes[-1]


def _fetch_one_cross_asset(label: str, sym: str, unit: str) -> Optional[Dict[str, Any]]:
    import urllib.parse
    import urllib.request

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1d&range=5d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            res = ((json.loads(r.read().decode("utf-8", "replace")).get("chart") or {}).get("result") or [{}])[0]
        meta = res.get("meta") or {}
        last_px = _f(meta.get("regularMarketPrice"))
        raw_cs = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        closes = [float(c) for c in raw_cs if c is not None and float(c) > 0]
        if not last_px:
            return None
        prev = _prev_close_from_bars(last_px, closes)
        chg_pct = round(((last_px - prev) / prev) * 100.0, 2) if (prev and prev > 0) else None
        chg_bps = round((last_px - prev) * 100.0, 1) if (unit == "bps" and prev is not None) else None
        return {
            "label": label,
            "symbol": sym,
            "unit": unit,
            "price": round(last_px, 3 if unit == "bps" else 2),
            "prev_close": round(prev, 3 if unit == "bps" else 2) if prev else None,
            "change_pct": chg_pct,
            "change_bps": chg_bps,
        }
    except Exception:
        return None


def _get_cross_assets() -> List[Dict[str, Any]]:
    global _CROSS_CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _CROSS_CACHE and (now - _CROSS_CACHE[0]) < _CROSS_TTL_S:
            return _CROSS_CACHE[1]
    import concurrent.futures

    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_fetch_one_cross_asset, lbl, sym, unit) for lbl, sym, unit in _CROSS_ASSETS]
        for fut in futs:
            try:
                item = fut.result()
                if item:
                    out.append(item)
            except Exception:
                pass
    if out:
        with _CACHE_LOCK:
            _CROSS_CACHE = (now, out)
    return out


def _load_cached_memo() -> Dict[str, Any]:
    if not _MEMO_PATH.exists():
        return {}
    try:
        data = json.loads(_MEMO_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_memo(memo: Dict[str, Any]) -> None:
    try:
        _MEMO_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MEMO_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(memo, indent=2), encoding="utf-8")
        tmp.replace(_MEMO_PATH)
    except Exception as e:
        logger.debug(f"[premarket] memo write failed: {e}")


def _collect_morning_news(gap_tickers: List[str], today_iso: str) -> str:
    """Gather free overnight macro headlines + free Alpaca/Finnhub/DDG headlines for big gappers."""
    parts: List[str] = []
    try:
        from src.clients.news_client import get_macro_news

        macro_txt = str(get_macro_news(today_iso) or "").strip()
        if macro_txt:
            parts.append("MACRO & MARKET HEADLINES:\n" + macro_txt[:2200])
    except Exception as e:
        logger.debug(f"[premarket] macro news fetch failed: {e}")
    if gap_tickers:
        try:
            from src.plugins.grounded_search_plugin import collect_sources

            for sym in gap_tickers[:3]:
                srcs = collect_sources(sym, f"{sym} overnight premarket stock news catalyst", max_web=2, max_fetch=0, days=2)
                if srcs:
                    lines = [
                        f"- [{s.get('date') or ''}] {s.get('title') or ''} ({s.get('source') or ''})"
                        for s in srcs[:4]
                    ]
                    parts.append(f"NEWS FOR {sym}:\n" + "\n".join(lines))
        except Exception as e:
            logger.debug(f"[premarket] gapper news fetch failed: {e}")
    return "\n\n".join(parts)


def _load_tickets_and_held(
    watch_rows: Optional[List[Dict[str, Any]]] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], set[str], List[Dict[str, Any]]]:
    tickets: List[Dict[str, Any]] = []
    try:
        from src.logic.order_ticket import open_tickets

        for tk in (open_tickets(days=10) or [])[:6]:
            if not isinstance(tk, dict) or not tk.get("ticker"):
                continue
            lay = tk.get("layers") if isinstance(tk.get("layers"), dict) else {}
            rungs = [
                f"${float(t['price']):.2f} ({int(t['shares'])}sh)"
                for t in (lay.get("tranches") or [])
                if t.get("price") and t.get("shares")
            ]
            tickets.append({
                "ticker": str(tk["ticker"]).upper(),
                "side": str(tk.get("side") or "BUY").upper(),
                "order_type": str(tk.get("order_type") or "LIMIT").upper(),
                "qty": tk.get("qty"),
                "limit_price": _f(tk.get("limit_price")),
                "max_chase_price": _f(tk.get("max_chase_price")),
                "stop": _f(tk.get("stop")),
                "target_1": _f(tk.get("target_1")),
                "rr_at_limit": tk.get("rr_at_limit"),
                "risk_usd": tk.get("risk_usd"),
                "rungs": rungs,
                "verdict": tk.get("verdict") or "",
                "open_action": "REST_LIMIT",
                "live_price": None,
                "premarket_vol": None,
            })
    except Exception as e:
        logger.debug(f"[premarket] tickets read failed: {e}")

    stops_by_sym: Dict[str, float] = {}
    for r in watch_rows or []:
        st = _f(r.get("tactical_stop"))
        sym_r = str(r.get("ticker") or "").upper()
        if sym_r and st:
            stops_by_sym[sym_r] = st

    held_top: List[Dict[str, Any]] = []
    held_syms: set[str] = set()
    short_call_risks: List[Dict[str, Any]] = []
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions

        positions = get_portfolio_positions() or []
        total_mv = sum(max(0.0, float(p.get("market_value") or 0.0)) for p in positions if isinstance(p, dict))
        agg: Dict[str, Dict[str, Any]] = {}
        for p in positions:
            if not isinstance(p, dict):
                continue
            sym = str(p.get("symbol") or "").upper().strip()
            atype = str(p.get("asset_type") or "").upper()
            qty = float(p.get("quantity") or 0.0)
            mv = float(p.get("market_value") or 0.0)
            avg_p = _f(p.get("average_price") or p.get("avg_cost")) or 0.0
            cur_p = _f(p.get("current_price"))
            if not sym or qty == 0:
                continue
            if atype == "OPTION" and qty < 0 and str(p.get("put_call") or p.get("option_type") or "").upper().startswith("C"):
                strike = _f(p.get("strike") or p.get("strike_price"))
                und = str(p.get("underlying") or p.get("underlying_symbol") or "").upper()
                und_px = _f(p.get("underlying_price"))
                if strike and und and und_px:
                    dist_pct = round(((strike - und_px) / und_px) * 100.0, 2)
                    if dist_pct <= 3.0:
                        short_call_risks.append({
                            "ticker": und,
                            "strike": strike,
                            "expiry": str(p.get("expiration") or p.get("expiration_date") or "")[:10],
                            "qty": qty,
                            "dist_to_strike_pct": dist_pct,
                        })
                continue
            if atype not in ("EQUITY", "ETF", ""):
                continue
            held_syms.add(sym)
            rec = agg.setdefault(sym, {"ticker": sym, "qty": 0.0, "market_value": 0.0, "cost_basis": 0.0, "cur_price": None, "lots": 0})
            rec["qty"] += qty
            rec["market_value"] += mv
            rec["cost_basis"] += qty * avg_p
            rec["lots"] += 1
            if cur_p:
                rec["cur_price"] = cur_p

        eq_rows = []
        for sym, rec in agg.items():
            avg_cost = round(rec["cost_basis"] / rec["qty"], 2) if rec["qty"] > 0 and rec["cost_basis"] > 0 else None
            pl_usd = round(rec["market_value"] - rec["cost_basis"], 2) if rec["cost_basis"] > 0 else None
            pl_pct = round(((rec["market_value"] - rec["cost_basis"]) / rec["cost_basis"]) * 100.0, 1) if rec["cost_basis"] > 0 else None
            stop_px = stops_by_sym.get(sym)
            stop_buf = round(((rec["cur_price"] - stop_px) / rec["cur_price"]) * 100.0, 1) if (rec["cur_price"] and stop_px) else None
            eq_rows.append({
                "ticker": sym,
                "qty": round(rec["qty"], 2),
                "lots": rec["lots"],
                "market_value": round(rec["market_value"], 2),
                "weight_pct": round((rec["market_value"] / total_mv) * 100.0, 1) if total_mv > 0 else None,
                "avg_cost": avg_cost,
                "price": round(rec["cur_price"], 2) if rec["cur_price"] else None,
                "pl_usd": pl_usd,
                "pl_pct": pl_pct,
                "stop": round(stop_px, 2) if stop_px else None,
                "stop_buf_pct": stop_buf,
            })
        eq_rows.sort(key=lambda x: -abs(x["market_value"]))
        held_top = eq_rows[:6]
    except Exception as e:
        logger.debug(f"[premarket] portfolio positions read failed: {e}")
    return tickets, held_top, held_syms, short_call_risks


def _load_upcoming_macro(now_et: datetime) -> List[str]:
    try:
        from src.tracking import macro_calendar as mc

        groups = mc.release_groups(now_et, mc.fetch_events(now_et), [], horizon_h=72, include_today=True) or []
        lines: List[str] = []
        for g in groups[:3]:
            titles = ", ".join(
                f"{'[HIGH] ' if r.get('impact') == 'High' else ''}{r.get('title')}"
                for r in (g.get("releases") or [])[:4]
            )
            if titles:
                lines.append(f"{g.get('when')}: {titles}")
        return lines
    except Exception:
        return []


def _deterministic_brief(
    indexes: List[Dict[str, Any]],
    gap_watch: List[Dict[str, Any]],
    earnings_soon: List[Dict[str, Any]],
    ready_limits: List[Dict[str, Any]],
    trim_holds: List[str],
    master_regime: Optional[str],
    tickets: Optional[List[Dict[str, Any]]] = None,
    held_top: Optional[List[Dict[str, Any]]] = None,
    macro_lines: Optional[List[str]] = None,
) -> str:
    """Instant plain-English morning sentences when local Qwen4 is busy or offline."""
    idx_bits = []
    expect_bits = []
    for x in indexes:
        g = f"{x['gap_pct']:+.2f}%" if x.get("gap_pct") is not None else "no active ext quote"
        idx_bits.append(f"{x['symbol']} is at ${x['spot']:.2f} ({g})" if x.get("spot") else x["symbol"])
        if x.get("symbol") in ("SPY", "QQQ") and x.get("em_low") and x.get("em_high"):
            g_desc = "dealer pinning / mean-reverting range" if x.get("regime") == "LONG_GAMMA" else "amplified swings" if x.get("regime") == "SHORT_GAMMA" else "mixed flow"
            expect_bits.append(
                f"{x['symbol']} is pricing a ${x['em_low']:.2f}–${x['em_high']:.2f} range "
                f"(walls ${x.get('put_wall') or 0:.0f}/${x.get('call_wall') or 0:.0f}, {g_desc})"
            )
    s = [f"**What Happened Overnight:** " + "; ".join(idx_bits) + "."]
    if gap_watch:
        gw = "; ".join(
            f"{'HELD ' if g.get('held') else ''}{g['ticker']} is {g['flag'].replace('_', ' ').lower()} at ${g['price']:.2f}"
            + (f" ({g['gap_pct']:+.2f}%)" if g.get("gap_pct") is not None else "")
            + (f", {g['gap_to_zone_pct']:+.1f}% vs zone" if g.get("gap_to_zone_pct") is not None else "")
            for g in gap_watch[:5]
        )
        s[-1] += f" Notable mover: {gw}."
    reg_txt = f"The market regime is `{master_regime}` — " if master_regime else ""
    macro_txt = f" Upcoming macro: {'; '.join(macro_lines)}." if macro_lines else ""
    if expect_bits:
        s.append(f"**What to Expect Today:** {reg_txt}" + "; ".join(expect_bits) + "." + macro_txt)
    act = []
    if held_top:
        ht = ", ".join(f"{h['ticker']} ({h['weight_pct']}%)" for h in held_top[:3] if h.get("weight_pct"))
        if ht:
            act.append(f"Core concentration to monitor first: {ht}")
    if tickets:
        t_parts = []
        for t in tickets[:3]:
            if not (t.get("stop") and t.get("target_1") and (t.get("rungs") or t.get("limit_price"))):
                continue
            entry_txt = ", ".join(t["rungs"][:3]) if t.get("rungs") else f"${t['limit_price']:.2f}"
            t_parts.append(f"{t['ticker']} {t['side']} {t['qty']} sh layered at {entry_txt} (stop ${t['stop']:.2f}, T1 ${t['target_1']:.2f})")
        if t_parts:
            act.append("Armed order tickets ready to stage: " + "; ".join(t_parts))
    if trim_holds:
        act.append(f"Review TRIM flags on held names: {', '.join(trim_holds[:6])}")
    if ready_limits and not tickets:
        rl = ", ".join(
            f"{r['ticker']} ${r['zone_low']:.2f}" + (f"–${r['zone_high']:.2f}" if r['zone_high'] and r['zone_high'] != r['zone_low'] else "")
            for r in ready_limits[:4]
        )
        act.append(f"Leave resting pullback limits armed on {rl} and do not chase above zone")
    if earnings_soon:
        act.append("Earnings risk in the next 7 days: " + ", ".join(f"{e['ticker']} ({e['date']})" for e in earnings_soon[:4]))
    if act:
        s.append("**9:30 AM ET Game Plan:** " + ". ".join(act) + ".")
    return "\n".join(s)


def _generate_memo_worker(ctx: Dict[str, Any], force_llm: bool = False) -> None:
    global _MEMO_GENERATING
    try:
        today_iso = ctx["today_iso"]
        gap_tickers = [g["ticker"] for g in ctx["gap_watch"] if g["flag"] in ("GAP_THROUGH_STOP", "BIG_GAP", "GAP_PAST_ZONE")]
        news_block = _collect_morning_news(gap_tickers, today_iso)
        sys_p = (
            "You are a concise trading desk assistant writing a morning pre-market briefing in clear, natural English sentences for one swing trader. "
            "Use ONLY the verified numbers and headlines provided — NEVER invent prices, percentages, catalysts, dates, or forecasts. "
            "Write exact weekday/date matches (do NOT call a weekend date Friday). List ALL tickers in trim_flags verbatim. "
            "Write exactly these 3 short sections:\n"
            "**What Happened Overnight:** (2-3 plain sentences: index moves, notable gappers with whether HELD, and real headline catalysts if present — say 'no verified catalyst headline found' when missing)\n"
            "**What to Expect Today:** (2-3 plain sentences: gamma regime meaning — LONG_GAMMA = pinned/mean-reverting range, SHORT_GAMMA = faster swings — SPY/QQQ expected ranges, key walls/flip, and upcoming macro)\n"
            "**9:30 AM ET Game Plan:** (2-4 plain sentences: held book concentration & TRIM flags, exact armed layered order tickets ready to stage, gap alerts, and any earnings in 7 days)\n"
            "Keep the whole brief under 220 words."
        )
        user_p = json.dumps({
            "as_of_et": ctx["generated_at"],
            "today_weekday": ctx.get("today_weekday"),
            "last_equity_close_date": ctx.get("last_equity_close_date"),
            "session_mode": ctx["session_mode"],
            "master_regime": ctx["master_regime"],
            "cross_assets": ctx.get("cross_assets") or [],
            "indexes": ctx["indexes"],
            "gap_watch": ctx["gap_watch"],
            "held_top": ctx.get("held_top") or [],
            "short_call_risks": ctx.get("short_call_risks") or [],
            "tickets": ctx.get("tickets") or [],
            "macro_next_72h": ctx.get("macro_lines") or [],
            "ready_limits": ctx["ready_limits"],
            "trim_flags": ctx["trim_flags"],
            "earnings_soon": ctx["earnings_soon"],
        }, indent=1) + ("\n\n" + news_block if news_block else "\n\n(No overnight headlines returned.)")

        text = ""
        source = "deterministic"
        try:
            from src.clients.llm_client import LocalLLMUnreachableError, query_local_llm

            ans = query_local_llm(
                system_prompt=sys_p,
                user_prompt=user_p,
                json_mode=False,
                use_openrouter=False,
                use_tools=False,
                disable_thinking=True,
                max_tokens=600,
            )
            if ans and len(ans.strip()) >= 40:
                text = ans.strip()
                source = "local_llm"
        except LocalLLMUnreachableError:
            pass
        except Exception as e:
            logger.warning(f"[premarket] local LLM memo failed: {type(e).__name__}: {e}")

        if not text:
            text = _deterministic_brief(
                ctx["indexes"], ctx["gap_watch"], ctx["earnings_soon"],
                ctx["ready_limits"], ctx["trim_flags"], ctx["master_regime"],
                tickets=ctx.get("tickets"), held_top=ctx.get("held_top"), macro_lines=ctx.get("macro_lines"),
            )
        _save_memo({
            "text": text,
            "source": source,
            "generated_at": ctx["generated_at"],
            "ts": time.time(),
            "has_news": bool(news_block),
        })
    finally:
        with _CACHE_LOCK:
            _MEMO_GENERATING = False


def _trigger_memo_async(ctx: Dict[str, Any], force_brief: bool = False) -> tuple[Dict[str, Any], bool]:
    global _MEMO_GENERATING
    memo = _load_cached_memo()
    age = time.time() - float(memo.get("ts") or 0.0) if memo else 1e9
    stale = (not memo) or age >= _MEMO_TTL_S or force_brief or (memo.get("source") != "local_llm" and age >= 120.0)
    started = False
    if stale:
        with _CACHE_LOCK:
            if not _MEMO_GENERATING:
                _MEMO_GENERATING = True
                started = True
        if started:
            t = threading.Thread(target=_generate_memo_worker, args=(ctx, force_brief), daemon=True)
            t.start()
    if not memo:
        memo = {
            "text": _deterministic_brief(
                ctx["indexes"], ctx["gap_watch"], ctx["earnings_soon"],
                ctx["ready_limits"], ctx["trim_flags"], ctx["master_regime"],
                tickets=ctx.get("tickets"), held_top=ctx.get("held_top"), macro_lines=ctx.get("macro_lines"),
            ),
            "source": "deterministic",
            "generated_at": ctx["generated_at"],
            "ts": time.time(),
            "has_news": False,
        }
    return memo, (started or _MEMO_GENERATING)


def _extract_earnings_soon(rows: List[Dict[str, Any]], today_date) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in rows:
        raw_txt = r.get("raw_json")
        if not raw_txt:
            continue
        try:
            rj = json.loads(raw_txt) if isinstance(raw_txt, str) else raw_txt
        except Exception:
            continue
        ed_raw = str((rj or {}).get("next_earnings_date") or "").strip()[:10]
        if len(ed_raw) != 10:
            continue
        try:
            ed = datetime.strptime(ed_raw, "%Y-%m-%d").date()
        except ValueError:
            continue
        days_away = (ed - today_date).days
        if -1 <= days_away <= 7:
            out.append({
                "ticker": r["ticker"],
                "status": r["status"],
                "side": str(r.get("side") or "LONG").upper(),
                "date": ed_raw,
                "days_away": days_away,
            })
    out.sort(key=lambda x: (x["days_away"], x["ticker"]))
    return out


def build_premarket_game_plan(force: bool = False, refresh_brief: bool = False) -> Dict[str, Any]:
    global _PAYLOAD_CACHE
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        if not force and not refresh_brief and _PAYLOAD_CACHE and (now_mono - _PAYLOAD_CACHE[0]) < _PAYLOAD_TTL_S:
            cached = dict(_PAYLOAD_CACHE[1])
            memo = _load_cached_memo()
            if memo:
                cached["brief"] = memo
                cached["brief_generating"] = _MEMO_GENERATING
            return cached

    now_et = datetime.now(_ET)
    today_iso = now_et.strftime("%Y-%m-%d")
    mode = _session_mode(now_et)
    matrix = _load_etf_matrix()
    etfs = matrix.get("etfs") if isinstance(matrix.get("etfs"), dict) else {}
    index_gex = matrix.get("index_gex") if isinstance(matrix.get("index_gex"), dict) else {}
    rows = _load_active_rows()
    mas = _get_index_mas()

    # Single batch quote lookup covering indexes + active held/stalking rows
    cross_assets = _get_cross_assets()
    tickets, held_top, held_syms, short_call_risks = _load_tickets_and_held(rows)
    macro_lines = _load_upcoming_macro(now_et)
    action_rows = [r for r in rows if not str(r.get("verdict") or "").upper().startswith("CASH_SKIP")]
    batch_syms = list(dict.fromkeys([*_INDEX_SYMBOLS, *(r["ticker"] for r in action_rows), *(t["ticker"] for t in tickets)]))
    quotes: Dict[str, Any] = {}
    try:
        from src.clients.quote_router import quote_router

        quotes = quote_router.get_watchlist_quotes_batch(batch_syms) or {}
    except Exception as e:
        logger.debug(f"[premarket] quote batch failed: {e}")

    # On weekends/pre-market, Alpaca's snapshot prevDailyBar.c lags one session behind
    # (e.g. Thursday's close instead of Friday's). Pull true completed bar closes when needed.
    bar_closes: Dict[str, float] = {}
    if mode != "RTH":
        need_bars = [
            r["ticker"] for r in action_rows
            if _quote_reliable(quotes.get(r["ticker"])) and str(getattr(quotes.get(r["ticker"]), "source", "")).upper() == "ALPACA"
        ]
        if need_bars:
            try:
                from src.tracking.bars_store import fetch_daily

                daily_stocks = fetch_daily(need_bars, days=10)
                for sym, bs in (daily_stocks or {}).items():
                    done = [b for b in bs if b.get("close") is not None and float(b["close"]) > 0 and str(b.get("date") or "")[:10] < today_iso]
                    if done:
                        bar_closes[sym] = round(float(done[-1]["close"]), 2)
            except Exception as e:
                logger.debug(f"[premarket] completed bar close lookup failed: {e}")

    indexes: List[Dict[str, Any]] = []
    for sym in _INDEX_SYMBOLS:
        meta = (etfs.get(sym) if isinstance(etfs.get(sym), dict) else None) or (
            index_gex.get(sym) if isinstance(index_gex.get(sym), dict) else {}
        )
        gex = meta.get("gex") if isinstance(meta.get("gex"), dict) else {}
        ix = meta.get("index_setup") if isinstance(meta.get("index_setup"), dict) else {}
        em = ix.get("em") if isinstance(ix.get("em"), dict) else {}
        q = quotes.get(sym)
        q_ok = _quote_reliable(q)
        q_last = _f(getattr(q, "last_price", None)) if q_ok else None
        q_close = _f(getattr(q, "close", None)) if q is not None else None
        m = mas.get(sym) or {}
        # True prior completed session close from daily bars (beats Alpaca's lagging weekend close and stale matrix pdc).
        if mode == "RTH" and m.get("last_bar_date") == today_iso:
            bar_pdc = _f(m.get("prev_bar_close"))
        else:
            bar_pdc = _f(m.get("last_bar_close"))
        pdc = bar_pdc or _f(ix.get("pdc")) or q_close
        spot = q_last or _f(meta.get("spot")) or pdc
        gap_pct = (
            round(((q_last - pdc) / pdc) * 100.0, 2)
            if (q_last and pdc and pdc > 0)
            else None
        )
        indexes.append({
            "symbol": sym,
            "spot": round(spot, 2) if spot else None,
            "pdc": round(pdc, 2) if pdc else None,
            "gap_pct": gap_pct,
            "is_extended": bool(getattr(q, "is_extended_hours", False) or meta.get("is_extended_hours")),
            "pdh": _f(ix.get("pdh")),
            "pdl": _f(ix.get("pdl")),
            "em_dollar": _f(em.get("dollar")),
            "em_low": _f(em.get("low")),
            "em_high": _f(em.get("high")),
            "em_dte": em.get("dte"),
            "iv_rank": ix.get("iv_rank"),
            "regime": gex.get("regime"),
            "gamma_flip": _f(gex.get("gamma_flip")),
            "put_wall": _f(gex.get("put_wall")),
            "call_wall": _f(gex.get("call_wall")),
            "ema20": m.get("ema20"),
            "sma50": m.get("sma50"),
            "sma200": m.get("sma200"),
        })

    # Evaluate Opening-Bell ticket actions against reliable live/pre-market quotes
    for tk in tickets:
        q = quotes.get(tk["ticker"])
        if not _quote_reliable(q):
            continue
        px = _f(getattr(q, "last_price", None))
        if not px:
            continue
        tk["live_price"] = round(px, 2)
        vol = getattr(q, "volume", None)
        tk["premarket_vol"] = int(vol) if vol else None
        st = tk.get("stop")
        mc = tk.get("max_chase_price")
        lim = tk.get("limit_price")
        if tk["side"] == "BUY":
            if st and px <= st:
                tk["open_action"] = "CANCEL_BELOW_STOP"
            elif mc and px > mc:
                tk["open_action"] = "CANCEL_ABOVE_CHASE"
            elif lim and px <= lim:
                tk["open_action"] = "FILL_READY"
        else:
            if st and px >= st:
                tk["open_action"] = "CANCEL_ABOVE_STOP"
            elif mc and px < mc:
                tk["open_action"] = "CANCEL_BELOW_CHASE"
            elif lim and px >= lim:
                tk["open_action"] = "FILL_READY"

    gap_watch: List[Dict[str, Any]] = []
    for r in action_rows:
        q = quotes.get(r["ticker"])
        if not _quote_reliable(q):
            continue
        px = _f(getattr(q, "last_price", None))
        prev_c = bar_closes.get(r["ticker"]) or _f(getattr(q, "close", None))
        if not px:
            continue
        item = _gap_flag(r, px, prev_c, held_symbols=held_syms)
        if item:
            gap_watch.append(item)
    gap_watch.sort(key=lambda x: (x["severity"], -abs(x["gap_pct"] or 0.0), x["ticker"]))

    earnings_soon = _extract_earnings_soon(rows, now_et.date())
    ready_limits = [
        {
            "ticker": r["ticker"],
            "side": str(r.get("side") or "LONG").upper(),
            "zone_low": _f(r.get("entry_zone_low")),
            "zone_high": _f(r.get("entry_zone_high")) or _f(r.get("entry_zone_low")),
            "stop": _f(r.get("tactical_stop")),
            "target_1": _f(r.get("target_1")),
        }
        for r in action_rows
        if r.get("status") == "STALKING" and _f(r.get("entry_zone_low"))
    ][:6]
    trim_flags = [
        r["ticker"] for r in action_rows
        if r.get("status") == "IN_TRADE" and "TRIM" in str(r.get("verdict") or "").upper()
    ]
    last_close_date = next(
        (str((mas.get(s) or {}).get("last_bar_date") or "") for s in _INDEX_SYMBOLS if (mas.get(s) or {}).get("last_bar_date")),
        "",
    )
    ctx = {
        "today_iso": today_iso,
        "today_weekday": now_et.strftime("%A"),
        "last_equity_close_date": last_close_date,
        "generated_at": now_et.strftime("%A %Y-%m-%d %H:%M ET"),
        "session_mode": mode,
        "master_regime": matrix.get("master_regime"),
        "cross_assets": cross_assets,
        "indexes": indexes,
        "gap_watch": gap_watch[:12],
        "earnings_soon": earnings_soon,
        "ready_limits": ready_limits,
        "trim_flags": trim_flags,
        "tickets": tickets,
        "held_top": held_top,
        "short_call_risks": short_call_risks,
        "macro_lines": macro_lines,
    }
    brief, brief_generating = _trigger_memo_async(ctx, force_brief=refresh_brief)

    payload: Dict[str, Any] = {
        "generated_at": now_et.strftime("%Y-%m-%d %H:%M ET"),
        "matrix_as_of": matrix.get("as_of_et"),
        "has_matrix": bool(etfs),
        "session_mode": mode,
        "is_premarket": mode == "PREMARKET",
        "master_regime": matrix.get("master_regime"),
        "brief": brief,
        "brief_generating": brief_generating,
        "cross_assets": cross_assets,
        "indexes": indexes,
        "gap_watch": gap_watch[:12],
        "earnings_soon": earnings_soon,
        "ready_limits": ready_limits,
        "trim_flags": trim_flags,
        "tickets": tickets,
        "held_top": held_top,
        "short_call_risks": short_call_risks,
        "macro_lines": macro_lines,
    }
    with _CACHE_LOCK:
        _PAYLOAD_CACHE = (now_mono, payload)
    return payload
