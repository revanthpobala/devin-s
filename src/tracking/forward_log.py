"""
forward_log.py — Forward logging registry for unmeasured trading lanes and mover triggers.

Enforces repo rule: No new threshold or lane ships as 'measured' without an empirical
corpus replay. Unmeasured lanes ship labeled UNMEASURED and get forward-logged with a frozen
ship date and require n >= 200 observed live instances before any edge claim.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import config

logger = logging.getLogger(__name__)

SHIP_DATE = "2026-10-08"
# The runaway lane shipped later than the Catch Movers set; its ship date is frozen
# at its own ship, not backdated onto the first set's.
RUNAWAY_SHIP_DATE = "2026-10-12"
MIN_FORWARD_OBSERVATIONS = 200

# Registered unmeasured rules
UNMEASURED_RULES = {
    "MOMENTUM_BREAKOUT": {
        "ship_date": SHIP_DATE,
        "description": "Stage 2 momentum breakout above entry zone with momentum_rr >= 2.0 using tight_stop",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "COIL": {
        "ship_date": SHIP_DATE,
        "description": "Stage 1/2 base compression with low IV rank + squeeze + tight range (VST-type coil)",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "MOVER_TRIGGER": {
        "ship_date": SHIP_DATE,
        "description": "Live move >= 5.0% from dossier spot (placeholder) or zone-top break",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "LAYERED_ENTRY": {
        "ship_date": "2026-10-28",
        "description": "Deep-research plan scaled in: 1/3 at market when R:R at market >= 1.5 and no earnings in the block window, rest as limits at the zone; sized so risk if all fill = budget. In-sample n=67 (+0.41R mean, +0.15R median) is too small to claim an edge.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "EARNINGS_DRIFT": {
        "ship_date": "2026-11-01",
        "description": "Earnings-drift scan: 8-K 2.02 reaction day gapped >=5% on 2x volume and held through day 3; buy next open, 2 ATR stop, 21-bar exit. PEAD in-sample n=1,144 +0.61% vs universe (gate PASS); survivorship and no-hold variant caveats apply.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "RUNAWAY_AT_MARKET": {
        "ship_date": RUNAWAY_SHIP_DATE,
        "description": "At-market re-score after a level cross: price running above the plan, gates cleared, R:R at market >= floor. Not the in-zone PB lane, so it cannot claim that lane's edge until the honest replay measures it.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_INTRADAY_STRUCT": {
        "ship_date": SHIP_DATE,
        "description": "Big 4 ETF intraday structure trigger (SPY/QQQ/IWM/SMH): ORH/ORL break or VWAP reclaim/reject on RVOL >= 1.2, defined stop, T1 inside the session expected move, R:R >= 1.5, execution_timing_gates windows enforced. No multi-year 5m corpus replay exists in this repo, so it ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "INDEX_SWING_UNMEASURED": {
        "ship_date": SHIP_DATE,
        "description": "Big 4 ETF daily-bar swing setup (RSI2 pullback / 20EMA trend / bear-rally short) that did not pass the 4-era 2006-2026 replay gate in data/research/index_rule_labels.json -> forward-logged UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "CATALYST_1W": {
        "ship_date": "2026-11-20",
        "description": "Day-0 symmetric catalyst swing: overnight/8-K gap >= 4% on 1.8x volume holding the top/bottom 40% of the reaction range; 5-bar expected-move target, 1.25 ATR stop, 14-21 DTE defined-risk spread. Day-1 entry beat the 3-day hold in pead_study (+0.90% vs +0.61%), but the live lane is UNMEASURED until 200 forward observations.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
    "CATALYST_0DTE": {
        "ship_date": "2026-11-20",
        "description": "9:45 AM confluence 0DTE: Deep-Research 1W stance or macro surprise side must agree with the 15m Opening-Range break, VWAP alignment and RVOL >= 1.2x. No multi-year 5m corpus replay exists, so the lane ships UNMEASURED.",
        "status": "UNMEASURED",
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    },
}


def get_forward_log_path() -> Path:
    log_dir = config.tracking_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "forward_log_ledger.json"


def record_forward_observation(rule_name: str, ticker: str, data: Dict[str, Any]) -> None:
    """Record a live observation of an unmeasured lane or mover trigger."""
    rule_name = rule_name.upper()
    path = get_forward_log_path()
    ledger: Dict[str, List[Dict[str, Any]]] = {}

    if path.exists():
        try:
            ledger = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            ledger = {}

    if rule_name not in ledger:
        ledger[rule_name] = []

    rule_meta = UNMEASURED_RULES.get(rule_name, {})
    observation = {
        "ticker": ticker.upper(),
        "timestamp": datetime.now().isoformat(),
        "rule": rule_name,
        # Frozen at the rule's own ship date: a rule registered later keeps its own
        # date so the observation window is honest about when the lane went live.
        "ship_date": rule_meta.get("ship_date", SHIP_DATE),
        "data": data,
    }
    ledger[rule_name].append(observation)

    try:
        path.write_text(json.dumps(ledger, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug(f"Failed to persist forward observation for {ticker}: {e}")


def get_rule_forward_stats(rule_name: str) -> Dict[str, Any]:
    """Get observation count and qualification status for a rule."""
    rule_name = rule_name.upper()
    path = get_forward_log_path()
    count = 0

    if path.exists():
        try:
            ledger = json.loads(path.read_text(encoding="utf-8"))
            count = len(ledger.get(rule_name, []))
        except Exception:
            count = 0

    return {
        "rule": rule_name,
        "ship_date": UNMEASURED_RULES.get(rule_name, {}).get("ship_date", SHIP_DATE),
        "observations": count,
        "required": MIN_FORWARD_OBSERVATIONS,
        "is_measured": False,
        "tag": "UNMEASURED",
        "status": "UNMEASURED",
        "edge_claim_allowed": count >= MIN_FORWARD_OBSERVATIONS,
    }


def get_forward_summary() -> Dict[str, Any]:
    """Get forward log summary for all unmeasured rules."""
    return {
        "rules": {name: get_rule_forward_stats(name) for name in UNMEASURED_RULES},
        "ship_date": SHIP_DATE,
        "min_observations": MIN_FORWARD_OBSERVATIONS,
    }
