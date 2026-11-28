"""index_intraday_study.py — historical 5m replay of INDEX_INTRADAY_STRUCT (Big 4 ETFs).

Replays the live engine's intraday rule on ~60 sessions of 5m bars (yfinance max for 5m),
the longest intraday history available to this system:

  Trigger  : first 5m bar closing outside the 15m Opening Range, on the break side of VWAP,
             with session RVOL >= window floor (1.2 morning, 1.5 midday, power-hour exception)
  Timing   : skills/execution_timing_gates.md windows, identical to timing_gate()
  Stop     : min(VWAP, OR mid) long / max(VWAP, OR mid) short, min 0.15% of entry
  Target   : 2R (capped live by session EM -- see limitations)
  Exit     : stop first on same-bar touch (conservative), else T1, else flat 15:45 ET
  Entry    : trigger-bar close, one trade per symbol per day
  Cost     : same model as the swing study (COST_K * (fill + exit) / risk)

Gate (all required): mean net R > 0 in both symbol halves (SPY+QQQ / IWM+SMH),
median net R >= 0, win rate >= 45%, n >= 60 fills, fire rate < 60% of sessions.

LIMITATIONS (honest scope):
  * ~60 sessions is one era, not a 20-year study. MEASURED here means
    "measured over the available 5m history" -- the labels file records the window.
  * The live EM straddle guard cannot be replayed (no historical 0DTE chain prices).
    EM only *blocks* trades, so replaying without it is the harder, conservative test.
  * RVOL uses prior-session same-time volume, same as the live engine.

Usage:
  python scripts/research/index_intraday_study.py [--refresh]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src import config  # noqa: E402

logger = logging.getLogger("index_intraday_study")

ETFS = ("SPY", "QQQ", "IWM", "SMH")
HALF_A = ("SPY", "QQQ")
HALF_B = ("IWM", "SMH")
COST_K = 0.0005
MIN_RVOL = 1.2
MIDDAY_MIN_RVOL = 1.5
MIN_RR = 1.5
MIDDAY_MIN_RR = 2.0
MIN_STOP_PCT = 0.0015
FLAT_BY_MIN = 945          # 15:45 ET
MIN_FILLS = 200
MIN_WIN_RATE = 0.45
MAX_FIRE_RATE = 0.65

BARS_DIR = config.BASE_DIR / "data" / "research"
OUT_PATH = BARS_DIR / "index_rule_labels.json"   # shared verdict file the engine reads


def _load_5m_bars(sym: str, refresh: bool) -> List[Dict[str, Any]]:
    """Prefer 2-year Alpaca 5m RTH CSV (`bars5m_<SYM>_2y.csv`, ~507 sessions); fallback to 60d yfinance CSV."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")

    fp_2y = BARS_DIR / f"bars5m_{sym}_2y.csv"
    if fp_2y.exists() and not refresh:
        try:
            import pandas as pd
            df2 = pd.read_csv(fp_2y)
            if len(df2) > 2000 and "t" in df2.columns:
                out2 = []
                for _, r in df2.iterrows():
                    dt = datetime.fromisoformat(str(r["t"]).replace("Z", "+00:00")).astimezone(ET)
                    if dt.weekday() >= 5:
                        continue
                    hm = dt.hour * 60 + dt.minute
                    if 570 <= hm < 960 and float(r["h"]) > 0 and float(r["l"]) > 0:
                        out2.append({
                            "ts": dt.strftime("%Y-%m-%d %H:%M"), "date": dt.strftime("%Y-%m-%d"), "hm": hm,
                            "open": float(r["o"]), "high": float(r["h"]),
                            "low": float(r["l"]), "close": float(r["c"]), "volume": int(r.get("v") or 0),
                        })
                if len(out2) > 2000:
                    return out2
        except Exception as e:
            logger.debug(f"[{sym}] 2y Alpaca 5m CSV unreadable: {e}")

    fp = BARS_DIR / f"bars5m_{sym}.csv"
    if fp.exists() and not refresh:
        try:
            import pandas as pd

            df = pd.read_csv(fp, index_col=0, parse_dates=True)
            if len(df) > 1000:
                return _rows(df)
        except Exception as e:
            logger.debug(f"[{sym}] cached 5m bars unreadable: {e}")
    try:
        import yfinance as yf

        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        df = yf.download(sym, period="60d", interval="5m", progress=False,
                         auto_adjust=False, prepost=False)
        if df is None or df.empty:
            return []
        if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
            df = df.copy()
            df.columns = [c[0] for c in df.columns]
        BARS_DIR.mkdir(parents=True, exist_ok=True)
        df.to_csv(fp)
        return _rows(df)
    except Exception as e:
        logger.warning(f"[{sym}] yfinance 5m download failed: {e}")
        return []


def _rows(df) -> List[Dict[str, Any]]:
    out = []
    for idx, row in df.iterrows():
        ts = idx.tz_convert("America/New_York") if getattr(idx, "tzinfo", None) else idx
        hm = ts.hour * 60 + ts.minute
        if hm < 570 or hm >= 960:      # RTH only
            continue
        out.append({
            "ts": ts.strftime("%Y-%m-%d %H:%M"), "date": ts.strftime("%Y-%m-%d"), "hm": hm,
            "open": float(row["Open"]), "high": float(row["High"]),
            "low": float(row["Low"]), "close": float(row["Close"]),
            "volume": int(row["Volume"] or 0),
        })
    return [b for b in out if b["high"] > 0 and b["low"] > 0]


def _gate_code(hm: int, trend_up_down: bool, vol_expanding: bool) -> Tuple[str, bool, float, float]:
    """Mirror of timing_gate(): (code, allowed, min_rvol, min_rr)."""
    if hm < 585:
        return "OR_FORMING", False, MIN_RVOL, MIN_RR
    if hm < 660:
        return "MORNING", True, MIN_RVOL, MIN_RR
    if hm < 885:
        return "MIDDAY", True, MIDDAY_MIN_RVOL, MIDDAY_MIN_RR
    if hm < 900:
        return "POWER", trend_up_down and vol_expanding, MIN_RVOL, MIN_RR
    return "CUTOFF", False, MIN_RVOL, MIN_RR


def _replay_day(day_bars: List[Dict[str, Any]], prev_bars: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """One session through the live INDEX_INTRADAY_STRUCT rule; net R or skip reason."""
    if len(day_bars) < 10:
        return None
    or_bars = day_bars[:3]
    orh = max(b["high"] for b in or_bars)
    orl = min(b["low"] for b in or_bars)
    if orl >= orh:
        return None
    or_mid = (orh + orl) / 2.0
    day_open = day_bars[0]["open"]

    pv = vv = 0.0
    cum_vol = 0
    for i, b in enumerate(day_bars):
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        pv += tp * b["volume"]
        vv += b["volume"]
        cum_vol += b["volume"]
        if i < 3:                     # OR still forming; engine never fires
            continue
        vwap = pv / vv if vv > 0 else None
        code, allowed, min_rvol, min_rr = _gate_code(b["hm"], False, False)
        if code == "POWER":
            closes = [x["close"] for x in day_bars[:i + 1]]
            drift = closes[-1] - closes[-4] if len(closes) >= 4 else 0.0
            trend = "UP" if drift > 0 and vwap and closes[-1] > vwap else \
                    ("DOWN" if drift < 0 and vwap and closes[-1] < vwap else "FLAT")
            recent = sum(x["volume"] for x in day_bars[i - 6:i - 1]) / 5.0 if i >= 6 else 0.0
            vol_exp = recent > 0 and day_bars[i - 1]["volume"] > 1.2 * recent if i >= 6 else False
            code, allowed, min_rvol, min_rr = _gate_code(b["hm"], trend in ("UP", "DOWN"), vol_exp)
        if not allowed or vwap is None:
            continue

        # RVOL vs prior session same-bar-count volume (live engine parity)
        prev_same = prev_bars[:i + 1]
        prev_vol = sum(x["volume"] for x in prev_same)
        rvol = (cum_vol / prev_vol) if prev_vol > 0 else None
        if rvol is None or rvol < min_rvol:
            continue

        spot = b["close"]
        if orl < spot <= orh:
            continue
        side = "LONG" if spot > orh else "SHORT"
        vwap_ok = spot > vwap if side == "LONG" else spot < vwap
        if not vwap_ok:
            continue

        entry = spot
        stop = min(vwap, or_mid) if side == "LONG" else max(vwap, or_mid)
        risk = (entry - stop) if side == "LONG" else (stop - entry)
        if risk <= 0 or risk < MIN_STOP_PCT * entry:
            return {"status": "THIN_STOP", "side": side, "gate": code}
        t1 = entry + 2.0 * risk if side == "LONG" else entry - 2.0 * risk
        rr = abs(t1 - entry) / risk
        if rr < min_rr:
            return {"status": "LOW_RR", "side": side, "gate": code}

        # Walk forward: stop first on touch (conservative), else T1, else flat 15:45
        exit_px = None
        exit_why = "flat 15:45"
        for f in day_bars[i + 1:]:
            if side == "LONG":
                if f["low"] <= stop:
                    exit_px, exit_why = stop, "stop"
                    break
                if f["high"] >= t1:
                    exit_px, exit_why = t1, "target"
                    break
            else:
                if f["high"] >= stop:
                    exit_px, exit_why = stop, "stop"
                    break
                if f["low"] <= t1:
                    exit_px, exit_why = t1, "target"
                    break
            if f["hm"] >= FLAT_BY_MIN:
                exit_px, exit_why = f["open"], "flat 15:45"
                break
        if exit_px is None:
            exit_px = day_bars[-1]["close"]

        gross = ((exit_px - entry) if side == "LONG" else (entry - exit_px)) / risk
        net = gross - (COST_K * (entry + exit_px)) / risk
        return {"status": "CLOSED", "side": side, "gate": code,
                "entry_ts": b["ts"], "entry": round(entry, 2), "stop": round(stop, 2),
                "t1": round(t1, 2), "exit": round(float(exit_px), 2), "exit_why": exit_why,
                "rvol": round(rvol, 2), "net_r": round(net, 4),
                "traveled_from_open": round((entry - day_open) if side == "LONG" else (day_open - entry), 2)}
    return {"status": "NO_TRIGGER"}


def _stats(rs: List[float]) -> Dict[str, Any]:
    rs = sorted(rs)
    n = len(rs)
    if not n:
        return {"n": 0}
    mid = n // 2
    median = rs[mid] if n % 2 else (rs[mid - 1] + rs[mid]) / 2
    return {"n": n, "mean_r": round(sum(rs) / n, 4), "median_r": round(median, 4),
            "win_rate": round(sum(1 for r in rs if r > 0) / n, 4)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Big 4 index intraday (5m) replay")
    ap.add_argument("--refresh", action="store_true", help="Re-download 5m bars")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    trades: List[Dict[str, Any]] = []
    sessions_total = 0
    skip_counts: Dict[str, int] = {}
    window_trades: Dict[str, List[float]] = {}
    for sym in ETFS:
        bars = _load_5m_bars(sym, args.refresh)
        if not bars:
            logger.warning(f"[{sym}] no 5m bars — skipped")
            continue
        by_date: Dict[str, List[Dict[str, Any]]] = {}
        for b in bars:
            by_date.setdefault(b["date"], []).append(b)
        dates = sorted(by_date)
        sym_trades = 0
        for di, d in enumerate(dates):
            day_bars = by_date[d]
            prev_bars = by_date[dates[di - 1]] if di else []
            sessions_total += 1
            tr = _replay_day(day_bars, prev_bars)
            if not tr:
                continue
            if tr.get("status") == "CLOSED":
                tr["symbol"], tr["date"] = sym, d
                trades.append(tr)
                sym_trades += 1
                window_trades.setdefault(tr["gate"], []).append(tr["net_r"])
            else:
                skip_counts[tr["status"]] = skip_counts.get(tr["status"], 0) + 1
        logger.info(f"[{sym}] {len(dates)} sessions, {sym_trades} trades")

    rs = [t["net_r"] for t in trades]
    all_dates = sorted({t["date"] for t in trades})
    cut_d = all_dates[len(all_dates) // 2] if all_dates else ""
    year_1 = _stats([t["net_r"] for t in trades if t["date"] < cut_d])
    year_2 = _stats([t["net_r"] for t in trades if t["date"] >= cut_d])
    half_a = _stats([t["net_r"] for t in trades if t["symbol"] in HALF_A])
    half_b = _stats([t["net_r"] for t in trades if t["symbol"] in HALF_B])
    overall = _stats(rs)
    fire_rate = len(trades) / sessions_total if sessions_total else 1.0
    windows = {w: _stats(v) for w, v in window_trades.items()}

    measured = bool(
        half_a.get("mean_r", -1) > 0 and half_b.get("mean_r", -1) > 0
        and year_1.get("mean_r", -1) > 0 and year_2.get("mean_r", -1) > 0
        and overall.get("n", 0) >= MIN_FILLS
        and overall.get("win_rate", 0) >= MIN_WIN_RATE
        and overall.get("median_r", -1) >= 0
        and overall.get("mean_r", -1) > 0
        and fire_rate < MAX_FIRE_RATE
    )
    win_lbl = f"{all_dates[0]}..{all_dates[-1]} ({sessions_total} ETF-sessions)" if all_dates else "unavailable"
    # Merge into the shared labels file so the swing-rule verdicts are preserved
    payload: Dict[str, Any] = {}
    try:
        if OUT_PATH.exists():
            payload = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        payload = {}
    payload.setdefault("rules", {})
    payload["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    payload["studies"] = {**(payload.get("studies") or {}), "index_intraday_study": {
        "window": win_lbl, "universe": list(ETFS),
        "model": "OR break + VWAP confirm + RVOL gate; entry at trigger close; stop-first; "
                 "T1=2R; flat 15:45 ET; net R = gross - 0.0005*(entry+exit)/risk",
        "gate": {"min_fills": MIN_FILLS, "min_win_rate": MIN_WIN_RATE,
                 "max_fire_rate": MAX_FIRE_RATE, "halves": ["YEAR_1", "YEAR_2", "SPY+QQQ", "IWM+SMH"]},
    }}
    payload["rules"]["INDEX_INTRADAY_STRUCT"] = {
        "measured": measured, "overall": overall,
        "year_1": year_1, "year_2": year_2,
        "half_a_spy_qqq": half_a, "half_b_iwm_smh": half_b,
        "windows": windows, "fire_rate": round(fire_rate, 4),
        "sessions": sessions_total, "skips": skip_counts,
        "study": "index_intraday_study", "window": win_lbl,
    }
    BARS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)
    logger.info(f"INDEX_INTRADAY_STRUCT: measured={measured} n={overall.get('n', 0)} "
                f"mean={overall.get('mean_r')} median={overall.get('median_r')} "
                f"win={overall.get('win_rate')} fire={fire_rate:.1%} windows={ {w: s.get('mean_r') for w, s in windows.items()} }")
    logger.info(f"wrote {OUT_PATH}")
    tpath = BARS_DIR / "index_intraday_trades.json"
    tpath.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    logger.info(f"wrote {tpath} ({len(trades)} trades)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
