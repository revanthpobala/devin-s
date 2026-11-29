"""
Suggested trades, trade auditing, superforecasting calibration, and live options spread calculations.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, date
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from src import config
from src.ui.routes.status import get_company_names_dict
from src.ui.state import get_db

logger = logging.getLogger("ui_server")
router = APIRouter(tags=["trades"])

_SUGGESTED_CACHE: dict = {}
_SUGGESTED_CACHE_TTL = 30  # 30 seconds


def _safe_int(val, default):
    try:
        return int(val)
    except Exception:
        return default

def _safe_str(val, default=""):
    if val is None or not isinstance(val, (str, int, float)):
        return default
    return str(val)

@router.get("/api/trades/audit")
def get_trades_audit(
    tab: str = Query("ALL"),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=200),
    window: int = Query(100, ge=0, le=5000),
    primary_only: bool = Query(False),
    sort: str = Query("date_desc"),
):
    """Returns the pre-computed suggested trades audit trail, tab counts, and summary from SQLite."""
    try:
        from src.tracking.suggested_trades_auditor import get_audit_summary
        page_val = _safe_int(page, 1)
        page_size_val = _safe_int(page_size, 10)
        window_val = _safe_int(window, 100)
        tab_val = _safe_str(tab, "ALL")
        search_val = _safe_str(search, "") if search else None
        prim_val = bool(primary_only) if isinstance(primary_only, bool) else False
        sort_val = _safe_str(sort, "date_desc")
        return get_audit_summary(
            tab=tab_val,
            search=search_val,
            page=page_val,
            page_size=page_size_val,
            window=window_val,
            force_sync=False,
            primary_only=prim_val,
            sort=sort_val,
        )
    except Exception as e:
        logger.error(f"Error in get_trades_audit: {e}", exc_info=True)
        return {"success": False, "error": str(e), "summary": {}, "trades": [], "pagination": {}}


@router.post("/api/trades/audit/evaluate")
def evaluate_trades_audit(
    window: int = Query(100, ge=0, le=5000),
):
    """Triggers on-demand evaluation of suggested trades against live quotes and updates SQLite."""
    try:
        from src.tracking.suggested_trades_auditor import evaluate_all_suggested_trades, _AUDIT_CACHE
        result = evaluate_all_suggested_trades(refresh_quotes=True, window=window)
        _AUDIT_CACHE.clear()
        _SUGGESTED_CACHE.clear()
        return {"success": True, "message": f"Successfully evaluated live quotes on demand for last {window} trades.", **result}
    except Exception as e:
        logger.error(f"Error in evaluate_trades_audit: {e}", exc_info=True)
        return {"success": False, "error": str(e), "summary": {}, "trades": []}


@router.post("/api/trades/suggestions/evaluate")
def evaluate_suggestions_endpoint():
    """Triggers on-demand honest 21-bar R scoring for all suggestions."""
    try:
        from src.tracking.suggestion_scorer import evaluate_all_suggestions
        result = evaluate_all_suggestions()
        return {"success": True, **result}
    except Exception as e:
        logger.error(f"Error in evaluate_suggestions_endpoint: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@router.get("/api/trades/rs-core")
def get_rs_core_endpoint(force: bool = Query(False)):
    """Live 70/30 Barbell: Sector-capped Inverse-Vol RS Leaders + SPY RV20 Vol-Target Exposure."""
    try:
        from src.screener.rs_core_engine import compute_rs_core_portfolio
        return {"success": True, **compute_rs_core_portfolio(force=bool(force))}
    except Exception as e:
        logger.error(f"Error in get_rs_core_endpoint: {e}", exc_info=True)
        return {"success": False, "available": False, "error": str(e)}


@router.post("/api/trades/rs-core/queue-research")
def queue_rs_core_research_endpoint(max_queue: int = Query(8, ge=1, le=20)):
    """Queue unresearched Top-15 RS-Core leaders into Deep Research for fundamental landmine vetting."""
    try:
        from src.screener.rs_core_engine import queue_rs_core_for_research, _CORE_CACHE
        import src.screener.rs_core_engine as _rce
        out = queue_rs_core_for_research(max_queue=int(max_queue))
        _rce._CORE_CACHE = ((0, 0, 0.0), 0.0, {})
        return {"success": True, **out}
    except Exception as e:
        logger.error(f"Error in queue_rs_core_research_endpoint: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@router.get("/api/trades/pattern-lab")
def get_pattern_lab_endpoint(sweep: bool = Query(False)):
    """Read-only Research Lab view: Stop-Out Attribution, ATR Sweep, and Market-Relative Pattern Miner."""
    _ck = f"pattern_lab:{int(bool(sweep))}"
    _now = time.time()
    if _ck in _SUGGESTED_CACHE and (_now - _SUGGESTED_CACHE[_ck][0]) < 60.0:
        return _SUGGESTED_CACHE[_ck][1]
    try:
        import io
        from contextlib import redirect_stdout
        from src.tracking import pattern_miner, research_scorecard

        reanalysis = research_scorecard.reanalyze(include_sweep=bool(sweep))
        with redirect_stdout(io.StringIO()):
            patterns = pattern_miner.report(limit=25)
        try:
            from src.tracking import outcome_attribution

            attribution = outcome_attribution.summary(limit=400)
        except Exception as e_att:
            attribution = {"error": str(e_att)}
        payload = {"success": True, "reanalyze": reanalysis, "patterns": patterns, "attribution": attribution}
        _SUGGESTED_CACHE[_ck] = (_now, payload)
        return payload
    except Exception as e:
        logger.error(f"Error in get_pattern_lab_endpoint: {e}", exc_info=True)
        return {"success": False, "error": str(e), "reanalyze": {}, "patterns": []}


@router.get("/api/trades/benchmark-curve")
def get_benchmark_curve_endpoint():
    """Schwab-style cumulative % return series for Research Books vs SPY, QQQ, IWM, DIA (5m cached)."""
    _ck = "benchmark_curve"
    _now = time.time()
    if _ck in _SUGGESTED_CACHE and (_now - _SUGGESTED_CACHE[_ck][0]) < 300.0:
        return _SUGGESTED_CACHE[_ck][1]
    try:
        import concurrent.futures
        from src.tracking.db_locks import no_lock, readonly_connection
        from src.tracking.execution_validator import get_bars_since_date

        db_p = config.research_watch_db_path()
        short_rows = []
        opt_contribs: dict = {}
        sh_contribs: dict = {}
        short_contribs: dict = {}
        with no_lock, readonly_connection(db_p, timeout=2.0) as conn:
            picks = [(r[0].upper(), str(r[1])[:10]) for r in conn.execute(
                "SELECT ticker, MIN(date) FROM suggestions WHERE (source = 'contract' OR gate_status = 'PASS') "
                "AND COALESCE(side, 'LONG') = 'LONG' AND date >= '2026-09-01' GROUP BY UPPER(ticker)").fetchall() if r[0] and r[1]]
            opt_raw = conn.execute(
                "SELECT ticker, exit_date, date, r_multiple, side FROM suggested_trades_audit "
                "WHERE trade_type = 'OPTIONS' AND r_multiple IS NOT NULL AND date >= '2026-09-01'").fetchall()
            opt_rows = [(str(r[1] or r[2])[:10], float(r[3])) for r in opt_raw]
            for tk, ex_d, sig_d, rv, sd in opt_raw:
                opt_contribs.setdefault(str(ex_d or sig_d)[:10], []).append(
                    {"ticker": str(tk).upper(), "side": str(sd or "LONG").upper(), "r": round(float(rv), 2), "ret_pct": round(float(rv) * 0.5, 2), "book": "options_r"})
            sh_raw = conn.execute(
                "SELECT ticker, exit_date, date, r_net, side FROM suggestions "
                "WHERE gate_status = 'PASS' AND source != 'rule' AND COALESCE(scorer_version, 0) >= 2 "
                "AND r_net IS NOT NULL AND date >= '2026-09-01'").fetchall()
            sh_rows = [(str(r[1] or r[2])[:10], float(r[3])) for r in sh_raw]
            for tk, ex_d, sig_d, rv, sd in sh_raw:
                sh_contribs.setdefault(str(ex_d or sig_d)[:10], []).append(
                    {"ticker": str(tk).upper(), "side": str(sd or "LONG").upper(), "r": round(float(rv), 2), "ret_pct": round(float(rv) * 0.5, 2), "book": "gated_r"})
            try:
                sr_raw = conn.execute(
                    "SELECT ticker, date, r_short_limit FROM research_pattern_lab "
                    "WHERE LOWER(COALESCE(chosen_side,''))='short' AND r_short_limit IS NOT NULL AND date >= '2026-09-01'"
                ).fetchall()
                short_rows = [(str(r[1])[:10], float(r[2])) for r in sr_raw]
                for tk, sig_d, rv in sr_raw:
                    short_contribs.setdefault(str(sig_d)[:10], []).append(
                        {"ticker": str(tk).upper(), "side": "SHORT", "r": round(float(rv), 2), "ret_pct": round(float(rv) * 0.5, 2), "book": "shorts_r"})
            except Exception:
                short_rows = []

        # Pure Deep Research Approved dossiers (reports/202*/*_watch_levels.json with ENTER/ARMED),
        # separated cleanly from the 393 mechanical rsi2_scan rows in `picks`.
        dr_approved_picks = []
        try:
            import os
            from pathlib import Path
            rep_root = config.BASE_DIR / "reports"
            if rep_root.exists():
                seen_dr = {}
                for d_entry in os.scandir(rep_root):
                    if not d_entry.is_dir() or d_entry.name < "2026-09-01":
                        continue
                    for f_entry in os.scandir(d_entry.path):
                        if f_entry.name.endswith("_watch_levels.json"):
                            tk_d = f_entry.name[:-18].upper()
                            try:
                                jd = json.loads(Path(f_entry.path).read_text(encoding="utf-8"))
                                vd = str(jd.get("verdict") or "").upper().strip()
                                sd_d = str(jd.get("side") or "LONG").upper().strip()
                                if sd_d == "LONG" and (vd.startswith("ENTER") or vd == "ARMED"):
                                    if tk_d not in seen_dr or d_entry.name < seen_dr[tk_d]:
                                        seen_dr[tk_d] = d_entry.name
                            except Exception:
                                continue
                dr_approved_picks = sorted(seen_dr.items())
        except Exception:
            dr_approved_picks = []

        start_d = min([d for _, d in picks] or ["2026-10-30"])
        idx_syms = ("SPY", "QQQ", "IWM", "DIA")
        all_syms = sorted(set(idx_syms) | {tk for tk, _ in picks} | {tk for tk, _ in dr_approved_picks})

        # Check on-disk bar cache FIRST (0.2s for 712 symbols, zero network/SMB stalls); fall back
        # to get_bars_since_date only for symbols not present in the cache (and in tests where cache is absent).
        _pkl_bars: dict = {}
        try:
            from src.tracking.alert_setups import _tracking_dir, _unpickle_compat
            _vp = _tracking_dir() / "alert_bars_v2.pkl"
            if _vp.exists():
                _pkl_bars = _unpickle_compat(_vp.read_bytes()).get("bars") or {}
        except Exception:
            _pkl_bars = {}

        def _closes(sym: str):
            sb = _pkl_bars.get(sym)
            if isinstance(sb, dict) and "date" in sb and "close" in sb and sb["date"]:
                return sym, {str(d)[:10]: float(c) for d, c in zip(sb["date"], sb["close"]) if float(c or 0) > 0}
            # When the on-disk bar cache is populated (712 symbols), avoid firing 40+ blocking network calls
            # for uncached tail tickers on cold load (still fetch index ETFs or when cache is absent in tests).
            if len(_pkl_bars) > 50 and sym not in idx_syms:
                return sym, {}
            df = get_bars_since_date(sym, start_d)
            if df is not None and not df.empty:
                lc = {c.lower(): c for c in df.columns}
                col = lc.get("close")
                if col:
                    return sym, {str(i)[:10]: float(row[col]) for i, row in df.iterrows() if float(row[col] or 0) > 0}
            return sym, {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            cmap = dict(pool.map(_closes, all_syms))

        dates = sorted(d for d in (cmap.get("SPY") or {}) if d >= start_d)
        if len(dates) < 2:
            return {"success": False, "reason": "insufficient index bars", "dates": []}

        # Compute SPY > 20-EMA regime flag per date (warmed from any pre-start_d SPY bars in cmap)
        spy_all = sorted((d, c) for d, c in (cmap.get("SPY") or {}).items() if c > 0)
        _ema = None
        _bull_by_d: dict = {}
        for d_s, c_s in spy_all:
            _ema = c_s if _ema is None else (c_s - _ema) * (2.0 / 21.0) + _ema
            _bull_by_d[d_s] = bool(c_s > _ema)
        regime_bull = [_bull_by_d.get(d, True) for d in dates]

        def _idx_curve(sym: str):
            cs = cmap.get(sym) or {}
            base = next((cs[d] for d in dates if d in cs), None)
            if not base:
                return [0.0] * len(dates)
            last = base
            out = []
            for d in dates:
                last = cs.get(d, last)
                out.append(round((last / base - 1.0) * 100.0, 2))
            return out

        # Out-of-sample equal-weight daily hold return on Deep Research picks entered strictly before d_t,
        # plus per-day top movers so clicking any date on the chart drills into the exact names.
        eq = 1.0
        picks_curve = [0.0]
        picks_daily_ret: dict = {}
        daily_contributors: dict = {}
        for i in range(1, len(dates)):
            d_prev, d_cur = dates[i - 1], dates[i]
            rets = []
            movers = []
            for tk, sig_d in picks:
                if sig_d >= d_cur:
                    continue
                cs = cmap.get(tk) or {}
                if d_prev in cs and d_cur in cs and cs[d_prev] > 0:
                    r_d = cs[d_cur] / cs[d_prev] - 1.0
                    rets.append(r_d)
                    movers.append({"ticker": tk, "side": "LONG", "ret_pct": round(r_d * 100.0, 2), "book": "picks_hold"})
            if rets:
                day_r = sum(rets) / len(rets)
                picks_daily_ret[d_cur] = day_r
                eq *= (1.0 + day_r)
                movers.sort(key=lambda x: abs(x["ret_pct"]), reverse=True)
                daily_contributors[d_cur] = movers[:6]
            picks_curve.append(round((eq - 1.0) * 100.0, 2))

        def _r_curve(rows_r, risk_pct: float = 0.005):
            by_d: dict = {}
            for d_r, rv in rows_r:
                slot = max((x for x in dates if x <= d_r), default=dates[-1])
                by_d[slot] = by_d.get(slot, 0.0) + rv * risk_pct
            eq_r = 1.0
            out = []
            for i, d in enumerate(dates):
                if i > 0 and d in by_d:
                    eq_r = max(0.1, eq_r * (1.0 + by_d[d]))
                out.append(round((eq_r - 1.0) * 100.0, 2))
            return out

        # Combined Regime-Switched Research Book: PASS picks on SPY > 20 EMA days, Bear-Regime Shorts on
        # SPY <= 20 EMA days (and 4.5% annualized risk-free accrual on idle bear days without short fills).
        short_by_d: dict = {}
        for d_r, rv in short_rows:
            slot = max((x for x in dates if x <= d_r), default=dates[-1])
            short_by_d[slot] = short_by_d.get(slot, 0.0) + rv * 0.005
        eq_rs = 1.0
        eq_cg = 1.0
        regime_curve = [0.0]
        cash_gated_curve = [0.0]
        rf_daily = 0.045 / 252.0
        for i in range(1, len(dates)):
            d_cur = dates[i]
            # Strictly causal: use prior close's SPY > 20 EMA state (regime_bull[i - 1]), NEVER end-of-day i!
            if regime_bull[i - 1]:
                day_r = picks_daily_ret.get(d_cur, rf_daily)
                day_cg = day_r
            else:
                day_r = short_by_d.get(d_cur, rf_daily)
                day_cg = rf_daily
            eq_rs = max(0.1, eq_rs * (1.0 + day_r))
            eq_cg = max(0.1, eq_cg * (1.0 + day_cg))
            regime_curve.append(round((eq_rs - 1.0) * 100.0, 2))
            cash_gated_curve.append(round((eq_cg - 1.0) * 100.0, 2))

        # Out-of-sample equal-weight curve on PURE Deep Research Approved (ENTER / ARMED) dossiers
        dr_curve = [0.0]
        if dr_approved_picks:
            eq_dr = 1.0
            for i in range(1, len(dates)):
                d_prev, d_cur = dates[i - 1], dates[i]
                d_pairs = [
                    (tk, cmap[tk][d_cur] / cmap[tk][d_prev] - 1.0)
                    for tk, sig_d in dr_approved_picks
                    if sig_d < d_cur and tk in cmap and d_prev in cmap[tk] and d_cur in cmap[tk] and cmap[tk][d_prev] > 0
                ]
                if d_pairs:
                    eq_dr *= (1.0 + sum(v for _, v in d_pairs) / len(d_pairs))
                    d_pairs.sort(key=lambda x: abs(x[1]), reverse=True)
                    daily_contributors.setdefault(d_cur, []).extend(
                        [{"ticker": tk, "side": "LONG", "ret_pct": round(v * 100.0, 2), "book": "dr_approved"} for tk, v in d_pairs[:6]]
                    )
                dr_curve.append(round((eq_dr - 1.0) * 100.0, 2))

        # Strictly causal 70/30 Barbell curve (70% Sector-Capped Inverse-Vol RS Leaders w/ SPY RV20 throttle
        # + 30% Tactical SPY>20EMA sweep, charging 5 bps per-side turnover cost) over `dates`
        barbell_curve = None
        dd_accum_curve = None
        try:
            import math
            import pandas as _pd
            from src.screener.rs_core_engine import _load_merged_bars_and_sectors, TARGET_VOL_ANNUAL, TOP_K_CORE, MAX_PER_SECTOR
            _m_bars, _sec_m = _load_merged_bars_and_sectors()
            if _sec_m and "SPY" in _m_bars and len(_m_bars["SPY"].get("close", [])) >= 260:
                _spy_b = _m_bars["SPY"]
                _spy_raw = _pd.Series([float(x) for x in _spy_b["close"]], index=[str(x)[:10] for x in _spy_b["date"]])
                _spy_s = _spy_raw[~_spy_raw.index.duplicated(keep="last")]
                _all_d = list(_spy_s.index)
                _spy_r = _spy_s.pct_change().fillna(0.0)
                _spy_dd = (_spy_s / _spy_s.rolling(252).max() - 1.0) * 100.0
                _rv20 = _spy_r.rolling(20).std() * math.sqrt(252)
                _s200_spy = _spy_s.rolling(200).mean()
                _ser_map = {}
                for _s in _sec_m:
                    if _s in _m_bars and _m_bars[_s].get("date") and _m_bars[_s].get("close"):
                        _sr = _pd.Series(_m_bars[_s]["close"], index=[str(x)[:10] for x in _m_bars[_s]["date"]], dtype=float)
                        _ser_map[_s] = _sr[~_sr.index.duplicated(keep="last")]
                _px_df = _pd.DataFrame(_ser_map, index=_all_d).ffill()
                _ret_df = _px_df.pct_change()
                _ret_cl = _ret_df.where((_ret_df > -0.60) & (_ret_df < 1.00), 0.0)
                _px_cl = (1.0 + _ret_cl.fillna(0.0)).cumprod()
                _s50 = _px_cl.rolling(50).mean()
                _s200 = _px_cl.rolling(200).mean()
                _s200_prev = _s200.shift(20)
                _hi60 = _px_cl.rolling(60).max()
                _m12 = _px_cl.shift(21) / _px_cl.shift(252) - 1.0
                _m6 = _px_cl / _px_cl.shift(126) - 1.0
                _v60 = _ret_cl.rolling(60).std()
                _eq_bb, _eq_dd = 1.0, 1.0
                _bb_vals, _dd_vals = [0.0], [0.0]
                _cur_w: dict = {}
                _sale_w: dict = {}
                _sale_lvl = 0
                _cur_sc = 1.0
                for _i in range(1, len(dates)):
                    _dp, _dc = dates[_i - 1], dates[_i]
                    _prev_eff = {_s: _w * _cur_sc for _s, _w in _cur_w.items()}
                    _prev_raw_w = dict(_cur_w)
                    if (_dc[:7] != _dp[:7] or _i == 1) and _dp in _px_cl.index:
                        _ok = (_px_cl.loc[_dp] > _s50.loc[_dp]) & (_px_cl.loc[_dp] > _s200.loc[_dp]) & (_s50.loc[_dp] > _s200.loc[_dp]) & _m12.loc[_dp].notna() & _m6.loc[_dp].notna() & (_v60.loc[_dp] > 0.005)
                        _sc_s = ((0.5 * _m12.loc[_dp] + 0.5 * _m6.loc[_dp]) / _v60.loc[_dp])[_ok].sort_values(ascending=False)
                        _pks, _scnt = [], {}
                        for _sym in _sc_s.index:
                            _sec = _sec_m.get(_sym, "Other")
                            if _scnt.get(_sec, 0) >= MAX_PER_SECTOR:
                                continue
                            _pks.append(_sym)
                            _scnt[_sec] = _scnt.get(_sec, 0) + 1
                            if len(_pks) >= TOP_K_CORE:
                                break
                        if _pks:
                            _iv = [1.0 / float(_v60.loc[_dp, _sym]) for _sym in _pks]
                            _ivs = sum(_iv)
                            _cur_w = {_sym: _w / _ivs for _sym, _w in zip(_pks, _iv)}
                    if (_i % 5 == 1) and _dp in _rv20.index:
                        _rv = float(_rv20.loc[_dp]) if _pd.notna(_rv20.loc[_dp]) and _rv20.loc[_dp] > 0.05 else TARGET_VOL_ANNUAL
                        _cur_sc = min(1.0, max(0.35, TARGET_VOL_ANNUAL / _rv))
                        if _spy_s.loc[_dp] < _s200_spy.loc[_dp] and _rv > TARGET_VOL_ANNUAL:
                            _cur_sc = min(_cur_sc, 0.50)
                    _eff = {_s: _w * _cur_sc for _s, _w in _cur_w.items()}
                    _turn = sum(abs(_eff.get(_s, 0.0) - _prev_eff.get(_s, 0.0)) for _s in set(_eff) | set(_prev_eff)) if _i > 1 else sum(_eff.values())
                    _turn_full = sum(abs(_cur_w.get(_s, 0.0) - _prev_raw_w.get(_s, 0.0)) for _s in set(_cur_w) | set(_prev_raw_w)) if _i > 1 else sum(_cur_w.values())
                    _cost = _turn * 0.0005
                    _cost_full = _turn_full * 0.0005
                    _r_core, _r_core_full = rf_daily - _cost, rf_daily - _cost_full
                    if _dc in _ret_cl.index and _eff:
                        _rr = _ret_cl.loc[_dc]
                        _r_core = sum(_w * float(_rr.get(_s, 0.0)) for _s, _w in _eff.items()) + (1.0 - _cur_sc) * rf_daily - _cost
                        _r_core_full = sum(_w * float(_rr.get(_s, 0.0)) for _s, _w in _cur_w.items()) - _cost_full
                        _bb_mv = sorted([(_s, float(_rr.get(_s, 0.0)) * 100.0) for _s in _eff], key=lambda z: abs(z[1]), reverse=True)[:6]
                        daily_contributors.setdefault(_dc, []).extend(
                            [{"ticker": _tk, "side": "LONG", "ret_pct": round(_rv_p, 2), "book": "barbell_70_30"} for _tk, _rv_p in _bb_mv]
                        )
                    _r_tact = (float(_spy_r.loc[_dc]) if _dc in _spy_r.index else 0.0) if regime_bull[_i - 1] else rf_daily
                    _eq_bb *= (1.0 + 0.70 * _r_core + 0.30 * _r_tact)
                    _bb_vals.append(round((_eq_bb - 1.0) * 100.0, 2))

                    # Counter-cyclical 3-Tranche Drawdown Accumulation reserve leg (matching rs_core_engine: rising SMA200 + <=3/sector + 5bps cost)
                    _prev_sale_eff = {_s: _w * (_sale_lvl / 3.0) for _s, _w in _sale_w.items()}
                    _dd_now = float(_spy_dd.loc[_dp]) if (_dp in _spy_dd.index and _pd.notna(_spy_dd.loc[_dp])) else 0.0
                    _w_lvl = 3 if _dd_now <= -16.0 else (2 if _dd_now <= -10.0 else (1 if _dd_now <= -6.0 else 0))
                    if _dd_now > -2.5:
                        _sale_lvl, _sale_w = 0, {}
                    elif _w_lvl > _sale_lvl and _dp in _px_cl.index:
                        _sale_lvl = _w_lvl
                        _dd60 = (_px_cl.loc[_dp] / _hi60.loc[_dp] - 1.0) * 100.0
                        _ok_sl = (_px_cl.loc[_dp] >= _s200.loc[_dp] * 0.94) & (_s200.loc[_dp] >= _s200_prev.loc[_dp] * 0.995) & (_m12.loc[_dp] >= 0.20) & (_dd60 >= -25.0) & (_dd60 <= -7.0) & (_v60.loc[_dp] > 0.005)
                        _sc_sl = (_m12.loc[_dp] / _v60.loc[_dp])[_ok_sl].sort_values(ascending=False)
                        _p_sl, _sl_sec = [], {}
                        for _sym_s in _sc_sl.index:
                            _sec_s = _sec_m.get(_sym_s, "Other")
                            if _sl_sec.get(_sec_s, 0) >= 3:
                                continue
                            _p_sl.append(_sym_s)
                            _sl_sec[_sec_s] = _sl_sec.get(_sec_s, 0) + 1
                            if len(_p_sl) >= 10:
                                break
                        if _p_sl:
                            _sale_w = {_s: 1.0 / len(_p_sl) for _s in _p_sl}
                    _cur_sale_eff = {_s: _w * (_sale_lvl / 3.0) for _s, _w in _sale_w.items()}
                    _sale_cost = sum(abs(_cur_sale_eff.get(_s, 0.0) - _prev_sale_eff.get(_s, 0.0)) for _s in set(_cur_sale_eff) | set(_prev_sale_eff)) * 0.0005
                    if regime_bull[_i - 1] and _sale_lvl == 0:
                        _r_dd_res = _r_tact - _sale_cost
                    elif _sale_lvl > 0 and _sale_w and _dc in _ret_cl.index:
                        _dep = _sale_lvl / 3.0
                        _rr_d = _ret_cl.loc[_dc]
                        _r_dd_res = _dep * sum(_w * float(_rr_d.get(_s, 0.0)) for _s, _w in _sale_w.items()) + (1.0 - _dep) * rf_daily - _sale_cost
                    else:
                        _r_dd_res = rf_daily - _sale_cost
                    if _dc in _ret_cl.index:
                        _rr_m = _ret_cl.loc[_dc]
                        _dd_pool = set(_cur_w) | (set(_sale_w) if _sale_lvl > 0 else set())
                        _dd_mv = sorted([(_s, float(_rr_m.get(_s, 0.0)) * 100.0) for _s in _dd_pool], key=lambda z: abs(z[1]), reverse=True)[:6]
                        daily_contributors.setdefault(_dc, []).extend(
                            [{"ticker": _tk, "side": "LONG", "ret_pct": round(_rv_p, 2), "book": "dd_accum_barbell"} for _tk, _rv_p in _dd_mv]
                        )
                    _eq_dd *= (1.0 + 0.70 * _r_core_full + 0.30 * _r_dd_res)
                    _dd_vals.append(round((_eq_dd - 1.0) * 100.0, 2))
                barbell_curve = _bb_vals
                dd_accum_curve = _dd_vals
        except Exception as _e_bb:
            logger.debug(f"Barbell curve skip: {_e_bb}")

        books = {}
        if barbell_curve and len(barbell_curve) == len(dates):
            books["barbell_70_30"] = {"label": "🛡️ Defensive VT Barbell (10Y +17.6%/yr, -15% DD)", "values": barbell_curve, "n": TOP_K_CORE}
        if dd_accum_curve and len(dd_accum_curve) == len(dates):
            books["dd_accum_barbell"] = {"label": "🎁 3-Tranche Drawdown Accum (10Y +23.2%/yr)", "values": dd_accum_curve, "n": TOP_K_CORE}
        if dr_approved_picks:
            books["dr_approved"] = {"label": "🔬 Deep Research Approved (ENTER/ARMED)", "values": dr_curve, "n": len(dr_approved_picks)}
        books.update({
            "gated_r": {"label": "Stop-Managed Shares (0.5% Risk/R)", "values": _r_curve(sh_rows), "n": len(sh_rows)},
            "options_r": {"label": "Defined-Risk Options (0.5% Risk/R)", "values": _r_curve(opt_rows), "n": len(opt_rows)},
            "cash_gated": {"label": "Counterfactual: Hold Only After SPY >20EMA", "values": cash_gated_curve, "n": len(picks)},
            "picks_hold": {"label": "All Scans incl. RSI2 (Unstopped Hold)", "values": picks_curve, "n": len(picks)},
            "regime_switched": {"label": "Shadow: Longs >20EMA + Shorts ≤20EMA", "values": regime_curve, "n": len(picks) + len(short_rows)},
        })
        if short_rows:
            books["shorts_r"] = {"label": "Bear-Regime Shorts (Shadow)", "values": _r_curve(short_rows), "n": len(short_rows)}

        # Merge resolved options / shares / short contributors onto their trading date slot
        for src_map in (opt_contribs, sh_contribs, short_contribs):
            for d_r, items in src_map.items():
                slot = max((x for x in dates if x <= d_r), default=dates[-1])
                daily_contributors.setdefault(slot, []).extend(items[:6])

        payload = {
            "success": True,
            "start_date": dates[0],
            "end_date": dates[-1],
            "dates": dates,
            "regime_bull": regime_bull,
            "indexes": {s: _idx_curve(s) for s in idx_syms},
            "books": books,
            "daily_contributors": daily_contributors,
        }
        _SUGGESTED_CACHE[_ck] = (_now, payload)
        return payload
    except Exception as e:
        logger.error(f"Error in get_benchmark_curve_endpoint: {e}", exc_info=True)
        return {"success": False, "error": str(e), "dates": []}


from src.tracking import rr_config

_TIER_TONE = {"green": "green", "yellow": "yellow", "orange": "orange"}

_DEAD_WHY = {
    "INVALIDATED": "stop breached before the plan filled", "STOP_BREACHED": "stop breached", "STOPPED": "stopped out",
    "EXPIRED": "plan expired unfilled", "REJECTED_BY_GATE": "rejected by the R:R gate", "COMPLETED": "plan finished",
}


_ATR_CACHE: dict = {}


def _bars_atr(ticker):
    """ATR14 from daily bars when the plan carries none; cached per day."""
    from src.logic.level_validation import _compute_atr14_from_bars

    key = (ticker, time.strftime("%Y-%m-%d"))
    if key not in _ATR_CACHE:
        _ATR_CACHE[key] = _compute_atr14_from_bars(ticker, key[1])
    return _ATR_CACHE[key]


def _action_for(side, status, last, low, high, stop, t1, taken, filled, hit_target, hit_stop, gate_ok, gate_fails,
                opt_actionable=False, opt_summary=""):
    """One plain call per row: what to do now and why. Group is LIVE, DONE or DEAD for the filters."""
    def rr(px):
        if not (t1 and stop and px):
            return None
        if side == "SHORT":
            return round((px - t1) / (stop - px), 2) if t1 < px < stop else None
        return round((t1 - px) / (px - stop), 2) if t1 > px > stop else None
    rr_now = rr(last) if last else None
    out = _action_core(side, status, last, low, high, stop, t1, taken, filled, hit_target, hit_stop, gate_ok, gate_fails,
                       rr, rr_now, opt_actionable=opt_actionable, opt_summary=opt_summary)
    out["rr_top"] = rr(high) if high else None
    return out


def _action_core(side, status, last, low, high, stop, t1, taken, filled, hit_target, hit_stop, gate_ok, gate_fails, rr, rr_now,
                 opt_actionable=False, opt_summary=""):
    if side == "SHORT":
        if opt_actionable and not hit_stop and not hit_target:
            return {"label": "ACT", "group": "LIVE", "tone": "cyan",
                    "why": f"Defined-risk Put actionable: {opt_summary or 'see Put Spread in modal'} (SHADOW_SHORT — options only, no short shares).",
                    "rr_live": rr_now}
        return {"label": "NO EDGE", "group": "LIVE", "tone": "muted", "why": "Shorts measured no edge on shares: defined-risk puts only when actionable.", "rr_live": rr_now}
    if taken or filled:
        own = "yours" if taken else "the tracker's fill, not yours"
        if hit_target:
            return {"label": "TAKE PROFIT" if taken else "DONE", "group": "LIVE" if taken else "DONE", "tone": "cyan",
                    "why": f"T1 ${t1:.2f} reached ({own}): sell the planned share or trail the stop.", "rr_live": rr_now}
        if hit_stop:
            return {"label": "EXIT" if taken else "DEAD", "group": "LIVE" if taken else "DEAD", "tone": "red",
                    "why": f"Price ${last:.2f} is at or under the ${stop:.2f} stop ({own}).", "rr_live": None}
        left = f"R:R left {rr_now}" if rr_now else "past T1" if t1 and last and last >= t1 else "R:R n/a"
        return {"label": "HOLD" if taken else "TRACKING", "group": "LIVE", "tone": "cyan",
                "why": f"{own.capitalize()}: stop ${stop:.2f}, T1 ${t1:.2f}, {left}.", "rr_live": rr_now}
    if status == "MISSED_RUNAWAY":
        return {"label": "MISSED", "group": "DEAD", "tone": "red", "why": f"Ran past T1 ${t1:.2f} with no fill: do not chase.", "rr_live": None}
    if status in _DEAD_WHY:
        return {"label": "DEAD", "group": "DEAD", "tone": "red", "why": _DEAD_WHY[status].capitalize() + ".", "rr_live": None}
    if stop and last and ((side == "LONG" and last <= stop) or (side == "SHORT" and last >= stop)):
        return {"label": "DEAD", "group": "DEAD", "tone": "red", "why": f"Price ${last:.2f} breached the ${stop:.2f} stop before entry: thesis invalidated.", "rr_live": None}
    in_zone = bool(low and high and last and low <= last <= high)
    floor = rr_config.min_rr()
    tier = rr_config.tier(rr_now)
    if in_zone and gate_ok:
        return {"label": "ACT", "group": "LIVE", "tone": _TIER_TONE.get(tier, "green"),
                "why": f"In zone, R:R {rr_now} at market ({tier}, floor {floor}): buy limit, stop ${stop:.2f}, T1 ${t1:.2f}.", "rr_live": rr_now}
    if in_zone:
        hard = [g for g in gate_fails if "missing" not in g]
        if not hard and rr_now and rr_now >= floor:
            return {"label": "CHECK", "group": "LIVE", "tone": _TIER_TONE.get(tier, "amber"), "why": f"In zone, R:R {rr_now} at market, but fade and PB flags are not available for this plan: confirm on the chart Data Window before buying. Stop ${stop:.2f}, T1 ${t1:.2f}.", "rr_live": rr_now}
        why = hard[0] if hard else "R:R at market is under the floor"
        if why.startswith("stop width"):
            why += " (UNMEASURED floor: wider stops measured no better)"
        return {"label": "SKIP", "group": "LIVE", "tone": "orange" if tier == "orange" else "amber", "why": f"In zone but no trade: {why}.", "rr_live": rr_now}
    if opt_actionable and not hit_stop and not hit_target:
        return {"label": "ACT", "group": "LIVE", "tone": "cyan",
                "why": f"Defined-risk Call actionable now: {opt_summary or 'see Call Spread in modal'} (share limit rests at zone).",
                "rr_live": rr_now}
    top = rr(high) if high else None
    if last and low and last < low:
        return {"label": "WAIT", "group": "LIVE", "tone": "amber", "why": f"Below the ${low:.2f}-${high:.2f} zone: buy only on a reclaim.", "rr_live": rr_now}
    if top is not None and top >= floor:
        return {"label": "WAIT", "group": "LIVE", "tone": "amber", "why": f"Set a buy limit at the zone top ${high:.2f}: R:R {top} ({rr_config.tier(top)}) if filled there. Do not chase.", "rr_live": rr_now}
    return {"label": "SKIP", "group": "LIVE", "tone": "muted", "why": f"R:R only {top if top is not None else 'n/a'} at the zone top (floor {floor}): no trade unless the plan moves.", "rr_live": rr_now}


def _missed_reason(t, zstate):
    """Why a plan was missed: price traded into its zone (a fill was possible) or ran away from above without touching it."""
    low, high = t.get("entry_zone_low"), t.get("entry_zone_high")
    if not (low and high):
        return None
    band = [x for x in (zstate.get(t["ticker"], {}).get("touches") or []) if low * 0.99 <= x["p"] <= high * 1.003 and x["d"] >= (t.get("date") or "")]
    if band:
        d = max(x["d"] for x in band)
        return f"touched the zone on {d}; the entry was available and not taken"
    return "no touch of the zone recorded: it ran away from above (zone tracking only covers recent days)"


@router.post("/api/trades/decision")
def record_decision(data: dict):
    """Store your take, skip or reject next to what the system said at that moment."""
    from src.tracking import decision_log

    try:
        _SUGGESTED_CACHE.clear()
        return decision_log.record(int(data["id"]), str(data["ticker"]), str(data.get("date") or ""), str(data["decision"]),
                                   data.get("reason"), data.get("label"), data.get("rr"), data.get("spot"))
    except (KeyError, ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/trades/suggested")
def get_suggested_trades_endpoint():
    """Returns structured suggested trades from watch_targets with live PnL and outcome metrics."""
    try:
        _cache_key = "suggested_trades"
        _now = time.time()
        if _cache_key in _SUGGESTED_CACHE:
            _cached_ts, _cached_result = _SUGGESTED_CACHE[_cache_key]
            if _now - _cached_ts < _SUGGESTED_CACHE_TTL:
                return _cached_result

        rep_root = config.BASE_DIR / "reports"
        primary_audit_map: dict = {}
        with get_db() as conn:
            c = conn.cursor()
            try:
                rows = c.execute(
                    """
                    SELECT wt.rowid as id, wt.*, 
                           s.gate_status, s.setup_lane, s.kind, s.atr_at_signal, s.rr_at_market_at_signal,
                           s.taken, s.your_fill, s.notes as suggestion_notes,
                           s.pb_funnel
                    FROM watch_targets wt
                    LEFT JOIN suggestions s ON s.id = wt.suggestion_id
                    WHERE (wt.is_active IS NULL OR wt.is_active = 1)
                      AND wt.status != 'UNRESEARCHED'
                      AND (wt.entry_zone_low IS NOT NULL OR wt.entry_zone_high IS NOT NULL)
                    ORDER BY wt.date DESC, wt.updated_at DESC
                    """
                ).fetchall()
            except Exception:
                rows = c.execute(
                    """
                    SELECT rowid as id, * 
                    FROM watch_targets 
                    WHERE (is_active IS NULL OR is_active = 1)
                      AND status != 'UNRESEARCHED'
                      AND (entry_zone_low IS NOT NULL OR entry_zone_high IS NOT NULL)
                    ORDER BY date DESC, updated_at DESC
                    """
                ).fetchall()
            try:
                for ar in c.execute(
                    "SELECT ticker, date, trade_type, trade_structure, trade_label, entry_price, "
                    "status, r_multiple, dollar_pnl "
                    "FROM suggested_trades_audit "
                    "WHERE COALESCE(status, '') != 'INVALID_GEOMETRY' AND COALESCE(trade_type, '') != 'NONE' "
                    "AND COALESCE(vehicle_tier, '') != 'shadow_short' "
                    "ORDER BY CASE WHEN trade_type = 'INCOME' THEN 1 ELSE 0 END ASC, "
                    "CASE WHEN status IN ('IN_TRADE','TARGET_HIT','COMPLETED','RECOVERY_EXIT','TIME_EXIT','STOP_BREACHED','STOPPED','GAP_STOP') THEN 0 ELSE 1 END ASC, "
                    "COALESCE(is_primary, 0) DESC, id ASC"
                ).fetchall():
                    ad = dict(ar)
                    ak = ((ad.get("ticker") or "").upper(), str(ad.get("date") or "")[:10])
                    if ak[0] and ak not in primary_audit_map:
                        primary_audit_map[ak] = ad
            except Exception:
                primary_audit_map = {}

        trades = []
        from src.tracking import decision_log, zone_ledger
        my_decisions = decision_log.latest_by_plan()
        zstate = zone_ledger._load_state()
        from src.tracking import agent_trader
        agent_rows = agent_trader.by_plan()
        agent_by_sym = agent_trader.by_ticker()
        schwab_held: dict = {}
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map
            schwab_held = get_held_equity_map()
        except Exception:
            schwab_held = {}
        company_names = get_company_names_dict()

        missing_syms = [dict(r)["ticker"] for r in rows if dict(r).get("ticker") and not dict(r).get("last_price")]
        live_quotes = {}
        if missing_syms:
            try:
                from src.clients.quote_router import quote_router
                live_quotes = quote_router.get_watchlist_quotes_batch(missing_syms)
            except Exception as e_q:
                logger.debug(f"Failed fetching missing quotes for suggested trades: {e_q}")

        for r in rows:
            t = dict(r)
            sym = (t.get("ticker") or "").upper()
            d_str = t.get("date") or ""

            raw = {}
            if t.get("raw_json"):
                try:
                    raw = json.loads(t["raw_json"])
                except Exception:
                    pass
            t["options_plan"] = raw.get("options_plan") or {}
            t["options_menu"] = raw.get("options_menu") or {}
            if not t["options_plan"] or str(t["options_plan"].get("structure") or "NONE").upper() in ("", "NONE"):
                # The contract writes options_menu, legacy callers wrote options_plan. Promote the
                # best defined-risk tier so a card never says "No options plan" while one exists.
                try:
                    from src.logic.options_menu import promote_primary_option

                    t["options_plan"] = promote_primary_option(t["options_menu"],
                                                               side=str(t.get("side") or "LONG")) or t["options_plan"]
                except Exception:
                    pass
            t["shares_plan"] = raw.get("shares_plan") or {}
            t["invalidation"] = raw.get("invalidation") or {}
            if raw.get("horizon_1m_conflict"):
                t["horizon_1m_conflict"] = True

            rep_path = rep_root / d_str / f"{sym}_summary.md"
            arb_path = rep_root / d_str / f"{sym}_arbitration.md"
            has_report = rep_path.exists() or arb_path.exists()

            entry_low = t.get("entry_zone_low")
            entry_high = t.get("entry_zone_high")
            stop_loss = t.get("tactical_stop")
            target_1 = t.get("target_1")
            target_2 = t.get("target_2")
            side = (t.get("side") or "LONG").upper()
            status_str = (t.get("status") or "STALKING").upper()

            last_price = t.get("last_price")
            if (not last_price or last_price <= 0) and sym in live_quotes and live_quotes[sym] and live_quotes[sym].last_price > 0:
                last_price = live_quotes[sym].last_price
                try:
                    from src.tracking.watch_manager import update_target_live_state
                    update_target_live_state(sym, last_price)
                except Exception:
                    pass
            t["last_price"] = last_price

            entry_mid = None
            if entry_low is not None and entry_high is not None and (entry_low > 0 or entry_high > 0):
                entry_mid = round((entry_low + entry_high) / 2.0, 2)
            elif entry_low is not None:
                entry_mid = entry_low
            elif entry_high is not None:
                entry_mid = entry_high

            pnl_pct = None
            pnl_dollar = None
            if entry_mid and last_price and entry_mid > 0:
                if side == "SHORT":
                    pnl_pct = round(((entry_mid - last_price) / entry_mid) * 100.0, 2)
                    pnl_dollar = round((entry_mid - last_price) * 100.0, 2)
                else:
                    pnl_pct = round(((last_price - entry_mid) / entry_mid) * 100.0, 2)
                    pnl_dollar = round((last_price - entry_mid) * 100.0, 2)

            target_1_pct = None
            target_1_dollar = None
            if entry_mid and target_1 and entry_mid > 0:
                if side == "SHORT":
                    target_1_pct = round(((entry_mid - target_1) / entry_mid) * 100.0, 2)
                    target_1_dollar = round(abs(entry_mid - target_1) * 100.0, 2)
                else:
                    target_1_pct = round(((target_1 - entry_mid) / entry_mid) * 100.0, 2)
                    target_1_dollar = round(abs(target_1 - entry_mid) * 100.0, 2)

            stop_risk_pct = None
            stop_risk_dollar = None
            if entry_mid and stop_loss and entry_mid > 0:
                stop_risk_pct = round((abs(entry_mid - stop_loss) / entry_mid) * 100.0, 2)
                stop_risk_dollar = round(abs(entry_mid - stop_loss) * 100.0, 2)

            rr_ratio = None
            if target_1_pct is not None and stop_risk_pct is not None and stop_risk_pct > 0:
                rr_ratio = round(abs(target_1_pct) / max(0.01, stop_risk_pct), 2)

            # User / Broker taken trade & Deterministic Paper trade tracking
            broker_pos = schwab_held.get(sym)
            is_broker_held = bool(broker_pos)
            is_manual_taken = bool(t.get("user_taken") or t.get("taken"))
            is_taken = is_manual_taken or is_broker_held
            t["broker_held"] = is_broker_held
            t["broker_qty"] = broker_pos["quantity"] if broker_pos else None
            t["broker_avg_price"] = broker_pos["avg_price"] if broker_pos else None

            verdict_u = str(t.get("verdict") or raw.get("verdict") or "").upper().strip()
            kind_u = str(t.get("kind") or raw.get("kind") or "").upper().strip()
            entry_type_u = str((t.get("shares_plan") or {}).get("entry_type") or t.get("entry_type") or "LIMIT").upper().strip()
            has_swing_entry = entry_type_u != "NO_ENTRY" and bool((float(entry_low or 0) > 0) or (float(entry_high or 0) > 0) or (float(t.get("breakout_level") or 0) > 0))
            is_manage_only = (kind_u == "MANAGE" or verdict_u in ("HOLD", "TRIM")) and not has_swing_entry
            is_dr_live = verdict_u.startswith("ENTER") or verdict_u in ("ARMED", "STALK", "PASS")
            is_shadow = any(w in verdict_u for w in ("SKIP", "CUT", "REJECT", "STAND_ASIDE", "AVOID", "NO_TRADE", "EVENT RISK")) or (
                not is_dr_live and str(t.get("gate_status") or "").upper() in ("REJECTED_BY_GATE", "WATCH_SHADOW", "CASH_SKIP")
            )
            aud = primary_audit_map.get((sym, d_str[:10])) if (not is_shadow and not is_manage_only) else None
            aud_st = str(aud.get("status") or "").upper() if aud else ""
            PAPER_STATUSES = {"IN_TRADE", "TARGET_HIT", "COMPLETED", "RECOVERY_EXIT", "TIME_EXIT", "STOP_BREACHED", "STOPPED", "GAP_STOP"}
            is_paper_trade = (not is_shadow and not is_manage_only) and (
                (aud_st in PAPER_STATUSES) or (status_str == "IN_TRADE" and has_swing_entry)
            )
            paper_status = aud_st if aud_st in PAPER_STATUSES else ("IN_TRADE" if is_paper_trade else None)
            paper_fill = (
                float(aud["entry_price"]) if (aud and aud_st in PAPER_STATUSES and aud.get("entry_price") and float(aud["entry_price"]) > 0)
                else (float(t["fill_price"]) if (t.get("fill_price") and float(t["fill_price"]) > 0 and not is_broker_held) else entry_mid)
            )

            user_fill = (
                float(t["your_fill"]) if (t.get("your_fill") and float(t["your_fill"]) > 0)
                else (float(t["fill_price"]) if (is_manual_taken and t.get("fill_price") and float(t["fill_price"]) > 0)
                      else (float(broker_pos["avg_price"]) if (broker_pos and broker_pos.get("avg_price")) else (entry_mid or last_price or 0.0)))
            )
            user_qty = float(t["quantity"]) if (is_manual_taken and t.get("quantity") and float(t["quantity"]) > 0) else (
                float(broker_pos["quantity"]) if broker_pos else 100.0
            )
            user_pnl_dollar = None
            user_pnl_pct = None
            if is_taken and user_fill > 0 and last_price:
                user_pnl_dollar = round(((last_price - user_fill) if side == "LONG" else (user_fill - last_price)) * user_qty, 2)
                user_pnl_pct = round((((last_price - user_fill) if side == "LONG" else (user_fill - last_price)) / user_fill) * 100.0, 2)

            t["company_name"] = company_names.get(sym, sym)
            t["entry_midpoint"] = entry_mid
            t["pnl_pct"] = pnl_pct
            t["pnl_dollar"] = pnl_dollar
            t["target_1_pct"] = target_1_pct
            t["target_1_dollar"] = target_1_dollar
            t["stop_risk_pct"] = stop_risk_pct
            t["stop_risk_dollar"] = stop_risk_dollar
            t["rr_ratio"] = rr_ratio
            t["has_report"] = has_report
            t["is_taken"] = is_taken
            t["is_paper_trade"] = is_paper_trade
            t["is_paper_open"] = bool(paper_status == "IN_TRADE")
            t["paper_status"] = paper_status
            t["paper_fill"] = paper_fill if is_paper_trade else None
            t["paper_r_multiple"] = float(aud["r_multiple"]) if (aud and aud_st in PAPER_STATUSES and aud.get("r_multiple") is not None) else None
            if is_paper_trade and t["paper_r_multiple"] is None and paper_fill and last_price and stop_loss:
                from src.tracking.r_calculator import compute_r
                t["paper_r_multiple"] = compute_r(unit="share", entry=paper_fill, exit_px=last_price, stop=stop_loss, side=side)
            t["r_multiple"] = t["paper_r_multiple"]
            t["paper_dollar_pnl"] = float(aud["dollar_pnl"]) if (aud and aud_st in PAPER_STATUSES and aud.get("dollar_pnl") is not None) else None
            t["user_fill"] = user_fill if is_taken else None
            t["user_qty"] = user_qty if is_taken else None
            t["user_pnl_dollar"] = user_pnl_dollar
            t["user_pnl_pct"] = user_pnl_pct
            t["gate_status"] = t.get("gate_status") if (t.get("gate_status") and t.get("gate_status") != "UNKNOWN") else ("PASS" if t.get("actionable") else "WATCH")
            t["setup_lane"] = t.get("setup_lane") if (t.get("setup_lane") and t.get("setup_lane") != "DEFAULT") else "RR_SETUP"
            t["kind"] = t.get("kind") or "NEW"
            atr_val = t.get("atr_at_signal") or (raw.get("indicators", {}).get("RSI2 ATR14") if raw else None)
            try:
                atr_num = float(atr_val) if atr_val is not None else 0.0
            except (ValueError, TypeError):
                atr_num = 0.0
            if atr_num <= 0 and t.get("ticker") and status_str not in ("MISSED_RUNAWAY", "EXPIRED", "REJECTED_BY_GATE", "INVALIDATED"):
                atr_num = _bars_atr(t["ticker"])
            if atr_num > 0 and stop_loss is not None and entry_mid is not None:
                t["stop_in_atr"] = round(abs(entry_mid - stop_loss) / atr_num, 2)
            else:
                t["stop_in_atr"] = None
            t["rr_at_market"] = t.get("rr_at_market_at_signal")

            # Dynamic live distance to entry zone
            dist_val = t.get("distance_to_entry_pct")
            if entry_low is not None and entry_high is not None and entry_low > 0 and entry_high > 0 and last_price:
                if side == "LONG":
                    if last_price > entry_high:
                        dist_val = round(((last_price - entry_high) / entry_high) * 100.0, 2)
                    elif last_price < entry_low:
                        dist_val = round(((last_price - entry_low) / entry_low) * 100.0, 2)
                    else:
                        dist_val = 0.0
                else:  # SHORT
                    if last_price < entry_low:
                        dist_val = round(((entry_low - last_price) / entry_low) * 100.0, 2)
                    elif last_price > entry_high:
                        dist_val = round(((last_price - entry_high) / entry_high) * 100.0, 2)
                    else:
                        dist_val = 0.0
                t["distance_to_entry_pct"] = dist_val

            # Dynamic state transition verification against live price
            status_str = (t.get("status") or "STALKING").upper()
            paper_terminal = paper_status in ("TARGET_HIT", "COMPLETED", "RECOVERY_EXIT", "TIME_EXIT", "STOP_BREACHED", "STOPPED", "GAP_STOP")
            if paper_status == "IN_TRADE" and status_str in ("LONG_TERM_WATCH", "STALKING"):
                status_str = "IN_TRADE"
            elif paper_status in ("TARGET_HIT", "COMPLETED", "RECOVERY_EXIT", "TIME_EXIT"):
                status_str = "TARGET_HIT" if paper_status != "TIME_EXIT" else "TIME_EXIT"
            elif paper_status in ("STOP_BREACHED", "STOPPED", "GAP_STOP"):
                status_str = "STOP_BREACHED"
            is_filled = bool((status_str == "IN_TRADE" and not is_manage_only) or is_paper_trade or t.get("fill_price") or is_taken)
            t["was_filled"] = is_filled

            if not paper_terminal:
                hit_target = False
                if target_1 and last_price and is_filled and not is_manage_only:
                    if side == "LONG" and last_price >= target_1:
                        hit_target = True
                    elif side == "SHORT" and last_price <= target_1:
                        hit_target = True
                if target_2 and last_price and is_filled and not is_manage_only:
                    if side == "LONG" and last_price >= target_2:
                        hit_target = True
                    elif side == "SHORT" and last_price <= target_2:
                        hit_target = True

                hit_stop = False
                if stop_loss and last_price and not is_manage_only:
                    if is_filled and t.get("setup_lane") not in ("RSI2", "RSI2_PULLBACK", "OVERSOLD"):
                        # Swing shares honor daily-close stops with -1.5R intraday circuit breaker
                        ref_f = paper_fill or entry_mid or last_price
                        rk_f = abs(ref_f - stop_loss)
                        cat_px = (ref_f - 1.5 * rk_f) if side == "LONG" else (ref_f + 1.5 * rk_f)
                        hit_stop = (last_price <= cat_px) if side == "LONG" else (last_price >= cat_px)
                    elif side == "LONG" and last_price <= stop_loss:
                        hit_stop = True
                    elif side == "SHORT" and last_price >= stop_loss:
                        hit_stop = True

                if hit_target:
                    status_str = "TARGET_HIT"
                    if is_paper_trade:
                        t["paper_status"] = "TARGET_HIT"
                        t["is_paper_open"] = False
                elif hit_stop:
                    status_str = "STOP_BREACHED" if is_filled else "INVALIDATED"
                    if is_paper_trade and (not aud or str(aud.get("trade_type") or "").upper() != "OPTIONS"):
                        t["paper_status"] = "STOP_BREACHED"
                        t["is_paper_open"] = False
                        t["paper_r_multiple"] = -1.0
                        t["r_multiple"] = -1.0
                elif not is_filled and not is_manage_only and target_1 and last_price and ((side == "LONG" and last_price >= target_1) or (side == "SHORT" and last_price <= target_1)):
                    status_str = "MISSED_RUNAWAY"
                elif entry_low and entry_high and entry_low > 0 and entry_high > 0 and last_price:
                    if entry_low <= last_price <= entry_high:
                        if status_str not in ("IN_TRADE",):
                            status_str = "IN_ZONE"
                    elif status_str == "IN_ZONE":
                        status_str = "STALKING"
            t["status"] = status_str
            if not paper_terminal and last_price and not is_manage_only and (r["last_price"] is None or status_str != (r["status"] or "")):
                try:
                    from src.tracking.watch_manager import update_target_live_state
                    update_target_live_state(sym, last_price, status=status_str, distance_to_entry_pct=t.get("distance_to_entry_pct"))
                except Exception:
                    pass

            is_terminated = status_str in (
                "TARGET_HIT", "COMPLETED", "INVALIDATED", "STOP_BREACHED",
                "STOPPED", "MISSED_RUNAWAY", "EXPIRED", "REJECTED_BY_GATE"
            )
            is_strictly_in_zone = bool(
                entry_low and entry_high and entry_low > 0 and entry_high > 0
                and last_price and entry_low <= last_price <= entry_high
            )

            eval_verdict = t.get("evaluation_verdict")
            eval_playbook = t.get("evaluation_playbook") or ""

            from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow

            in_zone_flag = 1.0 if is_strictly_in_zone else 0.0
            entry_px = entry_high or last_price or entry_low
            dw_dict = {
                "long_in_zone": in_zone_flag,
                "long_rr_at_market": rr_ratio,
                "long_stop_loss": stop_loss,
                "atr14": atr_num if atr_num > 0 else None,
                "price": last_price,
                "signal_pack": float(t["signal_pack"]) if t.get("signal_pack") is not None else (raw.get("signal_pack")),
                "fade_long": float(t["fade"]) if t.get("fade") is not None else (raw.get("fade_long")),
                "action_long": float(t["action_long"]) if t.get("action_long") is not None else (20.0 if t.get("setup_lane") == "CODE20" else raw.get("action_long")),
                "ext_z_self": float(t["ext_z"]) if t.get("ext_z") is not None else (raw.get("ext_z_self")),
            }
            dw_raw = raw.get("datawindow") or raw.get("_datawindow")
            if dw_raw:
                gate_in_dw = gate_inputs_from_datawindow(dw_raw)
                for k, v in gate_in_dw.items():
                    if dw_dict.get(k) is None and v is not None:
                        dw_dict[k] = v

            gate_in = gate_inputs_from_datawindow(dw_dict)
            is_actionable_now, gate_fails = is_actionable(gate_in, {"side": side.lower(), "entry": entry_px})

            # Rigorous Actionability Gate: Terminated, stopped, target hit, or out-of-zone trades are NEVER actionable to buy now!
            if is_terminated or hit_target or hit_stop or not is_strictly_in_zone:
                is_actionable_now = False
                if hit_target or status_str in ("TARGET_HIT", "COMPLETED"):
                    eval_verdict = "TARGET_HIT"
                    gate_fails.append("Trade already reached target")
                elif hit_stop or status_str in ("INVALIDATED", "STOP_BREACHED", "STOPPED"):
                    eval_verdict = "STAND_ASIDE"
                    gate_fails.append("Trade breached stop")
                elif not is_strictly_in_zone:
                    if "price not in actionable zone" not in gate_fails and "long_in_zone missing or zero" not in gate_fails:
                        gate_fails.append("Price not in entry zone")
            else:
                if is_actionable_now:
                    eval_verdict = "ACTIONABLE_BUY"

            t["evaluation_verdict"] = eval_verdict
            t["is_actionable_now"] = is_actionable_now
            t["evaluation_playbook"] = eval_playbook
            t["gate_reasons"] = [g for g in gate_fails if "missing" not in g]
            opt_act_flag = bool(t.get("options_actionable") or (t.get("options_plan") or {}).get("actionable"))
            opt_sum_str = t.get("options_summary") or (t.get("options_plan") or {}).get("summary") or ""
            act = _action_for(side, status_str, last_price, entry_low, entry_high, stop_loss, target_1,
                              bool(is_taken), bool(is_filled and not is_taken), hit_target, hit_stop, is_actionable_now, gate_fails,
                              opt_actionable=opt_act_flag, opt_summary=opt_sum_str)
            t["action"] = act
            t["rr_live"] = act["rr_live"]
            t["agent"] = agent_rows.get(t.get("id")) or agent_by_sym.get(sym)
            t["my_decision"] = (my_decisions.get(t.get("id")) or {}).get("decision")
            t["missed_reason"] = _missed_reason(t, zstate) if act["label"] == "MISSED" else None
            from src.logic.trade_state import trade_state

            t["trade_state"] = trade_state(last_price, entry_low, entry_high, stop_loss, target_1, atr_num or None, side=side,
                                           gate_rejected=status_str == "REJECTED_BY_GATE", fade=t.get("fade"))

            trades.append(t)

        summary = {
            "total": len(trades),
            "in_zone": sum(1 for tr in trades if tr.get("status") == "IN_ZONE"),
            "stalking": sum(1 for tr in trades if tr.get("status") == "STALKING"),
            "target_hit": sum(1 for tr in trades if tr.get("status") in ("TARGET_HIT", "COMPLETED")),
            "stopped": sum(1 for tr in trades if tr.get("status") in ("STOP_BREACHED", "STOPPED") or (tr.get("status") in ("INVALIDATED", "GAP_STOP") and tr.get("was_filled"))),
            "user_taken": sum(1 for tr in trades if tr.get("is_taken")),
            "paper_open": sum(1 for tr in trades if tr.get("is_paper_open")),
            "paper_total": sum(1 for tr in trades if tr.get("is_paper_trade")),
            "missed_touched": sum(1 for tr in trades if (tr.get("missed_reason") or "").startswith("touched")),
            "missed_never": sum(1 for tr in trades if (tr.get("missed_reason") or "").startswith("no touch")),
        }
        result = {"trades": trades, "summary": summary}
        _SUGGESTED_CACHE[_cache_key] = (_now, result)
        return result
    except Exception as e:
        logger.error(f"Failed to fetch suggested trades: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": str(e)})


@router.post("/api/trades/take")
def take_trade_endpoint(data: dict):
    """Record that the user personally took this trade with actual fill price and quantity."""
    try:
        ticker = (data.get("ticker") or "").upper().strip()
        fill_price = float(data.get("fill_price") or 0.0)
        from src import config
        from src.tracking.watch_manager import placeholder_rows_sql
        default_qty = getattr(config, "DEFAULT_QTY", getattr(config, "USER_DEFAULT_QUANTITY", 100))
        quantity = float(data.get("quantity") or default_qty or 100)
        notes = data.get("notes") or "User personally entered position"
        row_id = data.get("id") or data.get("row_id")
        sugg_id = data.get("suggestion_id")

        if not ticker and not row_id and not sugg_id:
            raise HTTPException(status_code=400, detail="Ticker, row_id, or suggestion_id required")

        side = "LONG"
        stop = None
        t1 = None
        t2 = None

        with get_db() as conn:
            c = conn.cursor()
            if sugg_id:
                s_r = c.execute("SELECT ticker, side, stop, target_1, target_2, entry_high, entry_low FROM suggestions WHERE id = ?", (sugg_id,)).fetchone()
                if s_r:
                    ticker = ticker or s_r["ticker"]
                    side = s_r["side"] or "LONG"
                    stop = s_r["stop"]
                    t1 = s_r["target_1"]
                    t2 = s_r["target_2"]
                    if fill_price <= 0:
                        fill_price = float(s_r["entry_high"] or s_r["entry_low"] or 0.0)
                c.execute("""
                    UPDATE suggestions 
                    SET taken = 1, your_fill = ?, notes = COALESCE(?, notes)
                    WHERE id = ?
                """, (fill_price if fill_price > 0 else None, notes, sugg_id))

            elif row_id:
                w_r = c.execute(f"SELECT ticker, side, tactical_stop, target_1, target_2, entry_zone_high, entry_zone_low FROM watch_targets WHERE rowid = ? AND NOT ({placeholder_rows_sql(active_only=False)})", (row_id,)).fetchone()
                if w_r:
                    ticker = ticker or w_r["ticker"]
                    side = w_r["side"] or "LONG"
                    stop = w_r["tactical_stop"]
                    t1 = w_r["target_1"]
                    t2 = w_r["target_2"]
                    if fill_price <= 0:
                        fill_price = float(w_r["entry_zone_high"] or w_r["entry_zone_low"] or 0.0)
                c.execute(f"""
                    UPDATE watch_targets
                    SET user_taken = 1, status = 'IN_TRADE', fill_price = ?, quantity = ?, updated_at = datetime('now')
                    WHERE rowid = ? AND NOT ({placeholder_rows_sql(active_only=False)})
                """, (fill_price if fill_price > 0 else None, quantity, row_id))

            elif ticker:
                s_r = c.execute(
                    "SELECT id, ticker, side, stop, target_1, target_2, entry_high, entry_low FROM suggestions "
                    "WHERE LOWER(ticker) = LOWER(?) AND stop IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (ticker,),
                ).fetchone()
                w_r = c.execute(
                    f"SELECT rowid, ticker, side, tactical_stop, target_1, target_2, entry_zone_high, entry_zone_low "
                    f"FROM watch_targets WHERE LOWER(ticker) = LOWER(?) AND NOT ({placeholder_rows_sql(active_only=False)}) "
                    f"ORDER BY rowid DESC LIMIT 1",
                    (ticker,),
                ).fetchone()
                if w_r:
                    row_id = w_r["rowid"]
                    side = w_r["side"] or side
                    stop = w_r["tactical_stop"] or stop
                    t1 = w_r["target_1"] or t1
                    t2 = w_r["target_2"] or t2
                    if fill_price <= 0:
                        fill_price = float(w_r["entry_zone_high"] or w_r["entry_zone_low"] or 0.0)
                if s_r:
                    sugg_id = s_r["id"]
                    side = s_r["side"] or side
                    stop = stop or s_r["stop"]
                    t1 = t1 or s_r["target_1"]
                    t2 = t2 or s_r["target_2"]
                    if fill_price <= 0:
                        fill_price = float(s_r["entry_high"] or s_r["entry_low"] or 0.0)
                if fill_price <= 0:
                    try:
                        from src.clients.price_client import get_current_price
                        sp_live = get_current_price(ticker, context="execution")
                        if sp_live and float(sp_live) > 0:
                            fill_price = float(sp_live)
                    except Exception:
                        pass
                if sugg_id:
                    c.execute(
                        "UPDATE suggestions SET taken = 1, your_fill = ?, notes = COALESCE(?, notes) WHERE id = ?",
                        (fill_price if fill_price > 0 else None, notes, sugg_id),
                    )
                if row_id:
                    c.execute(
                        f"UPDATE watch_targets SET user_taken = 1, status = 'IN_TRADE', fill_price = ?, quantity = ?, "
                        f"updated_at = datetime('now') WHERE rowid = ? AND NOT ({placeholder_rows_sql(active_only=False)})",
                        (fill_price if fill_price > 0 else None, quantity, row_id),
                    )

            conn.commit()
        _SUGGESTED_CACHE.clear()

        # If fill price is still 0, fetch live spot
        if fill_price <= 0 and ticker:
            try:
                from src.clients.price_client import get_current_price
                spot = get_current_price(ticker, context="execution")
                if spot and float(spot) > 0:
                    fill_price = float(spot)
            except Exception:
                pass

        # Open tracking position in position_state single source of truth
        if ticker:
            from src.tracking import position_state
            position_state.open_position(
                ticker,
                side=side,
                strategy="Swing",
                entry_price=fill_price if fill_price > 0 else None,
                stop=stop,
                target=t1,
                target_2=t2,
                quantity=quantity,
                suggestion_id=sugg_id,
                watch_target_id=row_id,
                notes=notes,
            )

        _SUGGESTED_CACHE.clear()
        try:
            from src.ui.routes.watchlist import _WATCH_TARGETS_CACHE
            _WATCH_TARGETS_CACHE.clear()
        except Exception:
            pass
        warnings = [w for w, missing in (
            ("no stop: position is untracked for stop breach", not stop),
            ("no target: position is untracked for target hit", not t1),
        ) if missing]
        return {
            "success": True,
            "message": f"Successfully recorded trade for {ticker or row_id or sugg_id} at ${fill_price:.2f}",
            "warnings": warnings,
        }
    except Exception as e:
        logger.error(f"Error in take_trade_endpoint: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@router.post("/api/trades/untake")
def untake_trade_endpoint(data: dict):
    """Revert user taken status."""
    try:
        ticker = (data.get("ticker") or "").upper().strip()
        row_id = data.get("id") or data.get("row_id")
        sugg_id = data.get("suggestion_id")
        with get_db() as conn:
            c = conn.cursor()
            if sugg_id:
                if not ticker:
                    s_r = c.execute("SELECT ticker FROM suggestions WHERE id = ?", (sugg_id,)).fetchone()
                    if s_r:
                        ticker = s_r["ticker"]
                c.execute("""
                    UPDATE suggestions 
                    SET taken = 0, your_fill = NULL
                    WHERE id = ?
                """, (sugg_id,))

            elif row_id:
                if not ticker:
                    w_r = c.execute("SELECT ticker FROM watch_targets WHERE rowid = ?", (row_id,)).fetchone()
                    if w_r:
                        ticker = w_r["ticker"]
                c.execute("""
                    UPDATE watch_targets 
                    SET user_taken = 0, status = 'WATCH', fill_price = NULL, quantity = NULL, updated_at = datetime('now')
                    WHERE rowid = ? AND COALESCE(user_taken, 0) = 1
                """, (row_id,))

            elif ticker:
                s_r = c.execute("SELECT id FROM suggestions WHERE LOWER(ticker) = LOWER(?) AND taken = 1 ORDER BY id DESC LIMIT 1", (ticker,)).fetchone()
                if s_r:
                    c.execute("UPDATE suggestions SET taken = 0, your_fill = NULL WHERE id = ?", (s_r["id"],))
                w_r = c.execute("SELECT rowid FROM watch_targets WHERE LOWER(ticker) = LOWER(?) AND user_taken = 1 ORDER BY rowid DESC LIMIT 1", (ticker,)).fetchone()
                if w_r:
                    c.execute(
                        "UPDATE watch_targets SET user_taken = 0, status = 'WATCH', fill_price = NULL, quantity = NULL, updated_at = datetime('now') WHERE rowid = ?",
                        (w_r["rowid"],),
                    )

            conn.commit()

        if ticker:
            from src.tracking import position_state
            position_state.cancel_position(ticker, reason="Untaken by user")

        _SUGGESTED_CACHE.clear()
        try:
            from src.ui.routes.watchlist import _WATCH_TARGETS_CACHE
            _WATCH_TARGETS_CACHE.clear()
        except Exception:
            pass
        return {"success": True, "message": f"Successfully reverted trade for {ticker or row_id or sugg_id}"}
    except Exception as e:
        logger.error(f"Error in untake_trade_endpoint: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@router.get("/api/superforecasting/stats")
def get_superforecasting_calibration_stats_api():
    """Fetch Brier calibration stats for Model A (Pine) vs Model B (Independent)."""
    try:
        from src.tracking.watch_manager import get_superforecasting_stats
        stats = get_superforecasting_stats()
        return stats
    except Exception as e:
        return {"error": str(e), "model_a": {}, "model_b": {}, "recent_audits": []}


@router.post("/api/superforecasting/audit")
def trigger_superforecasting_audit_api():
    """Trigger an immediate audit scan of historical report predictions."""
    try:
        from src.tracking.superforecasting_auditor import run_superforecasting_audit
        res = run_superforecasting_audit()
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@router.get("/api/options/spread-calc")
def calculate_options_spread_live(
    ticker: str,
    expiration: str,
    short_strike: float,
    long_strike: float,
    structure: Optional[str] = "BULL_PUT_SPREAD"
):
    """Live mathematical options spread calculator using real-time Schwab market data."""
    try:
        from src.clients.schwab_client import get_schwab_client

        sym = ticker.upper().strip().replace(".", "/")
        exp_clean = expiration.strip()
        try:
            exp_date = datetime.strptime(exp_clean, "%Y-%m-%d").date()
        except Exception:
            return {"success": False, "error": f"Invalid expiration format: {expiration}. Expected YYYY-MM-DD."}

        client = get_schwab_client()
        r = client.get_option_chain(
            sym,
            contract_type=client.Options.ContractType.ALL,
            from_date=exp_date,
            to_date=exp_date
        )
        if r.status_code != 200:
            return {"success": False, "error": f"Schwab API error {r.status_code}: {r.text[:200]}"}

        data = r.json()
        underlying = float(data.get("underlyingPrice") or 0.0)
        is_put = "PUT" in (structure or "").upper()
        target_map = data.get("putExpDateMap", {}) if is_put else data.get("callExpDateMap", {})

        if not target_map:
            return {"success": False, "error": f"No {'put' if is_put else 'call'} chains found for {sym} on {expiration}"}

        exp_key = list(target_map.keys())[0]
        strike_dict = target_map[exp_key]

        def find_contract(target_strike):
            for k, contracts in strike_dict.items():
                if abs(float(k) - target_strike) < 0.05:
                    return contracts[0]
            return None

        c_short = find_contract(short_strike)
        c_long = find_contract(long_strike)

        if not c_short or not c_long:
            return {
                "success": False,
                "error": f"Strikes {short_strike} or {long_strike} not found in {expiration} chain.",
                "available_sample": [float(k) for k in list(strike_dict.keys())[:10]],
                "underlying_price": underlying
            }

        s_bid = float(c_short.get("bid") or 0.0)
        s_ask = float(c_short.get("ask") or 0.0)
        s_mid = round((s_bid + s_ask) / 2, 2)
        s_vol = int(c_short.get("totalVolume") or 0)
        s_oi = int(c_short.get("openInterest") or 0)
        s_delta = float(c_short.get("delta") or 0.0)

        l_bid = float(c_long.get("bid") or 0.0)
        l_ask = float(c_long.get("ask") or 0.0)
        l_mid = round((l_bid + l_ask) / 2, 2)
        l_vol = int(c_long.get("totalVolume") or 0)
        l_oi = int(c_long.get("openInterest") or 0)
        l_delta = float(c_long.get("delta") or 0.0)

        width = abs(short_strike - long_strike)
        is_credit = ("PUT" in (structure or "").upper() and "BULL" in (structure or "").upper()) or ("CALL" in (structure or "").upper() and "BEAR" in (structure or "").upper())

        if is_credit:
            live_mid = round(s_mid - l_mid, 2)
            live_natural = round(s_bid - l_ask, 2)
            max_profit = round(live_mid * 100, 2)
            max_loss = round((width - live_mid) * 100, 2)
            pricing_type = "CREDIT"
        else:
            live_mid = round(l_mid - s_mid, 2)
            live_natural = round(l_ask - s_bid, 2)
            max_loss = round(live_mid * 100, 2)
            max_profit = round((width - live_mid) * 100, 2)
            pricing_type = "DEBIT"

        return {
            "success": True,
            "ticker": sym,
            "expiration": exp_clean,
            "structure": structure,
            "pricing_type": pricing_type,
            "underlying_price": underlying,
            "spread_width": width,
            "live_mid": live_mid,
            "live_natural": live_natural,
            "live_max_profit": max_profit,
            "live_max_loss": max_loss,
            "short_leg": {
                "strike": short_strike,
                "bid": s_bid,
                "ask": s_ask,
                "mid": s_mid,
                "volume": s_vol,
                "open_interest": s_oi,
                "delta": s_delta
            },
            "long_leg": {
                "strike": long_strike,
                "bid": l_bid,
                "ask": l_ask,
                "mid": l_mid,
                "volume": l_vol,
                "open_interest": l_oi,
                "delta": l_delta
            },
            "quote_source": "SCHWAB_REALTIME",
            "calculated_at": datetime.now().isoformat()
        }
    except Exception as e:
        logger.error(f"Error calculating live options spread: {e}")
        return {"success": False, "error": str(e)}


@router.get("/api/trades/sources")
def get_trades_per_source():
    """Return performance metrics aggregated per research source from suggestions ledger."""
    try:
        from src.tracking.suggestions_ledger import get_per_source_stats
        return {"success": True, "sources": get_per_source_stats()}
    except Exception as e:
        logger.error(f"Error fetching per-source stats: {e}", exc_info=True)
        return {"success": False, "error": str(e), "sources": []}


@router.post("/api/trades/suggestions/{suggestion_id}/taken")
def update_suggestion_taken_endpoint(
    suggestion_id: int,
    taken: bool = Query(...),
    your_fill: Optional[float] = Query(None),
    notes: Optional[str] = Query(None),
):
    """Toggle taken flag and optionally update your_fill/notes on a suggestion row."""
    try:
        from src.tracking.suggestions_ledger import update_suggestion_user_input
        ok = update_suggestion_user_input(suggestion_id, taken=taken, your_fill=your_fill, notes=notes)
        return {"success": ok}
    except Exception as e:
        logger.error(f"Error updating suggestion {suggestion_id}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@router.get("/api/scoreboard")
def get_scoreboard(since: Optional[str] = None):
    """Return unified empirical scoreboard for Intraday and Swing suggestions."""
    try:
        from src.tracking.intraday_stats import generate_postmortem_stats
        from src.tracking.suggestions_ledger import get_per_source_stats
        from src.tracking.suggestion_scorer import get_main_record_stats

        stats = generate_postmortem_stats(since=since)
        intraday_data = {
            "by_grade": stats.get("by_grade", {}),
            "by_hour": stats.get("by_hour", {}),
            "by_score": stats.get("by_score", {}),
            "by_llm": stats.get("by_llm", {}),
            "n_scored": stats.get("n_scored", 0),
            "go_no_go": stats.get("go_no_go", {}),
            # Signal stats above grade Pine's exits; "live" is the account's realized R on taken trades.
            "live": stats.get("live", {}),
        }

        swing_data = get_per_source_stats(since=since)
        main_record_data = get_main_record_stats()
        return {
            "intraday": intraday_data,
            "swing": swing_data,
            "main_record": main_record_data,
        }
    except Exception as e:
        logger.error(f"Error generating scoreboard: {e}", exc_info=True)
        return {
            "intraday": {
                "by_grade": {},
                "by_hour": {},
                "by_score": {},
                "by_llm": {},
                "n_scored": 0,
                "go_no_go": {},
                "live": {},
            },
            "swing": [],
            "error": str(e),
        }
