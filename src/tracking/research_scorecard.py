"""Research scorecard: what did every research plan actually do? Measurement only; nothing trades on it.

One row per (ticker, date) research plan in `suggestions` (judge preferred over rule, LONG, kind NEW), gate
PASS or REJECTED alike. Daily bars after the research date, scored four ways:

  hold   buy at the research spot, close-to-close 5/10/21 bars later, minus SPY over the same bars
  market enter next open, plan stop / T1, 21-bar walk from the signal, stop first on a shared bar, a gap
         through the stop exits at the open
  limit  one resting limit at the zone top, good for 10 sessions (order_ticket.TICKET_GOOD_TIL_SESSIONS)
  layer  src.logic.layered_entry tranches (starter when R:R at market >= 1.5; earnings unknown historically,
         so no earnings block), equal shares, R = P&L / risk-if-all-fill; unfilled tranches cancel on a
         close below the stop or when T1 prints

`run_bucket` = stock 10-bar return minus SPY's before the research date: RAN (>= +5%), FELL (<= -5%), MIDDLE.
(The Oct 28 audit used the Schwab-1000 percentile; this proxy needs no universe download.) Rows re-score each
night until 21 bars have passed (mature = 1). Run: python -m src.tracking.research_scorecard [--report]

`b1_n` = B1 composite count from the research run's own Pine datawindow (src.logic.b1_label); by_b1 splits
plans into B1 (>= 3), not_B1, no_datawindow. Label only: B1 passed the T20 holdout as a ranking rule, not a gate.
`by_rr_band` splits on R:R at market at signal: 1-2 is the half-size lane opened 2026-11-01 (floor 1.0).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics as st
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso

logger = logging.getLogger(__name__)

HORIZON = 21
LIMIT_GOOD_BARS = 10
START_DATE = "2026-08-01"
RAN, FELL = 0.05, -0.05
MIN_READ = 30
B1_MIN = 3  # src.logic.b1_label.MIN_COUNT; frozen 2026-10-29
FEE = 0.0005  # 5 bps per side = 10 bps round-trip friction (spread/slippage; matches UI subtitle)
SCORER_V = 4  # 4: gap-open cat_stop fix, SHORT gate_matched mirror, shadow B2/C2 stops + spy_above_ema20

_COLS = (
    "suggestion_id INTEGER PRIMARY KEY, ticker TEXT, date TEXT, source TEXT, lane TEXT, gate TEXT, verdict TEXT,"
    " spot REAL, rel10_pre REAL, run_bucket TEXT, h5 REAL, h10 REAL, h21 REAL, s5 REAL, s10 REAL, s21 REAL,"
    " r_market REAL, r_limit REAL, r_layer REAL, limit_filled INTEGER, layer_fills INTEGER, layer_mode TEXT,"
    " bars INTEGER, mature INTEGER, scored_at TEXT, b1_n INTEGER, scorer_v INTEGER, rr_mkt REAL, side TEXT"
)
_LONG_HORIZONS = (63, 126, 252)


def _init(conn: sqlite3.Connection) -> None:
    conn.execute(f"CREATE TABLE IF NOT EXISTS research_scorecard ({_COLS})")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(research_scorecard)")}
    if "b1_n" not in cols:
        conn.execute("ALTER TABLE research_scorecard ADD COLUMN b1_n INTEGER")
    for col, typ in (("scorer_v", "INTEGER"), ("rr_mkt", "REAL"), ("side", "TEXT"),
                     ("stance_1y", "TEXT"), ("stance_my", "TEXT"),
                     ("r_b2_2atr", "REAL"), ("r_c2_2close", "REAL"), ("spy_above_ema20", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE research_scorecard ADD COLUMN {col} {typ}")
    for k in _LONG_HORIZONS:
        for p in ("h", "s"):
            if f"{p}{k}" not in cols:
                conn.execute(f"ALTER TABLE research_scorecard ADD COLUMN {p}{k} REAL")


def _bars(ticker: str, start: str) -> List[Dict[str, Any]]:
    from src.tracking.execution_validator import get_bars_since_date

    df = get_bars_since_date(ticker, start)
    if df is None or df.empty:
        return []
    lc = {c.lower(): c for c in df.columns}
    if not all(k in lc for k in ("open", "high", "low", "close")):
        return []
    return [{"date": str(idx)[:10], **{k: float(row[lc[k]]) for k in ("open", "high", "low", "close")}}
            for idx, row in df.iterrows()]


def _atr14(before: List[Dict[str, Any]]) -> float:
    if len(before) < 15:
        return 0.0
    trs = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"]))
           for a, b in zip(before[:-1], before[1:])]
    atr = sum(trs[:14]) / 14
    for tr in trs[14:]:
        atr = (atr * 13 + tr) / 14
    return atr


def _net(fill: float, exit_px: float, stop: float) -> float:
    return (exit_px * (1 - FEE) - fill * (1 + FEE)) / (fill - stop)


def _net_short(fill: float, exit_px: float, stop: float) -> float:
    """Short R: the mirror of _net, with the stop above the fill."""
    return (fill * (1 - FEE) - exit_px * (1 + FEE)) / (stop - fill)


def _walk(after, i0: int, fill: float, stop: float, t1: float, short: bool = False,
          close_only: bool = False, catastrophic_r: float = 1.5, confirm_closes: int = 1) -> float:
    """Net R of one entry from bar i0 (the fill bar) to the end of the 21-bar window; stop first on a shared bar.

    `close_only` mirrors the live `close_only_stop` rule (DYNAMIC_STRUCTURAL_STOP): the plan exits on a
    daily CLOSE through the stop, or intraday at `-catastrophic_r` risk (gap-open fill if overnight open
    is already past the catastrophic price). `confirm_closes=2` requires two consecutive closes through stop.
    """
    end = min(len(after), HORIZON)
    risk = abs(fill - stop)
    cat_long = fill - catastrophic_r * risk if risk > 0 else stop
    cat_short = fill + catastrophic_r * risk if risk > 0 else stop
    streak = 0
    for i, x in enumerate(after[i0:end]):
        if short:
            if close_only and x["high"] >= cat_short:
                exit_px = max(x["open"], cat_short) if i > 0 else cat_short
                return _net_short(fill, exit_px, stop)
            if (x["close"] >= stop) if close_only else (x["high"] >= stop):
                streak += 1
                if streak >= confirm_closes:
                    exit_px = x["close"] if (close_only and confirm_closes > 1) else (stop if i == 0 else max(x["open"], stop))
                    return _net_short(fill, exit_px, stop)
            else:
                streak = 0
            if x["low"] <= t1:
                return _net_short(fill, t1, stop)
        else:
            if close_only and x["low"] <= cat_long:
                exit_px = min(x["open"], cat_long) if i > 0 else cat_long
                return _net(fill, exit_px, stop)
            if (x["close"] <= stop) if close_only else (x["low"] <= stop):
                streak += 1
                if streak >= confirm_closes:
                    exit_px = x["close"] if (close_only and confirm_closes > 1) else (stop if i == 0 else min(x["open"], stop))
                    return _net(fill, exit_px, stop)
            else:
                streak = 0
            if x["high"] >= t1:
                return _net(fill, t1, stop)
    last = after[end - 1]["close"]
    return _net_short(fill, last, stop) if short else _net(fill, last, stop)


def _spy_above_ema20(spy: Dict[str, float], spy_dates: List[str], d: str) -> Optional[int]:
    """1 if SPY close on/before `d` >= its 20-day EMA, 0 if below, None if fewer than 20 bars."""
    eligible = [x for x in spy_dates if x <= d and spy.get(x) is not None]
    if len(eligible) < 20:
        return None
    ema = None
    k = 2.0 / 21.0
    for x in eligible:
        c = float(spy[x])
        ema = c if ema is None else c * k + ema * (1.0 - k)
    return int(float(spy[eligible[-1]]) >= ema)


def score_market(after, stop: float, t1: float, short: bool = False, close_only: bool = False) -> Optional[float]:
    if not after:
        return None
    o = after[0]["open"]
    if short:
        return _walk(after, 0, o, stop, t1, short=True, close_only=close_only) if t1 < o < stop else None
    return _walk(after, 0, o, stop, t1, close_only=close_only) if stop < o < t1 else None


def score_limit(after, zone_hi: float, stop: float, t1: float, short: bool = False,
                close_only: bool = False) -> Optional[float]:
    """None = never filled within LIMIT_GOOD_BARS (or the stop/T1 printed first)."""
    for i, x in enumerate(after[:min(LIMIT_GOOD_BARS, HORIZON)]):
        if short:
            if x["high"] >= zone_hi:
                fill = max(zone_hi, x["open"])
                return _walk(after, i, fill, stop, t1, short=True, close_only=close_only) if fill < stop else None
            if x["low"] <= t1:
                return None
            continue
        if x["low"] <= zone_hi:
            fill = min(zone_hi, x["open"])
            return _walk(after, i, fill, stop, t1, close_only=close_only) if fill > stop else None
        if x["high"] >= t1:
            return None
    return None


def _saved_plan_meta(ticker: str, date_str: str) -> Dict[str, Any]:
    """`shares_plan` extras the suggestions row does not carry: close_only_stop + the dossier's own layers."""
    from src import config

    p = config.BASE_DIR / "reports" / str(date_str)[:10] / f"{str(ticker).upper().replace(':', '_')}_watch_levels.json"
    if not p.is_file():
        return {}
    try:
        wl = json.loads(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    sp = wl.get("shares_plan") or {}
    return {"close_only_stop": bool(sp.get("close_only_stop")),
            "catastrophic_r": float(sp.get("catastrophic_r") or 1.5),
            "layers": sp.get("layers") if isinstance(sp.get("layers"), dict) else None}


def score_layers(after, lay: Dict[str, Any], close_only: bool = False,
                 catastrophic_r: float = 1.5) -> Dict[str, Any]:
    """Equal-share tranches; R = total P&L / risk if every tranche filled."""
    stop, t1 = float(lay["stop"]), float(lay["target_1"])
    tr = lay["tranches"]
    full_risk = sum(t["shares"] * (t["price"] - stop) for t in tr)
    if full_risk <= 0 or not after:
        return {"r": None, "fills": 0}
    filled: List[tuple] = []
    exit_px = None
    end = min(len(after), HORIZON)
    for i, x in enumerate(after[:end]):
        for k, t in enumerate(tr):
            if any(f[0] == k for f in filled):
                continue
            if t["type"] == "MARKET":
                if i == 0:
                    cap = float(t.get("limit_cap") or t["price"])
                    if x["open"] <= cap and x["open"] > stop:
                        filled.append((k, x["open"], t["shares"]))
                    elif x["low"] <= cap < x["high"] and cap > stop:
                        filled.append((k, cap, t["shares"]))
            elif i < LIMIT_GOOD_BARS and x["low"] <= t["price"] and min(t["price"], x["open"]) > stop:
                filled.append((k, min(t["price"], x["open"]), t["shares"]))
        if filled:
            risk = abs(filled[0][1] - stop)
            if (x["close"] <= stop) if close_only else (x["low"] <= stop):
                exit_px = min(x["open"], stop) if i > 0 else stop
                break
            if close_only and risk > 0 and x["low"] <= filled[0][1] - catastrophic_r * risk:
                cat_px = filled[0][1] - catastrophic_r * risk
                exit_px = min(x["open"], cat_px) if i > 0 else cat_px
                break
        if filled and x["high"] >= t1:
            exit_px = t1
            break
        if not filled and ((x["close"] < stop) if close_only else (x["close"] < stop or x["high"] >= t1)):
            break  # cancel rule: nothing filled and the plan is over
    if not filled:
        return {"r": None, "fills": 0}
    if exit_px is None:
        exit_px = after[end - 1]["close"]
    pnl = sum(sh * (exit_px * (1 - FEE) - px * (1 + FEE)) for _, px, sh in filled)
    return {"r": pnl / full_risk, "fills": len(filled)}


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    return (a / b - 1.0) if a and b else None


def score_row(r: Dict[str, Any], bars: List[Dict[str, Any]], spy: Dict[str, float], spy_dates: List[str]) -> Dict[str, Any]:
    from src.logic.layered_entry import build_layers

    short = str(r.get("side") or "LONG").upper() == "SHORT"
    d = str(r["date"])[:10]
    before = [b for b in bars if b["date"] <= d]
    after = [b for b in bars if b["date"] > d]
    meta = _saved_plan_meta(str(r.get("ticker") or ""), d)
    close_only = bool(meta.get("close_only_stop"))
    catastrophic_r = float(meta.get("catastrophic_r") or 1.5)
    close0 = before[-1]["close"] if before else 0.0
    spot = float(r.get("spot_at_signal") or 0) or close0
    if close0 and spot and abs(spot / close0 - 1) > 0.15:
        spot = close0  # bad stored spot (e.g. HAL 4725 vs a $36 close); trust the bar
    out: Dict[str, Any] = {"spot": spot or None, "bars": len(after), "mature": int(len(after) >= HORIZON)}

    # SPY on the signal date and on each horizon bar's date
    spy0_d = max((x for x in spy_dates if x <= d), default=None)
    spy0 = spy.get(spy0_d) if spy0_d else None
    for k in (5, 10, 21, *_LONG_HORIZONS):
        if spot and len(after) >= k:
            out[f"h{k}"] = _pct(after[k - 1]["close"], spot)
            out[f"s{k}"] = _pct(spy.get(after[k - 1]["date"]), spy0)
        else:
            out[f"h{k}"] = out[f"s{k}"] = None
    # Long-horizon stances as stated by the dossier, so the 3M/6M/1Y call can be graded against SPY.
    out["stance_1y"] = out["stance_my"] = None
    try:
        from src import config

        rep = config.BASE_DIR / "reports" / d / f"{str(r['ticker']).upper()}_report.json"
        if rep.exists():
            hz = (json.loads(rep.read_text(encoding="utf-8")) or {}).get("horizons") or {}
            out["stance_1y"] = (hz.get("1Y") or {}).get("stance")
            out["stance_my"] = (hz.get("MULTI_YEAR") or {}).get("stance")
    except Exception:
        pass

    # what the stock did vs SPY in the 10 bars BEFORE the research
    rel = None
    if len(before) >= 11 and spy0:
        d10 = before[-11]["date"]
        spy10 = spy.get(max((x for x in spy_dates if x <= d10), default=""), None)
        s_ret, m_ret = _pct(before[-1]["close"], before[-11]["close"]), _pct(spy0, spy10)
        if s_ret is not None and m_ret is not None:
            rel = s_ret - m_ret
    out["rel10_pre"] = rel
    out["run_bucket"] = None if rel is None else ("RAN" if rel >= RAN else ("FELL" if rel <= FELL else "MIDDLE"))

    zl, zh = float(r.get("entry_low") or 0), float(r.get("entry_high") or 0)
    stop, t1 = float(r.get("stop") or 0), float(r.get("target_1") or 0)
    out.update(r_market=None, r_limit=None, r_layer=None, r_b2_2atr=None, r_c2_2close=None,
               spy_above_ema20=_spy_above_ema20(spy, spy_dates, d),
               limit_filled=None, layer_fills=None, layer_mode=None,
               side="SHORT" if short else "LONG")
    atr = float(r.get("atr_at_signal") or 0) or _atr14(before)
    if short:
        # Short geometry mirrors the long: target below the zone, stop above it.
        if not (0 < t1 < zl <= zh < stop) or not after:
            return out
        out["r_market"] = score_market(after, stop, t1, short=True, close_only=close_only)
        lim = score_limit(after, zh, stop, t1, short=True, close_only=close_only)
        out["r_limit"], out["limit_filled"] = lim, int(lim is not None)
        o0 = after[0]["open"]
        if t1 < o0 < stop:
            out["r_c2_2close"] = _walk(after, 0, o0, stop, t1, short=True, close_only=True, catastrophic_r=2.0, confirm_closes=2)
            if atr > 0:
                b2_stop = max(stop, o0 + 2.0 * atr)
                out["r_b2_2atr"] = _walk(after, 0, o0, b2_stop, t1, short=True, close_only=True, catastrophic_r=1.5)
        return out
    if not (0 < stop < zl <= zh < t1) or not after:
        return out
    out["r_market"] = score_market(after, stop, t1, close_only=close_only)
    lim = score_limit(after, zh, stop, t1, close_only=close_only)
    out["r_limit"], out["limit_filled"] = lim, int(lim is not None)
    o0 = after[0]["open"]
    if stop < o0 < t1:
        out["r_c2_2close"] = _walk(after, 0, o0, stop, t1, close_only=True, catastrophic_r=2.0, confirm_closes=2)
        if atr > 0:
            b2_stop = min(stop, o0 - 2.0 * atr)
            out["r_b2_2atr"] = _walk(after, 0, o0, b2_stop, t1, close_only=True, catastrophic_r=1.5)
    saved_lay = meta.get("layers") if isinstance(meta.get("layers"), dict) else None
    lay = saved_lay or (build_layers(spot, zl, zh, stop, t1, atr, risk_budget_usd=500.0) if spot else None)
    if lay:
        res = score_layers(after, lay, close_only=close_only, catastrophic_r=catastrophic_r)
        out.update(r_layer=res["r"], layer_fills=res["fills"], layer_mode=lay.get("mode"))
    return out


# One scored row per (ticker, date): the adjudicated plan beats the rule baseline.
_SOURCE_PRECEDENCE = {"contract": 0, "judge": 1, "rsi2_scan": 2, "earnings_drift": 3, "rule": 4}
_SCORABLE_SOURCES = tuple(_SOURCE_PRECEDENCE)


def _candidates() -> List[Dict[str, Any]]:
    with _db_lock, _get_connection() as conn:
        conn.row_factory = sqlite3.Row
        _init(conn)
        rows = [dict(x) for x in conn.execute(
            "SELECT s.* FROM suggestions s LEFT JOIN research_scorecard c ON c.suggestion_id = s.id "
            "WHERE s.source IN ('contract', 'judge', 'rsi2_scan', 'earnings_drift', 'rule') "
            "AND (s.kind IS NULL OR s.kind = 'NEW') "
            "AND s.date >= ? AND COALESCE(s.gate_status, '') != 'BAD_PRICE' "
            "AND (c.suggestion_id IS NULL OR c.mature = 0 OR COALESCE(c.scorer_v, 1) < ?"
            # Long-horizon re-score once the calendar has actually reached each window.
            "    OR (julianday('now') - julianday(s.date) >= 90 AND c.h63 IS NULL)"
            "    OR (julianday('now') - julianday(s.date) >= 180 AND c.h126 IS NULL)"
            "    OR (julianday('now') - julianday(s.date) >= 365 AND c.h252 IS NULL))"
            "ORDER BY s.date", (START_DATE, SCORER_V))]
        done = {(x[0], x[1]) for x in conn.execute(
            "SELECT ticker, date FROM research_scorecard WHERE source IN ('contract', 'judge', 'rsi2_scan', 'earnings_drift')")}
    best: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        key = (r["ticker"], str(r["date"])[:10])
        if r["source"] == "rule" and key in done:
            continue  # an adjudicated row for the same plan is already scored
        cur = best.get(key)
        if cur is None or _SOURCE_PRECEDENCE.get(r["source"], 9) < _SOURCE_PRECEDENCE.get(cur["source"], 9):
            best[key] = r
    return list(best.values())


def run() -> Dict[str, int]:
    rows = _candidates()
    if not rows:
        return {"candidates": 0, "scored": 0, "mature": 0}
    first = min(str(r["date"])[:10] for r in rows)
    start = (datetime.strptime(first, "%Y-%m-%d") - timedelta(days=45)).strftime("%Y-%m-%d")
    spy_b = _bars("SPY", start)
    if not spy_b:
        # Without SPY every s5/s10/s21 and run_bucket would write NULL over previously
        # valid benchmark values (the transient-fetch wipeout). Skip the run entirely.
        logger.warning("[scorecard] no SPY bars fetched; skipping run to preserve benchmark columns")
        return {"candidates": len(rows), "scored": 0, "mature": 0, "skipped": "no SPY bars"}
    spy = {b["date"]: b["close"] for b in spy_b}
    spy_dates = sorted(spy)
    by_tk: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_tk.setdefault(r["ticker"], []).append(r)
    # Prefetch every ticker's bars in parallel; the scoring loop below stays sequential so all
    # SQLite writes remain ordered under _db_lock.
    import concurrent.futures

    def _load_bars(item: Tuple[str, List[Dict[str, Any]]]):
        tk, rs = item
        t0 = min(str(r["date"])[:10] for r in rs)
        start_tk = (datetime.strptime(t0, "%Y-%m-%d") - timedelta(days=45)).strftime("%Y-%m-%d")
        try:
            return tk, _bars(tk, start_tk)
        except Exception as e:
            logger.debug(f"[scorecard] {tk} bars failed: {e}")
            return tk, []

    bars_by_tk: Dict[str, List[Dict[str, Any]]] = {}
    if by_tk:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for tk, bars_tk in pool.map(_load_bars, list(by_tk.items())):
                bars_by_tk[tk] = bars_tk
    scored = mature = 0
    for tk, rs in by_tk.items():
        bars = bars_by_tk.get(tk) or []
        if not bars:
            continue
        for r in rs:
            try:
                res = score_row(r, bars, spy, spy_dates)
            except Exception as e:
                logger.debug(f"[scorecard] {tk} {r['date']} failed: {e}")
                continue
            with _db_lock, _get_connection() as conn:
                _init(conn)
                # Benchmark fields a missing SPY date would null out are restored from the
                # stored row before the replace -- a gap in the SPY series can never wipe
                # a previously computed s5/s10/s21 or run_bucket.
                prev_row = conn.execute(
                    "SELECT s5, s10, s21, s63, s126, s252, rel10_pre, run_bucket, spy_above_ema20 FROM research_scorecard WHERE suggestion_id = ?",
                    (r["id"],)).fetchone()
                if prev_row:
                    for ci, cname in enumerate(("s5", "s10", "s21", "s63", "s126", "s252", "rel10_pre", "run_bucket", "spy_above_ema20")):
                        if res.get(cname) is None:
                            res[cname] = prev_row[ci]
                long_vals = [res.get(f"{p}{k}") for k in _LONG_HORIZONS for p in ("h", "s")]
                conn.execute(
                    "INSERT OR REPLACE INTO research_scorecard (suggestion_id, ticker, date, source, lane, gate, verdict,"
                    " spot, rel10_pre, run_bucket, h5, h10, h21, s5, s10, s21, r_market, r_limit, r_layer, limit_filled,"
                    " layer_fills, layer_mode, bars, mature, scored_at, b1_n, scorer_v, rr_mkt, side,"
                    " h63, h126, h252, s63, s126, s252, stance_1y, stance_my, r_b2_2atr, r_c2_2close, spy_above_ema20)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
                    " (SELECT b1_n FROM research_scorecard WHERE suggestion_id = ?), ?, ?, ?, ?,?,?,?,?,?, ?, ?, ?,?,?)",
                    (r["id"], tk, str(r["date"])[:10], r["source"], r.get("setup_lane"), r.get("gate_status"), r.get("verdict"),
                     res["spot"], res["rel10_pre"], res["run_bucket"], res["h5"], res["h10"], res["h21"], res["s5"],
                     res["s10"], res["s21"], res["r_market"], res["r_limit"], res["r_layer"], res["limit_filled"],
                     res["layer_fills"], res["layer_mode"], res["bars"], res["mature"], _now_iso(), r["id"], SCORER_V,
                     r.get("rr_at_market_at_signal"), res.get("side"),
                     *long_vals, res.get("stance_1y"), res.get("stance_my"),
                     res.get("r_b2_2atr"), res.get("r_c2_2close"), res.get("spy_above_ema20")))
                conn.commit()
            scored += 1
            mature += res["mature"]
    out = {"candidates": len(rows), "scored": scored, "mature": mature}
    try:
        out["b1_labeled"] = label_b1()
    except Exception as e:
        logger.warning(f"[scorecard] B1 labeling failed: {e}")
    try:
        from src.tracking import outcome_attribution

        out["attribution"] = outcome_attribution.run()
    except Exception as e:
        logger.warning(f"[scorecard] outcome attribution failed: {e}")
    return out


def label_b1() -> int:
    """Fill b1_n on rows that lack it. -1 = no research datawindow; NULL stays NULL until the HV20 median exists."""
    from zoneinfo import ZoneInfo

    from src import config
    from src.logic import b1_label

    with _db_lock, _get_connection() as conn:
        _init(conn)
        rows = conn.execute("SELECT suggestion_id, ticker, date FROM research_scorecard WHERE b1_n IS NULL").fetchall()
    if not rows:
        return 0
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    comps: Dict[int, Optional[Dict[str, Any]]] = {}
    for sid, tk, d in rows:
        dw = b1_label.load_datawindow(config.BASE_DIR, tk, str(d)[:10])
        comps[sid] = b1_label.components(dw, str(d)[:10]) if dw is not None else None
    need = sorted({c["bar_date"] for c in comps.values() if c and c["bar_date"] < today})
    with _db_lock, _get_connection() as conn:
        med: Dict[str, Optional[float]] = dict(b1_label.cached_medians(conn, need))
    missing = [d for d in need if d not in med]
    if missing:
        built = {d: v for d, v in b1_label.build_medians(missing[0], missing[-1]).items() if d in set(missing)}
        if built:
            with _db_lock, _get_connection() as conn:
                b1_label.store_medians(conn, built)
            med.update({d: v[0] for d, v in built.items()})
    labeled = 0
    with _db_lock, _get_connection() as conn:
        for sid, c in comps.items():
            if c is None:
                n: Optional[int] = -1
            else:
                n = b1_label.count(c, med.get(c["bar_date"]))
                if n is None:
                    continue
            conn.execute("UPDATE research_scorecard SET b1_n = ? WHERE suggestion_id = ?", (n, sid))
            labeled += 1
        conn.commit()
    return labeled


def _stats(vals: List[float]) -> Dict[str, Any]:
    v = [x for x in vals if x is not None]
    if not v:
        return {"n": 0}
    return {"n": len(v), "mean": round(st.mean(v), 3), "median": round(st.median(v), 3),
            "pos_pct": round(100 * sum(x > 0 for x in v) / len(v), 1), "read": len(v) >= MIN_READ}


def _group(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    def ex(k: int) -> List[float]:
        out: List[float] = []
        for r in rows:
            h, s = r.get(f"h{k}"), r.get(f"s{k}")
            if h is None or s is None:
                continue
            # Long alpha is stock minus SPY; short alpha is the mirror (SPY minus stock).
            out.append((s - h) if str(r.get("side") or "LONG").upper() == "SHORT" else (h - s))
        return out
    planned = [r for r in rows if r["r_market"] is not None or r["r_limit"] is not None or r["r_layer"] is not None]
    return {
        "n": len(rows),
        "mature": sum(r["mature"] or 0 for r in rows),
        "hold_vs_spy_10d": _stats(ex(10)),
        "hold_vs_spy_21d": _stats(ex(21)),
        "with_plan": len(planned),
        "r_market": _stats([r["r_market"] for r in planned]),
        "r_limit": {**_stats([r["r_limit"] for r in planned]),
                    "fill_pct": round(100 * sum(r["limit_filled"] or 0 for r in planned) / len(planned), 1) if planned else None},
        "r_layer": {**_stats([r["r_layer"] for r in planned]),
                    "any_fill_pct": round(100 * sum((r["layer_fills"] or 0) > 0 for r in planned) / len(planned), 1) if planned else None},
        "r_b2_2atr": _stats([r.get("r_b2_2atr") for r in planned]),
        "r_c2_2close": _stats([r.get("r_c2_2close") for r in planned]),
    }


def _gate_matched(rows: List[Dict[str, Any]], horizon: str = "10") -> Dict[str, Any]:
    """PASS minus REJECTED_BY_GATE excess return, date-blocked. One value per (ticker, date): duplicate
    rows (re-research of the same name on the same session) are averaged, not stacked."""
    from src.tracking.measurement_stats import date_clustered

    hk, sk = f"h{horizon}", f"s{horizon}"
    cell: Dict[tuple, list] = {}
    for r in rows:
        if r.get("gate") not in ("PASS", "REJECTED_BY_GATE"):
            continue
        if r.get(hk) is None or r.get(sk) is None:
            continue
        ex_v = (float(r[sk]) - float(r[hk])) if str(r.get("side") or "LONG").upper() == "SHORT" else (float(r[hk]) - float(r[sk]))
        cell.setdefault((r["ticker"], r["date"], r["gate"]), []).append(ex_v)
    vals = {(tk, d, g): sum(v) / len(v) for (tk, d, g), v in cell.items()}
    pass_pairs = [(d, v) for (tk, d, g), v in vals.items() if g == "PASS"]
    rej_pairs = [(d, v) for (tk, d, g), v in vals.items() if g == "REJECTED_BY_GATE"]
    # matched difference: per date, mean PASS excess minus mean REJECTED excess, only where both exist
    by_date: Dict[str, Dict[str, list]] = {}
    for (tk, d, g), v in vals.items():
        by_date.setdefault(d, {}).setdefault(g, []).append(v)
    diffs = []
    for d, gs in sorted(by_date.items()):
        if gs.get("PASS") and gs.get("REJECTED_BY_GATE"):
            diffs.append((d, sum(gs["PASS"]) / len(gs["PASS"]) - sum(gs["REJECTED_BY_GATE"]) / len(gs["REJECTED_BY_GATE"])))
    out = {
        "horizon": horizon,
        "pass": date_clustered(pass_pairs),
        "rejected": date_clustered(rej_pairs),
        "matched_diff": date_clustered(diffs),
        "duplicate_cells_collapsed": sum(1 for v in cell.values() if len(v) > 1),
        "note": "excess = h - s (stock fwd minus SPY fwd). matched_diff positive means PASS beats REJECTED "
                "on the same dates. read=false means the sample cannot answer the question yet.",
    }
    return out


def report(since: Optional[str] = None) -> Dict[str, Any]:
    """hold = % vs SPY; r_* = R per plan (unfilled limit/layers count as None in R, see fill pcts).
    since defaults to config.RECORD_EPOCH; pass START_DATE for the full history."""
    from src import config

    since = since or config.RECORD_EPOCH
    with _db_lock, _get_connection() as conn:
        conn.row_factory = sqlite3.Row
        _init(conn)
        rows = [dict(r) for r in conn.execute(
            "SELECT c.*, s.macro_regime AS macro_regime, s.options_flow_sentiment AS flow "
            "FROM research_scorecard c LEFT JOIN suggestions s ON s.id = c.suggestion_id "
            "WHERE COALESCE(s.gate_status, '') != 'BAD_PRICE' AND c.date >= ?", (since,))]
    if not rows:
        return {"n": 0}
    for r in rows:
        b = r.get("b1_n")
        r["b1"] = "unlabeled" if b is None else ("no_datawindow" if b < 0 else ("B1" if b >= B1_MIN else "not_B1"))
        rr = r.get("rr_mkt")
        r["rr_band"] = "na" if rr is None else ("<1" if rr < 1 else ("1-2" if rr < 2 else ">=2"))
        r["macro_regime"] = r.get("macro_regime") or "UNTAGGED"
        r["flow"] = r.get("flow") or "UNTAGGED"
        r["side"] = str(r.get("side") or "LONG").upper()
    out: Dict[str, Any] = {"all": _group(rows), "dates": [min(r["date"] for r in rows), max(r["date"] for r in rows)]}
    for key in ("gate", "source", "run_bucket", "lane", "layer_mode", "b1", "rr_band",
                "macro_regime", "flow", "side"):
        out[f"by_{key}"] = {str(k): _group([r for r in rows if r[key] == k]) for k in sorted({r[key] for r in rows}, key=str)}
    lt_fav = [r for r in rows if "FAVORABLE" in (r.get("stance_1y"), r.get("stance_my"))]
    lt_oth = [r for r in rows if (r.get("stance_1y") or r.get("stance_my")) and r not in lt_fav]
    out["by_long_term_stance"] = {
        label: {"n": len(grp), **{f"h{k}_vs_spy": _stats([r[f"h{k}"] - r[f"s{k}"] for r in grp
                                                          if r.get(f"h{k}") is not None and r.get(f"s{k}") is not None])
                                  for k in (21, *_LONG_HORIZONS)}}
        for label, grp in (("FAVORABLE", lt_fav), ("OTHER", lt_oth))
    }
    # gate_matched: does the gate discriminate? Date-blocked excess-return comparison. Rows cluster
    # hard by date and the h/s columns are raw SPY and stock forwards, so the only honest test is
    # excess return with the date-mean as the unit of independence. Verified 2026-12-04: the naive
    # row-level comparison (+0.3% vs -2.0%) was pure date clustering; matched, the gap was +0.13%
    # with SE 1.2%. Duplicate (ticker, date) rows are collapsed to their mean first.
    out["gate_matched"] = _gate_matched(rows)
    out["note"] = ("Measurement only. hold = close-to-close % vs SPY from the research spot; r_market / r_limit / r_layer = "

                   "plan stop & T1, 21 bars, stop first, gaps through the stop exit at the open, no costs. "
                   "Read a cell only when read=true (n >= 30).")
    return out


_STOP_EXITS = {"STOP_BREACHED", "STOPPED", "GAP_STOP"}
_ATR_SWEEP = (0.75, 1.0, 1.25, 1.5)


def _atr_sweep_r(entry: float, atr: float, t1: float, bars: List[Dict[str, Any]],
                 k: float) -> Optional[float]:
    """Replay one filled limit entry with a k*ATR stop at constant dollar risk.

    Same conventions as score_row: fill requires a bar low at/below the zone-mid
    limit inside 10 sessions; stop first within a bar; gaps through the stop exit
    at the open; 21-bar horizon; T1 exit at t1. R = gain / (entry - stop) so the
    same k normalizes to the same planned dollar risk.
    """
    if entry <= 0 or atr <= 0:
        return None
    stop = entry - k * atr
    filled = False
    for b in bars[:21]:
        lo, hi, op, cl = b.get("low"), b.get("high"), b.get("open"), b.get("close")
        if None in (lo, hi, op, cl):
            continue
        if not filled:
            if lo <= entry:
                filled = True
            else:
                continue
        if filled:
            if lo <= stop:
                out = op if op < stop else stop
                return round((out - entry) / (entry - stop), 2)
            if t1 > entry and hi >= t1:
                return round((t1 - entry) / (entry - stop), 2)
    if not filled:
        return None
    last = bars[min(len(bars), 21) - 1].get("close")
    return round((last - entry) / (entry - stop), 2) if last else None


def reanalyze(since: Optional[str] = None, include_sweep: bool = True) -> Dict[str, Any]:
    """Research-only re-analysis: why plan R diverges from spot alpha.

    Read-only. Sections:
      spot_vs_plan   -- hold-vs-SPY vs r_market/r_limit/r_layer (from report())
      stop_attribution -- Type A (noise stop-out, stock still beat SPY) vs
                          Type B (genuine breakdown), on scorer exit_reason
      mae            -- MAE distribution on stopped vs resolved rows
      atr_sweep      -- mean R replayed with 0.75/1.0/1.25/1.5 ATR stops at
                        constant dollar risk
      vehicles       -- r_multiple by trade_structure from suggested_trades_audit
    """
    from src import config

    since = since or config.RECORD_EPOCH
    with _db_lock, _get_connection() as conn:
        conn.row_factory = sqlite3.Row
        _init(conn)
        all_rows = [dict(r) for r in conn.execute(
            "SELECT c.*, s.exit_reason, s.exit_price, s.mae_r, s.atr_at_signal, COALESCE(s.side, 'LONG') AS s_side,"
            " s.entry_low, s.entry_high, s.stop AS s_stop, s.target_1 AS s_t1"
            " FROM research_scorecard c JOIN suggestions s ON s.id = c.suggestion_id"
            " WHERE COALESCE(s.gate_status, '') != 'BAD_PRICE' AND c.date >= ?", (since,))]
        rows = [r for r in all_rows if r["s_side"] != "SHORT"]
        short_rows = [r for r in all_rows if r["s_side"] == "SHORT"]
        opt_dr_rows = [r for r in all_rows if r.get("gate") == "OPTIONS_DEFINED_RISK"]
        vehicles = [dict(r) for r in conn.execute(
            "SELECT trade_type, trade_structure, COUNT(*) n,"
            " AVG(r_multiple) mean_r, SUM(r_multiple) sum_r,"
            " SUM(CASE WHEN r_multiple >= 0.1 THEN 1 ELSE 0 END) wins,"
            " SUM(CASE WHEN r_multiple <= -0.1 THEN 1 ELSE 0 END) losses,"
            " AVG(dollar_pnl) mean_pnl, SUM(dollar_pnl) sum_pnl"
            " FROM suggested_trades_audit WHERE date >= ? AND r_multiple IS NOT NULL"
            " GROUP BY trade_type, trade_structure ORDER BY n DESC", (since,))]

    out: Dict[str, Any] = {"n": len(rows), "since": since}
    out["spot_vs_plan"] = {
        "hold10_vs_spy": _stats([r["h10"] - r["s10"] for r in rows if r["h10"] is not None and r["s10"] is not None]),
        "r_market": _stats([r["r_market"] for r in rows]),
        "r_limit": _stats([r["r_limit"] for r in rows]),
        "r_layer": _stats([r["r_layer"] for r in rows]),
    }
    out["shadow_short"] = _group(short_rows) if short_rows else {"n": 0}
    out["options_defined_risk"] = _group(opt_dr_rows) if opt_dr_rows else {"n": 0}
    # Did the dossier's own 1Y / MULTI_YEAR FAVORABLE call actually beat SPY at 21d / 63d / 126d / 252d?
    lt = [r for r in rows if (r.get("stance_1y") or r.get("stance_my")) == "FAVORABLE"]
    out["by_long_term_stance"] = {
        "FAVORABLE": {f"h{k}_vs_spy": _stats([r[f"h{k}"] - r[f"s{k}"] for r in lt
                                              if r.get(f"h{k}") is not None and r.get(f"s{k}") is not None])
                      for k in (21, *_LONG_HORIZONS)},
        "n": len(lt),
    }

    # Stop-out attribution: did the stock beat SPY anyway (noise stop) or not (real break)?
    stopped = [r for r in rows if (r.get("exit_reason") or "") in _STOP_EXITS]
    type_a, type_b, unknown = [], [], []
    for r in stopped:
        if r["h10"] is not None and r["s10"] is not None:
            (type_a if r["h10"] > r["s10"] else type_b).append(r)
        else:
            unknown.append(r)
    out["stop_attribution"] = {
        "stopped_n": len(stopped),
        "type_a_noise": {"n": len(type_a),
                         "mean_r": _stats([r["r_market"] for r in type_a]),
                         "hold10_vs_spy": _stats([r["h10"] - r["s10"] for r in type_a
                                                  if r["h10"] is not None and r["s10"] is not None])},
        "type_b_breakdown": {"n": len(type_b),
                             "mean_r": _stats([r["r_market"] for r in type_b]),
                             "hold10_vs_spy": _stats([r["h10"] - r["s10"] for r in type_b
                                                      if r["h10"] is not None and r["s10"] is not None])},
        "unlabeled_n": len(unknown),
        "note": "Type A = stopped out but the stock still beat SPY over 10 bars (stop too tight). "
                "Type B = stopped and the stock lost to SPY (genuine breakdown; stop did its job).",
    }

    maes = [r["mae_r"] for r in rows if r.get("mae_r") is not None]
    out["mae"] = {"all": _stats(maes),
                  "stopped": _stats([r["mae_r"] for r in stopped if r.get("mae_r") is not None])}

    # Constant-dollar-risk ATR stop sweep: replays the same entries with wider/
    # tighter stops so each k risks the same dollars -> mean R is directly comparable.
    sweep: Dict[str, List[float]] = {f"{k:g}": [] for k in _ATR_SWEEP}
    if include_sweep:
        for r in rows:
            atr = r.get("atr_at_signal")
            lo_e, hi_e = r.get("entry_low"), r.get("entry_high")
            if not atr or not lo_e or not hi_e or hi_e <= 0:
                continue
            entry = round((lo_e + hi_e) / 2.0, 2)
            t1 = r.get("s_t1") or r.get("target_1") or 0.0
            bars = _bars(r["ticker"], (datetime.strptime(str(r["date"])[:10], "%Y-%m-%d")
                                       - timedelta(days=45)).strftime("%Y-%m-%d"))
            start_idx = next((i for i, b in enumerate(bars) if b["date"] >= str(r["date"])[:10]), len(bars))
            fwd = bars[start_idx + 1:start_idx + 1 + 21 + 10]  # 10-session fill window + 21-bar hold
            if not fwd:
                continue
            for k in _ATR_SWEEP:
                v = _atr_sweep_r(entry, float(atr), float(t1 or 0.0), fwd, k)
                if v is not None:
                    sweep[f"{k:g}"].append(v)
    out["atr_sweep"] = ({k: _stats(v) for k, v in sweep.items()} if include_sweep else {})
    out["atr_sweep"]["note"] = ("Constant dollar risk: stop = entry - k*ATR, R = gain/(entry-stop). "
                                "Same entries replayed at each k. Analysis only -- no live stop changed.")

    out["vehicles"] = vehicles
    return out


def _fmt(g: Dict[str, Any]) -> str:
    def s(x, pct=False):
        if not x.get("n"):
            return "      n/a"
        m = x["mean"] * (100 if pct else 1)
        return f"{m:+7.2f}{'%' if pct else 'R'} n={x['n']}"
    return (f"n={g['n']:<4} hold10 {s(g['hold_vs_spy_10d'], True)} | mkt {s(g['r_market'])} | "
            f"limit {s(g['r_limit'])} fill {g['r_limit'].get('fill_pct')}% | layer {s(g['r_layer'])}")


if __name__ == "__main__":
    import argparse
    import json

    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--reanalyze", action="store_true", help="spot alpha vs plan R, stop attribution, ATR stop sweep (read-only)")
    ap.add_argument("--since", help="first signal date (default RECORD_EPOCH)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.reanalyze:
        print(json.dumps(reanalyze(a.since), indent=1))
        raise SystemExit(0)
    if not a.report:
        print(run())
    rep = report(a.since)
    if rep.get("n") == 0:
        print("no rows")
    else:
        print("ALL        ", _fmt(rep["all"]))
        for key in ("lane", "gate", "run_bucket", "source", "layer_mode", "b1", "rr_band",
                    "macro_regime", "flow"):
            for k, g in rep[f"by_{key}"].items():
                print(f"{key}={k:<14}", _fmt(g))
        if a.json:
            print(json.dumps(rep, indent=1))
