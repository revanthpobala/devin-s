"""Empirical calibration & safe cell guard: feed measured outcomes back into the contract judge."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from src.tracking import trust_report
from src.tracking.watch_manager import _db_lock, _get_connection

logger = logging.getLogger(__name__)

MIN_N = 30
MIN_BARS = 10   # Day-12 evaluation horizon
EXOGENOUS = "EXOGENOUS_SHOCK"
_VOICES = (("model_a", "a"), ("model_b", "b"), ("judge", "j"))


def _summ(vals: List[Optional[float]]) -> Dict[str, Any]:
    v = [float(x) for x in vals if x is not None]
    if not v:
        return {"n": 0, "win_rate": None, "mean_r": None, "ci": None}
    s = trust_report.summarize(v)
    return {"n": s["n"], "win_rate": s["win_rate"], "mean_r": s["mean_r"],
            "ci": s["mean_ci"], "win_ci": s["win_ci"]}


def _rows(where: str = "", args: tuple = (), limit: int = 4000) -> List[Dict[str, Any]]:
    try:
        with _db_lock, _get_connection() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS outcome_attribution (ticker TEXT, date TEXT, failure_mode TEXT,"
                " news_attribution_class TEXT, spy_phase TEXT, stage INTEGER, setup_lane TEXT,"
                " horizon_1m_stance TEXT, a_net REAL, b_net REAL, j_net REAL, j_r_market REAL,"
                " alpha10 REAL, s10 REAL, mature INTEGER, veto_gate_rule TEXT, bars INTEGER,"
                " PRIMARY KEY (ticker, date))")
            cur = conn.execute(
                "SELECT * FROM outcome_attribution WHERE bars >= ?"
                " AND COALESCE(news_attribution_class, '') != ?" + (f" AND {where}" if where else "")
                + " ORDER BY date DESC LIMIT ?", (MIN_BARS, EXOGENOUS, *args, limit))
            names = [c[0] for c in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]
    except Exception as e:
        logger.debug(f"[calibration] attribution read failed: {e}")
        return []


def _brier_line() -> str:
    try:
        with _db_lock, _get_connection() as conn:
            rows = conn.execute(
                "SELECT model_type, COUNT(*), AVG(brier_score) FROM superforecasting_audits"
                " WHERE brier_score IS NOT NULL GROUP BY model_type").fetchall()
        bits = [f"{m} n={n} Brier {b:.3f}" for m, n, b in rows if n and b is not None]
        return ("- Superforecasting Brier calibration (lower is better): " + " · ".join(bits)) if bits else ""
    except Exception:
        return ""


def build_calibration_section(dw: Optional[Dict[str, Any]] = None,
                              setup_lane: Optional[str] = None,
                              spy_phase: Optional[str] = None,
                              stage: Optional[int] = None,
                              horizon_1m: Optional[str] = None) -> str:
    """Citable '[EMPIRICAL CALIBRATION & SELF-AUDIT (code)]' block, or '' when nothing is mature yet."""
    rows = _rows()
    if not rows:
        return ""
    lines = ["EMPIRICAL CALIBRATION & SELF-AUDIT (code) — measured on post-signal daily OHLC; "
             "exogenous-shock rows excluded."]
    voice_bits = []
    for label, key in _VOICES:
        s = _summ([r.get(f"{key}_net") for r in rows])
        if s["n"]:
            voice_bits.append(f"{label} n={s['n']} {s['win_rate']}%W {s['mean_r']:+.2f}R "
                              f"[{s['ci'][0]:+.2f},{s['ci'][1]:+.2f}]")
    if voice_bits:
        lines.append("- Voice leaderboard (Model A vs. Model B vs. Contract Judge, executed plan R): "
                     + " · ".join(voice_bits))
    if spy_phase or stage is not None:
        reg_rows = [r for r in rows
                    if (not spy_phase or str(r.get("spy_phase") or "") == str(spy_phase))
                    and (stage is None or r.get("stage") == stage)]
        if len(reg_rows) < 5 and spy_phase:
            reg_rows = [r for r in rows if str(r.get("spy_phase") or "") == str(spy_phase)]
        if len(reg_rows) >= 5:
            s10s = [float(r["s10"]) * 100.0 for r in reg_rows if r.get("s10") is not None]
            spy_note = f", SPY 10d {sum(s10s)/len(s10s):+.1f}%" if s10s else ""
            rb = [f"{lbl} {s['win_rate']}%W ({s['mean_r']:+.2f}R, n={s['n']})"
                  for lbl, k in _VOICES for s in (_summ([r.get(f"{k}_net") for r in reg_rows]),) if s["n"]]
            if rb:
                lines.append(f"- Market-regime slice ({spy_phase or 'all'}, Stage {stage if stage is not None else 'all'}{spy_note}): "
                             + " · ".join(rb))
    brier = _brier_line()
    if brier:
        lines.append(brier)
    lane = str(setup_lane or "").strip()
    phase = str(spy_phase or "").strip()
    if lane:
        lane_rows = [r for r in rows if str(r.get("setup_lane") or "") == lane]
        if phase:
            lane_rows = [r for r in lane_rows if str(r.get("spy_phase") or "") == phase] or lane_rows
        s = _summ([r.get("j_net") for r in lane_rows])
        if s["n"] >= 5:
            lines.append(f"- Lane {lane}{(' @ ' + phase) if phase else ''}: n={s['n']} {s['win_rate']}%W "
                         f"{s['mean_r']:+.2f}R (95% CI [{s['ci'][0]:+.2f},{s['ci'][1]:+.2f}])")
    if horizon_1m:
        hz_rows = [r for r in rows if str(r.get("horizon_1m_stance") or "").upper() == str(horizon_1m).upper()]
        s = _summ([r.get("j_net") for r in hz_rows])
        if s["n"] >= 5:
            lines.append(f"- Writer 1M horizon {horizon_1m}: n={s['n']} {s['win_rate']}%W {s['mean_r']:+.2f}R")
    modes: Dict[str, int] = {}
    for r in rows:
        m = str(r.get("failure_mode") or "")
        if m:
            modes[m] = modes.get(m, 0) + 1
    if modes:
        top = sorted(modes.items(), key=lambda kv: kv[1], reverse=True)[:5]
        lines.append("- OHLC failure mix: " + " · ".join(f"{m} {n}" for m, n in top))
    news: Dict[str, int] = {}
    for r in rows:
        c = str(r.get("news_attribution_class") or "")
        if c:
            news[c] = news.get(c, 0) + 1
    if news:
        top = sorted(news.items(), key=lambda kv: kv[1], reverse=True)[:4]
        lines.append("- News attribution mix: " + " · ".join(f"{c} {n}" for c, n in top))
    gates: Dict[str, List[float]] = {}
    for r in rows:
        g = str(r.get("veto_gate_rule") or "")
        if g:
            gates.setdefault(g, []).append(r.get("j_r_market"))
    if gates:
        bits = []
        for g, vals in sorted(gates.items(), key=lambda kv: len(kv[1]), reverse=True)[:3]:
            s = _summ([v for v in vals if v is not None])
            if s["n"] >= 5:
                bits.append(f"{g[:70]} n={s['n']} vetoed mean {s['mean_r']:+.2f}R")
        if bits:
            lines.append("- Gate Veto Lift (advisory, vetoed counterfactual R): " + " · ".join(bits))
    return "\n".join(lines)


def check_empirical_cell_guard(setup_lane: Optional[str], spy_phase: Optional[str] = None,
                               horizon_1m: Optional[str] = None) -> Tuple[bool, str]:
    """(demote, reason). True only when BOTH raw R 95% CI hi < 0R AND market-relative alpha vs SPY <= 0
    (n >= 30) — never penalizes a bull cohort that beat SPY during an unexpected market-wide pullback."""
    lane = str(setup_lane or "").strip()
    if not lane:
        return False, ""
    rows = _rows(where="setup_lane = ?", args=(lane,))
    if spy_phase:
        phase_rows = [r for r in rows if str(r.get("spy_phase") or "") == str(spy_phase)]
        if len(phase_rows) >= MIN_N:
            rows = phase_rows
    if horizon_1m:
        hz_rows = [r for r in rows if str(r.get("horizon_1m_stance") or "").upper() == str(horizon_1m).upper()]
        if len(hz_rows) >= MIN_N:
            rows = hz_rows
    s = _summ([r.get("j_net") for r in rows])
    if s["n"] < MIN_N or s["ci"] is None:
        return False, ""
    alphas = [float(r["alpha10"]) for r in rows if r.get("j_net") is not None and r.get("alpha10") is not None]
    mean_alpha_pct = round(100.0 * sum(alphas) / len(alphas), 2) if alphas else None
    if s["ci"][1] < 0.0 and (mean_alpha_pct is None or mean_alpha_pct <= 0.0):
        alpha_str = f", 10d alpha vs SPY {mean_alpha_pct:+.2f}%" if mean_alpha_pct is not None else ""
        return True, (f"empirical cell guard: {lane}"
                      f"{(' @ ' + str(spy_phase)) if spy_phase else ''} has n={s['n']} mature non-exogenous "
                      f"trades at {s['mean_r']:+.2f}R mean (95% CI [{s['ci'][0]:+.2f},{s['ci'][1]:+.2f}] < 0{alpha_str}) "
                      f"— ENTER demoted to STALK (no risk gate was relaxed)")
    return False, ""
