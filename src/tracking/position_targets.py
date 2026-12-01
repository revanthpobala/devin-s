"""Per-ticker target position sizes and broker-held share counts.

Targets live in data/position_targets.json, e.g. {"GOOGL": 200}. A held name with a target gets
its layered entry sized to the gap (src.logic.layered_entry.cap_layers_to_position); at or above
target it gets "no adds". Held shares come from the synced Schwab positions (EQUITY rows, all
accounts). Unreadable sources return None, so sizing falls back to the normal fresh-trade plan.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from src import config

logger = logging.getLogger(__name__)


def _path():
    return config.BASE_DIR / "data" / "position_targets.json"


def get_targets() -> Dict[str, float]:
    p = _path()
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {str(k).upper(): float(v) for k, v in raw.items() if float(v) > 0}
    except Exception as e:
        logger.warning(f"position_targets.json unreadable: {e}")
        return {}


def get_target(ticker: str) -> Optional[float]:
    return get_targets().get(str(ticker or "").upper())


def held_shares(ticker: str) -> Optional[float]:
    """Total equity shares held at the broker across accounts; None when unknown."""
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions

        rows = get_portfolio_positions(asset_type="EQUITY") or []
    except Exception as e:
        logger.debug(f"held_shares({ticker}) unavailable: {e}")
        return None
    t = str(ticker or "").upper()
    qty = sum(float(r.get("quantity") or 0) for r in rows
              if str(r.get("symbol") or r.get("underlying_symbol") or "").upper() == t)
    return qty if qty > 0 else 0.0


def _opt_exp_strike(o: Dict[str, Any]) -> tuple[str, float, bool]:
    sym = str(o.get("symbol") or "").strip()
    opt_t = str(o.get("option_type") or "").upper()
    exp = str(o.get("option_expiration") or o.get("expiration") or o.get("expiration_date") or "")[:10]
    strike = float(o.get("option_strike") or o.get("strike") or o.get("strike_price") or 0.0)
    if (not opt_t or not exp or strike <= 0) and sym:
        try:
            from src.tracking.schwab_portfolio_manager import parse_option_details

            det = parse_option_details(sym, str(o.get("description") or ""), opt_t or None)
            opt_t = opt_t or str(det.get("option_type") or "").upper()
            exp = exp or str(det.get("expiration") or "")[:10]
            if strike <= 0 and det.get("strike"):
                strike = float(det["strike"])
        except Exception:
            pass
    is_call = opt_t == "CALL" or ("C" in opt_t) or (not opt_t and len(sym) > 6 and "C" in sym[6:])
    return exp, strike, is_call


def pair_call_legs(
    options: list[Dict[str, Any]],
    today_iso: Optional[str] = None,
    spot: float = 0.0,
) -> tuple[int, list[Dict[str, Any]]]:
    """Pair same-account short calls against covering long calls (long_exp >= short_exp, long_strike <= short_strike).
    Returns (uncovered_short_call_count, remaining_unencumbered_leaps_calls_180d_plus)."""
    from datetime import date as _dt_date

    t_d = _dt_date.fromisoformat(today_iso[:10]) if today_iso else _dt_date.today()
    shorts: list[tuple[str, float]] = []
    longs: list[Dict[str, Any]] = []
    for o in options or []:
        oq = float(o.get("quantity") or 0.0)
        if abs(oq) < 1e-6:
            continue
        exp, strike, is_call = _opt_exp_strike(o)
        if not is_call:
            continue
        n = int(round(abs(oq)))
        if oq < 0:
            shorts.extend([(exp, strike)] * n)
        else:
            avg_px = float(o.get("average_price") or o.get("avg_price") or 0.0)
            acct = str(o.get("account") or o.get("account_number_masked") or "")
            sym = str(o.get("symbol") or "").strip()
            for _ in range(n):
                longs.append({"exp": exp, "strike": strike, "average_price": avg_px,
                              "breakeven": round(strike + avg_px, 2) if strike > 0 else 0.0,
                              "account": acct, "symbol": sym})
    avail_longs = sorted(longs, key=lambda x: (x["exp"] or "9999-99-99", -x["strike"]))
    uncovered = 0
    for s_exp, s_k in sorted(shorts, key=lambda x: (x[0] or "", -x[1])):
        matched = next(
            (
                idx for idx, lg in enumerate(avail_longs)
                if (not s_exp or not lg["exp"] or lg["exp"] >= s_exp)
                and (s_k <= 0 or lg["strike"] <= 0 or lg["strike"] <= s_k + 1e-6)
            ),
            None,
        )
        if matched is not None:
            avail_longs.pop(matched)
        else:
            uncovered += 1
    pmcc_legs: list[Dict[str, Any]] = []
    for lg in avail_longs:
        if not lg["exp"]:
            continue
        try:
            dte = (_dt_date.fromisoformat(lg["exp"][:10]) - t_d).days
        except ValueError:
            continue
        if dte >= 180 and (spot <= 0 or lg["strike"] <= spot * 1.08):
            pmcc_legs.append({**lg, "dte": dte})
    return uncovered, pmcc_legs


def net_uncovered_short_calls(options: list[Dict[str, Any]]) -> int:
    """Short calls NOT covered by a same-account long call with long_exp >= short_exp and long_strike <= short_strike."""
    return pair_call_legs(options)[0]


def deliverable_cc_lots_for_position(ticker: str, position: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Per-account deliverable covered-call capacity (shares across separate accounts never combine) + PMCC LEAPS capacity."""
    pos = position or {}
    if not pos and ticker:
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map

            pos = get_held_equity_map().get(str(ticker).upper()) or {}
        except Exception:
            pos = {}
    spot_hint = float(pos.get("current_price") or pos.get("last_price") or 0.0)
    if spot_hint <= 0 and float(pos.get("quantity") or 0) > 0 and float(pos.get("market_value") or 0) > 0:
        spot_hint = float(pos["market_value"]) / float(pos["quantity"])
    if "deliverable_cc_lots" in pos:
        deliv = int(pos.get("deliverable_cc_lots") or 0)
        open_sc = int(pos.get("open_short_calls") or 0)
        avail = int(pos["available_cc_lots"]) if "available_cc_lots" in pos else max(0, deliv - open_sc)
        avg_c = float(pos.get("cc_lot_avg_price") or pos.get("avg_price") or pos.get("average_price") or 0.0)
        accts = [a for a in (pos.get("accounts") or []) if int(a.get("cc_lots") or int(float(a.get("quantity") or a.get("shares") or 0) // 100)) > 0]
        pmcc_legs_in = [
            lg for lg in list(pos.get("pmcc_legs") or [])
            if spot_hint <= 0 or float(lg.get("strike") or 0) <= spot_hint * 1.08
        ]
        if not pmcc_legs_in and pos.get("options"):
            _, pmcc_legs_in = pair_call_legs(list(pos.get("options") or []), spot=spot_hint)
        pmcc_n = len(pmcc_legs_in) if (pos.get("pmcc_legs") or pos.get("options")) else int(pos.get("pmcc_lots") or 0)
        return {"deliverable_lots": deliv, "available_lots": avail, "open_short_calls": open_sc,
                "avg_cost": avg_c, "cc_accounts": accts, "pmcc_lots": pmcc_n, "pmcc_legs": pmcc_legs_in}
    accts = pos.get("accounts") or []
    opts_by_acct: Dict[str, list[Dict[str, Any]]] = {}
    unassigned_opts: list[Dict[str, Any]] = []
    for o in (pos.get("options") or []):
        oa = str(o.get("account") or o.get("account_number_masked") or "")
        if oa:
            opts_by_acct.setdefault(oa, []).append(o)
        else:
            unassigned_opts.append(o)
    paired_by_acct = {oa: pair_call_legs(ol, spot=spot_hint) for oa, ol in opts_by_acct.items()}
    sc_by_acct = {oa: v[0] for oa, v in paired_by_acct.items()}
    net_unassigned_sc, unassigned_pmcc = pair_call_legs(unassigned_opts, spot=spot_hint)
    pmcc_legs = [lg for v in paired_by_acct.values() for lg in v[1]] + unassigned_pmcc
    open_sc = sum(sc_by_acct.values()) + net_unassigned_sc
    if accts:
        deliv = 0
        avail = 0
        cost_num = 0.0
        sh_den = 0.0
        cc_accts = []
        for a in accts:
            aq = float(a.get("quantity") if a.get("quantity") is not None else (a.get("shares") or 0.0))
            lots = int(aq // 100) if aq >= 100 else 0
            acct_id = str(a.get("account") or "")
            if lots > 0:
                a_avg = float(a.get("average_price") if a.get("average_price") is not None else (a.get("avg_cost") or 0.0))
                deliv += lots
                avail += max(0, lots - sc_by_acct.get(acct_id, 0))
                cost_num += aq * a_avg
                sh_den += aq
                cc_accts.append({"account": acct_id, "quantity": aq, "average_price": a_avg, "cc_lots": lots})
        avail = max(0, avail - net_unassigned_sc)
        avg_c = round(cost_num / sh_den, 2) if sh_den > 0 else float(pos.get("average_price") or pos.get("avg_price") or 0.0)
        return {"deliverable_lots": deliv, "available_lots": avail, "open_short_calls": open_sc,
                "avg_cost": avg_c, "cc_accounts": cc_accts, "pmcc_lots": len(pmcc_legs), "pmcc_legs": pmcc_legs}
    qty = float(pos.get("quantity") or 0.0)
    deliv = int(qty // 100) if qty >= 100 else 0
    avg_c = float(pos.get("average_price") or pos.get("avg_price") or 0.0)
    return {"deliverable_lots": deliv, "available_lots": max(0, deliv - open_sc), "open_short_calls": open_sc,
            "avg_cost": avg_c, "cc_accounts": [], "pmcc_lots": len(pmcc_legs), "pmcc_legs": pmcc_legs}

