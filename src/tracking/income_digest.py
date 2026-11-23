"""
INCOME tier and the after-close digest.

INCOME fires on held shares or CSP-eligible names that have run extended: Ext Z >= 2.0 in a
regime that is not a climax. Three constraints are load-bearing:

  * It is labelled a TOUCH PROBABILITY, never an expectancy. There is no options price data in
    this pipeline, so "this makes money" is not a claim that can be supported here.
  * Regime 2 is a hard "do NOT sell calls". Climax drifts +3.1% relative after the call is sold.
  * A post-crash regime (the index >15% off its high) needs a 5-10 bar expiry: touching a strike
    inside a dead-cat bounce is the base case, not an exception.

The digest carries everything deliberately excluded from push: non-PB onsets, stalking names that
reached their zone, the Code-20 secondary lane, the watch list ranked by measured R:R with stop
width, and the scoreboard delta.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from src.logic.data_window_filter import decode_action
from src.tracking.entry_risk_alerts import (
    EXT_Z_TRIM,
    Onset,
    _num,
    fire_entry,
    load_onsets_for_date,
)
from src.tracking.notify import is_digest_time, notify

logger = logging.getLogger(__name__)

# Measured in the corpus: P(touch within +1x Exp Move over 21 bars).
TOUCH_PROB_WITH_EXT_Z_GATE = 0.216
TOUCH_PROB_BASELINE = 0.382

# Short strikes at the Short Stop Loss were hit 63-73% of the time.
SHORT_STOP_LOSS_HIT_RATE = (0.63, 0.73)

# Climax drift after selling the call.
CLIMAX_RELATIVE_DRIFT_PCT = 3.1

POST_CRASH_DRAWDOWN_PCT = 15.0
POST_CRASH_MIN_BARS = 5
POST_CRASH_MAX_BARS = 10

CLIMAX_REGIME = 2
STRIKE_EXP_MOVE_MULTIPLE = 1.0


@dataclass
class IncomeSignal:
    ticker: str
    ext_z: float
    regime: Optional[int]
    close: Optional[float]
    exp_move_pct: Optional[float]
    index_drawdown_pct: Optional[float]
    strike: Optional[float] = None
    bars_to_expiry: Optional[int] = None
    blocked: bool = False
    reasons: List[str] = None

    def __post_init__(self):
        if self.reasons is None:
            self.reasons = []

    @property
    def is_climax(self) -> bool:
        return self.regime == CLIMAX_REGIME

    @property
    def is_post_crash(self) -> bool:
        return (self.index_drawdown_pct or 0.0) >= POST_CRASH_DRAWDOWN_PCT

    @property
    def expiry_window(self) -> str:
        if self.is_post_crash:
            return f"{POST_CRASH_MIN_BARS}-{POST_CRASH_MAX_BARS} bars (post-crash)"
        return "21 bars (standard)"


def covered_call_candidate(o: Onset, index_drawdown_pct: Optional[float] = None) -> Optional[IncomeSignal]:
    """Build an INCOME signal for an extended held name, or None when it is not a candidate.

    The strike is set at >= 1x Exp Move and is explicitly NOT the Short Stop Loss: a strike parked
    at the invalidation level was hit 63-73% of the time, which is the same as selling at the stop.
    """
    if o.ext_z is None or o.ext_z < EXT_Z_TRIM:
        return None

    sig = IncomeSignal(
        ticker=o.ticker,
        ext_z=o.ext_z,
        regime=o.regime,
        close=o.close,
        exp_move_pct=o.exp_move_pct,
        index_drawdown_pct=index_drawdown_pct,
    )

    if sig.is_climax:
        sig.blocked = True
        sig.reasons.append(
            f"Regime 2 (climax): do NOT sell calls. Calls sold into a climax drifted "
            f"{CLIMAX_RELATIVE_DRIFT_PCT:+.1f}% relative afterwards."
        )
        return sig

    if o.close and o.exp_move_pct:
        sig.strike = round(o.close * (1 + STRIKE_EXP_MOVE_MULTIPLE * o.exp_move_pct / 100.0), 2)
    sig.bars_to_expiry = POST_CRASH_MIN_BARS if sig.is_post_crash else 21

    sig.reasons.append(
        f"Ext Z {o.ext_z:.2f} >= {EXT_Z_TRIM}: extension is where premium is richest"
    )
    if sig.strike:
        sig.reasons.append(
            f"strike >= {STRIKE_EXP_MOVE_MULTIPLE:.0f}x Exp Move -> ${sig.strike:.2f} "
            f"(1x EM = {o.exp_move_pct:.2f}%)"
        )
        sig.reasons.append(
            f"do NOT place the strike at the Short Stop Loss (hit "
            f"{SHORT_STOP_LOSS_HIT_RATE[0]:.0%}-{SHORT_STOP_LOSS_HIT_RATE[1]:.0%})"
        )
    if sig.is_post_crash:
        sig.reasons.append(
            f"index is {sig.index_drawdown_pct:.0f}% off its high: use a "
            f"{POST_CRASH_MIN_BARS}-{POST_CRASH_MAX_BARS} bar expiry, not a monthly"
        )
    return sig


def income_body(sig: IncomeSignal) -> str:
    lines = [f"**{sig.ticker}** · covered-call candidate", ""]
    if sig.blocked:
        lines.extend(sig.reasons)
        lines.append("")
        lines.append("_No strike suggested: this is a do-not-sell condition._")
        return "\n".join(lines)

    lines.extend([
        f"- Ext Z: {sig.ext_z:.2f} · Regime: {sig.regime if sig.regime is not None else '?'}"
        f" · expiry: {sig.expiry_window}",
        f"- P(touch within +1x Exp Move, 21 bars): **{TOUCH_PROB_WITH_EXT_Z_GATE:.1%}**"
        f" vs {TOUCH_PROB_BASELINE:.1%} baseline — so this gate is an EXCLUSION, not an edge",
        "",
    ])
    lines.extend(f"- {r}" for r in sig.reasons)
    lines.extend([
        "",
        "**This is a touch probability, not an expectancy.** No options price data exists in "
        "this pipeline, so the premium collected and the downside if it is touched are both "
        "unmeasured here.",
    ])
    return "\n".join(lines)


def fire_income(signals: List[IncomeSignal], date: str, force: bool = False) -> List[str]:
    """Push each INCOME signal once per (tier, ticker, date).

    force=True is used only by run_digest. The digest is emitted after the close, which is by
    definition outside the interactive push window; INCOME findings computed from the same settled
    bar ship with it rather than being silently dropped. A mid-session INCOME call keeps the normal
    quiet-hours rule, so a 3 AM sweep still cannot page the phone.
    """
    pushed: List[str] = []
    for sig in signals:
        title = (f"{sig.ticker} DO NOT sell calls (climax)" if sig.blocked
                 else f"{sig.ticker} covered-call candidate")
        if notify("INCOME", title, income_body(sig),
                  dedupe_key=f"INCOME:{sig.ticker}:{date}", force=force):
            pushed.append(sig.ticker)
    return pushed


def collect_income(
    onsets: List[Onset],
    index_drawdown_pct: Optional[float] = None,
    holdings: Optional[List[str]] = None,
) -> List[IncomeSignal]:
    """Collect covered call candidates for held positions only."""
    holdings_set = {h.upper() for h in (holdings or []) if h}
    return [
        s for s in (covered_call_candidate(o, index_drawdown_pct) for o in onsets if o.ticker in holdings_set)
        if s is not None
    ]


# =====================================================================================
# DIGEST
# =====================================================================================

CODE20_REVERSAL_ACTION_CODE = 20


@dataclass
class DigestSection:
    title: str
    lines: List[str]


# The one screen the user actually reads: what to act on, what to accumulate, what to wait for.
_BRIEF_CACHE: List[Any] = [0.0, None]
_BRIEF_TTL_SEC = 60.0


def build_executive_brief(limit: int = 5) -> Dict[str, Any]:
    """Three buckets from the latest research dossiers + watch_targets. Read-only, cached 60s.

    act_now      actionable in-zone shares (R:R >= 2) and actionable defined-risk spreads
    compounders  3M+6M+1Y+MULTI_YEAR FAVORABLE, veto NONE, above stop, 1M not UNFAVORABLE
    shopping     same long thesis but 1W/1M UNFAVORABLE (Stage-4 pullback): wait for the trend
    """
    now_ts = time.time()
    if _BRIEF_CACHE[1] is not None and (now_ts - _BRIEF_CACHE[0]) < _BRIEF_TTL_SEC:
        return _BRIEF_CACHE[1]
    out: Dict[str, Any] = {"act_now": [], "compounders": [], "bottom_fish": [],
                           "shopping_list": [], "quick_trades": [], "as_of": None}
    try:
        import glob
        import json
        import os
        import sqlite3

        from src import config

        latest: Dict[str, tuple] = {}
        for fp in glob.glob(os.path.join(str(config.BASE_DIR), "reports", "*", "*_report.json")):
            d, fn = fp.replace("\\", "/").split("/")[-2:]
            tk = fn.replace("_report.json", "").upper()
            if tk not in latest or d > latest[tk][0]:
                latest[tk] = (d, fp)

        db = config.research_watch_db_path()
        wt: Dict[str, Dict[str, Any]] = {}
        if os.path.exists(str(db)):
            # Read-only brief must never stall on a writer lock or fail the whole brief if WAL -shm cannot open ?mode=ro.
            for uri_opts in ("mode=ro", "immutable=1"):
                try:
                    conn = sqlite3.connect(f"file:{db}?{uri_opts}", uri=True, timeout=0.2)
                    try:
                        conn.row_factory = sqlite3.Row
                        wt = {r["ticker"]: dict(r) for r in conn.execute(
                            "SELECT ticker, last_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,"
                            " verdict, status, options_structure, options_summary, options_actionable FROM watch_targets")}
                    finally:
                        conn.close()
                    break
                except sqlite3.OperationalError:
                    continue

        for tk, (d, fp) in latest.items():
            try:
                with open(fp, encoding="utf-8") as fh:
                    rep = json.loads(fh.read())
            except Exception:
                continue
            hz = rep.get("horizons") or {}
            st = {k: (hz.get(k) or {}).get("stance") for k in ("1W", "1M", "3M", "6M", "1Y", "MULTI_YEAR")}
            veto = (rep.get("audit") or {}).get("veto") or rep.get("veto") or "NONE"
            w = wt.get(tk) or {}
            plan = rep.get("plan") or {}
            spot = float(w.get("last_price") or (rep.get("as_of") or {}).get("live_price")
                         or (rep.get("as_of") or {}).get("close") or 0)
            lo = float(w.get("entry_zone_low") or plan.get("entry_zone_low") or 0)
            hi = float(w.get("entry_zone_high") or plan.get("entry_zone_high") or 0)
            stop = float(w.get("tactical_stop") or plan.get("tactical_stop") or 0)
            t1 = float(w.get("target_1") or plan.get("target_1") or 0)
            if not spot:
                continue
            q = rep.get("quant") or {}
            hv20 = float(q.get("hv20") or 0)
            dd52 = float(q.get("dd_from_52w") or 0)
            if -1.0 < dd52 < 0.0:
                dd52 = round(dd52 * 100.0, 1)
            long_fav = st["1Y"] == "FAVORABLE" or st["MULTI_YEAR"] == "FAVORABLE"
            in_zone = bool(lo > 0 and hi > 0 and lo <= spot <= hi * 1.005)
            leaps = ((rep.get("options_menu") or {}).get("leaps") or {})
            row = {"ticker": tk, "date": d, "spot": round(spot, 2), "zone": [round(lo, 2), round(hi, 2)],
                   "stop": round(stop, 2), "t1": round(t1, 2), "in_zone": in_zone, "dd_52w_pct": round(dd52, 1),
                   "hv20": round(hv20, 1),
                   "thesis": str((hz.get("MULTI_YEAR") or {}).get("why")
                                 or (hz.get("1Y") or {}).get("why") or "")[:150],
                   "leaps": leaps.get("summary"), "leaps_time_value_pct": leaps.get("time_value_pct")}

            # High-velocity (HV20 >= 55%) names belong in 1-5d quick tactical trades, NEVER long-term bottom-fishing,
            # even when an LLM likes the multi-year narrative (e.g. OKLO, IREN, NBIS, CRWV).
            dvol = float(q.get("dollar_vol_20d") or 0)
            if hv20 >= 62.0 and (dd52 <= -20.0 or st["1M"] == "UNFAVORABLE"):
                mode_q = "Bear Put / Credit Call" if st["1M"] == "UNFAVORABLE" else "1-5d Oversold Bounce"
                out["quick_trades"].append({**row, "vehicle": mode_q, "kind": "QUICK_TACTICAL"})
                continue

            if veto not in ("NONE", "EVENT_RISK") or not long_fav:
                continue
            # Deep-discount secular franchises (-20%+, controlled HV < 62%, liquid >= $150M/day) get a bottom-fishing plan.
            is_franchise = (0 < hv20 < 62.0) and (dvol == 0 or dvol >= 150_000_000)
            if is_franchise and st["1Y"] == "FAVORABLE" and st["MULTI_YEAR"] == "FAVORABLE" and dd52 <= -20.0 and (
                    (stop > 0 and spot <= stop) or st["1W"] == "UNFAVORABLE" or st["1M"] == "UNFAVORABLE"):
                out["bottom_fish"].append({**row, "playbook": "CSP at 20d low · add Shares/LEAPS > 20SMA"})
            if stop > 0 and spot <= stop:
                continue
            if veto == "NONE" and all(st[k] == "FAVORABLE" for k in ("3M", "6M", "1Y", "MULTI_YEAR")) and st["1M"] != "UNFAVORABLE":
                row["above_zone_pct"] = round(((spot - hi) / hi) * 100, 1) if hi > 0 else 0.0
                out["compounders"].append(row)
            elif veto == "NONE" and (st["1W"] == "UNFAVORABLE" or st["1M"] == "UNFAVORABLE"):
                row["wait_why"] = "Stage-4 tape: wait for a daily close back above the 20 EMA"
                out["shopping_list"].append(row)

        for tk, w in wt.items():
            if w.get("options_actionable") and str(w.get("options_structure") or "NONE").upper() != "NONE":
                spot = float(w.get("last_price") or 0)
                lo, hi = float(w.get("entry_zone_low") or 0), float(w.get("entry_zone_high") or 0)
                stop, t1 = float(w.get("tactical_stop") or 0), float(w.get("target_1") or 0)
                if spot > 0 and not (stop > 0 and ((t1 > stop and spot <= stop) or (t1 < stop and spot >= stop))):
                    out["act_now"].append({"ticker": tk, "spot": round(spot, 2), "zone": [round(lo, 2), round(hi, 2)],
                                           "stop": round(stop, 2), "t1": round(t1, 2), "rr": 1.8,
                                           "vehicle": w.get("options_structure"),
                                           "vehicle_summary": w.get("options_summary"), "kind": "OPTIONS", "in_zone": True})
                    continue
            if any(x["ticker"] == tk for x in out["act_now"]):
                continue
            spot, lo, hi = (float(w.get("last_price") or 0), float(w.get("entry_zone_low") or 0),
                            float(w.get("entry_zone_high") or 0))
            stop, t1 = float(w.get("tactical_stop") or 0), float(w.get("target_1") or 0)
            if not (spot > 0 and stop > 0 and t1 > spot and lo <= spot <= hi * 1.005):
                continue
            rr = (t1 - spot) / (spot - stop) if spot > stop else 0.0
            if rr < 2.0 or not str(w.get("verdict") or "").upper().startswith(("ENTER", "STALK")):
                continue
            out["act_now"].append({"ticker": tk, "spot": round(spot, 2), "zone": [round(lo, 2), round(hi, 2)],
                                   "stop": round(stop, 2), "t1": round(t1, 2), "rr": round(rr, 2),
                                   "vehicle": "SHARES", "kind": "SHARES", "in_zone": True})

        # Read warm catalyst caches only (never block /api/desk/today on cold provider calls).
        try:
            from src.tracking import catalyst_ledger as _cl

            hit_0 = _cl._0DTE_CACHE.get("v")
            for s0 in (hit_0[2] if hit_0 else []):
                if s0.get("status") != "CONFLUENCE_TRIGGERED":
                    continue
                q_row = {"ticker": s0["ticker"], "spot": round(float(s0.get("entry") or 0), 2),
                         "zone": [None, None], "stop": s0.get("stop"), "t1": s0.get("target_1"),
                         "rr": s0.get("rr"), "vehicle": f"0DTE {s0.get('research_side') or ''}".strip(),
                         "kind": "CATALYST_0DTE", "in_zone": True}
                out["act_now"].append(q_row)
                out["quick_trades"].insert(0, q_row)
            hit_w = _cl._WATCH_CACHE.get(datetime.now().strftime("%Y-%m-%d"))
            for ev in ((hit_w[1].get("day0_reactions") if hit_w else None) or [])[:3]:
                c_row = {"ticker": ev["ticker"], "spot": ev.get("close"),
                         "zone": [None, None], "stop": None, "t1": None, "rr": None,
                         "vehicle": f"1W {ev['side']} ({ev.get('gap_pct', 0):+.1f}%)", "kind": "CATALYST_1W", "in_zone": True}
                out["act_now"].append(c_row)
                out["quick_trades"].insert(0, c_row)
        except Exception as e:
            logger.debug(f"catalyst lanes skipped in brief: {e}")

        # Live-quote overlay for all brief tickers (single fast Schwab batch call, <250ms, cached 60s)
        # so NVDA/AVGO/AMD/GOOGL NEVER show stale Friday closes or conflicting prices across columns.
        all_buckets = ("act_now", "compounders", "bottom_fish", "shopping_list", "quick_trades")
        brief_syms = sorted({str(r.get("ticker") or "").upper() for k in all_buckets for r in out[k] if r.get("ticker")})
        live_map: Dict[str, Dict[str, float]] = {}
        if brief_syms and not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from src.clients.schwab_client import get_schwab_client
                q_resp = get_schwab_client().get_quotes(brief_syms).json()
                if isinstance(q_resp, dict):
                    for sym_k, payload_q in q_resp.items():
                        qd = (payload_q or {}).get("quote") or {}
                        px = float(qd.get("lastPrice") or qd.get("mark") or 0.0)
                        hi52 = float(qd.get("52WeekHigh") or 0.0)
                        if px > 0:
                            live_map[sym_k.upper()] = {"spot": px, "hi52": hi52}
            except Exception as e_lq:
                logger.debug(f"executive brief live Schwab batch skipped: {e_lq}")

        for k in all_buckets:
            deduped = []
            seen_tk = set()
            for r in out[k]:
                tk_u = str(r.get("ticker") or "").upper()
                if not tk_u or tk_u in seen_tk:
                    continue
                seen_tk.add(tk_u)
                lq = live_map.get(tk_u)
                if lq:
                    px = round(lq["spot"], 2)
                    r["spot"] = px
                    if lq["hi52"] > 0:
                        r["dd_52w_pct"] = round(((px / lq["hi52"]) - 1.0) * 100.0, 1)
                    z = r.get("zone") or [0, 0]
                    lo_z, hi_z = float(z[0] or 0), float(z[1] or 0)
                    r["in_zone"] = bool(lo_z > 0 and hi_z > 0 and lo_z <= px <= hi_z * 1.005)
                    if hi_z > 0 and "above_zone_pct" in r:
                        r["above_zone_pct"] = round(((px - hi_z) / hi_z) * 100.0, 1)
                    st_z, t1_z = float(r.get("stop") or 0), float(r.get("t1") or 0)
                    if k == "act_now" and r.get("kind") == "SHARES":
                        if not (st_z > 0 and t1_z > px and r["in_zone"] and px > st_z):
                            continue
                        rr_live = round((t1_z - px) / (px - st_z), 2)
                        if rr_live < 2.0:
                            continue
                        r["rr"] = rr_live
                # Drop bottom-fish entries that have already rallied out of -20% discount territory
                if k == "bottom_fish" and float(r.get("dd_52w_pct") or 0.0) > -18.0:
                    continue
                deduped.append(r)
            out[k] = deduped

        # Re-check act_now share stops against STOP_ATR_MIN so sub-noise fake R:R 7.97 rows don't surface
        from src.tracking.rr_config import STOP_ATR_MIN
        clean_act = []
        for r in out["act_now"]:
            if r.get("kind") == "SHARES":
                sp_a, st_a = float(r.get("spot") or 0), float(r.get("stop") or 0)
                if sp_a > 0 and st_a > 0 and ((sp_a - st_a) / sp_a) < 0.015:
                    continue
            clean_act.append(r)
        out["act_now"] = clean_act

        out["compounders"].sort(key=lambda x: (not x["in_zone"], abs(x.get("above_zone_pct") or 0)))
        out["bottom_fish"].sort(key=lambda x: float(x.get("dd_52w_pct") or 0))  # deepest franchise discount first
        out["act_now"].sort(key=lambda x: -float(x.get("rr") or 0))
        for k in all_buckets:
            out[k] = out[k][:max(1, int(limit))]
        from zoneinfo import ZoneInfo
        out["as_of"] = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M ET")
    except Exception as e:
        logger.warning(f"executive brief build failed: {e}")
        # A locked/absent DB must degrade to the last good brief, never to an empty desk.
        if _BRIEF_CACHE[1] is not None:
            return _BRIEF_CACHE[1]
    _BRIEF_CACHE[0], _BRIEF_CACHE[1] = now_ts, out
    return out


def format_executive_brief_md(brief: Optional[Dict[str, Any]]) -> str:
    """Terse Markdown for the phone/bell digest. Empty string when there is nothing to say."""
    if not brief:
        return ""
    lines: List[str] = ["### 📋 Executive brief (act · accumulate · wait)"]
    for key, title in (("act_now", "⚡ Act today"), ("compounders", "🏛️ Compounders in zone"),
                       ("shopping_list", "⏳ Shopping list (wait for trend)")):
        rows = brief.get(key) or []
        if not rows:
            continue
        lines.append(f"**{title}**")
        for r in rows:
            bits = [f"${r['spot']:,.2f}"]
            if r.get("zone") and r["zone"][1]:
                bits.append(f"zone ${r['zone'][0]:,.2f}-${r['zone'][1]:,.2f}")
            if r.get("stop"):
                bits.append(f"stop ${r['stop']:,.2f}")
            if r.get("t1"):
                bits.append(f"T1 ${r['t1']:,.2f}")
            if r.get("rr"):
                bits.append(f"R:R {r['rr']}")
            if r.get("vehicle") and r["vehicle"] != "SHARES":
                bits.append(str(r["vehicle"]))
            if r.get("wait_why"):
                bits.append(r["wait_why"])
            lines.append(f"- **{r['ticker']}** · " + " · ".join(bits))
    return "\n".join(lines) if len(lines) > 1 else ""


def build_digest(
    date: str,
    onsets: List[Onset],
    entry_digest_candidates: Optional[List[Dict[str, Any]]] = None,
    code20_on_action: Optional[List[str]] = None,
    holdings: Optional[List[str]] = None,
    scoreboard_delta: Optional[str] = None,
    executive_brief: Optional[Dict[str, Any]] = None,
) -> str:
    """The after-close summary. Everything here is a deliberate non-push."""
    holdings_set = {h.upper() for h in (holdings or [])}
    sections: List[DigestSection] = []

    # 1. Non-PB R:R onsets -- the whole reason a digest exists.
    non_pb = [c for c in (entry_digest_candidates or []) if not c.get("pb")]
    if non_pb:
        sections.append(DigestSection("Non-PB R:R onsets (measured flat/negative -> no push)", [
            f"- {c['ticker']} RR {c.get('rr_at_market')} · stop "
            f"{c.get('stop_width_atr')} ATR · {'; '.join(c.get('reasons', []))}"
            for c in non_pb
        ]))

    # 2. Stalking names that reached their zone.
    in_zone = [
        o for o in onsets
        if o.packs_present and o.in_zone and o.rr_ok and o.rr_at_market is not None
        and o.ticker in holdings_set
    ]
    if in_zone:
        sections.append(DigestSection("Held names now in zone", [
            f"- {o.ticker} RR {_num(o.rr_at_market, '.1f')} · stop {_num(o.stop_width_atr)} ATR"
            for o in sorted(in_zone, key=lambda x: -(x.rr_at_market or 0))
        ]))

    # 3. Code 20 REVERSAL -- a secondary lane, +0.05R. Never a push.
    rev = [o for o in onsets if o.action_code == CODE20_REVERSAL_ACTION_CODE]
    rev_tickers = [t for t in (code20_on_action or [])] or [o.ticker for o in rev]
    if rev_tickers:
        sections.append(DigestSection(
            "Code 20 REVERSAL BUY (secondary lane, ~+0.05R -- no push)", [
                f"- {t} ({decode_action(CODE20_REVERSAL_ACTION_CODE)})" for t in rev_tickers
            ]
        ))

    # 4. Watch list. Sorting by raw R:R alone is the defect this whole tier exists to prevent: a
    # 0.02-ATR stop reports RR 250 and takes the top slot while the ratio means nothing. Rows whose
    # stop is inside noise are therefore demoted BELOW every row with a measurable stop, and R:R
    # only orders rows that are actually comparable.
    watchable = [o for o in onsets if o.packs_present and o.rr_at_market is not None]
    watchable.sort(key=lambda o: (o.stop_tight, -(o.rr_at_market or 0)))
    if watchable:
        sections.append(DigestSection("Watch list by RR@mkt (stop width matters more than the ratio)", [
            f"- {o.ticker} RR {_num(o.rr_at_market, '.1f')}"
            + (f" ⚠️ {_num(o.stop_width_atr)} ATR inside noise — ratio not comparable"
               if o.stop_tight
               else f" · {_num(o.stop_width_atr)} ATR")
            + (f" · {o.lane}" if o.lane else "")
            for o in watchable[:25]
        ]))

    # 5. Scoreboard delta.
    sections.append(DigestSection("Scoreboard delta", [f"- {scoreboard_delta or 'no change'}"]))

    header = [f"**Daily digest · {date} MT**", ""]
    brief_md = format_executive_brief_md(executive_brief) if executive_brief else ""
    if brief_md:
        header.append(brief_md)
        header.append("")
    if not sections[:-1]:
        header.append("_No non-PB onsets, no in-zone held names, no code-20. Quiet session._")
        header.append("")
    for s in sections:
        header.append(f"### {s.title}")
        header.extend(s.lines)
        header.append("")
    return "\n".join(header)


def run_digest(
    date: Optional[str] = None,
    holdings: Optional[List[str]] = None,
    scoreboard_delta: Optional[str] = None,
    notify_enabled: bool = True,
) -> Dict[str, Any]:
    """Emit the digest and the INCOME tier together. Both are after-close work."""
    date = date or datetime.now().strftime("%Y-%m-%d")
    onsets = load_onsets_for_date(date)

    entry = fire_entry(onsets, date) if notify_enabled else {
        "pushed": [], "digest_candidates": [], "checked": len(onsets),
    }

    if holdings is None:
        try:
            from src.tracking.position_state import list_open
            pos_data = list_open()
            if isinstance(pos_data, dict):
                open_pos = pos_data.get("open_positions", pos_data)
                if isinstance(open_pos, dict):
                    holdings = list(open_pos.keys())
                elif isinstance(open_pos, list):
                    holdings = [p.get("ticker", "") for p in open_pos if isinstance(p, dict)]
        except Exception as e:
            logger.warning(f"Could not load holdings for income digest: {e}")
            holdings = []

    income_signals = collect_income(onsets, holdings=holdings)
    # Only deliver out-of-window when the digest itself is actually due.
    after_close = is_digest_time()
    income_pushed = fire_income(income_signals, date, force=after_close) if notify_enabled else []

    body = build_digest(
        date=date,
        onsets=onsets,
        entry_digest_candidates=entry["digest_candidates"],
        holdings=holdings,
        scoreboard_delta=scoreboard_delta,
        executive_brief=build_executive_brief(5),
    )
    digest_sent = notify("DIGEST", f"Daily digest {date}", body,
                         dedupe_key=f"DIGEST:{date}") if notify_enabled else False

    return {
        "date": date,
        "onsets_scanned": len(onsets),
        "entry_pushed": entry["pushed"],
        "non_pb_onsets": [c["ticker"] for c in entry["digest_candidates"] if not c.get("pb")],
        "income_candidates": [s.ticker for s in income_signals],
        "income_blocked_climax": [s.ticker for s in income_signals if s.blocked],
        "income_pushed": income_pushed,
        "digest_sent": digest_sent,
        "after_close": after_close,
        "digest_body": body,
    }