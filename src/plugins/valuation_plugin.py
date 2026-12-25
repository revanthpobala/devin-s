"""
src/plugins/valuation_plugin.py

Deterministic core-earnings valuation & reverse-DCF plugin.
Reuses SEC XBRL facts from ``src.clients.sec_edgar_client`` (disk-cached daily)
so unrealized equity marks (e.g. Anthropic/SpaceX gains) do not distort P/E,
while interest/minority-interest drag (e.g. DIS/UBER) is not overstated.
"""

from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from src.plugins.base_plugin import BaseAnalyticsPlugin

CORE_TAX_RATE = 0.18
DCF_DISCOUNT = 0.10
DCF_TERMINAL_MULT = 18.0
SCENARIOS = (
    ("bear", 0.05, 16.0),
    ("base", 0.15, 22.0),
    ("bull", 0.25, 27.0),
)


def _sum_ttm(quarters: List[Dict[str, Any]], field: str) -> Tuple[Optional[float], int]:
    vals = [float(q[field]) for q in quarters if q.get(field) is not None]
    if not vals:
        return None, 0
    return sum(vals) * (4.0 / len(vals)), len(vals)


def _fcf_ttm(quarters: List[Dict[str, Any]]) -> Tuple[Optional[float], int]:
    pairs = [
        float(q["ocf"]) - abs(float(q["capex"]))
        for q in quarters
        if q.get("ocf") is not None and q.get("capex") is not None
    ]
    if not pairs:
        return None, 0
    return sum(pairs) * (4.0 / len(pairs)), len(pairs)


def _implied_5y_cagr(spot: float, eps: float) -> Tuple[Optional[float], str]:
    """Solve for the 5-year annual EPS CAGR implied by ``spot`` (10% discount, 18x terminal)."""
    if spot <= 0 or eps <= 0:
        return None, "N/A"

    def _pv(g: float) -> float:
        cur = eps
        total = 0.0
        for yr in range(1, 6):
            cur *= 1.0 + g
            total += cur / ((1.0 + DCF_DISCOUNT) ** yr)
        total += (cur * DCF_TERMINAL_MULT) / ((1.0 + DCF_DISCOUNT) ** 5)
        return total

    lo, hi = -0.20, 0.60
    if _pv(lo) > spot:
        return None, "<-20%"
    if _pv(hi) < spot:
        return None, ">60%"
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if _pv(mid) < spot:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi) * 100.0, 1), "SOLVED"


def _spot_from_inputs(ticker: str, df: pd.DataFrame, dw: Dict[str, Any]) -> Optional[float]:
    for k in ("close", "Close", "last_price"):
        try:
            v = float(dw.get(k)) if dw.get(k) is not None else 0.0
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    if df is not None and not df.empty:
        c_col = next((c for c in df.columns if c.lower() == "close"), None)
        if c_col:
            s = pd.to_numeric(df[c_col], errors="coerce").dropna()
            if not s.empty and float(s.iloc[-1]) > 0:
                return float(s.iloc[-1])
    try:
        from src.clients.schwab_client import get_last_price
        px = get_last_price(ticker)
        if px and px > 0:
            return float(px)
    except Exception:
        pass
    return None


class ValuationPlugin(BaseAnalyticsPlugin):
    @property
    def name(self) -> str:
        return "valuation"

    @property
    def description(self) -> str:
        return (
            "Core-earnings valuation from SEC XBRL (strips unrealized investment marks, guards "
            "interest/minority drag): Core & GAAP EPS/P/E, run-rate EPS, EV/EBIT, FCF yield, "
            "reverse-DCF implied 5Y growth, Bear/Base/Bull fair value, and 20%-discount buy price."
        )

    def run(self, ticker: str, df: pd.DataFrame, dw: Dict[str, Any]) -> Dict[str, Any]:
        sym = (ticker or "").upper().strip()
        if not sym or sym in ("UNKNOWN", "NONE"):
            return {}

        spot = _spot_from_inputs(sym, df, dw or {})
        if not spot or spot <= 0:
            return {}

        from src.clients.sec_edgar_client import _fetch_facts_json, _xbrl_quarters, get_cik_for_ticker

        cik = get_cik_for_ticker(sym)
        if not cik:
            return {}
        raw = _fetch_facts_json(cik)
        facts = (raw or {}).get("facts") or {}
        if not facts.get("us-gaap"):
            return {}
        quarters, shares = _xbrl_quarters(facts)
        if not quarters or not shares or shares <= 0:
            return {}

        op_inc_ttm, op_q = _sum_ttm(quarters, "operating_income")
        if op_inc_ttm is None:
            return {}
        ni_ttm, ni_q = _sum_ttm(quarters, "net_income")
        rev_ttm, _ = _sum_ttm(quarters, "revenue")
        fcf_ttm, fcf_q = _fcf_ttm(quarters)

        sh = float(shares)
        mkt_cap = spot * sh
        core_eps = (op_inc_ttm * (1.0 - CORE_TAX_RATE)) / sh
        gaap_eps = (ni_ttm / sh) if ni_ttm is not None else None
        core_pe = round(spot / core_eps, 2) if core_eps > 0 else None
        gaap_pe = round(spot / gaap_eps, 2) if (gaap_eps is not None and gaap_eps > 0) else None
        op_margin_pct = round(op_inc_ttm / rev_ttm * 100.0, 1) if (rev_ttm and rev_ttm > 0) else None
        fcf_yield_pct = round(fcf_ttm / mkt_cap * 100.0, 2) if (fcf_ttm is not None and mkt_cap > 0) else None

        latest = quarters[0]
        latest_oi = float(latest["operating_income"]) if latest.get("operating_income") is not None else None
        run_rate_oi = (latest_oi * 4.0) if latest_oi is not None else None
        run_rate_core_eps = ((run_rate_oi * (1.0 - CORE_TAX_RATE)) / sh) if run_rate_oi is not None else None
        run_rate_pe = round(spot / run_rate_core_eps, 2) if (run_rate_core_eps and run_rate_core_eps > 0) else None

        cash = float(latest["cash"]) if latest.get("cash") is not None else None
        debt = float(latest["long_term_debt"]) if latest.get("long_term_debt") is not None else None
        net_debt = (debt - cash) if (debt is not None and cash is not None) else None
        ev = (mkt_cap + net_debt) if net_debt is not None else mkt_cap
        ev_to_ebit = round(ev / op_inc_ttm, 2) if op_inc_ttm > 0 else None
        ev_to_ebit_rr = round(ev / run_rate_oi, 2) if (run_rate_oi and run_rate_oi > 0) else None

        # Choose conservative anchor EPS: strip mark-to-market inflation (GAAP > core),
        # and respect real interest/minority-interest drag (0 < GAAP < 0.80 * core).
        eps_divergence = None
        if gaap_eps is not None and core_eps > 0:
            if gaap_eps > core_eps * 1.25:
                eps_divergence = "GAAP_ABOVE_CORE_NON_OP_GAINS"
            elif 0 < gaap_eps < core_eps * 0.80:
                eps_divergence = "GAAP_BELOW_CORE_INTEREST_OR_MINORITY_DRAG"
            elif gaap_eps <= 0:
                eps_divergence = "GAAP_NEGATIVE_VS_POSITIVE_CORE"

        if gaap_eps is not None and 0 < gaap_eps < core_eps * 0.80:
            anchor_eps, anchor_basis = gaap_eps, "gaap_eps_conservative"
        else:
            anchor_eps, anchor_basis = core_eps, "core_eps"

        out: Dict[str, Any] = {
            "spot": round(spot, 2),
            "shares_billions": round(sh / 1e9, 3),
            "market_cap_billions": round(mkt_cap / 1e9, 1),
            "ev_billions": round(ev / 1e9, 1),
            "quarters_used": op_q,
            "fcf_quarters_matched": fcf_q,
            "annualized_warning": (op_q < 4 or (fcf_q and fcf_q < 4)),
            "period_end": latest.get("end_date"),
            "assumed_tax_rate_pct": round(CORE_TAX_RATE * 100.0, 1),
            "core_op_income_ttm_b": round(op_inc_ttm / 1e9, 2),
            "core_eps": round(core_eps, 2),
            "core_pe": core_pe,
            "gaap_eps_ttm": round(gaap_eps, 2) if gaap_eps is not None else None,
            "gaap_pe_ttm": gaap_pe,
            "run_rate_core_eps": round(run_rate_core_eps, 2) if run_rate_core_eps is not None else None,
            "run_rate_pe": run_rate_pe,
            "ev_to_ebit_ttm": ev_to_ebit,
            "ev_to_ebit_run_rate": ev_to_ebit_rr,
            "eps_divergence_flag": eps_divergence,
            "valuation_eps_basis": anchor_basis,
            "op_margin_pct": op_margin_pct,
            "fcf_ttm_b": round(fcf_ttm / 1e9, 2) if fcf_ttm is not None else None,
            "fcf_yield_pct": fcf_yield_pct,
            "net_debt_b": round(net_debt / 1e9, 2) if net_debt is not None else None,
        }

        if anchor_eps > 0:
            implied_g, implied_note = _implied_5y_cagr(spot, anchor_eps)
            fvs = {lbl: round(anchor_eps * (1.0 + g) * mult, 2) for lbl, g, mult in SCENARIOS}
            buy_px = round(fvs["base"] * 0.80, 2)
            upside_base = round((fvs["base"] / spot - 1.0) * 100.0, 1)
            vs_buy = "BELOW_BUY_PRICE" if spot <= buy_px else ("BELOW_BASE" if spot <= fvs["base"] else "ABOVE_BASE")
            out.update({
                "implied_5y_eps_cagr_pct": implied_g,
                "implied_5y_eps_cagr_note": implied_note,
                "fair_value_bear": fvs["bear"],
                "fair_value_base": fvs["base"],
                "fair_value_bull": fvs["bull"],
                "buy_price_20pct_disc": buy_px,
                "bear_floor": fvs["bear"],
                "upside_to_base_pct": upside_base,
                "price_vs_buy": vs_buy,
                "assumptions": "12-18M Anchor EPS x Multiple (Bear +5%/16x, Base +15%/22x, Bull +25%/27x); Reverse DCF 10% disc / 18x term",
            })
        else:
            out["price_vs_buy"] = "UNPROFITABLE_CORE_OP_INCOME"

        return out
