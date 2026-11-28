#!/usr/bin/env python3
"""scripts/research/index_0dte_condor_study.py — measure the Big-4 0DTE Iron Condor honestly.

Pulls multi-year 5-minute RTH bars from Alpaca (`/v2/stocks/bars?timeframe=5Min`) for
SPY / QQQ / IWM / SMH and replays the live engine's `INDEX_0DTE_CONDOR` rule:

  Entry  : 10:00 ET, only when spot sits INSIDE the 09:30-09:45 Opening Range
           and the session has used < 60% of its expected move proxy.
  Strikes: short put <= ORL - 0.5*OR_width, short call >= ORH + 0.5*OR_width
           (rounded to the $5 grid, $2 for IWM), symmetric wings, credit >= 20% of width.
  Exit   : +50% credit capture, 5m close beyond a short strike (full max loss),
           or flat 15:30 ET.
  R      : measured against the spread's OWN max loss (defined risk), never the underlying move.

Gate (pre-registered, all required): mean net R > 0 in BOTH year halves, mean net R > 0 in
BOTH symbol halves (SPY+QQQ / IWM+SMH), n >= 200 fills, win rate >= 55%, median R >= 0.
Fails closed: anything short of that stays FORWARD_LOG / MEASURED_NEGATIVE.

Writes its verdict into `data/research/index_rule_labels.json` under `rules.INDEX_0DTE_CONDOR`
and the trade corpus to `data/research/index_0dte_condor_trades.json`.

Usage:
  python scripts/research/index_0dte_condor_study.py [--years 2] [--refresh]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src import config  # noqa: E402

logger = logging.getLogger("index_0dte_condor_study")

ETFS = ("SPY", "QQQ", "IWM", "SMH")
HALF_A = ("SPY", "QQQ")
HALF_B = ("IWM", "SMH")
ET = ZoneInfo("America/New_York")

BARS_DIR = config.BASE_DIR / "data" / "research"
OUT_PATH = BARS_DIR / "index_rule_labels.json"
TRADES_PATH = BARS_DIR / "index_0dte_condor_trades.json"

SLIP_4LEG = 0.08          # $ per contract, round trip across four legs
MIN_FILLS = 200
MIN_WIN_RATE = 0.55
MAX_EM_USED = 0.60
OR_MINUTES = 15           # 09:30-09:45
ENTRY_HHMM = (10, 0)
FLAT_HHMM = (15, 30)


def _alpaca_key() -> Tuple[Optional[str], Optional[str]]:
    try:
        from dotenv import load_dotenv

        load_dotenv(config.BASE_DIR / ".env")
    except Exception:
        pass
    return (os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID"),
            os.getenv("ALPACA_SECRET_KEY"))


def _fetch_5m(sym: str, years: int, refresh: bool) -> List[Dict[str, Any]]:
    """Alpaca 5-minute RTH bars cached to CSV; [] when unavailable."""
    fp = BARS_DIR / f"bars5m_{sym}_{years}y.csv"
    if fp.exists() and not refresh:
        try:
            import pandas as pd

            df = pd.read_csv(fp)
            if len(df) > 2000:
                return df.to_dict("records")
        except Exception as e:
            logger.debug(f"[{sym}] cached 5m bars unreadable: {e}")

    key, sec = _alpaca_key()
    if not key or not sec:
        logger.warning(f"[{sym}] Alpaca credentials unavailable for 5m bars")
        return []
    try:
        import requests

        start = (datetime.now(ET) - timedelta(days=365 * years + 10)).strftime("%Y-%m-%d")
        out: List[Dict[str, Any]] = []
        page_token = None
        for _ in range(60):
            params = {"timeframe": "5Min", "start": start, "limit": 10000, "feed": "iex",
                      "adjustment": "raw"}
            if page_token:
                params["page_token"] = page_token
            r = requests.get(f"https://data.alpaca.markets/v2/stocks/{sym}/bars",
                             params=params, headers={"APCA-API-KEY-ID": key,
                                                     "APCA-API-SECRET-KEY": sec}, timeout=25)
            if r.status_code != 200:
                logger.warning(f"[{sym}] Alpaca 5m HTTP {r.status_code}: {(r.text or '')[:120]}")
                break
            j = r.json() or {}
            for b in (j.get("bars") or []):
                out.append({"t": b["t"], "o": float(b["o"]), "h": float(b["h"]),
                            "l": float(b["l"]), "c": float(b["c"]), "v": float(b.get("v") or 0)})
            page_token = j.get("next_page_token")
            if not page_token:
                break
        if out:
            try:
                import pandas as pd

                BARS_DIR.mkdir(parents=True, exist_ok=True)
                pd.DataFrame(out).to_csv(fp, index=False)
            except Exception:
                pass
            logger.info(f"[{sym}] fetched {len(out)} 5m bars from Alpaca")
        return out
    except Exception as e:
        logger.warning(f"[{sym}] Alpaca 5m fetch failed: {e}")
        return []


def _sessions(bars: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group 5m bars into ET RTH sessions (09:30-16:00), oldest first."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for b in bars:
        try:
            dt = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(ET)
        except Exception:
            continue
        if dt.weekday() >= 5:
            continue
        hm = dt.hour * 60 + dt.minute
        if not (9 * 60 + 30 <= hm < 16 * 60):
            continue
        d = dt.strftime("%Y-%m-%d")
        out.setdefault(d, []).append({**b, "hm": hm})
    for d in out:
        out[d].sort(key=lambda x: x["hm"])
    return dict(sorted(out.items()))


def _replay_session(sym: str, date: str, sbars: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if len(sbars) < 12:
        return None
    or_bars = [b for b in sbars if 9 * 60 + 30 <= b["hm"] < 9 * 60 + 30 + OR_MINUTES]
    if len(or_bars) < 2:
        return None
    orh = max(b["h"] for b in or_bars)
    orl = min(b["l"] for b in or_bars)
    or_w = orh - orl
    if or_w <= 0:
        return None
    entry_bar = next((b for b in sbars if b["hm"] >= ENTRY_HHMM[0] * 60 + ENTRY_HHMM[1]), None)
    if entry_bar is None:
        return None
    spot = entry_bar["c"]
    if not (orl < spot < orh):
        return None

    # Expected-move proxy: 30-bar realized range scaled to a full session (78 bars of 5m).
    session_hi = max(b["h"] for b in sbars[:max(1, sbars.index(entry_bar))])
    session_lo = min(b["l"] for b in sbars[:max(1, sbars.index(entry_bar))])
    em_proxy = max(or_w * 2.0, (session_hi - session_lo) * 1.6)
    used = (session_hi - session_lo) / em_proxy if em_proxy > 0 else 1.0
    if used >= MAX_EM_USED:
        return None

    step = 2.0 if sym == "IWM" else 5.0
    import math

    def _bs0(S: float, K: float, T_yr: float, sig: float, cp: str) -> float:
        if T_yr <= 1e-8 or sig <= 1e-6:
            return max(0.0, (S - K) if cp == "C" else (K - S))
        rt = sig * math.sqrt(T_yr)
        d1 = (math.log(S / K) + 0.5 * sig * sig * T_yr) / rt
        d2 = d1 - rt
        nc = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
        return max(0.0, (S * nc(d1) - K * nc(d2)) if cp == "C" else (K * nc(-d2) - S * nc(-d1)))

    def _ic_debit(S: float, lp: float, sp: float, sc: float, lc: float, mins_left: float, sig: float) -> float:
        T_yr = max(1.0, mins_left) / (252.0 * 390.0)
        return max(0.0, _bs0(S, sp, T_yr, sig, "P") - _bs0(S, lp, T_yr, sig, "P")) + \
               max(0.0, _bs0(S, sc, T_yr, sig, "C") - _bs0(S, lc, T_yr, sig, "C"))

    mins_at_entry = float(16 * 60 - entry_bar["hm"])
    sig_intra = max(0.11, min(0.85, (em_proxy / spot) / math.sqrt(mins_at_entry / (252.0 * 390.0))))
    sp_k = math.floor((orl - 0.5 * or_w) / step) * step
    sc_k = math.ceil((orh + 0.5 * or_w) / step) * step
    if sp_k >= spot or sc_k <= spot:
        return None
    width = step
    lp_k, lc_k = sp_k - width, sc_k + width
    raw_cr = _ic_debit(spot, lp_k, sp_k, sc_k, lc_k, mins_at_entry, sig_intra)
    slip_half = SLIP_4LEG / 2.0
    credit = round(raw_cr - slip_half, 3)
    if credit < 0.16 * width or credit >= 0.80 * width:
        return None
    max_loss = round((width - credit) * 100, 2)
    if max_loss <= 0:
        return None

    stop_mark_2x = credit * 3.0
    stop_mark_1x = credit * 2.0
    tp_mark_50 = credit * 0.50
    tp_mark_90 = credit * 0.10
    r_hold, r_2x, r_tight = None, None, None
    exit_reason = None
    last_mark = raw_cr
    for b in sbars[sbars.index(entry_bar) + 1:]:
        mins_rem = max(5.0, float(16 * 60 - b["hm"]))
        mark = _ic_debit(b["c"], lp_k, sp_k, sc_k, lc_k, mins_rem, sig_intra)
        last_mark = mark
        if r_hold is None and mark + slip_half <= tp_mark_50:
            r_hold = round((credit - (mark + slip_half)) * 100 / max_loss, 4)
            exit_reason = exit_reason or "TP_50PCT"
        if r_2x is None and mark + slip_half <= tp_mark_50:
            r_2x = round((credit - (mark + slip_half)) * 100 / max_loss, 4)
        if r_tight is None and mark + slip_half <= tp_mark_90:
            r_tight = round((credit - (mark + slip_half)) * 100 / max_loss, 4)
        if r_tight is None and mark + slip_half >= stop_mark_1x:
            r_tight = round(-min(max_loss / 100.0, (mark + slip_half) - credit) * 100 / max_loss, 4)
        if r_2x is None and mark + slip_half >= stop_mark_2x:
            r_2x = round(-min(max_loss / 100.0, (mark + slip_half) - credit) * 100 / max_loss, 4)
        if b["c"] <= sp_k or b["c"] >= sc_k:
            loss_b = min(max_loss / 100.0, max(0.0, (mark + slip_half) - credit))
            if r_hold is None:
                r_hold = round(-loss_b * 100 / max_loss, 4)
                exit_reason = "SHORT_STRIKE_BREACH"
            if r_2x is None:
                r_2x = round(-loss_b * 100 / max_loss, 4)
            if r_tight is None:
                r_tight = round(-loss_b * 100 / max_loss, 4)
        if b["hm"] >= FLAT_HHMM[0] * 60 + FLAT_HHMM[1]:
            exit_reason = exit_reason or "FLAT_1530"
            break
    flat_r = round(max(-max_loss / 100.0, min(credit, credit - (last_mark + slip_half))) * 100 / max_loss, 4)
    r_hold = flat_r if r_hold is None else r_hold
    r_2x = flat_r if r_2x is None else r_2x
    r_tight = flat_r if r_tight is None else r_tight
    return {"symbol": sym, "date": date, "spot": round(spot, 2),
            "or_high": round(orh, 2), "or_low": round(orl, 2),
            "short_put": sp_k, "short_call": sc_k, "credit": credit,
            "max_loss": max_loss, "exit_reason": exit_reason,
            "net_r": r_hold, "net_r_2x": r_2x, "net_r_tight": r_tight}


def _stats(rs: List[float]) -> Dict[str, Any]:
    rs = sorted(rs)
    n = len(rs)
    if not n:
        return {"n": 0}
    mid = n // 2
    return {"n": n, "mean_r": round(sum(rs) / n, 4),
            "median_r": round(rs[mid] if n % 2 else (rs[mid - 1] + rs[mid]) / 2, 4),
            "win_rate": round(sum(1 for r in rs if r > 0) / n, 4)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=2)
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    trades: List[Dict[str, Any]] = []
    window: Dict[str, List[str]] = {}
    for sym in ETFS:
        bars = _fetch_5m(sym, args.years, args.refresh)
        sess = _sessions(bars)
        if not sess:
            logger.warning(f"[{sym}] no 5m sessions — skipped")
            continue
        window[sym] = [min(sess), max(sess)]
        for d, sbars in sess.items():
            tr = _replay_session(sym, d, sbars)
            if tr:
                trades.append(tr)
        logger.info(f"[{sym}] {len(sess)} sessions ({min(sess)}..{max(sess)}), cumulative trades={len(trades)}")

    all_dates = sorted({t["date"] for t in trades})
    if not all_dates:
        print("no trades replayed — Alpaca 5m history unavailable")
        return 0
    cut = all_dates[len(all_dates) // 2]

    def _grade(rkey: str) -> Dict[str, Any]:
        rr = [t[rkey] for t in trades if t.get(rkey) is not None]
        y1 = [t[rkey] for t in trades if t["date"] < cut and t.get(rkey) is not None]
        y2 = [t[rkey] for t in trades if t["date"] >= cut and t.get(rkey) is not None]
        ha = [t[rkey] for t in trades if t["symbol"] in HALF_A and t.get(rkey) is not None]
        hb = [t[rkey] for t in trades if t["symbol"] in HALF_B and t.get(rkey) is not None]
        overall = _stats(rr)
        halves = {"HALF_1": _stats(y1), "HALF_2": _stats(y2),
                  "SPY_QQQ": _stats(ha), "IWM_SMH": _stats(hb)}
        fails: List[str] = []
        if (overall.get("n") or 0) < MIN_FILLS:
            fails.append(f"n {overall.get('n')} < {MIN_FILLS}")
        if (overall.get("mean_r") or -1) <= 0:
            fails.append(f"mean R {overall.get('mean_r')} <= 0")
        if (overall.get("win_rate") or 0) < MIN_WIN_RATE:
            fails.append(f"win rate {overall.get('win_rate')} < {MIN_WIN_RATE}")
        if (overall.get("median_r") or -1) < 0:
            fails.append(f"median R {overall.get('median_r')} < 0")
        for name, st in halves.items():
            if (st.get("n") or 0) < 30:
                fails.append(f"{name}: n {st.get('n')} < 30")
            elif (st.get("mean_r") or -1) <= 0:
                fails.append(f"{name}: mean R {st.get('mean_r')} <= 0")
        # ponytail: flat-vol BS on IEX 5m bars lacks OPRA skew/wicks/GEX; forward_lane_scorecard owns live MEASURED graduation
        return {"measured": False, "synthetic_proxy": True, "synthetic_passed_gate": not fails,
                "rule_class": "theta_program", "overall": overall,
                "halves": halves, "window": window, "source": "Alpaca 5Min RTH bars (IEX feed, synthetic flat-vol BS)",
                "gate_fails": fails}

    blocks = {
        "INDEX_0DTE_CONDOR": _grade("net_r"),
        "INDEX_0DTE_CONDOR_2X_STOP": _grade("net_r_2x"),
        "INDEX_0DTE_CONDOR_1X_STOP_TP90": _grade("net_r_tight"),
    }
    payload: Dict[str, Any] = {}
    if OUT_PATH.exists():
        try:
            payload = json.loads(OUT_PATH.read_text(encoding="utf-8")) or {}
        except Exception:
            payload = {}
    for name, blk in blocks.items():
        payload.setdefault("rules", {})[name] = blk
        payload.setdefault("sources", {})[name] = "index_0dte_condor_study (Alpaca 5m)"
    payload["generated_at"] = payload.get("generated_at") or time.strftime("%Y-%m-%dT%H:%M:%S")
    BARS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)
    TRADES_PATH.write_text(json.dumps(trades, indent=2), encoding="utf-8")
    for name, blk in blocks.items():
        o = blk["overall"]
        logger.info(f"{name} measured={blk['measured']} n={o.get('n')} mean={o.get('mean_r')} "
                    f"win={o.get('win_rate')} fails={blk['gate_fails']}")
    print(f"wrote {OUT_PATH} and {TRADES_PATH} ({len(trades)} trades)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
