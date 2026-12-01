"""
src/plugins/schwab_plugin.py

Schwab Quantitative Analytics Plugin.
Enriches the research dossier with user's active brokerage holdings (cost basis,
shares, unrealized P/L, asset type) and 90-day institutional unusual options sweeps
(Volume > 1.5x Open Interest, call/put premium ratios).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List
import pandas as pd

from src.plugins.base_plugin import BaseAnalyticsPlugin

logger = logging.getLogger(__name__)


class SchwabPlugin(BaseAnalyticsPlugin):
    """Fetches real-time Schwab brokerage holdings and institutional options flow."""

    @property
    def name(self) -> str:
        return "schwab_analytics"

    @property
    def description(self) -> str:
        return (
            "Provides user's active Schwab brokerage holdings (shares, cost basis, unrealized P/L) "
            "and institutional unusual options sweep flow (volume > 1.5x OI, call/put premium splits)."
        )

    def run(self, ticker: str, df: pd.DataFrame, dw: Dict[str, Any]) -> Dict[str, Any]:
        safe_ticker = (ticker or "").strip().upper()
        if not safe_ticker or safe_ticker in ("SPX", "VIX", "NDX", "RUT", "DJI"):
            return {}

        results: Dict[str, Any] = {}

        # 1. Active Portfolio Position check
        try:
            from src.clients.schwab_client import get_active_position_for_ticker

            pos = get_active_position_for_ticker(safe_ticker)
            if pos and pos.get("has_position"):
                results.update({
                    "schwab_has_position": True,
                    "schwab_position_source": pos.get("source", "SCHWAB"),
                    "schwab_position_type": pos.get("asset_type", "EQUITY"),
                    "schwab_quantity": pos.get("quantity", 0),
                    "schwab_cost_basis": pos.get("average_price", 0.0),
                    "schwab_current_price": pos.get("last_price") or pos.get("current_price", 0.0),
                    "schwab_market_value": pos.get("market_value", 0.0),
                    "schwab_day_pnl": pos.get("day_pnl", 0.0),
                    "schwab_day_pnl_pct": pos.get("day_pnl_pct", 0.0),
                    "schwab_account": pos.get("account", "N/A"),
                    "schwab_side": pos.get("side", "LONG"),
                })
            else:
                results["schwab_has_position"] = False
        except Exception as e:
            logger.debug(f"SchwabPlugin position check failed for {safe_ticker}: {e}")
            results["schwab_has_position"] = False

        # 2. Institutional Unusual Options Flow check
        try:
            from src.clients.schwab_client import get_unusual_options_flow_data

            flow = get_unusual_options_flow_data(safe_ticker)
            if flow and flow.get("status") == "ok":
                anomalies: List[Dict[str, Any]] = flow.get("anomalies", [])
                top_summaries = [
                    f"{a['type']} ${a['strike']} exp {a['expiry']} (vol {a['volume']} vs OI {a['open_interest']}, prem ${a.get('notional_premium', 0):,})"
                    for a in anomalies[:3]
                ]

                results.update({
                    "schwab_flow_sentiment": flow.get("sentiment", "NEUTRAL"),
                    "schwab_flow_sentiment_label": flow.get("sentiment_label", ""),
                    "schwab_call_sweeps_count": flow.get("call_sweeps_count", 0),
                    "schwab_put_sweeps_count": flow.get("put_sweeps_count", 0),
                    "schwab_total_call_premium": flow.get("total_call_premium", 0),
                    "schwab_total_put_premium": flow.get("total_put_premium", 0),
                    "schwab_put_call_volume_ratio": flow.get("put_call_volume_ratio", 0.0),
                    "schwab_put_call_premium_ratio": flow.get("put_call_premium_ratio", 0.0),
                    "schwab_total_sweeps_count": flow.get("total_anomalies_count", 0),
                    "schwab_top_sweeps": top_summaries,
                })
            else:
                results["schwab_flow_sentiment"] = "NO_DATA"
        except Exception as e:
            logger.debug(f"SchwabPlugin options flow check failed for {safe_ticker}: {e}")
            results["schwab_flow_sentiment"] = "UNAVAILABLE"

        return results


def format_active_position_block(ticker: str, pos: dict | None = None) -> str:
    """Format active broker position into a prominent prompt block for Deep Research & Senior PM."""
    try:
        if pos is None:
            from src.clients.schwab_client import get_active_position_for_ticker

            pos = get_active_position_for_ticker(ticker)
        if not pos or not pos.get("has_position"):
            return "- USER ACTIVE BROKER POSITION: NONE (No current holdings in Schwab or tracked portfolio; evaluate as fresh prospective trade)."

        def _fnum(v, d=0.0):
            try:
                return float(v or d)
            except (TypeError, ValueError):
                return d

        source = pos.get("source", "SCHWAB")
        qty = _fnum(pos.get("quantity"))
        side = pos.get("side", "LONG")
        avg_px = _fnum(pos.get("average_price"))
        curr_px = _fnum(pos.get("last_price") or pos.get("current_price"))
        mv = _fnum(pos.get("market_value"))
        pnl = _fnum(pos.get("day_pnl"))
        pnl_pct = _fnum(pos.get("day_pnl_pct"))
        acct = pos.get("account", "N/A")
        asset_type = pos.get("asset_type", "EQUITY")

        accts = pos.get("accounts") or []
        split = "; ".join(f"{a['account']}: {_fnum(a.get('quantity')):g} @ ${_fnum(a.get('average_price')):,.2f}" for a in accts)
        opts = "; ".join(f"{_fnum(o.get('quantity')):+g} {str(o.get('symbol') or '').strip()} (${_fnum(o.get('market_value')):,.0f})" for o in pos.get("options") or [])
        from src.tracking.position_targets import deliverable_cc_lots_for_position

        lot_info = deliverable_cc_lots_for_position(ticker, pos)
        cc_lots = int(lot_info["available_lots"])
        deliv_lots = int(lot_info["deliverable_lots"])
        cc_accts = ", ".join(f"{a['account']} ({int(_fnum(a.get('quantity')) // 100)}x)" for a in accts if _fnum(a.get("quantity")) >= 100)
        cc = (
            f"{cc_lots} covered-call contract(s) possible ({cc_accts + '; ' if cc_accts else ''}against {qty:g} total shares; unwritten capacity — NOT an existing position)"
            if asset_type in ("EQUITY", "COLLECTIVE_INVESTMENT") and cc_lots >= 1
            else (
                f"0 unwritten covered-call contracts remaining ({deliv_lots}x deliverable lot(s) already covered by open short call(s))"
                if asset_type in ("EQUITY", "COLLECTIVE_INVESTMENT") and deliv_lots >= 1
                else "under 100 shares in any single account: no covered calls"
            )
        )
        return (
            f"--- USER ACTIVE BROKER POSITION ({source}) ---\n"
            f"• Status: ACTIVE HOLDING ({side} {qty:g} units / {asset_type}), all accounts combined\n"
            + (f"• By account: {split}\n" if len(accts) > 1 else "")
            + f"• Open option legs held: {opts if opts else 'NONE (0 option contracts currently held — never claim an existing covered call or option leg)'}\n"
            + f"• Covered-call capacity (unwritten): {cc}\n"
            f"• Cost Basis: ${avg_px:,.2f} | Current Price: ${curr_px:,.2f} | Market Value: ${mv:,.2f}\n"
            f"• Day P/L: ${pnl:+,.2f} ({pnl_pct:+.2f}%)\n"
            f"• Account: {acct}\n"
            f"• MANDATORY DUAL-LANE DIRECTIVE: Evaluate BOTH lanes explicitly and separately:\n"
            f"  - LANE 1 (Based on Held Position — {qty:g} sh @ ${avg_px:,.2f}): Active Holding Playbook covering profit scale-out at Target 1 / Target 2, stop defense / breakeven ratchet, and covered-call yield sizing"
            + (" (plus role/interaction of the open option legs listed above).\n" if opts else " (0 option legs are currently open).\n")
            + f"  - LANE 2 (Standalone / Ignores Existing Position): Objective fresh-capital trade evaluation (entry zone, tactical stop, targets, R:R) as if 0 shares were held."
        )
    except Exception as e:
        logger.debug(f"format_active_position_block failed for {ticker}: {e}")
        return "- USER ACTIVE BROKER POSITION: UNKNOWN (Error checking holdings; evaluate as prospective trade)."
