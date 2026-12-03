"""Layered entry: scale into a research plan instead of one resting limit that may never fill.

Measured Oct 28 2026 on 203 deep-research plans (Aug-Oct 2026, daily bars, plan stop and T1,
stop first on a shared bar; script: /tmp/rev/dr layers replay, numbers in AGENTS.md):

| R:R at market | all at market | one limit at zone top | 1/3 market + 1/3 zone top + 1/3 zone low |
|---|---|---|---|
| >= 1.5 (n=67)  | +0.23R mean / -0.02 median | +0.39R / +0.00, 15% never fill | +0.41R / +0.15, always a fill |
| <  1.5 (n=136) | -0.14R | -0.08R | -0.09R (the market starter does not help) |

So: a market STARTER only when R:R at market >= LAYER_RR_MIN and no earnings inside the block
window; otherwise limits only (zone top, mid, zone low). Total share count is sized so the risk
if EVERY tranche fills equals the risk budget, so averaging down never adds risk beyond the plan.
Unfilled tranches cancel on a daily close below the stop or when T1 prints. n=67 is small: the
lane is UNMEASURED and forward-logged as LAYERED_ENTRY.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

LAYER_RR_MIN = 1.5
STARTER_CAP_ATR = 0.10  # marketable-limit cap above spot for the starter
MAX_TOTAL_SHARES = 500
LAYER_MIN_GAP_ATR = 0.10  # tranches closer than this are one order split for nothing


def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def build_layers(
    spot: Any,
    zone_lo: Any,
    zone_hi: Any,
    stop: Any,
    t1: Any,
    atr: Any,
    risk_budget_usd: float,
    earnings_days: Optional[int] = None,
    earnings_block_days: int = 7,
    rr_min: float = LAYER_RR_MIN,
    implied_move_pct: Optional[float] = None,
    gap_pct: Optional[float] = None,
    equity_usd: float = 0.0,
    event_risk: bool = False,
    stage: Optional[int] = None,
    pyramid: bool = False,
) -> Optional[Dict[str, Any]]:
    """Tranches for a long plan, or None when no valid layering exists (never invents levels).

    Stage-4 decliners disable only the MARKET starter (LIMITS_ONLY scaling on pullbacks).
    When `pyramid=True`, rungs enforce >= 0.35 ATR spacing down toward the structural floor and
    inverse-pyramid share weights (25% / 35% / 40%) so probes start small and deep flushes get the
    best size, while total risk if ALL tranches fill stays <= risk_budget_usd (1R).
    """
    from src.tracking import trade_rules as _tr

    spot, lo, hi, stop, t1, atr = (_f(x) for x in (spot, zone_lo, zone_hi, stop, t1, atr))
    if min(spot, lo, hi, stop, t1) <= 0 or not (stop < lo <= hi < t1):
        return None
    if not (stop < spot < t1):
        return None
    rr_mkt = (t1 - spot) / (spot - stop)
    earnings_blocked = earnings_days is not None and 0 <= int(earnings_days) <= earnings_block_days
    event_only = event_risk and not earnings_blocked
    if event_only:
        earnings_blocked, earnings_days = True, 0
    stage4_no_starter = (stage == 4)

    starter = (rr_mkt >= rr_min and not earnings_blocked and not stage4_no_starter and spot >= lo)
    prices: List[tuple] = []
    if pyramid and atr > 0:
        min_gap = 0.35 * atr
        # Volatility-scaled stop room: high-vol stocks (daily ATR >= 4% of spot, e.g. NVDA 6.4%, CRWV 12.6%)
        # require >= 1.0x ATR above stop so normal daily noise doesn't wick out resting limits; calm names use >= 0.75x ATR.
        high_vol = (atr / spot) >= 0.04
        min_stop_room = max((1.0 if high_vol else 0.75) * atr, 0.015 * spot)
        stop_buf = stop + min_stop_room
        if starter:
            prices.append(("MARKET", round(spot, 2)))
        elif hi >= stop_buf and hi < spot - 0.005:
            prices.append(("LIMIT", round(hi, 2)))
        elif lo >= stop_buf and lo < spot - 0.005:
            prices.append(("LIMIT", round(lo, 2)))

        if prices:
            top_p = prices[-1][1]
            # Rung 2: Zone Low if >= 0.35 ATR below Rung 1, else step 0.35 ATR down (respecting min_stop_room above stop)
            cand2 = min(lo, top_p - min_gap) if lo < top_p - 0.005 else (top_p - min_gap)
            if cand2 < spot - 0.005 and top_p - cand2 >= 0.20 * atr and cand2 >= stop_buf:
                prices.append(("LIMIT", round(cand2, 2)))
            # Rung 3: Deep washout bid near structural floor (stop + min_stop_room), >= 0.30 ATR below Rung 2
            prev_p = prices[-1][1]
            cand3 = max(stop_buf, min(lo, prev_p - 0.45 * atr))
            if len(prices) < 3 and cand3 < prev_p - 0.25 * atr and cand3 >= stop_buf and cand3 < spot - 0.005:
                prices.append(("LIMIT", round(cand3, 2)))
        # Fallback if tight stop left 0 spaced rungs while hi/lo sit below spot with valid buffer
        if not prices:
            for p in sorted({round(x, 2) for x in (hi, lo) if stop + 0.50 * atr <= x < spot - 0.005}, reverse=True):
                if not prices or prices[-1][1] - p >= LAYER_MIN_GAP_ATR * atr:
                    prices.append(("LIMIT", p))
    else:
        if starter:
            limits = [p for p in (hi, lo) if p < spot - 0.005]
        else:
            limits = [p for p in (hi, (hi + lo) / 2.0, lo) if p < spot - 0.005]
        limits = sorted({round(p, 2) for p in limits}, reverse=True)
        if starter:
            prices.append(("MARKET", round(spot, 2)))
        for p in limits:
            if atr > 0 and prices and prices[-1][1] - p < LAYER_MIN_GAP_ATR * atr:
                continue
            prices.append(("LIMIT", p))

    if not prices:
        return None

    n = len(prices)
    size_cap = None
    notional_total = _tr.max_shares_by_notional(max(p for _, p in prices), equity_usd)
    gap_total = _tr.max_shares_by_earnings_gap(
        spot, implied_move_pct, earnings_days, gap_pct=gap_pct,
    )
    total_cap = min(MAX_TOTAL_SHARES, notional_total)
    if gap_total is not None and gap_total < total_cap:
        total_cap, size_cap = gap_total, "earnings_gap"

    if pyramid and n >= 2:
        weights = (0.40, 0.60) if n == 2 else (0.25, 0.35, 0.40)[:n]
        w_risk = sum(w * (p - stop) for w, (_, p) in zip(weights, prices))
        raw_total = int(float(risk_budget_usd) / w_risk) if w_risk > 0 else 0
        if raw_total > total_cap:
            raw_total = total_cap
            size_cap = size_cap or "notional"
        if raw_total < n:
            if total_cap < 1 or float(risk_budget_usd) <= 0:
                shares_list = []
            else:
                # Tiny share count (e.g. $1,000+ stock): 1 share per affordable rung from top
                shares_list = []
                rem_b = float(risk_budget_usd)
                for _, p in prices:
                    if len(shares_list) < total_cap and (p - stop) <= rem_b or not shares_list:
                        if len(shares_list) < total_cap:
                            shares_list.append(1)
                            rem_b -= (p - stop)
                prices = prices[:len(shares_list)]
                n = len(prices)
        else:
            shares_list = [max(1, int(round(raw_total * w))) for w in weights]
            # Trim highest-priced tranche first if rounding nudged risk above budget or total_cap
            while sum(shares_list) > total_cap and max(shares_list) > 1:
                idx = next(i for i, s in enumerate(shares_list) if s > 1)
                shares_list[idx] -= 1
            while sum(s * (p - stop) for s, (_, p) in zip(shares_list, prices)) > float(risk_budget_usd) + 1e-6 and max(shares_list) > 1:
                idx = next(i for i, s in enumerate(shares_list) if s > 1)
                shares_list[idx] -= 1
        if not shares_list or sum(shares_list) < 1:
            return {"mode": "NO_SIZE", "tranches": [], "total_shares": 0, "risk_usd_if_all_fill": 0.0,
                    "avg_price_if_all_fill": None, "rr_at_market": round(rr_mkt, 2),
                    "stop": round(stop, 2), "target_1": round(t1, 2), "size_cap": size_cap or "notional",
                    "why": f"account caps allow 0 shares ({size_cap or 'notional'} cap at this price)",
                    "cancel_rule": "n/a", "lane": "LAYERED_ENTRY", "label": "UNMEASURED"}
    else:
        risk_sum = sum(p - stop for _, p in prices)
        each = int(float(risk_budget_usd) / risk_sum) if risk_sum > 0 else 0
        each = max(1, min(each, MAX_TOTAL_SHARES // n))
        capped_each = max(0, total_cap // n)
        if capped_each < each:
            each = capped_each
            size_cap = size_cap or "notional"
        if each < 1:
            return {"mode": "NO_SIZE", "tranches": [], "total_shares": 0, "risk_usd_if_all_fill": 0.0,
                    "avg_price_if_all_fill": None, "rr_at_market": round(rr_mkt, 2),
                    "stop": round(stop, 2), "target_1": round(t1, 2), "size_cap": size_cap or "notional",
                    "why": f"account caps allow 0 shares ({size_cap or 'notional'} cap at this price)",
                    "cancel_rule": "n/a", "lane": "LAYERED_ENTRY", "label": "UNMEASURED"}
        shares_list = [each] * n

    tranches = []
    for i, ((kind, p), sh) in enumerate(zip(prices, shares_list), 1):
        tr = {
            "n": i,
            "type": kind,
            "price": p,
            "shares": sh,
            "rr_at_fill": round((t1 - p) / (p - stop), 2),
            "status": "ARMED",
            "fill_price": None,
            "filled_at": None,
            "note": "",
        }
        if kind == "MARKET":
            tr["limit_cap"] = round(spot + STARTER_CAP_ATR * atr, 2) if atr > 0 else round(spot, 2)
        tranches.append(tr)

    total = sum(t["shares"] for t in tranches)
    avg = sum(t["price"] * t["shares"] for t in tranches) / total if total > 0 else 0.0
    if starter:
        why = f"R:R at market {rr_mkt:.2f} >= {rr_min:g}: starter probe now, pyramid larger tranches on pullbacks"
    elif stage4_no_starter:
        why = "Stage-4 downtrend: no market starter — pyramid resting limit tranches into support only"
    elif event_only:
        why = "binary event risk: no starter before it, limits only"
    elif earnings_blocked:
        why = f"earnings in {earnings_days} trading days: no starter through the print, limits only"
    else:
        why = f"R:R at market {rr_mkt:.2f} < {rr_min:g}: no starter (measured no help), limits only"
    if size_cap == "earnings_gap":
        if gap_pct is not None and float(gap_pct) > 0:
            why += (
                f"; capped to {total} shares so a {float(gap_pct):.1f}% earnings gap "
                f"loses <= ${_tr.MAX_EARNINGS_GAP_LOSS_USD:.0f}"
            )
        else:
            why += (
                f"; capped to {total} shares so a 2x-implied-move earnings gap "
                f"loses <= ${_tr.MAX_EARNINGS_GAP_LOSS_USD:.0f}"
            )
    elif size_cap == "notional":
        why += f"; capped to {total} shares at {_tr.MAX_POSITION_NOTIONAL_PCT:.0%} of equity"
    return {
        "mode": "STARTER_PLUS_LIMITS" if starter else "LIMITS_ONLY",
        "rr_at_market": round(rr_mkt, 2),
        "size_cap": size_cap,
        "tranches": tranches,
        "total_shares": total,
        "avg_price_if_all_fill": round(avg, 2),
        "risk_usd_if_all_fill": round(sum(t["shares"] * (t["price"] - stop) for t in tranches), 2),
        "stop": round(stop, 2),
        "initial_stop": round(stop, 2),
        "target_1": round(t1, 2),
        "initial_target_1": round(t1, 2),
        "filled_shares": 0,
        "blended_avg": None,
        "scaled_50_at_t1": False,
        "realized_r": 0.0,
        "bars_since_fill": 0,
        "recalibrated_at": None,
        "events": [],
        "cancel_rule": f"cancel unfilled tranches on a daily close below {stop:.2f} or when T1 {t1:.2f} prints",
        "why": why,
        "lane": "LAYERED_ENTRY",
        "label": _layered_measurement_label(),
    }


def _layered_measurement_label() -> str:
    """Live empirical badge from the measurement registry (never a hardcoded UNMEASURED)."""
    try:
        from src.tracking.forward_log import measurement_badge

        return measurement_badge("LAYERED_ENTRY")
    except Exception:
        return "UNMEASURED"


ARRIVAL_CHECK_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["THESIS_INTACT", "CATALYST_WAIT", "THESIS_BROKEN"]},
        "cited_headline": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "cited_headline", "reason"],
    "additionalProperties": False,
}

ARRIVAL_CHECK_SYS = (
    "You are a strict institutional catalyst auditor. You DO NOT judge charts, price momentum, or red candles. "
    "You ONLY evaluate whether POST-PLAN news headlines materially break the original trade thesis.\n"
    "Rules:\n"
    "1. THESIS_BROKEN: ONLY if a post-plan headline reports concrete fundamental damage (CEO/CFO exit, SEC/DOJ probe, "
    "guidance cut, equity offering/dilution, clinical/regulatory rejection, accounting restatement, major customer loss). "
    "You MUST copy a verbatim substring (>=12 chars) of that exact headline into cited_headline.\n"
    "2. CATALYST_WAIT: Unconfirmed rumor, pending binary event, or severe sector shock requiring 5m buyer confirmation.\n"
    "3. THESIS_INTACT: Routine chatter, analyst noise, market-wide pullback, or no material adverse news since plan date.\n"
    "Return JSON only."
)

_ARRIVAL_CACHE_MEM: Dict[str, Dict[str, Any]] = {}


def _norm_txt(s: str) -> str:
    return " ".join(str(s or "").lower().replace("’", "'").replace("—", "-").split())


def _filter_post_plan_news(news_text: str, plan_date: str) -> str:
    """Keep ONLY news blocks dated on or after plan_date (drops stale pre-t1 headlines that get_fresh_news
    / Yahoo may return from prior days/weeks so already-known pre-plan news can never trigger ABORT)."""
    import re

    pdate = str(plan_date or "")[:10]
    raw = str(news_text or "").strip()
    if not raw or len(pdate) != 10:
        return raw
    date_re = re.compile(r"(?:\[|^|\s)(20\d{2}-\d{2}-\d{2})(?:\]|\s|:|$)")
    blocks = re.split(r"\n\s*\n+", raw)
    kept: List[str] = []
    for blk in blocks:
        b = blk.strip()
        if not b:
            continue
        m = date_re.search(b[:80])
        if m and m.group(1) < pdate:
            continue
        kept.append(b)
    return "\n\n".join(kept).strip()


def arrival_catalyst_check(
    ticker: str,
    plan_date: str,
    news_text: str,
    *,
    thesis_summary: str = "",
    market_tape: str = "",
    side: str = "LONG",
    llm_fn: Optional[Any] = None,
    cache_path: Optional[Any] = None,
) -> Dict[str, Any]:
    """Fast (~2s), strictly bounded 3-verdict catalyst audit for L1/L2/L3 touches and active-trade shocks.

    Hard invariants:
      - Pre-plan headlines (< plan_date) are stripped deterministically before caching/LLM.
      - Zero post-t1 news -> instant THESIS_INTACT (zero LLM call).
      - THESIS_BROKEN without a verbatim >=12-char substring from post-t1 news is rejected -> THESIS_INTACT.
      - LLM outage degrades cleanly to THESIS_INTACT (never freezes valid deterministic fills).
      - Content-hashed (ticker|plan_date|side|news_text) so repeated 60s polls hit cache in <1ms.
    """
    import hashlib
    import json
    from pathlib import Path

    sym = str(ticker or "").upper().strip()
    pdate = str(plan_date or "")[:10]
    news = _filter_post_plan_news(news_text, pdate)
    if not news:
        return {"verdict": "THESIS_INTACT", "cited_headline": "", "reason": "no post-plan news", "cached": False, "llm_called": False}

    key = hashlib.sha1(f"{sym}|{pdate}|{str(side or 'LONG').upper()}|{news}".encode("utf-8")).hexdigest()
    if key in _ARRIVAL_CACHE_MEM:
        return {**_ARRIVAL_CACHE_MEM[key], "cached": True, "llm_called": False}

    fp: Optional[Path] = None
    disk_cache: Dict[str, Any] = {}
    if cache_path is not None:
        fp = Path(cache_path)
    else:
        try:
            from src import config as _cfg
            fp = _cfg.BASE_DIR / "data" / "cache" / "arrival_catalyst_cache.json"
        except Exception:
            fp = None
    if fp is not None and fp.exists():
        try:
            disk_cache = json.loads(fp.read_text(encoding="utf-8")) or {}
            if key in disk_cache and isinstance(disk_cache[key], dict):
                _ARRIVAL_CACHE_MEM[key] = disk_cache[key]
                return {**disk_cache[key], "cached": True, "llm_called": False}
        except Exception:
            disk_cache = {}

    user_prompt = (
        f"Ticker: {sym} ({str(side or 'LONG').upper()}) | Original Plan Date: {pdate}\n"
        f"Market Tape Today: {market_tape or 'unknown'}\n"
        f"Original Thesis: {(thesis_summary or 'n/a')[:350]}\n"
        f"POST-PLAN HEADLINES (published on/after {pdate}):\n{news[:2200]}"
    )

    try:
        if llm_fn is None:
            import concurrent.futures as _cf
            from src.clients.llm_client import query_local_llm

            # Bound local LLM wait to 8s with wait=False so a busy GPU (e.g. Deep Research running)
            # never stalls run_watch_alerts.py for 600s!
            _pool = _cf.ThreadPoolExecutor(max_workers=1)
            try:
                raw = _pool.submit(
                    query_local_llm,
                    system_prompt=ARRIVAL_CHECK_SYS,
                    user_prompt=user_prompt,
                    json_mode=True,
                    json_schema=ARRIVAL_CHECK_SCHEMA,
                    max_tokens=768,
                    use_openrouter=False,
                    use_tools=False,
                    disable_thinking=True,
                ).result(timeout=8.0) or ""
            finally:
                _pool.shutdown(wait=False, cancel_futures=True)
        else:
            raw = llm_fn(ARRIVAL_CHECK_SYS, user_prompt) or ""
        txt = str(raw).strip()
        if "</think>" in txt:
            txt = txt.split("</think>")[-1].strip()
        s_i, e_i = txt.find("{"), txt.rfind("}")
        parsed = json.loads(txt[s_i:e_i + 1]) if (s_i != -1 and e_i > s_i) else {}
    except Exception as e:
        return {
            "verdict": "THESIS_INTACT", "cited_headline": "",
            "reason": f"catalyst LLM unavailable ({type(e).__name__}); defaulting to deterministic math",
            "cached": False, "llm_called": True, "llm_unavailable": True,
        }

    verdict = str(parsed.get("verdict") or "THESIS_INTACT").upper().strip()
    if verdict not in ("THESIS_INTACT", "CATALYST_WAIT", "THESIS_BROKEN"):
        verdict = "THESIS_INTACT"
    cited = str(parsed.get("cited_headline") or "").strip()
    reason = str(parsed.get("reason") or "").strip()[:180]

    # Hard Anti-Hallucination / Anti-Recency-Bias Guard: THESIS_BROKEN requires verbatim >=12-char substring in news!
    grounded = bool(len(cited) >= 12 and _norm_txt(cited) in _norm_txt(news))
    if verdict == "THESIS_BROKEN" and not grounded:
        verdict = "THESIS_INTACT"
        reason = f"ungrounded THESIS_BROKEN rejected (no verbatim post-plan headline match): {reason[:90]}"
        cited = ""

    res = {
        "verdict": verdict,
        "cited_headline": cited[:180],
        "reason": reason or verdict.lower().replace("_", " "),
        "grounded": grounded,
        "cached": False,
        "llm_called": True,
    }
    _ARRIVAL_CACHE_MEM[key] = res
    if fp is not None:
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            disk_cache[key] = res
            trimmed = dict(list(disk_cache.items())[-500:])
            tmp = fp.with_suffix(".tmp")
            tmp.write_text(json.dumps(trimmed), encoding="utf-8")
            tmp.replace(fp)
        except Exception:
            pass
    return res


def evaluate_and_recalibrate_layers(
    ticker: str,
    lay: Optional[Dict[str, Any]],
    live_price: float,
    *,
    bars_5m: Optional[List[Dict[str, Any]]] = None,
    daily_atr: Optional[float] = None,
    daily_ema20: Optional[float] = None,
    rvol: Optional[float] = None,
    veto_reason: Optional[str] = None,
    catalyst_check: Optional[Dict[str, Any]] = None,
    risk_budget_usd: float = 500.0,
    now_et: Optional[Any] = None,
    real_held_shares: Optional[float] = None,
    real_avg_cost: Optional[float] = None,
    target_2: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministic stateful trader loop on L1/L2/L3 tranches.

    Enforces two hard invariants across every transition:
      1. One-Way Stop Ratchet: new_stop >= initial_stop (never widens stop downward on dumps).
      2. Hard 1R Budget Cap: open risk + armed risk <= risk_budget_usd.
    """
    import copy
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not isinstance(lay, dict) or not lay.get("tranches") or float(live_price or 0) <= 0:
        return {"layers": lay, "action": "NOOP", "alert_type": None, "message": "", "changed": False}

    out = copy.deepcopy(lay)
    px = round(float(live_price), 2)
    sym = str(ticker or "").upper()
    now_obj = now_et if now_et is not None else datetime.now(ZoneInfo("America/New_York"))
    ts_iso = now_obj.isoformat(timespec="seconds") if hasattr(now_obj, "isoformat") else str(now_obj)

    initial_stop = round(float(out.get("initial_stop") or out.get("stop") or 0.0), 2)
    stop = round(max(float(out.get("stop") or 0.0), initial_stop), 2)
    orig_t1 = round(float(out.get("initial_target_1") or out.get("target_1") or 0.0), 2)
    t1 = round(float(out.get("target_1") or orig_t1), 2)
    out["initial_stop"] = initial_stop
    out["initial_target_1"] = orig_t1
    out["stop"] = stop
    out["target_1"] = t1
    if stop <= 0 or t1 <= stop:
        return {"layers": out, "action": "NOOP", "alert_type": None, "message": "", "changed": False}

    tranches = out["tranches"]
    for tr in tranches:
        tr.setdefault("status", "ARMED")
        tr.setdefault("fill_price", None)
        tr.setdefault("filled_at", None)
        tr.setdefault("note", "")

    filled_shares = int(out.get("filled_shares") or 0)
    blended_avg = float(out["blended_avg"]) if out.get("blended_avg") else None
    baseline_held = float(out.get("held_shares") or 0.0)
    if real_held_shares is not None and real_avg_cost is not None and float(real_avg_cost) > 0:
        # Only count NEW shares above legacy baseline_held so pre-existing holdings (e.g. 176 sh GOOGL) never fake a tactical fill
        tactical_held = max(0, int(round(float(real_held_shares) - baseline_held)))
        if tactical_held > filled_shares:
            filled_shares = tactical_held
            blended_avg = round(float(real_avg_cost), 2)
            out["filled_shares"] = filled_shares
            out["blended_avg"] = blended_avg

    eff_atr = float(daily_atr) if (daily_atr and float(daily_atr) > 0) else max(0.01 * px, abs(t1 - stop) / 4.0)
    budget = float(risk_budget_usd or 500.0)
    events = list(out.get("events") or [])

    def _log_ev(ev_name: str, note: str, rung: Optional[int] = None) -> None:
        events.append({
            "ts": ts_iso, "event": ev_name, "rung": rung, "price": px,
            "filled_shares": out.get("filled_shares", 0), "stop": out.get("stop"),
            "target_1": out.get("target_1"), "note": note,
        })
        out["events"] = events[-10:]
        out["recalibrated_at"] = ts_iso

    def _open_risk() -> float:
        fs = int(out.get("filled_shares") or 0)
        ba = out.get("blended_avg")
        if fs <= 0 or not ba:
            return 0.0
        return max(0.0, (float(ba) - float(out["stop"])) * fs)

    def _recompute_totals() -> None:
        out["stop"] = round(max(float(out["stop"]), initial_stop), 2)
        open_r_usd = _open_risk()
        armed_r_usd = sum(max(0.0, (float(t["price"]) - out["stop"]) * int(t["shares"]))
                          for t in tranches if t.get("status") == "ARMED")
        out["open_risk_usd"] = round(open_r_usd, 2)
        out["risk_usd_if_all_fill"] = round(open_r_usd + armed_r_usd, 2)
        out["total_shares"] = int(out.get("filled_shares") or 0) + sum(
            int(t["shares"]) for t in tranches if t.get("status") == "ARMED"
        )

    # Merge strict arrival_catalyst_check verdict into veto / wait guard
    cat_v = str((catalyst_check or {}).get("verdict") or "").upper()
    cat_wait = (cat_v == "CATALYST_WAIT")
    if cat_v == "THESIS_BROKEN" and not veto_reason:
        cited_h = str((catalyst_check or {}).get("cited_headline") or "")
        cat_r = str((catalyst_check or {}).get("reason") or "post-plan adverse catalyst")
        veto_reason = f"{cat_r} [\"{cited_h}\"]" if cited_h else cat_r

    # 1. Catalyst Veto (ABORT) — idempotent (fires once per abort reason, never spams events on 60s polls!)
    if veto_reason:
        if out.get("aborted") and out.get("abort_reason") == veto_reason:
            return {"layers": out, "action": "ALREADY_ABORTED", "alert_type": None, "message": "", "changed": False}
        out["aborted"] = True
        out["abort_reason"] = veto_reason
        for tr in tranches:
            if tr["status"] in ("ARMED", "DEFERRED"):
                tr["status"] = "CANCELED"
                tr["note"] = f"veto: {veto_reason}"
        if filled_shares > 0:
            basis_txt = f"basis ${blended_avg:.2f}" if blended_avg is not None else "basis n/a"
            msg = (f"[{sym}] TRANCHE ABORT @ ${px:.2f}: adverse catalyst ({veto_reason}) — "
                   f"cancel remaining rungs & scratch {filled_shares} sh probe ({basis_txt})")
            _log_ev("ABORT_EXIT", msg)
            _recompute_totals()
            return {"layers": out, "action": "ABORT_EXIT", "alert_type": "TRANCHE_ABORT_VETO", "message": msg, "changed": True}
        msg = f"[{sym}] TRANCHE ABORT @ ${px:.2f}: adverse catalyst ({veto_reason}) — canceled all unfilled rungs"
        _log_ev("ABORT_CANCEL", msg)
        _recompute_totals()
        return {"layers": out, "action": "ABORT_CANCEL", "alert_type": "TRANCHE_ABORT_VETO", "message": msg, "changed": True}

    # 2. Target 1 Scale-Out (50% trim + trail runner stop to +0.5R, once)
    if filled_shares > 0 and blended_avg and not out.get("scaled_50_at_t1") and px >= t1:
        init_risk = max(0.01, blended_avg - initial_stop)
        trim_sh = max(1, filled_shares // 2)
        rem_sh = max(0, filled_shares - trim_sh)
        out["scaled_50_at_t1"] = True
        out["filled_shares"] = rem_sh
        out["realized_r"] = round(float(out.get("realized_r") or 0.0) + 0.5 * (px - blended_avg) / init_risk, 2)
        new_stop = round(max(stop, blended_avg + 0.5 * init_risk), 2)
        out["stop"] = new_stop
        for tr in tranches:
            if tr["status"] in ("ARMED", "DEFERRED"):
                tr["status"] = "CANCELED"
                tr["note"] = "T1 hit; canceled lower adds"
        msg = (f"[{sym}] T1 SCALE 50% @ ${px:.2f}: trim {trim_sh} sh (basis ${blended_avg:.2f}, "
               f"banked {out['realized_r']:+.2f}R), trail stop on {rem_sh} sh runner -> ${new_stop:.2f}")
        _log_ev("SCALE_T1", msg)
        _recompute_totals()
        return {"layers": out, "action": "SCALE_T1", "alert_type": "TRANCHE_SCALE_T1", "message": msg, "changed": True}

    # 3. Pump After Fill (>= +1.0R -> Breakeven Stop Ratchet + Cancel Deep Rungs + Optional House-Money Add)
    if filled_shares > 0 and blended_avg:
        init_risk = max(0.01, blended_avg - initial_stop)
        if px >= blended_avg + 1.0 * init_risk and stop < blended_avg - 0.01:
            be_stop = round(max(stop, blended_avg), 2)
            out["stop"] = be_stop
            for tr in tranches:
                if tr["status"] in ("ARMED", "DEFERRED") and float(tr["price"]) < be_stop:
                    tr["status"] = "CANCELED"
                    tr["note"] = "canceled on +1.0R pump (breakeven ratchet)"
            # Freed 1R budget: arm 1 higher-low pyramid-up rung ONLY if R:R >= 2.0 to T1/T2,
            # add_risk >= 0.35 ATR (no tiny stop exploding share count), AND total shares stay within notional cap!
            add_note = ""
            reanchor_px = round(px - 0.5 * eff_atr, 2)
            t_ref = float(target_2) if (target_2 and float(target_2) > t1 and (t1 - reanchor_px) < 1.5 * max(0.01, reanchor_px - be_stop)) else t1
            if be_stop + 0.35 * eff_atr <= reanchor_px < px - 0.01:
                add_risk = reanchor_px - be_stop
                add_rr = round((t_ref - reanchor_px) / add_risk, 2) if add_risk > 0 else 0.0
                if add_rr >= 2.0:
                    from src.tracking import trade_rules as _tr_p
                    notional_room = max(0, _tr_p.max_shares_by_notional(reanchor_px, _tr_p.ACCOUNT_EQUITY_USD) - filled_shares)
                    share_room = max(0, min(MAX_TOTAL_SHARES - filled_shares, notional_room))
                    add_sh = min(share_room, int(budget // add_risk))
                    if add_sh >= 1 and add_sh * add_risk <= budget + 1e-6:
                        next_n = max((int(t.get("n") or 0) for t in tranches), default=0) + 1
                        tranches.append({
                            "n": next_n, "type": "LIMIT", "price": reanchor_px, "shares": add_sh,
                            "rr_at_fill": add_rr, "status": "ARMED", "fill_price": None,
                            "filled_at": None, "note": "house-money +1R pyramid-up rung",
                        })
                        add_note = f"; armed higher-low add {add_sh} sh @ ${reanchor_px:.2f} ({add_rr:.1f}R)"
            msg = (f"[{sym}] +1.0R PUMP @ ${px:.2f}: ratchet Stop -> BE ${be_stop:.2f} (free roll on {filled_shares} sh), "
                   f"cancel deep rungs{add_note}")
            _log_ev("RATCHET_BE", msg)
            _recompute_totals()
            return {"layers": out, "action": "RATCHET_BE", "alert_type": "TRANCHE_RATCHET_BE", "message": msg, "changed": True}

    # 4. Fast 6-Bar Time-Decay Review (auto-compute elapsed business days since earliest fill_at so it fires live!)
    bars_held = int(out.get("bars_since_fill") or 0)
    fill_dates = [str(tr.get("filled_at") or "")[:10] for tr in tranches if tr.get("status") == "FILLED" and tr.get("filled_at")]
    if fill_dates and hasattr(now_obj, "date"):
        try:
            from datetime import date as _d, timedelta as _td_b
            d0 = _d.fromisoformat(min(fill_dates))
            d1 = now_obj.date()
            if d1 > d0:
                bus_d = sum(1 for k in range((d1 - d0).days) if (d0 + _td_b(days=k)).weekday() < 5)
                bars_held = max(bars_held, bus_d)
                out["bars_since_fill"] = bars_held
        except Exception:
            pass
    if filled_shares > 0 and blended_avg and bars_held >= 6:
        init_risk = max(0.01, blended_avg - initial_stop)
        open_r = (px - blended_avg) / init_risk
        if open_r < 0.5 and not out.get("time_decay_flagged"):
            out["time_decay_flagged"] = True
            for tr in tranches:
                if tr["status"] in ("ARMED", "DEFERRED"):
                    tr["status"] = "CANCELED"
                    tr["note"] = "6-bar time decay: no lower adds"
            msg = (f"[{sym}] 6-BAR TIME REVIEW @ ${px:.2f}: {bars_held} bars held at {open_r:+.2f}R (< +0.5R) — "
                   f"canceled remaining adds; review exit/tighten stop")
            _log_ev("TIME_DECAY_REVIEW", msg)
            _recompute_totals()
            return {"layers": out, "action": "TIME_DECAY_REVIEW", "alert_type": "TRANCHE_TIME_REVIEW", "message": msg, "changed": True}

    # 5. Touch / Gap-Down Re-Evaluation on ARMED / DEFERRED Rungs (above hard stop)
    if px <= stop:
        return {"layers": out, "action": "NOOP", "alert_type": None, "message": "", "changed": False}
    # Opening-10m guard (09:30-09:39 ET): wait for 2 completed 5m bars before confirming dip entries
    if hasattr(now_obj, "hour") and now_obj.hour == 9 and 30 <= now_obj.minute < 40:
        return {"layers": out, "action": "HOLD_OPENING_NOISE", "alert_type": None, "message": "", "changed": False}

    # Highest-priced eligible ARMED rung: MARKET starters honor limit_cap (never missed if price opens +$0.10 above spot!)
    hit_rung = next(
        (tr for tr in sorted(tranches, key=lambda x: -float(x["price"]))
         if tr["status"] == "ARMED" and px <= float((tr.get("limit_cap") if str(tr.get("type") or "").upper() == "MARKET" else tr["price"]) or tr["price"]) + 0.005),
        None,
    )
    if not hit_rung:
        return {"layers": out, "action": "NOOP", "alert_type": None, "message": "", "changed": False}

    rung_px = float(hit_rung["price"])
    rung_n = int(hit_rung.get("n") or 1)
    c_state, c_why = "NO_DATA", ""
    if bars_5m:
        from src.logic.order_ticket import confirm_from_bars

        # Use the real structural stop as zone_lo (NOT rung_px - 0.25*ATR) so a V-shaped intraday flush
        # above stop that reclaims the rung can still return CONFIRMED instead of permanently returning FAILED!
        c_state, c_why = confirm_from_bars(bars_5m, stop, rung_px)

    # Dealer-GEX regime labels are descriptive-only and never a gate (AGENTS.md);
    # waterfall detection keys off measured price/RVOL action only.
    is_waterfall = bool(
        cat_wait
        or (rvol is not None and float(rvol) >= 2.0 and px < rung_px - 0.15 * eff_atr)
        or (px < rung_px - 0.35 * eff_atr)
    )
    if is_waterfall and c_state != "CONFIRMED":
        lower_armed = next(
            (tr for tr in sorted(tranches, key=lambda x: -float(x["price"]))
             if tr["status"] == "ARMED" and float(tr["price"]) < rung_px - 0.01),
            None,
        )
        # Never cascade-defer a rung that ALREADY absorbed a prior deferral (e.g. gap past L1 & L2 -> wait at L2 for 5m pivot)
        if lower_armed is not None and not hit_rung.get("absorbed_deferral") and px < rung_px - 0.25 * eff_atr:
            hit_rung["status"] = "DEFERRED"
            hit_rung["note"] = f"deferred on waterfall/gap @ ${px:.2f} -> rolled into L{lower_armed['n']}"
            lower_armed["absorbed_deferral"] = True
            # Roll deferred risk budget into next lower rung within strict 1R cap
            other_armed_r = sum(
                max(0.0, (float(t["price"]) - stop) * int(t["shares"]))
                for t in tranches if t["status"] == "ARMED" and t is not lower_armed
            )
            rem_b = max(0.0, budget - _open_risk() - other_armed_r)
            low_risk = max(0.01, float(lower_armed["price"]) - stop)
            max_sh = int(rem_b // low_risk)
            new_sh = min(max_sh, int(lower_armed["shares"]) + int(hit_rung["shares"]))
            if new_sh > int(lower_armed["shares"]):
                lower_armed["shares"] = new_sh
            msg = (f"[{sym}] DEFER L{rung_n} (${rung_px:.2f}) @ ${px:.2f}: waterfall/-GEX without 5m pivot — "
                   f"rolled size into L{lower_armed['n']} ({lower_armed['shares']} sh @ ${lower_armed['price']:.2f}, <= 1R)")
            _log_ev("DEFER_WATERFALL", msg, rung=rung_n)
            _recompute_totals()
            return {"layers": out, "action": "DEFER_WATERFALL", "alert_type": "TRANCHE_DEFER_WATERFALL", "message": msg, "changed": True}
        return {"layers": out, "action": "WAIT_5M_PIVOT", "alert_type": None,
                "message": f"[{sym}] L{rung_n} waterfall/crash hold @ ${px:.2f}; awaiting 5m pivot ({c_why or 'no bars'})", "changed": False}

    # Adding L2/L3 into a drop requires confirmed 5m buyer absorption (if 5m bars are missing, allow ONLY calm RVOL < 1.2)
    is_dip_add = bool((rung_n >= 2 or filled_shares > 0) and (blended_avg is None or px < blended_avg))
    if is_dip_add and c_state != "CONFIRMED":
        if bars_5m or rvol is None or float(rvol) >= 1.2:
            return {"layers": out, "action": "WAIT_5M_PIVOT", "alert_type": None,
                    "message": f"[{sym}] L{rung_n} @ ${px:.2f} awaiting 5m buyer pivot ({c_why or 'no 5m bars'})", "changed": False}

    # Execute Fill within strict 1R risk cap
    rem_budget = max(0.0, budget - _open_risk())
    per_sh_risk = max(0.01, px - stop)
    allowed_sh = min(int(hit_rung["shares"]), int(rem_budget // per_sh_risk))
    if allowed_sh < 1:
        hit_rung["status"] = "CANCELED"
        hit_rung["note"] = "canceled: 1R risk budget exhausted"
        _recompute_totals()
        return {"layers": out, "action": "BUDGET_CAPPED", "alert_type": None, "message": "", "changed": True}

    hit_rung["status"] = "FILLED"
    hit_rung["shares"] = allowed_sh
    hit_rung["fill_price"] = px
    hit_rung["filled_at"] = ts_iso
    hit_rung["note"] = f"filled @ ${px:.2f}" + (f" ({c_why})" if c_why else "")

    new_total_sh = filled_shares + allowed_sh
    new_avg = round(((blended_avg or px) * filled_shares + px * allowed_sh) / new_total_sh, 2)
    out["filled_shares"] = new_total_sh
    out["blended_avg"] = new_avg

    # Deeper DIP-fill recalibration ONLY (px < prior blended_avg): adapt T1 to overhead EMA20 with >= 1.5R floor,
    # NEVER shrink T1 when pyramiding UP into a winner (px >= prior blended_avg)!
    recal_note = ""
    if filled_shares > 0 and blended_avg is not None and px < blended_avg:
        blended_risk = max(0.01, new_avg - stop)
        ema_cap = min(orig_t1, float(daily_ema20)) if (daily_ema20 and float(daily_ema20) > new_avg) else orig_t1
        new_t1 = round(max(new_avg + 1.5 * blended_risk, ema_cap), 2)
        out["target_1"] = new_t1
        recal_note = f" | Recalibrated T1 -> ${new_t1:.2f} (>=1.5R)"
        # Re-space remaining unfilled lower rung off live ATR
        rem_rungs = [t for t in tranches if t["status"] == "ARMED" and float(t["price"]) < px]
        if rem_rungs:
            nxt = max(rem_rungs, key=lambda x: float(x["price"]))
            ideal_nxt = round(max(stop + 0.25 * eff_atr, min(float(nxt["price"]), px - 0.35 * eff_atr)), 2)
            if stop < ideal_nxt < px - 0.01:
                nxt["price"] = ideal_nxt
                nxt["rr_at_fill"] = round((new_t1 - ideal_nxt) / (ideal_nxt - stop), 2)

    _recompute_totals()
    nxt_armed = [f"L{t['n']} {t['shares']}sh@${t['price']:.2f}" for t in tranches if t["status"] == "ARMED"]
    nxt_txt = f" | Next: {', '.join(nxt_armed)}" if nxt_armed else ""
    msg = (f"[{sym}] BUY L{rung_n} {allowed_sh} sh @ ${px:.2f} | Blended {new_total_sh} sh @ ${new_avg:.2f} | "
           f"Stop ${out['stop']:.2f} | T1 ${out['target_1']:.2f}{recal_note}{nxt_txt}")
    _log_ev("FILL_TRANCHE", msg, rung=rung_n)
    return {"layers": out, "action": "FILL_TRANCHE", "alert_type": "TRANCHE_FILL_BUY", "message": msg, "changed": True}


def cap_layers_to_position(
    lay: Optional[Dict[str, Any]], held: Optional[float], target: Optional[float]
) -> Optional[Dict[str, Any]]:
    """Held name with a target position: size the layers as the gap to the target, never past it.

    remaining = target - held (whole shares, rounded), at most the plan's own total. <= 0 -> mode AT_TARGET, no tranches.
    Shares go to the highest-priced tranches first, so a small add fills first at the top layer.
    Held with no target: layers unchanged, the holding is stated.
    """
    if not lay:
        return lay
    if held is None or held <= 0:
        return lay
    lay = {**lay, "held_shares": round(float(held), 4)}
    if not target or target <= 0:
        lay["position_note"] = f"you hold {held:g} shares; no target position set"
        return lay
    gap = float(target) - float(held)
    remaining = min(int(round(gap)), int(lay.get("total_shares") or 0))  # never past the plan's risk budget and account caps
    lay["target_shares"] = float(target)
    if remaining <= 0:
        return {**lay, "mode": "AT_TARGET", "tranches": [], "total_shares": 0, "risk_usd_if_all_fill": 0.0,
                "avg_price_if_all_fill": None,
                "why": f"at target: hold {held:g} of {target:g} shares, no adds",
                "position_note": f"at target {target:g}"}
    old = lay.get("tranches") or []
    k = min(len(old), remaining)
    base, extra = divmod(remaining, k)
    tranches = []
    for i, t in enumerate(old[:k]):
        tranches.append({**t, "shares": base + (1 if i < extra else 0)})
    stop = float(lay["stop"])
    total = sum(t["shares"] for t in tranches)
    avg = sum(t["shares"] * t["price"] for t in tranches) / total
    return {
        **lay,
        "tranches": tranches,
        "total_shares": total,
        "avg_price_if_all_fill": round(avg, 2),
        "risk_usd_if_all_fill": round(sum(t["shares"] * (t["price"] - stop) for t in tranches), 2),
        "why": f"{lay['why']}; sized to the {gap:.2f}-share gap to your {target:g}-share target (hold {held:g})",
        "position_note": f"add {total} to reach {target:g}",
    }


def layers_line(lay: Dict[str, Any]) -> str:
    """One line for the TLDR / desk card."""
    if lay.get("mode") in ("AT_TARGET", "NO_SIZE") or not lay.get("tranches"):
        return f"🪜 Layered entry: {lay['why']}."
    return f"🪜 Layered entry: {layers_text(lay)} — {lay['why']}."


def layers_text(lay: Dict[str, Any]) -> str:
    parts = []
    for t in lay["tranches"]:
        if t["type"] == "MARKET":
            parts.append(f"{t['shares']} now (cap {t['limit_cap']})")
        else:
            parts.append(f"{t['shares']} @ {t['price']}")
    return (f"LAYERED {lay['total_shares']}: " + " + ".join(parts)
            + f" | stop {lay['stop']} T1 {lay['target_1']} | risk if all fill ${lay['risk_usd_if_all_fill']:.0f}")


def layers_markdown(lay: Dict[str, Any], ticker: str, rejected: bool = False) -> str:
    head = "### 🪜 Layered entry" + (" (display only — level gate rejected this plan)" if rejected else "")
    if lay.get("mode") in ("AT_TARGET", "NO_SIZE") or not lay.get("tranches"):
        return f"{head}\n\n{ticker}: {lay['why']}."
    rows = "\n".join(
        f"| {t['n']} | {'BUY NOW (market, cap ' + str(t['limit_cap']) + ')' if t['type'] == 'MARKET' else 'limit ' + str(t['price'])} "
        f"| {t['shares']} | {t['rr_at_fill']} |"
        for t in lay["tranches"]
    )
    return (
        f"{head}\n\n{ticker}: {lay['why']}.\n\n"
        f"| # | Order | Shares | R:R at fill |\n|---|---|---|---|\n{rows}\n\n"
        f"Average if all fill **{lay['avg_price_if_all_fill']}**, risk if all fill **${lay['risk_usd_if_all_fill']:.0f}** "
        f"(stop {lay['stop']}, T1 {lay['target_1']}). {lay['cancel_rule'].capitalize()}. "
        f"Lane {lay['lane']} [{lay['label']}], forward-logged until n >= 200."
    )
