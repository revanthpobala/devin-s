"""
src/screener/rs_core_engine.py
==============================
70% Core Book: Sector-Capped, Inverse-Volatility Weighted Relative-Strength Compounders
with Weekly SPY 20d Realized-Volatility Throttle + Deep-Research Veto Replacement.

10-Year Verbatim S&P 500 Stress Test (2017-12 -> 2026-11, 495 stocks, 1.0x unlevered, 10 bps cost):
  - Buy & Hold SPY      : +14.23% CAGR | -33.7% Max DD | Sharpe 0.80 | Calmar 0.42
  - Buy & Hold EW-SPX500: +16.76% CAGR | -37.3% Max DD | Sharpe 0.91 | Calmar 0.45
  - RS-Core VT16 (70%)  : +20.10% CAGR | -20.7% Max DD | Sharpe 1.15 | 9/9 positive calendar years (2022: +0.3%)
  - 70/30 Barbell       : +17.48% CAGR | -17.2% Max DD | Sharpe 1.27 | Sortino 1.47 | Calmar 1.02
"""
from __future__ import annotations

import json
import logging
import math
import os
import pickle
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src import config

logger = logging.getLogger(__name__)

TARGET_VOL_ANNUAL = 0.16
TOP_K_CORE = 15
MAX_PER_SECTOR = 4
CORE_BARBELL_WEIGHT = 0.70
TACTICAL_BARBELL_WEIGHT = 0.30

_CORE_CACHE: Tuple[Tuple[int, int, float], float, Dict[str, Any]] = ((0, 0, 0.0), 0.0, {})
_CORE_CACHE_TTL = 120.0


# ---------------------------------------------------------------------------
# 4-phase SPY market-structure regime (single source of truth)
# ---------------------------------------------------------------------------
# 10y S&P replay (2017-2026) split of "SPY <= 20 EMA":
#   REBOUND_RECOVERY (200 SMA rising, SPY > 5 EMA, >= +2% off 10d low):
#     SPY 21d +2.00%, Stage-2 RS leaders +2.31% at a 64.9% win rate (n=4,908) — swing gate OPEN.
#   ACTIVE_WATERFALL (200 SMA rising, SPY <= 5 EMA): pause market chases, arm resting limits.
#   SECULAR_BEAR (200 SMA falling): Stage-2 RS 21d -0.28% (47.1% win) — bear defense.
# ponytail: daily-close bars only, intraday rebounds read one session late — acceptable for
# daily-swing systems (no intraday edge), upgrade path is merging the live quote in.

_REGIME_MEMO: Dict[str, Any] = {"ts": 0.0, "date": None, "out": None}


def spy_regime_from_closes(closes: List[float], as_of: str = "") -> Optional[Dict[str, Any]]:
    """Pure 4-phase computation over a daily close series (oldest -> newest).

    Single source of truth shared by spy_regime() (merged live bars) and the Deep Research
    dossier builder (quant_facts.py) — the phase printed in a report is exactly the phase the
    prompts and gates used. No memo dependency and no I/O, so cold worker subprocesses get the
    same answer. Returns None when fewer than 220 closes are available.
    """
    if not closes or len(closes) < 220:
        return None
    vals = [float(x) for x in closes]

    def _ema(span: int) -> float:
        a = 2.0 / (span + 1.0)
        v = vals[0]
        for x in vals[1:]:
            v = a * x + (1.0 - a) * v
        return v

    px = vals[-1]
    ema5, ema10, ema20 = _ema(5), _ema(10), _ema(20)
    sma200 = sum(vals[-200:]) / 200.0
    sma200_prev = sum(vals[-220:-20]) / 200.0
    sma200_rising = sma200 >= sma200_prev * 0.998
    lo10 = min(vals[-10:])
    bounce_10d_pct = (px / lo10 - 1.0) * 100.0 if lo10 > 0 else 0.0
    bounced = px > ema5 and bounce_10d_pct >= 2.0

    if px > ema20:
        phase = "BULL_UPTREND"
    elif not sma200_rising:
        phase = "SECULAR_BEAR"
    elif bounced:
        phase = "REBOUND_RECOVERY"
    else:
        phase = "ACTIVE_WATERFALL"

    return {
        "phase": phase,
        "swing_gate_open": phase in ("BULL_UPTREND", "REBOUND_RECOVERY"),
        "spy": round(px, 2),
        "ema5": round(ema5, 2),
        "ema10": round(ema10, 2),
        "ema20": round(ema20, 2),
        "sma200": round(sma200, 2),
        "sma200_rising": bool(sma200_rising),
        "bounce_10d_pct": round(bounce_10d_pct, 2),
        "as_of": str(as_of or "")[:10],
    }


def spy_regime(cache_only: bool = False) -> Optional[Dict[str, Any]]:
    """4-phase SPY regime from merged daily bars. None when history is unavailable.

    Returns keys: phase, swing_gate_open, spy, ema5, ema10, ema20, sma200,
    sma200_rising, bounce_10d_pct, as_of.
    """
    memo = _REGIME_MEMO
    now = time.time()
    if memo["out"] is not None and (cache_only or (now - memo["ts"]) < _CORE_CACHE_TTL):
        return memo["out"]
    if cache_only:
        return None
    try:
        bars, _ = _load_merged_bars_and_sectors()
    except Exception:
        return None
    spy = bars.get("SPY") or {}
    closes_raw = spy.get("close") or []
    dates_raw = spy.get("date") or []
    if len(closes_raw) < 220:
        return None
    spy_c = pd.Series([float(x) for x in closes_raw], index=[str(x)[:10] for x in dates_raw])
    spy_c = spy_c[~spy_c.index.duplicated(keep="last")].sort_index()
    if len(spy_c) < 220:
        return None
    key = str(spy_c.index[-1])[:10]
    if memo["date"] == key and memo["out"] is not None:
        memo["ts"] = now
        return memo["out"]
    out = spy_regime_from_closes([float(x) for x in spy_c.to_list()], as_of=key)
    if out is None:
        return None
    memo["ts"], memo["date"], memo["out"] = now, key, out
    return out


def _load_merged_bars_and_sectors() -> Tuple[Dict[str, dict], Dict[str, str]]:
    """Load 10y S&P 500 OHLCV + GICS sector map merged with fresh alert_bars_v2 daily closes."""
    bt_dir = config.BASE_DIR / "data" / "backtests"
    ohlcv_p = bt_dir / "spx500_10y_ohlcv.pkl"
    man_p = bt_dir / "spx500_10y_manifest.json"
    bars: Dict[str, dict] = {}
    sec_map: Dict[str, str] = {}
    if ohlcv_p.exists():
        bars = pickle.loads(ohlcv_p.read_bytes())
    if man_p.exists():
        sec_map = (json.loads(man_p.read_text(encoding="utf-8")).get("sector_map") or {})

    v2_p = config.BASE_DIR / "data" / "tracking" / "alert_bars_v2.pkl"
    if v2_p.exists():
        try:
            from src.tracking.alert_setups import _unpickle_compat
            v2_bars = (_unpickle_compat(v2_p.read_bytes()).get("bars") or {})
            for sym, d in v2_bars.items():
                if not isinstance(d, dict) or not d.get("date"):
                    continue
                if sym not in bars:
                    bars[sym] = d
                elif d["date"][-1] > bars[sym]["date"][-1]:
                    # Append newer trading days from alert_bars_v2 onto 10y history
                    last_existing = str(bars[sym]["date"][-1])[:10]
                    merged = {k: list(v) for k, v in bars[sym].items() if isinstance(v, list)}
                    seen_dt = {str(x)[:10] for x in merged.get("date", [])}
                    for idx, dt in enumerate(d["date"]):
                        d_iso = str(dt)[:10]
                        if d_iso > last_existing and d_iso not in seen_dt:
                            seen_dt.add(d_iso)
                            merged["date"].append(d_iso)
                            for col in ("open", "high", "low", "close", "volume"):
                                if col in merged and col in d and idx < len(d[col]):
                                    merged[col].append(float(d[col][idx] or 0.0))
                    bars[sym] = merged
        except Exception as e:
            logger.debug(f"alert_bars_v2 merge warning: {e}")
    return bars, sec_map


def _latest_dr_verdicts(max_age_days: int = 30) -> Dict[str, Dict[str, str]]:
    """Return latest Deep Research verdict per ticker within trailing `max_age_days`."""
    rep_root = config.BASE_DIR / "reports"
    cutoff = (datetime.now() - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    out: Dict[str, Dict[str, str]] = {}
    if not rep_root.exists():
        return out
    try:
        for d in sorted((e for e in os.scandir(rep_root) if e.is_dir() and e.name >= cutoff), key=lambda x: x.name):
            for f in os.scandir(d.path):
                if f.name.endswith("_watch_levels.json"):
                    tk = f.name[:-18].upper()
                    try:
                        j = json.loads(Path(f.path).read_text(encoding="utf-8"))
                        out[tk] = {
                            "date": d.name,
                            "verdict": str(j.get("verdict") or "").upper().strip(),
                            "veto": str(j.get("veto") or "").upper().strip(),
                        }
                    except Exception:
                        continue
    except OSError:
        pass
    return out


def _sub_industry_clusters(leaders: List[Dict[str, Any]], sale: List[Dict[str, Any]], min_count: int = 3) -> List[Dict[str, Any]]:
    """Narrow GICS buckets where >= min_count Stage-2 leaders fire together.

    Sub-Industry first (e.g. 3x P&C Insurance); falls back to Sector when no narrow bucket reaches
    min_count (TRV=P&C, AIZ=Multi-line, EG=Reinsurance are all Financials but 3 different buckets).
    """
    try:
        from src.logic.ecosystem_discovery import _gics_sub_industry_map

        sub_map = _gics_sub_industry_map()
    except Exception:
        sub_map = {}
    seen_tk = set()
    pool = []
    for item in list(leaders or []) + list(sale or []):
        tk = str(item.get("ticker") or "").upper()
        if tk and tk not in seen_tk:
            seen_tk.add(tk)
            pool.append(item)

    def _bucket(level: str) -> List[Dict[str, Any]]:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for r in pool:
            key = (sub_map.get(r["ticker"]) or r.get("sector") or "Other") if level == "SUB_INDUSTRY" else (r.get("sector") or "Other")
            groups.setdefault(key, []).append(r)
        out = []
        for k, members in groups.items():
            if len(members) >= min_count:
                out.append({
                    "level": level, "sub_industry": k, "sector": members[0].get("sector"),
                    "count": len(members), "tickers": [m["ticker"] for m in members],
                    "avg_ret_12_1m_pct": round(sum(float(m.get("ret_12_1m_pct") or 0) for m in members) / len(members), 1),
                })
        out.sort(key=lambda x: (-x["count"], -x["avg_ret_12_1m_pct"]))
        return out

    return (_bucket("SUB_INDUSTRY") or _bucket("SECTOR"))[:6]


def compute_rs_core_portfolio(
    top_k: int = TOP_K_CORE,
    max_per_sector: int = MAX_PER_SECTOR,
    target_vol: float = TARGET_VOL_ANNUAL,
    force: bool = False,
) -> Dict[str, Any]:
    """Compute live Top-K Sector-Capped Inverse-Vol RS Leaders + SPY RV20 Vol-Target Exposure."""
    global _CORE_CACHE
    ck = (int(top_k), int(max_per_sector or 0), round(float(target_vol), 4))
    now = time.time()
    if not force and _CORE_CACHE[0] == ck and _CORE_CACHE[2] and (now - _CORE_CACHE[1]) < _CORE_CACHE_TTL:
        return _CORE_CACHE[2]

    bars, sec_map = _load_merged_bars_and_sectors()
    spy = bars.get("SPY")
    if not spy or len(spy.get("close", [])) < 260:
        return {"available": False, "reason": "Insufficient 1-year OHLCV history (run scripts/backtest_schwab_10y.py)"}

    spy_d = [str(x)[:10] for x in spy["date"]]
    spy_c = pd.Series([float(x) for x in spy["close"]], index=spy_d)
    spy_c = spy_c[~spy_c.index.duplicated(keep="last")]
    spy_ret = spy_c.pct_change().dropna()
    rv20 = float(spy_ret.tail(20).std() * math.sqrt(252)) if len(spy_ret) >= 20 else target_vol
    spy_px = float(spy_c.iloc[-1])
    spy_hi252 = float(spy_c.tail(252).max())
    spy_dd_52w = (spy_px / spy_hi252 - 1.0) * 100.0 if spy_hi252 > 0 else 0.0
    dd_tranche = 3 if spy_dd_52w <= -16.0 else (2 if spy_dd_52w <= -10.0 else (1 if spy_dd_52w <= -6.0 else 0))
    spy_ema20 = float(spy_c.ewm(span=20, adjust=False).mean().iloc[-1])
    spy_sma50 = float(spy_c.rolling(50).mean().iloc[-1])
    spy_sma200 = float(spy_c.rolling(200).mean().iloc[-1])
    spy_bull_20 = spy_px > spy_ema20
    spy_bull_200 = spy_px > spy_sma200

    vol_scale = min(1.0, max(0.35, target_vol / max(rv20, 0.05)))
    if not spy_bull_200 and rv20 > target_vol:
        vol_scale = min(vol_scale, 0.50)

    dr_map = _latest_dr_verdicts(max_age_days=30)
    candidates: List[Dict[str, Any]] = []
    sale_candidates: List[Dict[str, Any]] = []
    universe_syms = sorted(sec_map.keys()) if sec_map else sorted(k for k in bars if k not in ("SPY", "QQQ", "IWM", "DIA", "^VIX"))

    for sym in universe_syms:
        b = bars.get(sym)
        if not b or len(b.get("close", [])) < 255:
            continue
        cs = pd.Series([float(x) for x in b["close"]], dtype=np.float64)
        if len(cs) < 253 or cs.iloc[-1] <= 0:
            continue
        px = float(cs.iloc[-1])
        rets = cs.pct_change()
        # Clean unadjusted split jumps BEFORE computing SMAs & momentum so a prior split never skews SMA50/SMA200!
        rets = rets.where((rets > -0.60) & (rets < 1.00), 0.0)
        norm = (1.0 + rets.fillna(0.0)).cumprod()
        if norm.iloc[-1] <= 0 or norm.iloc[-252] <= 0 or norm.iloc[-126] <= 0:
            continue
        clean_px = norm * (px / float(norm.iloc[-1]))
        s50 = float(clean_px.tail(50).mean())
        s200 = float(clean_px.tail(200).mean())
        s200_prev = float(clean_px.iloc[-220:-20].mean()) if len(clean_px) >= 220 else s200
        hi60 = float(clean_px.tail(60).max())
        dd60_pct = (px / hi60 - 1.0) * 100.0 if hi60 > 0 else 0.0
        m12_1 = float(norm.iloc[-21] / norm.iloc[-252] - 1.0)
        m6_0 = float(norm.iloc[-1] / norm.iloc[-126] - 1.0)
        v60 = float(rets.tail(60).std())
        if not (math.isfinite(m12_1) and math.isfinite(m6_0) and math.isfinite(v60) and v60 > 0.005):
            continue
        dr_info = dr_map.get(sym) or {}
        ver = dr_info.get("verdict", "")
        veto = dr_info.get("veto", "")
        is_vetoed = any(k in ver for k in ("SKIP", "CUT", "REJECT", "STAND_ASIDE")) or veto in ("HARD_FUNDAMENTAL", "EVENT_RISK")

        # Secular Drawdown-Sale candidate: strong 12m leader (>=+20%), rising 200 SMA, pulled back -7% to -25% off 60d high
        if not is_vetoed and s200 > 0 and s200 >= s200_prev * 0.995 and px >= s200 * 0.94 and m12_1 >= 0.20 and -25.0 <= dd60_pct <= -7.0:
            sale_candidates.append({
                "ticker": sym, "sector": sec_map.get(sym, "Other"), "price": round(px, 2),
                "sma200": round(s200, 2), "pullback_60d_pct": round(dd60_pct, 1),
                "ret_12_1m_pct": round(m12_1 * 100.0, 1), "sale_score": round(m12_1 / v60, 2),
                "dr_date": dr_info.get("date"), "dr_verdict": ver or None,
            })

        if not (px > s50 > s200 and s200 > 0):
            continue
        score = (0.5 * m12_1 + 0.5 * m6_0) / v60
        candidates.append({
            "ticker": sym,
            "sector": sec_map.get(sym, "Other"),
            "price": round(px, 2),
            "sma50": round(s50, 2),
            "sma200": round(s200, 2),
            "ret_12_1m_pct": round(m12_1 * 100.0, 1),
            "ret_6m_pct": round(m6_0 * 100.0, 1),
            "vol_60d_ann_pct": round(v60 * math.sqrt(252) * 100.0, 1),
            "rs_score": round(score, 2),
            "inv_vol": 1.0 / v60,
            "dr_date": dr_info.get("date"),
            "dr_verdict": ver or None,
            "dr_vetoed": is_vetoed,
        })

    candidates.sort(key=lambda x: x["rs_score"], reverse=True)

    selected: List[Dict[str, Any]] = []
    vetoed_swaps: List[Dict[str, Any]] = []
    sec_counts: Dict[str, int] = {}
    for c in candidates:
        sec = c["sector"]
        if max_per_sector and sec_counts.get(sec, 0) >= max_per_sector:
            continue
        if c["dr_vetoed"]:
            if len(vetoed_swaps) < 6:
                vetoed_swaps.append({"ticker": c["ticker"], "sector": sec, "rs_score": c["rs_score"], "verdict": c["dr_verdict"]})
            continue
        selected.append(c)
        sec_counts[sec] = sec_counts.get(sec, 0) + 1
        if len(selected) >= top_k:
            break

    inv_sum = sum(x["inv_vol"] for x in selected) or 1.0
    core_eff_budget = CORE_BARBELL_WEIGHT * vol_scale  # e.g. 70% * 0.50 = 35% of NLV when RV20=32%
    for rank_i, item in enumerate(selected, 1):
        raw_w = item.pop("inv_vol") / inv_sum
        item["rank"] = rank_i
        item["core_weight_pct"] = round(raw_w * 100.0, 2)
        item["portfolio_weight_pct"] = round(raw_w * core_eff_budget * 100.0, 2)
        item["trail_exit_rule"] = f"Monthly rebalance or Close < 50 SMA (${item['sma50']:.2f})"

    sale_candidates.sort(key=lambda x: x["sale_score"], reverse=True)
    sale_selected: List[Dict[str, Any]] = []
    sale_sec_cnt: Dict[str, int] = {}
    for sc in sale_candidates:
        s_sec = sc["sector"]
        if sale_sec_cnt.get(s_sec, 0) >= 3:
            continue
        sale_selected.append(sc)
        sale_sec_cnt[s_sec] = sale_sec_cnt.get(s_sec, 0) + 1
        if len(sale_selected) >= 10:
            break

    tact_invested_pct = round(TACTICAL_BARBELL_WEIGHT * 100.0, 1) if spy_bull_20 else 0.0
    dd_accum_pct = round(TACTICAL_BARBELL_WEIGHT * (dd_tranche / 3.0) * 100.0, 1) if (not spy_bull_20 and dd_tranche > 0) else 0.0
    core_invested_pct = round(core_eff_budget * 100.0, 1)
    cash_reserve_pct = round(max(0.0, 100.0 - core_invested_pct - tact_invested_pct - dd_accum_pct), 1)

    _sreg = spy_regime() or {}
    res = {
        "available": True,
        "as_of_date": str(spy_c.index[-1]),
        "regime": {
            "spy_regime_phase": _sreg.get("phase"),
            "swing_gate_open": _sreg.get("swing_gate_open"),
            "spy_price": round(spy_px, 2),
            "spy_52w_high": round(spy_hi252, 2),
            "spy_dd_52w_pct": round(spy_dd_52w, 2),
            "dd_tranche_level": dd_tranche,
            "spy_ema20": round(spy_ema20, 2),
            "spy_sma50": round(spy_sma50, 2),
            "spy_sma200": round(spy_sma200, 2),
            "spy_above_ema20": spy_bull_20,
            "spy_above_sma200": spy_bull_200,
            "spy_rv20_pct": round(rv20 * 100.0, 1),
            "target_vol_pct": round(target_vol * 100.0, 1),
            "vol_scale": round(vol_scale, 3),
        },
        "barbell": {
            "core_target_pct": round(CORE_BARBELL_WEIGHT * 100.0, 1),
            "core_vol_scaled_pct": core_invested_pct,
            "tactical_active_pct": tact_invested_pct,
            "dd_accum_active_pct": dd_accum_pct,
            "dd_tranche_level": dd_tranche,
            "cash_reserve_pct": cash_reserve_pct,
            "posture_note": (
                f"SPY {spy_dd_52w:+.1f}% off 52w high -> Drawdown Tranche {dd_tranche}/3 ({dd_accum_pct:.1f}% NLV unlocked, no tight stop)"
                if dd_tranche > 0 and not spy_bull_20
                else f"RV20={rv20*100:.1f}% -> Core {core_invested_pct:.1f}% NLV; Tactical {tact_invested_pct:.1f}%"
            ),
        },
        "sector_counts": sec_counts,
        "leaders": selected,
        "drawdown_sale_leaders": sale_selected,
        "vetoed_swaps": vetoed_swaps,
        "stealth_clusters": _sub_industry_clusters(selected, sale_selected),
        "qualified_universe_count": len(candidates),
        "backtest_10y": {
            "period": "2017-12 -> 2026-11 (70% IS / 30% OOS, 495 SPX, 1.0x unlevered, 10 bps cost)",
            "rs_core_vt16_cagr": 20.10, "rs_core_vt16_dd": -20.7, "rs_core_vt16_sharpe": 1.15,
            "barbell_70_30_cagr": 17.63, "barbell_70_30_dd": -15.1, "barbell_70_30_sharpe": 1.25, "barbell_70_30_calmar": 1.17,
            "dd_accum_cagr": 23.19, "dd_accum_dd": -28.4, "dd_accum_sharpe": 1.22, "dd_accum_oos_cagr": 21.00,
            "spy_cagr": 14.23, "spy_dd": -33.7, "ew500_cagr": 16.76,
        },
    }
    _CORE_CACHE = (ck, now, res)
    return res


def queue_rs_core_for_research(max_queue: int = 8) -> Dict[str, Any]:
    """Queue unresearched Top-15 RS Core leaders into Deep Research so the Judge vets fundamental landmines."""
    port = compute_rs_core_portfolio(force=True)
    if not port.get("available"):
        return {"queued": [], "reason": port.get("reason")}
    from src.tracking.alert_db import queue_for_research
    today = port["as_of_date"]
    queued: List[str] = []
    seen_q: set = set()
    # In a drawdown (tranche >= 1), prioritize Drawdown-Sale secular leaders first, then RS-Core leaders
    pool = (list(port.get("drawdown_sale_leaders") or []) + list(port.get("leaders") or [])) if (port.get("regime", {}).get("dd_tranche_level") or 0) > 0 else (list(port.get("leaders") or []) + list(port.get("drawdown_sale_leaders") or []))
    for row in pool:
        tk = row["ticker"]
        if tk in seen_q or row.get("dr_date"):
            continue
        seen_q.add(tk)
        if len(queued) >= max_queue:
            break
        is_sale = "pullback_60d_pct" in row
        ok = queue_for_research(
            symbol=tk,
            date_str=today,
            setup="DRAWDOWN_ACCUM_CORE" if is_sale else "RS_LEADER_CORE",
            source="rs_core",
            reason=(
                f"Drawdown Sale ({row['sector']}): {row['pullback_60d_pct']:+.1f}% off 60d hi, 12-1m +{row['ret_12_1m_pct']:.1f}%"
                if is_sale
                else f"70% RS-Core #{row.get('rank')} ({row['sector']}): 12-1m {row['ret_12_1m_pct']:+.1f}%, score {row.get('rs_score')}"
            ),
        )
        if ok:
            queued.append(tk)
    return {"queued": queued, "count": len(queued), "as_of_date": today}
