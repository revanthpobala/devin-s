"""Outcome attribution: one OHLC-verified row per (ticker, date) dossier.

Grades Model A (`_summary.md`), Model B (`_independent.md`) and the Contract Judge
(`_watch_levels.json`) on the SAME post-signal daily OHLC path via `research_scorecard`'s
scorers, classifies why wrong verdicts failed, and reconciles inflection-session SEC filings
+ date-bounded headlines against Day-1 predictions.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src import config
from src.tracking import research_scorecard as rs
from src.tracking.watch_manager import _db_lock, _get_connection, _now_iso

logger = logging.getLogger(__name__)

HORIZONS = (5, 10, 21, 63)
NEWS_ALPHA_PCT = 2.5
NEWS_MAX_LOOKUPS = 15
IDEO_DAYS = 180

TRUE_WIN = "TRUE_WIN"
TRUE_SKIP = "TRUE_SKIP"
WHIPSAWED_STOP_TOO_TIGHT = "WHIPSAWED_STOP_TOO_TIGHT"
MISSED_FILL_TOO_DEEP = "MISSED_FILL_TOO_DEEP"
THESIS_WRONG_IDIOSYNCRATIC = "THESIS_WRONG_IDIOSYNCRATIC"
THESIS_WRONG_MARKET_DRAG = "THESIS_WRONG_MARKET_DRAG"
FALSE_SKIP_MISSED_WINNER = "FALSE_SKIP_MISSED_WINNER"
TIME_DECAY_FLAT = "TIME_DECAY_FLAT"
MANAGE_WRONG_HOLD = "MANAGE_WRONG_HOLD"
MANAGE_GOOD_EXIT = "MANAGE_GOOD_EXIT"
MANAGE_PREMATURE_EXIT = "MANAGE_PREMATURE_EXIT"
MANAGE_GOOD_HOLD = "MANAGE_GOOD_HOLD"

PREDICTED_RISK_IGNORED = "PREDICTED_RISK_IGNORED"
PREDICTED_CATALYST_WORKED = "PREDICTED_CATALYST_WORKED"
ANTICIPATED_RISK_RESPECTED = "ANTICIPATED_RISK_RESPECTED"
PREFETCH_BLIND_SPOT = "PREFETCH_BLIND_SPOT"
EXOGENOUS_SHOCK = "EXOGENOUS_SHOCK"
MARKET_OR_SECTOR_BETA = "MARKET_OR_SECTOR_BETA"
NO_CATALYST_TECHNICAL = "NO_CATALYST_TECHNICAL"

EXOGENOUS_NEWS_RE = re.compile(
    r"\b(offer|offering|public offering|private placement|dilut|shelf|"
    r"acquir|merger|buyout|takeover|tender|"
    r"probe|investigat|subpoena|lawsuit|sued|class action|sec charges|"
    r"resign|depart|oust|fired|"
    r"recall|halt|fraud|restat|guidance cut|cuts guidance|withdraw)\b", re.I)

_COLS = (
    "ticker TEXT, date TEXT, side TEXT, kind TEXT, verdict TEXT, gate_status TEXT, setup_lane TEXT,"
    " spy_phase TEXT, stage INTEGER, horizon_1m_stance TEXT,"
    " a_verdict TEXT, a_r_market REAL, a_r_limit REAL, a_r_layer REAL, a_fills INTEGER, a_net REAL,"
    " b_verdict TEXT, b_r_market REAL, b_r_limit REAL, b_r_layer REAL, b_fills INTEGER, b_net REAL,"
    " j_verdict TEXT, j_r_market REAL, j_r_limit REAL, j_r_layer REAL, j_fills INTEGER, j_net REAL,"
    " best_voice TEXT, worst_voice TEXT,"
    " h5 REAL, h10 REAL, h21 REAL, h63 REAL, s5 REAL, s10 REAL, s21 REAL, s63 REAL,"
    " alpha10 REAL, alpha21 REAL, mfe_pct REAL, mae_pct REAL,"
    " nearest_unfilled_atr REAL, post_stop_hit_t1 INTEGER,"
    " failure_mode TEXT, veto_gate_rule TEXT,"
    " inflection_date TEXT, inflection_alpha_pct REAL, inflection_rvol REAL,"
    " news_attribution_class TEXT, news_source TEXT, news_headlines_json TEXT, news_summary TEXT,"
    " bars INTEGER, mature INTEGER, scored_at TEXT,"
    " PRIMARY KEY (ticker, date)"
)


def _init(conn) -> None:
    conn.execute(f"CREATE TABLE IF NOT EXISTS outcome_attribution ({_COLS})")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(outcome_attribution)")}
    for extra, typ in (("news_summary", "TEXT"), ("news_headlines_json", "TEXT"),
                       ("news_source", "TEXT"), ("stage", "INTEGER")):
        if extra not in cols:
            conn.execute(f"ALTER TABLE outcome_attribution ADD COLUMN {extra} {typ}")


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    return (a / b - 1.0) if a and b else None


def _fnum(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def _dw_stage(dw: Dict[str, Any]) -> Optional[int]:
    for k in ("stage", "Stage", "Context Stage Age Pack", "context stage age pack"):
        v = _fnum(dw.get(k))
        if v is not None:
            return int(round(v)) % 8 if "pack" in k.lower() else int(round(v))
    return None


def _plan_from_md(path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return {}
    blocks = re.findall(r"```json:watch_levels\s*(\{.*?\})\s*```", text, re.S)
    for raw in reversed(blocks):
        try:
            wl = json.loads(raw)
        except Exception:
            continue
        sp = wl.get("shares_plan") if isinstance(wl.get("shares_plan"), dict) else {}
        if sp:
            return {"verdict": wl.get("verdict"), "side": wl.get("side") or sp.get("side"),
                    "entry_type": sp.get("entry_type"),
                    **{k: _fnum(sp.get(k)) for k in ("entry_zone_low", "entry_zone_high", "tactical_stop",
                                                     "target_1", "target_2", "breakout_level")},
                    "close_only_stop": bool(sp.get("close_only_stop")),
                    "catastrophic_r": _fnum(sp.get("catastrophic_r")) or 1.5,
                    "layers": sp.get("layers") if isinstance(sp.get("layers"), dict) else None}
    return {}


def _walk(plan: Dict[str, Any], after: List[Dict[str, Any]], atr: float = 0.0) -> Dict[str, Any]:
    """Score one voice's plan on the shared OHLC path using research_scorecard's exact scorers."""
    out: Dict[str, Any] = {"r_market": None, "r_limit": None, "r_layer": None, "fills": 0,
                           "mfe_pct": None, "mae_pct": None, "nearest_unfilled_atr": None,
                           "post_stop_hit_t1": 0}
    if not after or not plan:
        return out
    short = str(plan.get("side") or "LONG").upper() == "SHORT"
    el, eh = plan.get("entry_zone_low"), plan.get("entry_zone_high")
    st, t1 = plan.get("tactical_stop"), plan.get("target_1")
    close_only = bool(plan.get("close_only_stop"))
    cat = float(plan.get("catastrophic_r") or 1.5)
    ref = float(after[0]["open"] or 0)
    win = after[: rs.HORIZON]
    highs, lows = [float(b["high"]) for b in win], [float(b["low"]) for b in win]
    if ref > 0 and win:
        out["mfe_pct"] = round(100 * ((ref / min(lows) - 1) if short else (max(highs) / ref - 1)), 2)
        out["mae_pct"] = round(100 * ((ref / max(highs) - 1) if short else (min(lows) / ref - 1)), 2)
    if not (st and t1 and el and eh):
        return out
    valid_geom = (0 < t1 < el <= eh < st) if short else (0 < st < el <= eh < t1)
    if not valid_geom:
        return out
    r_mkt = rs.score_market(after, st, t1, short=short, close_only=close_only)
    r_lim = rs.score_limit(after, el if short else eh, st, t1, short=short, close_only=close_only)
    out["r_market"] = round(r_mkt, 3) if r_mkt is not None else None
    out["r_limit"] = round(r_lim, 3) if r_lim is not None else None
    out["fills"] = 1 if r_lim is not None else 0
    lay = plan.get("layers")
    if isinstance(lay, dict) and lay.get("tranches") and not short:
        lres = rs.score_layers(after, {"stop": st, "target_1": t1, "tranches": lay["tranches"]},
                               close_only=close_only, catastrophic_r=cat)
        out["r_layer"] = round(lres["r"], 3) if lres["r"] is not None else None
        if lres["fills"]:
            out["fills"] = int(lres["fills"])
    else:
        out["r_layer"] = out["r_limit"]
    if not out["fills"] and atr > 0 and after[: rs.LIMIT_GOOD_BARS]:
        if short:
            hi_max = max(float(b["high"]) for b in after[: rs.LIMIT_GOOD_BARS])
            out["nearest_unfilled_atr"] = round((el - hi_max) / atr, 2) if hi_max < el else 0.0
        else:
            lo_min = min(float(b["low"]) for b in after[: rs.LIMIT_GOOD_BARS])
            out["nearest_unfilled_atr"] = round((lo_min - eh) / atr, 2) if lo_min > eh else 0.0
    stop_i = next((i for i, b in enumerate(win)
                   if (((b["close"] >= st) if close_only else (b["high"] >= st)) if short
                       else ((b["close"] <= st) if close_only else (b["low"] <= st)))), None)
    if stop_i is not None and any((b["low"] <= t1 if short else b["high"] >= t1) for b in win[stop_i + 1:]):
        out["post_stop_hit_t1"] = 1
    return out


def _voice_net(plan: Dict[str, Any], walk: Dict[str, Any], fallback_verdict: str = "") -> Optional[float]:
    """Realized R of the trade the voice actually recommended taking (None when it skipped or never filled)."""
    v = str(plan.get("verdict") or fallback_verdict or "").upper()
    if not v or "SKIP" in v or v in ("AVOID", "REJECTED", "REJECTED_BY_GATE", "WATCH", "WATCH (EVENT RISK)",
                                     "HOLD", "TRIM", "EXIT", "NO TRADE"):
        return None
    if v.startswith("ENTER") or str(plan.get("entry_type") or "").upper() == "MARKET":
        return walk.get("r_layer") if walk.get("r_layer") is not None else walk.get("r_market")
    return walk.get("r_layer") if walk.get("r_layer") is not None else walk.get("r_limit")


def _failure_mode(plan: Dict[str, Any], walk: Dict[str, Any], verdict: str, kind: str,
                  h10: Optional[float], s10: Optional[float], st: Optional[float] = None,
                  min_low: Optional[float] = None) -> str:
    """`h10` and `s10` are fractions (-0.05 = -5%, -0.03 = -3%)."""
    v = str(verdict or "").upper()
    is_manage = str(kind or "").upper() == "MANAGE" or v in ("HOLD", "TRIM", "EXIT")
    if is_manage:
        if v == "EXIT":
            return MANAGE_GOOD_EXIT if (h10 is not None and h10 < 0) else MANAGE_PREMATURE_EXIT
        if v == "TRIM":
            return MANAGE_PREMATURE_EXIT if (h10 is not None and h10 > 0.03) else MANAGE_GOOD_EXIT
        if (st and min_low and min_low <= st) or (h10 is not None and h10 <= -0.05):
            return MANAGE_WRONG_HOLD
        return MANAGE_GOOD_HOLD
    cf_r = walk.get("r_limit") if walk.get("r_limit") is not None else walk.get("r_market")
    if v in ("CASH_SKIP", "AVOID", "REJECTED_BY_GATE", "WATCH (EVENT RISK)", "NO TRADE") or "SKIP" in v:
        if cf_r is not None and cf_r >= 1.5:
            return FALSE_SKIP_MISSED_WINNER
        return TRUE_SKIP
    exec_r = _voice_net(plan or {"verdict": v}, walk, fallback_verdict=v)
    if exec_r is None:
        near = walk.get("nearest_unfilled_atr")
        if near is not None and near <= 0.5 and (walk.get("r_market") or 0) >= 1.0:
            return MISSED_FILL_TOO_DEEP
        if walk.get("post_stop_hit_t1"):
            return WHIPSAWED_STOP_TOO_TIGHT
        return TIME_DECAY_FLAT
    if exec_r >= 0.5:
        return TRUE_WIN
    if walk.get("post_stop_hit_t1"):
        return WHIPSAWED_STOP_TOO_TIGHT
    if s10 is not None and s10 <= -0.03:
        return THESIS_WRONG_MARKET_DRAG
    return THESIS_WRONG_IDIOSYNCRATIC


def _inflection(before: List[Dict[str, Any]], after: List[Dict[str, Any]],
                spy: Dict[str, float]) -> Tuple[Optional[str], Optional[float], Optional[float]]:
    """Session with largest |stock - SPY| % move in the 21-bar window (including Day-1 bar `after[0]`)."""
    best: Tuple[Optional[str], Optional[float], Optional[float]] = (None, None, None)
    prev_close = _fnum(before[-1].get("close")) if before else None
    prev_date = str(before[-1].get("date"))[:10] if before else None
    vols = [_fnum(b.get("volume")) for b in (before[-20:] if before else [])]
    vols = [v for v in vols if v and v > 0]
    adv20 = (sum(vols) / len(vols)) if vols else None
    spy_dates = sorted(spy)
    for b in after[: rs.HORIZON]:
        d = str(b["date"])[:10]
        c = _fnum(b.get("close"))
        if c is None:
            continue
        if prev_close and prev_date:
            s_now = spy.get(d) or spy.get(max((x for x in spy_dates if x <= d), default=""))
            s_prev = spy.get(prev_date) or spy.get(max((x for x in spy_dates if x <= prev_date), default=""))
            r_stock = c / prev_close - 1.0
            r_spy = (s_now / s_prev - 1.0) if (s_now and s_prev) else 0.0
            alpha = round(100 * (r_stock - r_spy), 2)
            vol = _fnum(b.get("volume"))
            rvol = round(vol / adv20, 2) if (vol and adv20) else None
            if best[1] is None or abs(alpha) > abs(best[1]):
                best = (d, alpha, rvol)
        prev_close, prev_date = c, d
    return best


def _reconcile(report: Dict[str, Any], headlines: List[Dict[str, Any]],
               inflection: Optional[str], fm: str, h10: Optional[float]) -> str:
    if not headlines:
        return NO_CATALYST_TECHNICAL
    text = " ".join(f"{h.get('headline', '')} {h.get('summary', '')}" for h in headlines).lower()
    if EXOGENOUS_NEWS_RE.search(text):
        return EXOGENOUS_SHOCK
    watched = " ".join(
        json.dumps(x) if isinstance(x, dict) else str(x)
        for key in ("catalysts", "risks", "case_against", "conflicts", "news", "transmission")
        for x in (report.get(key) or [])
    ).lower()
    tokens = {t for t in re.findall(r"[a-z]{5,}", text) if t not in
              ("shares", "stock", "market", "company", "after", "before", "their", "there", "which", "about")}
    mentioned = sum(1 for t in tokens if t in watched) >= 3 or bool(inflection and str(inflection)[:10] in watched)
    if not mentioned:
        return PREFETCH_BLIND_SPOT
    dec_code = str((report.get("decision") or {}).get("code") or "").upper()
    lost = fm in (THESIS_WRONG_IDIOSYNCRATIC, THESIS_WRONG_MARKET_DRAG, WHIPSAWED_STOP_TOO_TIGHT, MANAGE_WRONG_HOLD)
    if dec_code == "AVOID" and (h10 is not None and h10 < 0):
        return ANTICIPATED_RISK_RESPECTED
    if lost:
        return PREDICTED_RISK_IGNORED
    return PREDICTED_CATALYST_WORKED


def _dossier_dates(days_back: int = IDEO_DAYS) -> List[str]:
    root = config.BASE_DIR / "reports"
    if not root.exists():
        return []
    cutoff = (date.today() - timedelta(days=days_back)).isoformat()
    return sorted(d.name for d in root.iterdir()
                  if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and d.name >= cutoff)


def run(days_back: int = IDEO_DAYS, news_lookups: int = NEWS_MAX_LOOKUPS) -> Dict[str, int]:
    """Score every dossier in the window and upsert one `outcome_attribution` row per (ticker, date)."""
    dates = _dossier_dates(days_back)
    if not dates:
        return {"dossiers": 0, "scored": 0, "news": 0}
    # Need >= 200 trading bars before dates[0] so `spy_regime_from_closes` has a full 200-SMA.
    start = (datetime.strptime(dates[0], "%Y-%m-%d") - timedelta(days=340)).strftime("%Y-%m-%d")
    spy_bars = rs._bars("SPY", start)
    spy = {b["date"]: b["close"] for b in spy_bars}
    if not spy:
        logger.warning("[attribution] no SPY bars; skipping run")
        return {"dossiers": 0, "scored": 0, "news": 0}
    spy_dates = sorted(spy)
    spy_closes = [b["close"] for b in spy_bars]
    spy_phase_map: Dict[str, str] = {}
    try:
        from src.screener.rs_core_engine import spy_regime_from_closes

        for i in range(200, len(spy_bars)):
            ph = spy_regime_from_closes(spy_closes[: i + 1], as_of=spy_dates[i])
            if ph and ph.get("phase"):
                spy_phase_map[spy_dates[i]] = str(ph["phase"])
    except Exception as e_ph:
        logger.debug(f"[attribution] spy_phase_map skipped: {e_ph}")

    def _phase_for(dt_str: str) -> str:
        if dt_str in spy_phase_map:
            return spy_phase_map[dt_str]
        prior = [x for x in spy_dates if x <= dt_str and x in spy_phase_map]
        return spy_phase_map[prior[-1]] if prior else ""

    # Preserve previously fetched news/filing attributions so a 0-lookup pass never wipes them.
    prior_news: Dict[Tuple[str, str], Tuple[Any, ...]] = {}
    with _db_lock, _get_connection() as conn:
        _init(conn)
        for r in conn.execute(
            "SELECT ticker, date, news_attribution_class, news_source, news_headlines_json, news_summary"
            " FROM outcome_attribution WHERE news_source IS NOT NULL").fetchall():
            prior_news[(r[0], r[1])] = (r[2], r[3], r[4], r[5])

    # Discover all (date, ticker, rdir) dossiers — including pre-contract Oct dossiers that wrote
    # `_watch_levels.json` / `_arbitration.md` / `_summary.md` without `_report.json`.
    items: List[Tuple[str, str, Any]] = []
    earliest_by_tk: Dict[str, str] = {}
    for d in dates:
        rdir = config.BASE_DIR / "reports" / d
        tks = {
            f.name[: -len(suf)].upper()
            for suf in ("_report.json", "_watch_levels.json", "_arbitration.md", "_summary.md")
            for f in rdir.glob(f"*{suf}")
        }
        for tk in sorted(tks):
            items.append((d, tk, rdir / f"{tk}_report.json"))
            if tk not in earliest_by_tk or d < earliest_by_tk[tk]:
                earliest_by_tk[tk] = d

    bars_by_tk: Dict[str, List[Dict[str, Any]]] = {}

    def _pull(kv: Tuple[str, str]):
        tk, d0 = kv
        s_tk = (datetime.strptime(d0, "%Y-%m-%d") - timedelta(days=45)).strftime("%Y-%m-%d")
        try:
            return tk, rs._bars(tk, s_tk)
        except Exception:
            return tk, []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for tk, b_list in pool.map(_pull, list(earliest_by_tk.items())):
            bars_by_tk[tk] = b_list

    news_used = scored = 0
    for d, ticker, rep_p in items:
        try:
            bars = bars_by_tk.get(ticker) or []
            if not bars:
                continue
            after = [b for b in bars if b["date"] > d]
            before = [b for b in bars if b["date"] <= d]
            if not after:
                continue
            rep = json.loads(rep_p.read_text(encoding="utf-8")) if rep_p.is_file() else {}
            rdir = rep_p.parent
            dw = {}
            for dw_p in (
                config.BASE_DIR / "data" / "raw" / d / ticker / f"{ticker}_datawindow.json",
                config.BASE_DIR / "data" / "triage" / d / "force" / ticker / f"{ticker}_datawindow.json",
                config.BASE_DIR / "data" / "triage" / d / "_DEEP_RESEARCH" / ticker / f"{ticker}_datawindow.json",
            ):
                if dw_p.is_file():
                    try:
                        dw = json.loads(dw_p.read_text(encoding="utf-8")) or {}
                        break
                    except Exception:
                        dw = {}
            atr = _fnum(dw.get("RSI2 ATR14")) or _fnum((rep.get("plan") or {}).get("atr14")) or rs._atr14(before)
            stage = _dw_stage(dw)
            plan_a = _plan_from_md(rdir / f"{ticker}_summary.md")
            plan_b = _plan_from_md(rdir / f"{ticker}_independent.md")
            plan_j: Dict[str, Any] = {}
            wl_p = rdir / f"{ticker}_watch_levels.json"
            if wl_p.is_file():
                try:
                    wl = json.loads(wl_p.read_text(encoding="utf-8")) or {}
                    sp = wl.get("shares_plan") or {}
                    plan_j = {"verdict": wl.get("verdict"), "side": wl.get("side") or sp.get("side"),
                              "entry_type": sp.get("entry_type"),
                              **{k: _fnum(sp.get(k)) for k in ("entry_zone_low", "entry_zone_high",
                                                              "tactical_stop", "target_1", "target_2",
                                                              "breakout_level")},
                              "close_only_stop": bool(sp.get("close_only_stop")),
                              "catastrophic_r": _fnum(sp.get("catastrophic_r")) or 1.5,
                              "layers": sp.get("layers") if isinstance(sp.get("layers"), dict) else None}
                except Exception:
                    plan_j = {}
            if not plan_j:
                plan_j = _plan_from_md(rdir / f"{ticker}_arbitration.md")
            wa, wb, wj = _walk(plan_a, after, atr), _walk(plan_b, after, atr), _walk(plan_j, after, atr)
            spot = float(before[-1]["close"]) if before else None
            s0 = spy.get(d) or spy.get(max((x for x in spy_dates if x <= d), default=""))
            hz: Dict[str, Optional[float]] = {}
            for k in HORIZONS:
                if spot and len(after) >= k:
                    hz[f"h{k}"] = _pct(after[k - 1]["close"], spot)
                    ak_d = after[k - 1]["date"]
                    sk = spy.get(ak_d) or spy.get(max((x for x in spy_dates if x <= ak_d), default=""))
                    hz[f"s{k}"] = _pct(sk, s0)
                else:
                    hz[f"h{k}"] = hz[f"s{k}"] = None
            kind = str(rep.get("kind") or ("MANAGE" if rep.get("status") == "IN_TRADE" else "NEW")).upper()
            verdict = str(plan_j.get("verdict") or rep.get("verdict") or (rep.get("decision") or {}).get("code") or "")
            gate = "REJECTED_BY_GATE" if rep.get("level_gate_rejected") else str(rep.get("judge_verdict") or "")
            if gate == "REJECTED_BY_GATE":
                verdict = "REJECTED_BY_GATE"
            fails = (rep.get("audit") or {}).get("fails") or []
            gate_rule = re.sub(r"\$[\d.]+", "$X", str(fails[0]))[:180] if fails else ""
            alpha10 = (hz["h10"] - hz["s10"]) if hz["h10"] is not None and hz["s10"] is not None else None
            alpha21 = (hz["h21"] - hz["s21"]) if hz["h21"] is not None and hz["s21"] is not None else None
            min_low_10 = min(float(b["low"]) for b in after[:10]) if after else None
            fm = _failure_mode(plan_j or plan_a, wj if plan_j else wa, verdict, kind,
                               hz["h10"], hz["s10"], st=plan_j.get("tactical_stop"), min_low=min_low_10)
            nets = {"A": _voice_net(plan_a, wa), "B": _voice_net(plan_b, wb),
                    "J": _voice_net(plan_j, wj, fallback_verdict=verdict)}
            scored_nets = {k: v for k, v in nets.items() if v is not None}
            best_voice = max(scored_nets, key=scored_nets.get) if scored_nets else None
            worst_voice = min(scored_nets, key=scored_nets.get) if scored_nets else None

            infl_date, infl_alpha, infl_rvol = _inflection(before, after, spy)
            cached = prior_news.get((ticker, d))
            if cached:
                cls, src, heads_json, summary_txt = cached
            else:
                cls, src, heads_json, summary_txt = NO_CATALYST_TECHNICAL, None, None, None
                if infl_alpha is not None and abs(infl_alpha) < NEWS_ALPHA_PCT and hz["s10"] is not None and abs(hz["s10"]) >= 0.025:
                    cls = MARKET_OR_SECTOR_BETA
                notable = (fm in (FALSE_SKIP_MISSED_WINNER, WHIPSAWED_STOP_TOO_TIGHT,
                                  THESIS_WRONG_IDIOSYNCRATIC, MANAGE_WRONG_HOLD, TRUE_WIN)
                           or (hz["h10"] is not None and abs(hz["h10"]) >= 0.08))
                if notable and infl_alpha is not None and abs(infl_alpha) >= NEWS_ALPHA_PCT and news_used < news_lookups:
                    try:
                        from src.clients.news_client import fetch_window_headlines
                        from src.logic import postmortem as pm

                        news_used += 1
                        win = fetch_window_headlines(ticker, infl_date, pad_days=1)
                        heads = win.get("headlines") or []
                        filing = None
                        try:
                            filing = pm.fetch_filing_text(ticker, date.fromisoformat(str(infl_date)[:10]))
                        except Exception:
                            filing = None
                        cls = _reconcile(rep, heads, infl_date, fm, hz["h10"])
                        if filing and EXOGENOUS_NEWS_RE.search(filing.lower()[:4000]):
                            cls = EXOGENOUS_SHOCK
                        src = win.get("source") or ("sec" if filing else "checked_empty")
                        heads_json = json.dumps(heads[:8]) if heads else None
                        if filing or heads:
                            exp = pm.explain(ticker, date.fromisoformat(str(infl_date)[:10]), "IDIOSYNCRATIC",
                                             lambda *_a: filing, direction="RALLY" if infl_alpha > 0 else "DROP")
                            summary_txt = (exp.get("bullets") or filing or win.get("text") or "")[:900] or None
                    except Exception as e:
                        logger.debug(f"[attribution] {ticker} {d} news failed: {e}")

            spy_phase_val = str(((rep.get("quant") or {}).get("spy_regime") or {}).get("phase") or "") or _phase_for(d)
            cf_j = wj["r_limit"] if wj["r_limit"] is not None else wj["r_market"]
            with _db_lock, _get_connection() as conn:
                _init(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO outcome_attribution VALUES (" + ",".join("?" * 56) + ")",
                    (ticker, d, str(plan_j.get("side") or rep.get("side") or "LONG"), kind, verdict, gate,
                     str(rep.get("setup_lane") or (rep.get("plan") or {}).get("setup_lane") or ""),
                     spy_phase_val,
                     stage, str((((rep.get("horizons") or {}).get("1M") or {}).get("stance")) or ""),
                     str(plan_a.get("verdict") or ""), wa["r_market"], wa["r_limit"], wa["r_layer"], wa["fills"],
                     nets["A"], str(plan_b.get("verdict") or ""), wb["r_market"], wb["r_limit"], wb["r_layer"],
                     wb["fills"], nets["B"], str(plan_j.get("verdict") or verdict), cf_j, wj["r_limit"],
                     wj["r_layer"], wj["fills"], nets["J"], best_voice, worst_voice,
                     hz["h5"], hz["h10"], hz["h21"], hz["h63"], hz["s5"], hz["s10"], hz["s21"], hz["s63"],
                     alpha10, alpha21, wj.get("mfe_pct") or wa.get("mfe_pct"), wj.get("mae_pct") or wa.get("mae_pct"),
                     wj.get("nearest_unfilled_atr"), wj.get("post_stop_hit_t1") or wa.get("post_stop_hit_t1"),
                     fm, gate_rule, infl_date, infl_alpha, infl_rvol, cls, src, heads_json, summary_txt,
                     len(after), int(len(after) >= rs.HORIZON), _now_iso()))
                conn.commit()
            scored += 1
        except Exception as e:
            logger.debug(f"[attribution] {rep_p.name} failed: {e}")
            continue
    logger.info(f"[attribution] dossiers={len(dates)} scored={scored} news_lookups={news_used}")
    return {"dossiers": len(dates), "scored": scored, "news": news_used}


def summary(limit: int = 200) -> Dict[str, Any]:
    """Model A vs. Model B vs. Judge leaderboard (raw R + vs-SPY alpha by SPY regime) + OHLC/news breakdown."""
    with _db_lock, _get_connection() as conn:
        _init(conn)
        cur = conn.execute("SELECT * FROM outcome_attribution WHERE bars >= 5 ORDER BY date DESC LIMIT ?", (limit,))
        names = [c[0] for c in cur.description]
        all_rows = [dict(zip(names, r)) for r in cur.fetchall()]
        rows = [r for r in all_rows if (r.get("bars") or 0) >= 10]
        modes = conn.execute(
            "SELECT failure_mode, COUNT(*), ROUND(AVG(alpha10)*100, 2) FROM outcome_attribution WHERE bars >= 5"
            " GROUP BY failure_mode ORDER BY 2 DESC").fetchall()
        news = conn.execute(
            "SELECT news_attribution_class, COUNT(*) FROM outcome_attribution"
            " WHERE news_attribution_class IS NOT NULL GROUP BY news_attribution_class ORDER BY 2 DESC").fetchall()
        news_cards = [
            dict(zip(["ticker", "date", "verdict", "failure_mode", "news_class", "inflection_date",
                      "inflection_alpha_pct", "news_source", "summary"], r))
            for r in conn.execute(
                "SELECT ticker, date, verdict, failure_mode, news_attribution_class, inflection_date,"
                " inflection_alpha_pct, news_source, SUBSTR(COALESCE(news_summary, ''), 1, 240)"
                " FROM outcome_attribution WHERE news_attribution_class != 'NO_CATALYST_TECHNICAL'"
                " ORDER BY ABS(COALESCE(inflection_alpha_pct, 0)) DESC LIMIT 12").fetchall()
        ]
        gates = conn.execute(
            "SELECT veto_gate_rule, COUNT(*), AVG(j_r_market) FROM outcome_attribution"
            " WHERE COALESCE(veto_gate_rule, '') != '' AND bars >= 5 GROUP BY veto_gate_rule ORDER BY 2 DESC LIMIT 10").fetchall()
        approved_r_row = conn.execute(
            "SELECT AVG(j_net) FROM outcome_attribution WHERE bars >= 10 AND j_net IS NOT NULL").fetchone()
        approved_mean = round(float(approved_r_row[0]), 3) if (approved_r_row and approved_r_row[0] is not None) else None

    def _voice(sub: List[Dict[str, Any]], key: str) -> Dict[str, Any]:
        k = key.lower()
        picked = [r for r in sub if r.get(f"{k}_net") is not None]
        vals = [float(r[f"{k}_net"]) for r in picked]
        alphas = [float(r["alpha10"]) * 100.0 for r in picked if r.get("alpha10") is not None]
        wins = sum(1 for v in vals if v > 0.01)
        beat = sum(1 for a in alphas if a > 0)
        return {"n": len(vals), "win_rate": round(100 * wins / len(vals), 1) if vals else None,
                "mean_r": round(sum(vals) / len(vals), 3) if vals else None,
                "mean_alpha10_pct": round(sum(alphas) / len(alphas), 2) if alphas else None,
                "beat_spy10_pct": round(100 * beat / len(alphas), 1) if alphas else None}

    by_regime = []
    for ph in ("BULL_UPTREND", "REBOUND_RECOVERY", "ACTIVE_WATERFALL", "SECULAR_BEAR"):
        pr = [r for r in all_rows if r.get("spy_phase") == ph]
        if not pr:
            continue
        s10s = [float(r["s10"]) * 100.0 for r in pr if r.get("s10") is not None]
        a10s = [float(r["alpha10"]) * 100.0 for r in pr if r.get("alpha10") is not None and r.get("j_net") is not None]
        by_regime.append({
            "spy_phase": ph, "dossiers": len(pr),
            "spy_10d_mean_pct": round(sum(s10s) / len(s10s), 2) if s10s else None,
            "active_alpha10_pct": round(sum(a10s) / len(a10s), 2) if a10s else None,
            "model_a": _voice(pr, "a"), "model_b": _voice(pr, "b"), "judge": _voice(pr, "j"),
        })

    return {"mature": len(rows), "total_5b": len(all_rows),
            "approved_mean_r": approved_mean,
            "voices": {"model_a": _voice(rows, "a"), "model_b": _voice(rows, "b"), "judge": _voice(rows, "j")},
            "by_spy_regime": by_regime,
            "failure_modes": [{"mode": m, "n": n, "avg_alpha10_pct": a} for m, n, a in modes],
            "news_attribution": [{"class": c, "n": n} for c, n in news],
            "recent_news_cards": news_cards,
            "veto_lift": [{"gate_rule": g, "n": n,
                           "vetoed_mean_r": round(r, 3) if r is not None else None,
                           "veto_lift_r": round(approved_mean - r, 3) if (approved_mean is not None and r is not None) else None}
                          for g, n, r in gates]}
