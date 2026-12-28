"""Generic N-leg option structures: one payoff analyzer, one validator, deterministic candidate builders.

A structure is just `legs`: [{"side": "C"|"P", "strike": float, "qty": int (+long/-short), "price": float}]
with `price` the per-share premium actually paid (long: ask) or received (short: bid). Vertical, iron
condor and (broken-wing) butterfly are builders over the same shape, so a new structure is data, not a
new code path. Everything here is descriptive and unmeasured: no probabilities, no edge claims.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

MAX_STRIKE_SPOT_DRIFT_PCT = 15.0
MAX_LEG_SPREAD_PCT = 25.0  # bid-ask wider than this % of mid (and > $0.10) is not a fillable price


def _intrinsic(side: str, strike: float, s: float) -> float:
    return max(0.0, s - strike) if side == "C" else max(0.0, strike - s)


def _payoff(legs: List[dict], s: float, net_debit: float) -> float:
    return sum(l["qty"] * _intrinsic(l["side"], l["strike"], s) for l in legs) - net_debit


def expiry_pnl(legs: List[dict], s: float) -> float:
    """Per-share P&L of a priced leg set if held to expiry with the underlying at `s`."""
    return _payoff(legs, s, sum(l["qty"] * l["price"] for l in legs))


def analyze(legs: List[dict]) -> Dict[str, Any]:
    """Expiry P&L per share. Payoff is piecewise linear, so extremes sit at 0 and the strikes;
    beyond the top strike the slope is the net call qty (non-zero = unbounded on that side)."""
    net_debit = sum(l["qty"] * l["price"] for l in legs)
    ks = sorted({l["strike"] for l in legs})
    pts = [0.0] + ks
    vals = [_payoff(legs, s, net_debit) for s in pts]
    up_slope = sum(l["qty"] for l in legs if l["side"] == "C")
    bes: List[float] = []
    for i in range(len(pts) - 1):
        a, b = vals[i], vals[i + 1]
        if a == 0 and i > 0:
            bes.append(pts[i])
        elif a * b < 0:
            bes.append(pts[i] + (pts[i + 1] - pts[i]) * a / (a - b))
    if vals[-1] == 0:
        bes.append(pts[-1])
    elif up_slope and vals[-1] * up_slope < 0:
        bes.append(pts[-1] - vals[-1] / up_slope)
    top = max(vals)
    bot = min(vals)
    unbounded_profit = up_slope > 0
    unbounded_loss = up_slope < 0
    max_profit = None if unbounded_profit else round(top, 4)
    max_loss = None if unbounded_loss else round(-bot, 4)
    return {
        "net_debit": round(net_debit, 4),
        "max_profit": max_profit,
        "max_loss": max_loss,
        "breakevens": [round(b, 2) for b in sorted(set(bes))],
        "unbounded_loss": unbounded_loss,
        "unbounded_profit": unbounded_profit,
        "reward_risk": round(top / -bot, 2) if (not unbounded_profit and not unbounded_loss and bot < 0) else None,
        "kind": "DEBIT" if net_debit > 0 else ("CREDIT" if net_debit < 0 else "EVEN"),
    }


def validate_legs(legs: List[dict], spot: float) -> Tuple[bool, List[str]]:
    """Structural defects that make a leg set unusable regardless of its name."""
    d: List[str] = []
    if not legs:
        return False, ["No legs"]
    vals = [spot] + [x for l in legs for x in (l.get("strike"), l.get("qty"), l.get("price"))]
    if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in vals):
        return False, ["Non-numeric or non-finite leg/spot value"]
    if spot <= 0:
        return False, ["Missing or invalid spot price"]
    seen = set()
    for l in legs:
        if l["side"] not in ("C", "P"):
            d.append(f"Leg side {l['side']!r} must be C or P")
        if l["strike"] <= 0 or l["qty"] == 0 or l["price"] < 0:
            d.append(f"Invalid leg {l}")
        key = (l["side"], l["strike"])
        if key in seen:
            d.append(f"Duplicate leg at {l['side']} {l['strike']}: merge into one qty")
        seen.add(key)
        if abs(l["strike"] - spot) / spot * 100 > MAX_STRIKE_SPOT_DRIFT_PCT:
            d.append(f"Leg {l['side']} {l['strike']} is >{MAX_STRIKE_SPOT_DRIFT_PCT:.0f}% from spot {spot:.2f}: stale quote")
    if d:
        return False, d
    a = analyze(legs)
    if a["unbounded_loss"]:
        d.append("Unbounded upside loss (net short calls): not a defined-risk structure")
    if a["max_loss"] is not None and a["max_loss"] <= 0:
        d.append("Zero-risk structure: leg prices are stale or crossed")
    if not a["unbounded_profit"] and (a["max_profit"] or 0) <= 0:
        d.append("Max profit <= 0: structure cannot make money at these prices")
    return (not d), d


def vertical(side: str, long_k: float, short_k: float) -> List[dict]:
    return [{"side": side, "strike": long_k, "qty": 1}, {"side": side, "strike": short_k, "qty": -1}]


def iron_condor(put_long: float, put_short: float, call_short: float, call_long: float) -> List[dict]:
    return [{"side": "P", "strike": put_long, "qty": 1}, {"side": "P", "strike": put_short, "qty": -1},
            {"side": "C", "strike": call_short, "qty": -1}, {"side": "C", "strike": call_long, "qty": 1}]


def broken_wing_butterfly(side: str, near: float, body: float, far: float) -> List[dict]:
    """+1 near wing / -2 body / +1 far wing; 'broken' = far wing farther from the body than the near wing.
    Put BWB: near > body > far.  Call BWB: near < body < far."""
    return [{"side": side, "strike": near, "qty": 1}, {"side": side, "strike": body, "qty": -2},
            {"side": side, "strike": far, "qty": 1}]


def _fill(legs: List[dict], quotes: Dict[str, Dict[float, dict]]) -> Tuple[Optional[List[dict]], List[str]]:
    """Attach natural-fill prices (long: ask, short: bid) from live quotes; refuse unfillable quotes."""
    out, d = [], []
    for l in legs:
        q = (quotes.get(l["side"]) or {}).get(l["strike"])
        bid, ask = (q or {}).get("bid") or 0.0, (q or {}).get("ask") or 0.0
        # A long leg is bought at the ask and a short leg sold at the bid, so only that side must exist: a far
        # wing routinely quotes 0.00 x 0.05, and rejecting it would drop exactly the cheap wing a BWB needs.
        if not q or (l["qty"] > 0 and ask <= 0) or (l["qty"] < 0 and bid <= 0) or (bid > 0 and ask > 0 and ask < bid):
            d.append(f"No fillable quote for {l['side']} {l['strike']}")
            continue
        mid = (bid + ask) / 2
        if bid > 0 and ask > 0 and (ask - bid) > 0.10 and (ask - bid) / mid * 100 > MAX_LEG_SPREAD_PCT:
            d.append(f"{l['side']} {l['strike']} bid/ask {bid}/{ask} too wide to fill")
            continue
        out.append({**l, "price": q["ask"] if l["qty"] > 0 else q["bid"]})
    return (None, d) if d else (out, [])


def _snap(strikes: List[float], target: float) -> Optional[float]:
    return min(strikes, key=lambda k: abs(k - target)) if strikes else None


def generate_candidates(quotes: Dict[str, Dict[float, dict]], spot: float, bias: str, em_dollars: float,
                        max_candidates: int = 4) -> List[Dict[str, Any]]:
    """Priced, validated structures for ONE expiry's quotes ({'C': {strike: {bid, ask}}, 'P': {...}}).

    bias BULL/BEAR: debit vertical + broken-wing butterfly toward the expected-move strike;
    bias NEUTRAL: iron condor outside 1.25x EM. Ranked by reward/risk; unmeasured, never a signal."""
    if spot <= 0 or em_dollars <= 0:
        return []
    bias = bias.upper()
    cs, ps = sorted(quotes.get("C") or {}), sorted(quotes.get("P") or {})
    raw: List[Tuple[str, List[dict]]] = []

    def pick(side_strikes: List[float], target: float) -> Optional[float]:
        return _snap(side_strikes, target)

    if bias == "BEAR" and ps:
        near, body = pick(ps, spot), pick(ps, spot - em_dollars)
        if near and body and near > body:
            raw.append(("BEAR_PUT_SPREAD", vertical("P", near, body)))
            far = pick(ps, body - 2 * (near - body))
            if far and far < body and (body - far) > (near - body):
                raw.append(("PUT_BROKEN_WING_BUTTERFLY", broken_wing_butterfly("P", near, body, far)))
    elif bias == "BULL" and cs:
        near, body = pick(cs, spot), pick(cs, spot + em_dollars)
        if near and body and near < body:
            raw.append(("BULL_CALL_SPREAD", vertical("C", near, body)))
            far = pick(cs, body + 2 * (body - near))
            if far and far > body and (far - body) > (body - near):
                raw.append(("CALL_BROKEN_WING_BUTTERFLY", broken_wing_butterfly("C", near, body, far)))
    elif bias == "NEUTRAL" and cs and ps:
        ps_k, cs_k = pick(ps, spot - 1.25 * em_dollars), pick(cs, spot + 1.25 * em_dollars)
        w = em_dollars / 2
        pl, cl = pick(ps, (ps_k or 0) - w), pick(cs, (cs_k or 0) + w)
        if ps_k and cs_k and pl and cl and pl < ps_k < spot < cs_k < cl:
            raw.append(("IRON_CONDOR", iron_condor(pl, ps_k, cs_k, cl)))

    out = []
    for name, legs in raw:
        filled, defects = _fill(legs, quotes)
        if filled is None:
            continue
        ok, defects = validate_legs(filled, spot)
        if not ok:
            continue
        a = analyze(filled)
        out.append({"structure": name, "legs": filled, **a, "descriptive_only": True})
    out.sort(key=lambda c: (c["reward_risk"] is None, -(c["reward_risk"] or 0)))
    return out[:max_candidates]


def quotes_from_schwab(raw: Dict[str, Any], expiry_prefix: str) -> Tuple[float, Dict[str, Dict[float, dict]]]:
    """Normalize a Schwab chain payload to (spot, {'C'|'P': {strike: {bid, ask}}}) for the expiry
    whose key starts with `expiry_prefix` (YYYY-MM-DD)."""
    spot = float(raw.get("underlyingPrice") or 0.0)
    out: Dict[str, Dict[float, dict]] = {"C": {}, "P": {}}
    for side, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for exp, strikes in (raw.get(key) or {}).items():
            if not str(exp).startswith(expiry_prefix):
                continue
            for k, cons in strikes.items():
                if cons:
                    # On monthly OPEX Friday Schwab returns [AM SPX, PM SPXW]; prefer PM-settled contracts.
                    c = next(
                        (x for x in cons if str(x.get("settlementType") or "").upper() == "P"
                         or str(x.get("symbol") or "").upper().startswith(("SPXW", "NDXP"))),
                        cons[0],
                    )
                    out[side][float(k)] = {"bid": float(c.get("bid") or 0.0), "ask": float(c.get("ask") or 0.0)}
    return spot, out
