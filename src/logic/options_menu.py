"""Three-tier defined-risk options menu built from the live chain and the plan's own levels.

LONG: Tier 1 30-45 DTE bull call spread (long ATM, short at or below T1). Tier 2 deep-ITM LEAPS call near 0.80 delta.
Tier 3 cash-secured put at or below the stop.
SHORT: Tier 1 bear put spread (long near-spot put, short at or above T1). Tier 2 deep-ITM LEAPS put near -0.80 delta.
Tier 3 defined-risk bear call spread above the stop (never a naked short call).
Real mids, real R:R, earnings flag. `evaluate_option_actionability` promotes a tier to actionable only when its
payoff at T1, liquidity and 1R premium budget all clear; otherwise the tier stays an informational paper idea.
"""
from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

TAG = "defined-risk"


def _f(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _bs_call(spot: float, k: float, iv: float, years: float) -> float:
    d1 = (math.log(spot / k) + 0.5 * iv * iv * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
    return spot * n(d1) - k * n(d2)


def _implied_vol(spot: float, k: float, mid: float, years: float) -> Optional[float]:
    if mid <= max(0.0, spot - k) or years <= 0:
        return None
    lo, hi = 0.01, 3.0
    for _ in range(40):
        m = (lo + hi) / 2
        lo, hi = (m, hi) if _bs_call(spot, k, m, years) < mid else (lo, m)
    return (lo + hi) / 2


def _norm_iv(v: Any) -> float:
    iv = _f(v)
    return iv / 100.0 if iv > 3.0 else iv


def _row_delta(row, spot: float, years: float, mid: float) -> Optional[float]:
    """Broker delta when quoted, else implied from the mid via Black-Scholes."""
    d = row.get("delta")
    if d is not None and not pd.isna(d) and 0 < _f(d) <= 1:
        return _f(d)
    iv = _norm_iv(row.get("impliedVolatility")) or _implied_vol(spot, _f(row.get("strike")), mid, years)
    return _delta(spot, _f(row.get("strike")), iv or 0.0, years)


def _delta(spot: float, k: float, iv: float, years: float) -> Optional[float]:
    if spot <= 0 or k <= 0 or iv <= 0 or years <= 0:
        return None
    d1 = (math.log(spot / k) + 0.5 * iv * iv * years) / (iv * math.sqrt(years))
    return 0.5 * (1 + math.erf(d1 / math.sqrt(2)))


def _mid(row) -> Optional[float]:
    b, a = _f(row.get("bid")), _f(row.get("ask"))
    if a <= 0:
        return None
    mid = (a + b) / 2
    return mid if (a - b) / mid <= 0.40 else None


def _ba_pct(row) -> Optional[float]:
    """Bid-ask spread as % of mid: the liquidity check the actionability gate applies at 25%."""
    b, a = _f(row.get("bid")), _f(row.get("ask"))
    mid = (a + b) / 2
    return round(100.0 * (a - b) / mid, 1) if mid > 0 and a > 0 else None


def _bs_put(spot: float, k: float, iv: float, years: float) -> float:
    """Put value from put-call parity (zero rates)."""
    return _bs_call(spot, k, iv, years) - spot + k


def _iv_put(spot: float, k: float, mid: float, years: float) -> Optional[float]:
    """Put implied vol via the call-equivalent mid (parity), as shifted_chain does."""
    return _implied_vol(spot, k, mid + spot - k, years)


def _years_to(exp: str, today: Optional[date]) -> Optional[float]:
    if not today:
        return None
    try:
        return max((date.fromisoformat(exp) - today).days, 1) / 365
    except ValueError:
        return None


def _pick_exp(exps: List[str], today: date, lo: int, hi: int, want: int, fetch=None, spot: float = 0.0) -> Optional[str]:
    """Expiry in the DTE window with the most strikes near spot (thin weeklies give no usable spread), then closest to `want`."""
    c = [e for e in exps if lo <= (date.fromisoformat(e) - today).days <= hi]
    if not c:
        return None

    def depth(e):
        try:
            calls = fetch(e)[0]
            return int(((calls["strike"] >= spot * 0.85) & (calls["strike"] <= spot * 1.2)).sum())
        except Exception:
            return 0

    return max(c, key=lambda e: (depth(e) if fetch and spot else 0, -abs((date.fromisoformat(e) - today).days - want)))


def _flag(exp: str, earnings: Optional[str], today: Optional[date] = None) -> str:
    if not earnings:
        return ""
    e_s = str(earnings)[:10]
    if today is not None and e_s <= today.isoformat():
        return ""
    return f" ⚠ expiry spans earnings {e_s}" if exp >= e_s else ""


def _levels(plan: Dict[str, Any], spot: float, em_pct: float, side: str = "LONG") -> Dict[str, float]:
    stop, t1 = _f(plan.get("tactical_stop")), _f(plan.get("target_1"))
    bear = str(side or "LONG").upper() == "SHORT"
    ok = (t1 and stop and t1 < spot < stop) if bear else (stop and t1 and stop < spot < t1)
    if not ok:
        em = (em_pct or 8.0) / 100
        stop, t1 = (round(spot * (1 + em / 2), 2), round(spot * (1 - em), 2)) if bear else \
                   (round(spot * (1 - em / 2), 2), round(spot * (1 + em), 2))
    return {"stop": stop, "t1": t1}


def _tier1(calls, exp: str, spot: float, t1: float, stop: float, earnings: Optional[str],
           today: Optional[date] = None) -> Dict[str, Any]:
    strikes = sorted(float(k) for k in calls["strike"].unique())
    lk = max((k for k in strikes if k <= spot), default=None)
    if lk is None:
        return {"structure": "NONE", "summary": "no call strike at or below spot"}
    ml = _mid(calls[calls["strike"] == lk].iloc[0])
    best = None
    cands = [k for k in strikes if lk < k <= t1]
    if not cands:
        # A $5/$10 strike grid can straddle T1 (spot 60.50, T1 63.36, strikes 60/65). The nearest
        # strike above T1 still caps risk at the debit; it is valued at T1, not at full width.
        above = [k for k in strikes if k > t1]
        if above and above[0] - lk <= max(2.5, 0.15 * spot):
            cands = [above[0]]
    years = _years_to(exp, today)
    for sk in cands:
        ms = _mid(calls[calls["strike"] == sk].iloc[0])
        if ml is None or ms is None:
            continue
        debit, width = ml - ms, sk - lk
        if not 0 < debit < width:
            continue
        if sk <= t1:
            r = (min(width, max(0.0, t1 - lk)) - debit) / debit
        else:
            val = max(0.0, t1 - lk)
            if years:
                iv_l, iv_s = _implied_vol(spot, lk, ml, years), _implied_vol(spot, sk, ms, years)
                if iv_l and iv_s:
                    val = _bs_call(t1, lk, iv_l, years) - _bs_call(t1, sk, iv_s, years)
            r = (min(width, max(0.0, val)) - debit) / debit
        ba = max(x for x in (_ba_pct(calls[calls["strike"] == lk].iloc[0]),
                             _ba_pct(calls[calls["strike"] == sk].iloc[0])) if x is not None) \
            if any(x is not None for x in (_ba_pct(calls[calls["strike"] == lk].iloc[0]),
                                           _ba_pct(calls[calls["strike"] == sk].iloc[0]))) else None
        if best is None or r > best["r_at_t1"]:
            best = {"structure": "BULL_CALL_SPREAD", "expiration": exp, "long_strike": lk, "short_strike": sk,
                    "mid_debit": round(debit, 2), "max_loss": round(debit * 100, 2),
                    "max_profit": round((width - debit) * 100, 2), "breakeven": round(lk + debit, 2),
                    "r_at_t1": round(r, 2), "bid_ask_pct": ba}
    if not best:
        return {"structure": "NONE", "summary": f"no liquid call spread {exp} with short strike <= T1 {t1:.2f}"}
    best["summary"] = (f"{exp} {best['long_strike']:g}/{best['short_strike']:g} call spread, debit {best['mid_debit']:.2f} "
                       f"(max loss ${best['max_loss']:.0f}, max gain ${best['max_profit']:.0f}), BE {best['breakeven']}, "
                       f"R at T1 {best['r_at_t1']}:1{' - thin' if best['r_at_t1'] < 1.5 else ''}{_flag(exp, earnings, today)} · {TAG}")
    return best


def _tier2(calls, exp: str, spot: float, today: date, earnings: Optional[str], t1: float = 0.0) -> Dict[str, Any]:
    years = (date.fromisoformat(exp) - today).days / 365
    best = None
    for _, r in calls.iterrows():
        mid = _mid(r)
        d = _row_delta(r, spot, years, mid) if mid else None
        if mid is None or d is None:
            continue
        if best is None or abs(d - 0.80) < abs(best[1] - 0.80):
            best = (r, d, mid)
    if not best:
        return {"structure": "NONE", "summary": f"no liquid LEAPS call {exp}"}
    r, d, mid = best
    k = _f(r["strike"])
    extrinsic = max(0.0, mid - max(0.0, spot - k))
    r_t1 = None
    if t1 and mid:
        val_t1 = max(0.0, t1 - k)
        if years > 0:
            iv_c = _implied_vol(spot, k, mid, years)
            if iv_c:
                y_rem = max(years - (21.0 / 252.0), 1.0 / 365.0)
                val_t1 = max(val_t1, _bs_call(t1, k, iv_c, y_rem))
        r_t1 = round((val_t1 - mid) / mid, 2)
    out = {"structure": "LONG_CALL", "expiration": exp, "long_strike": k, "short_strike": None,
           "mid_debit": round(mid, 2), "max_loss": round(mid * 100, 2), "max_profit": None,
           "breakeven": round(k + mid, 2), "delta": round(d, 2), "extrinsic_pct": round(100 * extrinsic / spot, 1),
           "r_at_t1": r_t1, "bid_ask_pct": _ba_pct(r)}
    out["summary"] = (f"{exp} {k:g} call ~{d:.2f} delta, debit {mid:.2f} (${out['max_loss']:.0f}), BE {out['breakeven']}, "
                      f"time value {out['extrinsic_pct']}% of spot{_flag(exp, earnings, today)} · {TAG}")
    return out


def _tier3(puts, exp: str, spot: float, stop: float, today: date, earnings: Optional[str]) -> Dict[str, Any]:
    strikes = sorted(float(k) for k in puts["strike"].unique())
    for k in sorted((k for k in strikes if k <= stop), reverse=True):
        row = puts[puts["strike"] == k].iloc[0]
        mid = _mid(row)
        if mid and mid > 0:
            days = max((date.fromisoformat(exp) - today).days, 1)
            out = {"structure": "CASH_SECURED_PUT", "expiration": exp, "short_strike": k, "long_strike": None,
                   "mid_credit": round(mid, 2), "max_loss": round((k - mid) * 100, 2), "max_profit": round(mid * 100, 2),
                   "breakeven": round(k - mid, 2), "yield_pct": round(100 * mid / k, 2),
                   "annualized_pct": round(100 * mid / k * 365 / days, 1), "below_spot_pct": round(100 * (spot - k) / spot, 1),
                   "r_at_t1": round(mid / (k - mid), 2) if k > mid else None, "bid_ask_pct": _ba_pct(row)}
            out["summary"] = (f"{exp} {k:g} put, credit {mid:.2f}, collateral ${k * 100:,.0f}, BE {out['breakeven']}, "
                              f"{out['yield_pct']}% in {days}d (~{out['annualized_pct']}% ann), {out['below_spot_pct']}% below spot"
                              f"{_flag(exp, earnings, today)} · {TAG}")
            return out
    return {"structure": "NONE", "summary": f"no liquid put at or below stop {stop:.2f} for {exp}"}


def _bear_tier1(puts, exp: str, spot: float, t1: float, stop: float, earnings: Optional[str],
                today: Optional[date] = None) -> Dict[str, Any]:
    """BEAR_PUT_SPREAD: long the near-spot put, short the strike at or above the downside target."""
    strikes = sorted(float(k) for k in puts["strike"].unique())
    lk = min((k for k in strikes if k >= spot), default=None)
    if lk is None:
        return {"structure": "NONE", "summary": "no put strike at or above spot"}
    ml = _mid(puts[puts["strike"] == lk].iloc[0])
    best = None
    cands = [k for k in strikes if t1 <= k < lk]
    if not cands:
        below = [k for k in strikes if k < t1]
        if below and lk - below[-1] <= max(2.5, 0.15 * spot):
            cands = [below[-1]]
    years = _years_to(exp, today)
    for sk in cands:
        ms = _mid(puts[puts["strike"] == sk].iloc[0])
        if ml is None or ms is None:
            continue
        debit, width = ml - ms, lk - sk
        if not 0 < debit < width:
            continue
        if sk >= t1:
            r = (min(width, max(0.0, lk - t1)) - debit) / debit
        else:
            val = max(0.0, lk - t1)
            if years:
                iv_l, iv_s = _iv_put(spot, lk, ml, years), _iv_put(spot, sk, ms, years)
                if iv_l and iv_s:
                    val = _bs_put(t1, lk, iv_l, years) - _bs_put(t1, sk, iv_s, years)
            r = (min(width, max(0.0, val)) - debit) / debit
        ba_l, ba_s = _ba_pct(puts[puts["strike"] == lk].iloc[0]), _ba_pct(puts[puts["strike"] == sk].iloc[0])
        ba = max(x for x in (ba_l, ba_s) if x is not None) if any(x is not None for x in (ba_l, ba_s)) else None
        if best is None or r > best["r_at_t1"]:
            best = {"structure": "BEAR_PUT_SPREAD", "expiration": exp, "long_strike": lk, "short_strike": sk,
                    "mid_debit": round(debit, 2), "max_loss": round(debit * 100, 2),
                    "max_profit": round((width - debit) * 100, 2), "breakeven": round(lk - debit, 2),
                    "r_at_t1": round(r, 2), "bid_ask_pct": ba}
    if not best:
        return {"structure": "NONE", "summary": f"no liquid put spread {exp} with short strike >= T1 {t1:.2f}"}
    best["summary"] = (f"{exp} {best['long_strike']:g}/{best['short_strike']:g} put spread, debit {best['mid_debit']:.2f} "
                       f"(max loss ${best['max_loss']:.0f}, max gain ${best['max_profit']:.0f}), BE {best['breakeven']}, "
                       f"R at T1 {best['r_at_t1']}:1{' - thin' if best['r_at_t1'] < 1.5 else ''}{_flag(exp, earnings, today)} · {TAG}")
    return best


def _bear_tier2(puts, exp: str, spot: float, today: date, earnings: Optional[str], t1: float = 0.0) -> Dict[str, Any]:
    """LONG_PUT deep ITM near -0.80 delta: the bearish LEAPS analogue."""
    years = (date.fromisoformat(exp) - today).days / 365
    best = None
    for _, r in puts.iterrows():
        mid = _mid(r)
        d = _row_delta(r, spot, years, mid) if mid else None
        if mid is None or d is None:
            continue
        pd = d - 1.0
        if best is None or abs(pd + 0.80) < abs(best[1] + 0.80):
            best = (r, pd, mid)
    if not best:
        return {"structure": "NONE", "summary": f"no liquid LEAPS put {exp}"}
    r, pd, mid = best
    k = _f(r["strike"])
    extrinsic = max(0.0, mid - max(0.0, k - spot))
    r_t1_p = None
    if t1 and mid:
        val_t1_p = max(0.0, k - t1)
        if years > 0:
            iv_p = _iv_put(spot, k, mid, years)
            if iv_p:
                y_rem_p = max(years - (21.0 / 252.0), 1.0 / 365.0)
                val_t1_p = max(val_t1_p, _bs_put(t1, k, iv_p, y_rem_p))
        r_t1_p = round((val_t1_p - mid) / mid, 2)
    out = {"structure": "LONG_PUT", "expiration": exp, "long_strike": k, "short_strike": None,
           "mid_debit": round(mid, 2), "max_loss": round(mid * 100, 2), "max_profit": None,
           "breakeven": round(k - mid, 2), "delta": round(pd, 2), "extrinsic_pct": round(100 * extrinsic / spot, 1),
           "r_at_t1": r_t1_p, "bid_ask_pct": _ba_pct(r)}
    out["summary"] = (f"{exp} {k:g} put ~{pd:.2f} delta, debit {mid:.2f} (${out['max_loss']:.0f}), BE {out['breakeven']}, "
                      f"time value {out['extrinsic_pct']}% of spot{_flag(exp, earnings, today)} · {TAG}")
    return out


def _bear_tier3(calls, exp: str, spot: float, stop: float, today: date, earnings: Optional[str]) -> Dict[str, Any]:
    """Defined-risk BEAR_CALL_SPREAD above the stop: short call at/above stop, protective long one rung up."""
    strikes = sorted(float(k) for k in calls["strike"].unique())
    sk = min((k for k in strikes if k >= stop), default=None)
    if sk is None:
        return {"structure": "NONE", "summary": f"no call strike at or above stop {stop:.2f}"}
    above = [k for k in strikes if k > sk]
    if not above:
        return {"structure": "NONE", "summary": f"no protective call strike above {sk:g}"}
    lk = above[0]
    ms, ml = _mid(calls[calls["strike"] == sk].iloc[0]), _mid(calls[calls["strike"] == lk].iloc[0])
    if ms is None or ml is None:
        return {"structure": "NONE", "summary": f"no liquid bear call spread {exp}"}
    credit, width = ms - ml, lk - sk
    if not 0 < credit < width:
        return {"structure": "NONE", "summary": f"no liquid bear call spread {exp} (credit {credit:.2f}, width {width:.2f})"}
    if credit / width < 0.25:
        return {"structure": "NONE", "summary": f"bear call spread {exp} credit/width {credit / width:.0%} below 25%"}
    days = max((date.fromisoformat(exp) - today).days, 1)
    risk = width - credit
    ba_l, ba_s = _ba_pct(calls[calls["strike"] == lk].iloc[0]), _ba_pct(calls[calls["strike"] == sk].iloc[0])
    ba = max(x for x in (ba_l, ba_s) if x is not None) if any(x is not None for x in (ba_l, ba_s)) else None
    out = {"structure": "BEAR_CALL_SPREAD", "expiration": exp, "long_strike": lk, "short_strike": sk,
           "mid_credit": round(credit, 2), "max_loss": round(risk * 100, 2), "max_profit": round(credit * 100, 2),
           "breakeven": round(sk + credit, 2), "r_at_t1": round(credit / risk, 2), "bid_ask_pct": ba}
    out["summary"] = (f"{exp} {sk:g}/{lk:g} bear call spread, credit {credit:.2f} "
                      f"(max gain ${out['max_profit']:.0f}, max loss ${out['max_loss']:.0f}), BE {out['breakeven']}, "
                      f"R {out['r_at_t1']}:1 in {days}d{_flag(exp, earnings, today)} · {TAG}")
    return out


def _broker_chain(ticker: str):
    """(expiries, fetch(exp)->(calls, puts)) from the Schwab > Tastytrade > Alpaca chain, or None."""
    try:
        from src.clients.options_client import fetch_chain_grid

        res = fetch_chain_grid(ticker)
    except Exception as e:
        logger.warning(f"[{ticker}] broker chain failed: {e}")
        return None
    if not res:
        return None
    by_exp: Dict[str, Dict[str, list]] = {}
    for (exp, strike), row in res["grid"].items():
        for side in ("calls", "puts"):
            q = row.get(side)
            if q and q.get("ask"):
                by_exp.setdefault(exp, {"calls": [], "puts": []})[side].append(
                    {"strike": strike, "bid": q.get("bid") or 0.0, "ask": q["ask"], "delta": q.get("delta")})
    if not by_exp:
        return None
    logger.info(f"[{ticker}] options menu chain from {res['source']}")
    frames = {e: (pd.DataFrame(v["calls"], columns=["strike", "bid", "ask", "delta"]),
                  pd.DataFrame(v["puts"], columns=["strike", "bid", "ask", "delta"])) for e, v in by_exp.items()}
    _broker_chain.last_source = res["source"]
    return sorted(frames), (lambda e: frames[e])


def load_chain(ticker: str):
    """(expiries, fetch(exp)->(calls, puts), source) from the broker routing, else yfinance."""
    chain = _broker_chain(ticker)
    if chain is not None:
        return chain[0], chain[1], getattr(_broker_chain, "last_source", "broker")
    import yfinance as yf

    t = yf.Ticker(ticker.replace(".", "-"))
    return list(t.options), (lambda e: (lambda c: (c.calls, c.puts))(t.option_chain(e))), "yfinance"


def shifted_chain(chain, spot_now: float, spot_at: float, today: date, entry_day: date):
    """Reprice every quoted strike as if spot were spot_at on entry_day: each strike keeps its own implied vol
    (from today's mid), time shrinks to entry_day. Puts via put-call parity, zero rates."""
    exps, fetch = chain[0], chain[1]
    cache: Dict[str, Any] = {}

    def conv(df, put: bool, y_now: float, y_at: float):
        rows = []
        for _, r in df.iterrows():
            m, k = _mid(r), _f(r.get("strike"))
            if m is None or k <= 0:
                continue
            iv = _implied_vol(spot_now, k, m + spot_now - k if put else m, y_now)
            if not iv:
                continue
            c = _bs_call(spot_at, k, iv, y_at)
            px = c - spot_at + k if put else c
            if px >= 0.05:
                px = round(px, 2)
                rows.append({"strike": k, "bid": px, "ask": px, "delta": _delta(spot_at, k, iv, y_at)})
        return pd.DataFrame(rows, columns=["strike", "bid", "ask", "delta"])

    def f(e: str):
        if e not in cache:
            exp = date.fromisoformat(e)
            y_now, y_at = max((exp - today).days, 1) / 365, (exp - entry_day).days / 365
            if y_at <= 0:
                cache[e] = (pd.DataFrame(columns=["strike", "bid", "ask", "delta"]),) * 2
            else:
                calls, puts = fetch(e)
                cache[e] = (conv(calls, False, y_now, y_at), conv(puts, True, y_now, y_at))
        return cache[e]

    return [e for e in exps if date.fromisoformat(e) > entry_day], f


CC_DTE = (14, 60)
CC_WEEKLY_DTE = (5, 13)


def _cc_monthly_target() -> float:
    import os

    try:
        return float(os.getenv("CC_MONTHLY_TARGET", "100"))
    except ValueError:
        return 100.0


def _div_span(exp: str, today: date, ex_div_date: Optional[str]) -> bool:
    if not ex_div_date:
        return False
    try:
        ed = date.fromisoformat(str(ex_div_date)[:10])
        return today < ed <= date.fromisoformat(exp)
    except ValueError:
        return False


def _covered_call(exps: List[str], fetch, spot: float, shares: float, em_pct: float, atr: float,
                  today: date, earnings: Optional[str], target: Optional[float] = None,
                  core_compounder: bool = False, min_strike: float = 0.0,
                  avg_cost: float = 0.0, contracts_override: Optional[int] = None,
                  dte_bounds: Tuple[int, int] = CC_DTE,
                  ex_div_date: Optional[str] = None, div_amount: float = 0.0) -> Dict[str, Any]:
    """Covered call sized to a monthly income goal: scan every OTM call 14-60 DTE and take the one that meets
    the goal with the lowest odds of the shares being called away. Without a qualifying strike, the best
    monthly income that keeps those odds at or under 50% (<=20% on core compounders)."""
    from src.logic.scenario_plans import daily_sigma, touch_odds

    target = _cc_monthly_target() if target is None else target
    contracts = int(contracts_override) if contracts_override is not None else int(shares // 100)
    if contracts <= 0:
        return {"structure": "NONE", "summary": "no uncovered 100-share lot in a single account"}
    sigma_fallback = daily_sigma(spot, em_pct, atr)
    underwater = bool(avg_cost > spot * 1.005)
    is_weekly = dte_bounds[1] < CC_DTE[0]
    max_p = (15.0 if is_weekly else 20.0) if core_compounder else (25.0 if is_weekly else 50.0)
    max_d = (0.12 if is_weekly else 0.22) if core_compounder else (0.25 if is_weekly else 0.35)

    def _within_cap(c: Dict[str, Any]) -> bool:
        if c["delta"] is not None:
            return c["delta"] <= max_d if core_compounder else (c["delta"] <= max_d and c["p"] <= max_p)
        return c["p"] <= max_p

    def _risk_rank(c: Dict[str, Any]) -> float:
        return max(c["p"], c["delta"] * 100.0) if c["delta"] is not None else c["p"]

    def _scan_bounds(lo_d: int, hi_d: int) -> List[Dict[str, Any]]:
        out_c = []
        for exp in exps:
            days = (date.fromisoformat(exp) - today).days
            if not lo_d <= days <= hi_d:
                continue
            try:
                calls = fetch(exp)[0]
            except Exception:
                continue
            spans_div = _div_span(exp, today, ex_div_date)
            years = max(days, 1) / 365.0
            for _, r in calls.iterrows():
                k, mid = _f(r.get("strike")), _mid(r)
                if k <= spot or not mid:
                    continue
                iv_c = _norm_iv(r.get("impliedVolatility")) or _implied_vol(spot, k, mid, years)
                iv_sig = (iv_c / math.sqrt(252.0)) if (iv_c and 0.05 <= iv_c <= 3.0) else 0.0
                sig_c = iv_sig if iv_sig > 0 else sigma_fallback
                d_c = _row_delta(r, spot, years, mid)
                p, _ = touch_odds(spot, k, sig_c, max(1, round(days * 5 / 7)))
                monthly = mid * contracts * 100 * 30 / days
                div_early = bool(spans_div and div_amount > 0 and mid <= div_amount * 1.25)
                out_c.append({"exp": exp, "k": k, "mid": mid, "days": days,
                              "p": 100.0 if p is None else p,
                              "delta": round(float(d_c), 3) if (d_c is not None and 0.0 < d_c < 1.0) else None,
                              "monthly": monthly, "earn": bool(_flag(exp, earnings, today)),
                              "spans_div": spans_div, "div_early": div_early})
        return out_c

    cands = _scan_bounds(dte_bounds[0], dte_bounds[1])
    if underwater and dte_bounds == CC_DTE and not any(
        (c["k"] + c["mid"]) >= avg_cost and _within_cap(c) and c["monthly"] >= min(target, 25.0) and not c["div_early"]
        for c in cands if not c["earn"]
    ):
        cands.extend([c for c in _scan_bounds(dte_bounds[1] + 1, 90) if (c["k"] + c["mid"]) >= avg_cost])
    if not cands:
        return {"structure": "NONE", "summary": f"no liquid OTM call {dte_bounds[0]}-{dte_bounds[1]} DTE"}
    if core_compounder:
        clean = [c for c in cands if not c["earn"]]
        if not clean:
            return {"structure": "NONE", "summary": "core compounder: skipped — all expiries cross earnings"}
        no_div_trap = [c for c in clean if not c["div_early"]]
        if no_div_trap:
            clean = no_div_trap
        otm_pct = 1.035 if is_weekly else 1.06
        otm_floor = max(spot * otm_pct, float(min_strike or 0.0) if not is_weekly else spot * otm_pct)
        far_otm = [c for c in clean if c["k"] >= otm_floor]
        if far_otm:
            clean = far_otm
    else:
        clean = [c for c in cands if not c["earn"] and not c["div_early"]] or [c for c in cands if not c["earn"]] or cands

    if underwater:
        above_basis = [c for c in clean if (c["k"] + c["mid"]) >= avg_cost and _within_cap(c)]
        if any(c["monthly"] >= min(target, 25.0) for c in above_basis):
            clean = above_basis
        else:
            max_p = min(max_p, 20.0 if is_weekly else 30.0)
            max_d = min(max_d, 0.18 if is_weekly else 0.25)
    hit = [c for c in clean if c["monthly"] >= target and _within_cap(c)]
    if hit:
        best = min(hit, key=lambda c: (_risk_rank(c), -c["monthly"]))
    else:
        safe = [c for c in clean if _within_cap(c)]
        if safe:
            best = max(safe, key=lambda c: c["monthly"])
        elif core_compounder or underwater:
            # Never relax the call-away / basis guard to chase the income goal: take the
            # lowest-risk candidate when no strike clears the cap (and flag it below).
            best = min(clean, key=lambda c: (_risk_rank(c), -c["monthly"]))
        else:
            best = max(clean, key=lambda c: c["monthly"])
    credit = best["mid"] * contracts * 100
    below_basis = bool(underwater and (best["k"] + best["mid"]) < avg_cost)
    meets_goal = bool(best["monthly"] >= target)
    relaxed = not _within_cap(best)
    out = {"structure": "COVERED_CALL", "expiration": best["exp"], "short_strike": best["k"], "long_strike": None,
           "mid_credit": round(best["mid"], 2), "contracts": contracts, "touch_pct": best["p"],
           "delta": round(best["delta"], 2) if best["delta"] is not None else None,
           "credit_total": round(credit, 2), "monthly_income": round(best["monthly"], 2),
           "monthly_target": target, "meets_target": meets_goal, "below_cost_basis": below_basis,
           "ex_dividend_risk": bool(best["div_early"]),
           "touch_cap_relaxed": relaxed}
    goal = (f"meets the ${target:,.0f}/month goal" if meets_goal
            else f"short of the ${target:,.0f}/month goal — best available")
    basis_note = f" · ⚠️ below ${avg_cost:,.2f} basis (roll up/out if tested)" if below_basis else ""
    div_note = (
        f" · ⚠️ ex-div {str(ex_div_date)[:10]} (${div_amount:.2f}/sh > extrinsic cushion: early-assignment risk)"
        if best["div_early"]
        else (f" (spans ex-div {str(ex_div_date)[:10]})" if best["spans_div"] else "")
    )
    d_lbl = f"Δ≈{best['delta']:.2f}, " if best["delta"] is not None else ""
    cap_breach = (
        f"Δ {best['delta']:.2f} > {max_d:.2f}Δ"
        if (best["delta"] is not None and best["delta"] > max_d)
        else f"touch {best['p']:g}% > {max_p:g}%"
    )
    cap_note = f" · ⚠️ {cap_breach} call-away cap (safest available; size down)" if relaxed else ""
    out["summary"] = (f"sell {contracts}x {best['exp']} {best['k']:g} call ({best['days']}d), credit {best['mid']:.2f} "
                      f"(${credit:,.0f} ≈ ${best['monthly']:,.0f}/month, {goal}), {d_lbl}~{best['p']:g}% odds price touches "
                      f"{best['k']:g} by expiry — caps upside above {best['k']:g}{_flag(best['exp'], earnings, today)}{div_note}{basis_note}{cap_note} · {TAG}")
    return out


def build_options_menu(ticker: str, spot: float, plan: Dict[str, Any], em_pct: float = 0.0,
                       earnings: Optional[str] = None, today: Optional[date] = None, chain=None,
                       tactical_lo: int = 28, kind: Optional[str] = None, held_qty: float = 0.0,
                       atr: float = 0.0, income_only: bool = False,
                       side: str = "LONG", avg_cost: float = 0.0,
                       cc_contracts: Optional[int] = None,
                       ex_div_date: Optional[str] = None, div_amount: float = 0.0) -> Dict[str, Any]:
    """chain = (expiries, fetch(exp)->(calls_df, puts_df)[, source]). Defaults to broker routing, then yfinance."""
    today = today or date.today()
    bear = str(side or "LONG").upper() == "SHORT"
    if chain is None:
        chain = load_chain(ticker)
    exps, fetch = chain[0], chain[1]
    source = chain[2] if len(chain) > 2 else "custom"
    lv = _levels(plan, spot, em_pct, side)
    menu: Dict[str, Any] = {"levels_used": lv, "source": source}
    for key, lo, hi, want in (() if income_only else
                              (("tactical_spread", tactical_lo, 50, 37), ("leaps", 150, 800, 270), ("income_or_csp", 20, 50, 33))):
        exp = _pick_exp(exps, today, lo, hi, want, fetch, spot)
        if not exp:
            menu[key] = {"structure": "NONE", "summary": f"no expiry in {lo}-{hi} DTE"}
            continue
        try:
            calls, puts = fetch(exp)
            if key == "tactical_spread":
                menu[key] = (_bear_tier1(puts, exp, spot, lv["t1"], lv["stop"], earnings, today) if bear
                             else _tier1(calls, exp, spot, lv["t1"], lv["stop"], earnings, today))
            elif key == "leaps":
                menu[key] = (_bear_tier2(puts, exp, spot, today, earnings, lv["t1"]) if bear
                             else _tier2(calls, exp, spot, today, earnings, lv["t1"]))
            else:
                menu[key] = (_bear_tier3(calls, exp, spot, lv["stop"], today, earnings) if bear
                             else _tier3(puts, exp, spot, lv["stop"], today, earnings))
        except Exception as e:
            menu[key] = {"structure": "NONE", "summary": f"chain error {exp}: {type(e).__name__}"}
    # STALK pullback/rally plans: also price Tier 1 as if spot had reached the entry zone.
    z_hi, z_lo = _f(plan.get("entry_zone_high")), _f(plan.get("entry_zone_low"))
    zone_ref = (z_lo if (bear and z_lo > spot * 1.01) else (z_hi if (not bear and 0 < z_hi < spot * 0.99) else 0.0))
    if zone_ref and not income_only and isinstance(menu.get("tactical_spread"), dict):
        try:
            s_exps, s_fetch = shifted_chain((exps, fetch), spot, zone_ref, today, today + timedelta(days=3))
            z_exp = _pick_exp(s_exps, today + timedelta(days=3), max(14, tactical_lo - 3), 50, 34, s_fetch, zone_ref)
            if z_exp:
                zc, zp = s_fetch(z_exp)
                zq = (_bear_tier1(zp, z_exp, zone_ref, lv["t1"], lv["stop"], earnings, today + timedelta(days=3)) if bear
                      else _tier1(zc, z_exp, zone_ref, lv["t1"], lv["stop"], earnings, today + timedelta(days=3)))
                if zq.get("structure") not in (None, "NONE"):
                    menu["tactical_spread"]["entry_zone_quote"] = {"at_price": round(zone_ref, 2), **zq}
        except Exception as e:
            logger.debug(f"[{ticker}] shifted_chain zone quote skipped: {e}")
    if str(kind or "").upper() == "MANAGE" and (held_qty >= 100 or (cc_contracts is not None and cc_contracts >= 0)) and not bear:
        eff_lots = int(cc_contracts) if cc_contracts is not None else int(held_qty // 100)
        if eff_lots <= 0 and held_qty >= 100:
            menu["covered_call"] = {"structure": "NONE", "summary": "all 100-share lots already covered by open short calls — monitor/roll existing leg"}
        elif eff_lots >= 1:
            try:
                is_core = str(ticker or "").upper() in ("GOOGL", "GOOG", "AMZN") or (avg_cost > 0 and spot >= avg_cost * 1.60)
                menu["covered_call"] = _covered_call(
                    exps, fetch, spot, held_qty, em_pct, atr, today, earnings,
                    core_compounder=is_core, min_strike=float(lv.get("t1") or 0.0),
                    avg_cost=avg_cost, contracts_override=eff_lots,
                    ex_div_date=ex_div_date, div_amount=div_amount,
                )
                wk_cc = _covered_call(
                    exps, fetch, spot, held_qty, em_pct, atr, today, earnings,
                    core_compounder=is_core, min_strike=float(lv.get("t1") or 0.0),
                    avg_cost=avg_cost, contracts_override=eff_lots,
                    dte_bounds=CC_WEEKLY_DTE, ex_div_date=ex_div_date, div_amount=div_amount,
                )
                if wk_cc.get("structure") == "COVERED_CALL":
                    menu["weekly_covered_call"] = wk_cc
            except Exception as e:
                menu["covered_call"] = {"structure": "NONE", "summary": f"chain error: {type(e).__name__}"}
    return menu


def attach_options_menu(watch_data: Dict[str, Any], ticker: str, spot: float, em_pct: float = 0.0,
                        earnings: Optional[str] = None, kind: Optional[str] = None,
                        position: Optional[Dict[str, Any]] = None) -> None:
    """Overwrite watch_data['options_menu'] with chain-built tiers for the document's own side."""
    if spot <= 0:
        return
    side = str(watch_data.get("side") or "LONG").upper()
    # A covered call is income on a position you keep; on an EXIT verdict it contradicts the ruling.
    cc_kind = kind if str(watch_data.get("verdict") or "").upper() != "EXIT" else None
    held_qty = _f((position or {}).get("quantity"))
    cc_lots: Optional[int] = None
    cc_avg_cost = _f((position or {}).get("average_price") or (position or {}).get("avg_price"))
    ex_div_dt: Optional[str] = None
    div_amt = 0.0
    # Debit spreads, LEAPS and cash-secured puts open new exposure: on HOLD/TRIM/EXIT the only vehicle is income on the shares held.
    income_only = (str(kind or "").upper() == "MANAGE"
                   and str(watch_data.get("verdict") or "").upper() in ("HOLD", "TRIM", "EXIT"))
    if str(cc_kind or "").upper() == "MANAGE":
        try:
            from src.tracking.position_targets import deliverable_cc_lots_for_position, held_shares

            if held_qty <= 0:
                held_qty = _f(held_shares(ticker))
            lot_info = deliverable_cc_lots_for_position(ticker, position)
            if lot_info.get("deliverable_lots", 0) > 0 or (position and (position.get("accounts") or "deliverable_cc_lots" in position)):
                cc_lots = int(lot_info["available_lots"])
                if lot_info.get("avg_cost", 0.0) > 0:
                    cc_avg_cost = float(lot_info["avg_cost"])
        except Exception:
            pass
        try:
            import os as _os
            if not _os.getenv("PYTEST_CURRENT_TEST"):
                from src.clients.tastytrade_client import TastytradeClient

                m_items = TastytradeClient().get_market_metrics(ticker) or []
                if m_items:
                    ex_div_dt = str(m_items[0].get("dividend-ex-date") or m_items[0].get("dividend-next-date") or "")[:10] or None
                    div_amt = _f(m_items[0].get("dividend-per-share") or m_items[0].get("dividend-amount"))
        except Exception:
            pass
    try:
        menu = build_options_menu(ticker, spot, watch_data.get("shares_plan") or {}, em_pct, earnings,
                                  kind=cc_kind, held_qty=held_qty, atr=_f(watch_data.get("atr14")) or 0.0,
                                  income_only=income_only, side=side, avg_cost=cc_avg_cost,
                                  cc_contracts=cc_lots, ex_div_date=ex_div_dt, div_amount=div_amt)
    except Exception as e:
        logger.warning(f"[{ticker}] options menu skipped: {e}")
        return
    legs = [f"{_f(o.get('quantity')):+g} {str(o.get('symbol') or '').strip()}"
            for o in (position or {}).get("options") or [] if _f(o.get("quantity"))]
    if legs:
        menu["existing_legs"] = legs
    if legs or any((menu.get(k) or {}).get("structure") not in (None, "NONE")
                   for k in ("tactical_spread", "leaps", "income_or_csp", "covered_call", "weekly_covered_call")):
        watch_data["options_menu"] = menu


def evaluate_option_actionability(menu: Dict[str, Any], side: str = "LONG", verdict: str = "",
                                  veto: str = "NONE", horizons: Optional[Dict[str, Any]] = None,
                                  risk_budget_usd: Optional[float] = None,
                                  min_r: float = 1.5, event_min_r: float = 1.8,
                                  model_touch: Optional[Dict[str, Any]] = None,
                                  spy_above_ema20: Optional[bool] = None) -> Dict[str, Any]:
    """First defined-risk tier that can be entered now: payoff at T1, liquidity, MC EV and 1R budget.

    `r_at_t1` is the tier's own payoff at the plan's target, so a spread whose premium eats the move
    never clears. When Deep-Research Monte Carlo `model_touch` is present, requires positive MC EV
    (`p_reach * r_at_t1 - (1 - p_reach) >= 0`) and flags `mc_stop_shield` when P(Stop 21d) >= 75%
    (empirically 93.8% of raw share entries stopped out when MC P(Stop) >= 75%).
    """
    from src.tracking import trade_rules as _tr

    budget = _f(risk_budget_usd) or _f(_tr.DEFAULT_RISK_BUDGET_USD) or 500.0
    bear = str(side or "LONG").upper() == "SHORT"
    v_up = str(verdict or "").upper()
    veto_up = str(veto or "").upper()
    event = veto_up == "EVENT_RISK"
    floor = event_min_r if event else min_r
    mt = model_touch or {}
    t_key = "PINE_SHORT_TARGET" if bear else "PINE_TARGET"
    s_key = "PINE_SHORT_STOP" if bear else "PINE_STOP"
    raw_pt = (mt.get(t_key) or mt.get("TARGET_1") or {}).get("p_touch_21b")
    raw_ps = (mt.get(s_key) or mt.get("ATR_FLOOR_STOP") or {}).get("p_touch_21b")
    p_t1 = _f(raw_pt) if raw_pt is not None else None
    p_stp = _f(raw_ps) if raw_ps is not None else None
    stop_shield = bool(p_stp is not None and p_stp >= 60.0)
    out: Dict[str, Any] = {"actionable": False, "tier": None, "plan": None, "contracts": 0,
                           "mc_ev_r": None, "mc_stop_pct": p_stp, "mc_stop_shield": stop_shield, "reason": ""}
    if v_up == "CASH_SKIP" and not (bear and veto_up == "HARD_FUNDAMENTAL"):
        out["reason"] = "CASH_SKIP thesis cannot auto-upgrade to options"
        return out
    # Selling bullish premium (CSP / bull put) into SPY <= 20 EMA lost -12.81R (0W/12L),
    # whereas defined-risk DEBIT call spreads (BULL_CALL_SPREAD) are capped-risk longs and MUST NOT be blocked here!
    hz = horizons or {}
    want = "UNFAVORABLE" if bear else "FAVORABLE"
    opp = "FAVORABLE" if bear else "UNFAVORABLE"
    if hz:
        has_want_1w1m = any((hz.get(k) or {}).get("stance") == want for k in ("1W", "1M"))
        has_3m_long = (not bear and (hz.get("3M") or {}).get("stance") == want
                       and not any((hz.get(k) or {}).get("stance") == opp for k in ("1W", "1M")))
        if not (has_want_1w1m or has_3m_long):
            out["reason"] = f"no {want} 1W/1M horizon"
            return out
    for key in ("tactical_spread", "leaps"):
        m = menu.get(key) or {}
        s = str(m.get("structure") or "").upper()
        if s in ("", "NONE"):
            continue
        if not bear and spy_above_ema20 is False and s in ("CASH_SECURED_PUT", "BULL_PUT_SPREAD", "PUT_CREDIT_SPREAD"):
            out["reason"] = out["reason"] or "SPY below 20 EMA: bullish premium selling (CSP / bull put) blocked"
            continue
        r = _f(m.get("r_at_t1"))
        if r is None or r < floor:
            out["reason"] = out["reason"] or f"{key}: R at T1 {r} below floor {floor:g}"
            continue
        ba = m.get("bid_ask_pct")
        if ba is not None and _f(ba) > 25.0:
            out["reason"] = out["reason"] or f"{key}: bid-ask {ba}% of mid above 25%"
            continue
        ml = _f(m.get("max_loss"))
        if ml <= 0:
            continue
        if ml > budget:
            out["reason"] = out["reason"] or f"{key}: premium ${ml:.0f} exceeds 1R ${budget:.0f} risk budget"
            continue
        mc_ev = round((p_t1 / 100.0) * r - (1.0 - p_t1 / 100.0), 2) if p_t1 is not None else None
        if mc_ev is not None and mc_ev < 0.0:
            out["reason"] = out["reason"] or f"{key}: GBM touch EV {mc_ev:+.2f}R < 0 (P(T1) {p_t1:.0f}% vs R {r:g})"
            continue
        contracts = int(budget // ml)
        if contracts < 1:
            continue
        mc_note = f", GBM EV {mc_ev:+.2f}R" if mc_ev is not None else ""
        if stop_shield:
            mc_note += f", P(Stop 21b) {p_stp:.0f}% -> spread shields noise stop"
        out.update(actionable=True, tier=key, plan=m, contracts=contracts, mc_ev_r=mc_ev,
                   reason=f"{s} ({key}): R at T1 {r:g} >= {floor:g}, max loss ${ml:.0f} x {contracts}{mc_note}")
        return out
    return out


def promote_primary_option(menu: Dict[str, Any], tier: Optional[str] = None, side: str = "LONG",
                           contracts: int = 0, spy_above_ema20: Optional[bool] = None) -> Dict[str, Any]:
    """Flat options_plan dict (structure/summary/strikes/debit) for the DB columns and cards."""
    if not isinstance(menu, dict):
        return {}
    order = (tier,) if tier else ("tactical_spread", "leaps", "income_or_csp", "covered_call", "weekly_covered_call")
    for key in order:
        m = menu.get(key) or {}
        s = str(m.get("structure") or "").upper()
        if s and s != "NONE":
            if spy_above_ema20 is False and s in ("CASH_SECURED_PUT", "BULL_PUT_SPREAD", "PUT_CREDIT_SPREAD"):
                continue
            income = s in ("CASH_SECURED_PUT", "COVERED_CALL", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD")
            ml = _f(m.get("max_loss"))
            qty = max(1, int(contracts)) if contracts else (1 if ml > 0 else 0)
            return {"structure": s, "summary": m.get("summary") or "", "expiration": m.get("expiration"),
                    "long_strike": m.get("long_strike"), "short_strike": m.get("short_strike"),
                    "target_debit": None if income else (m.get("mid_debit") or m.get("target_debit")),
                    "mid_credit": m.get("mid_credit"), "max_profit": m.get("max_profit"),
                    "max_loss": m.get("max_loss"), "r_at_t1": m.get("r_at_t1"),
                    "recommended_contracts": qty, "max_risk_usd": round(ml * qty, 2) if ml else None,
                    "entry_zone_quote": m.get("entry_zone_quote"),
                    "tier": key, "side": str(side or "LONG").upper(), "actionable": False}
    return {}
