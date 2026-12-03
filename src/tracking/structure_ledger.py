"""Track -> settle -> score -> gate loop for generated option structures (src.logic.option_legs).

Every suggested structure is recorded once per (symbol, day, expiry, structure, bias) at its natural-fill
entry price. After expiry it is settled on the underlying's closing price (held to expiry, no management,
no commissions), scored in R (P&L / max loss), and aggregated per structure and bias. A structure whose
scorecard is MEASURED_NEGATIVE (n >= MEASURED_N, mean R <= 0) is dropped from future suggestions, so the
generator learns from its own forward record instead of from opinion. Descriptive until proven.
"""
from __future__ import annotations

import json
import logging
import math
import os
import statistics
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

MEASURED_N = 200  # same graduation bar as the forward-log lanes
_LOCK = threading.Lock()
_SEEN: set = set()
_SEEN_DAY: Optional[str] = None
_SUGGEST_CACHE: Dict[tuple, tuple] = {}
SUGGEST_TTL = 300
SUGGEST_FAIL_TTL = 60  # also cache empty/failed lookups so a 15s poll loop cannot hammer a rate-limited chain API


_ET = ZoneInfo("America/New_York")
# Index/sector ETFs have no earnings; skip the lookup for them.
_NO_EARNINGS = frozenset({"SPY", "QQQ", "IWM", "SMH", "DIA", "SPX", "NDX", "RUT"})


def _today_et() -> str:
    """Trading date in ET, matching the audit DB (the local calendar day flips hours before the ET one)."""
    return datetime.now(_ET).date().isoformat()


def _next_earnings(sym: str) -> Optional[str]:
    if sym.upper() in _NO_EARNINGS:
        return None
    try:
        from src.clients.earnings_client import resolve_next_earnings_date

        d = resolve_next_earnings_date(sym)[0]
        return str(d)[:10] if d else None
    except Exception as e:
        logger.debug(f"[{sym}] earnings lookup unavailable: {e}")
        return None


def _paths() -> tuple:
    d = Path(config.BASE_DIR) / "data"
    return d / "structure_ledger.jsonl", d / "structure_outcomes.jsonl", d / "structure_scorecard.json"


def _read(path: Path) -> List[dict]:
    if not path.exists():
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def record(sym: str, bias: str, spot: float, em_dollars: float, expiry: str,
           candidates: List[dict], ctx: Optional[dict] = None) -> int:
    """Append unseen candidates to the ledger; returns rows written."""
    global _SEEN_DAY
    if os.getenv("STRUCTURE_NO_LEDGER"):
        return 0
    ledger, _, _ = _paths()
    today = _today_et()
    n = 0
    with _LOCK:
        if _SEEN_DAY != today:
            _SEEN.clear()
            _SEEN.update((r["sym"], r["date"], r["expiry"], r["structure"], r["bias"]) for r in _read(ledger) if r.get("date") == today)
            _SEEN_DAY = today
        for c in candidates:
            key = (sym, today, expiry, c["structure"], bias)
            if key in _SEEN:
                continue
            _SEEN.add(key)
            row = {"id": uuid.uuid4().hex[:12], "recorded_utc": datetime.now(timezone.utc).isoformat(), "date": today,
                   "sym": sym, "bias": bias, "spot": spot, "em_dollars": em_dollars, "expiry": expiry,
                   "structure": c["structure"], "legs": c["legs"], "net_debit": c["net_debit"],
                   "max_profit": c["max_profit"], "max_loss": c["max_loss"], "ctx": ctx or {}}
            try:
                ledger.parent.mkdir(parents=True, exist_ok=True)
                with open(ledger, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                n += 1
            except Exception as e:
                logger.debug(f"structure ledger write failed: {e}")
    return n


def settle(closes: Optional[Dict[tuple, float]] = None) -> int:
    """Score every expired, unsettled row on the expiry-date close. `closes` {(sym, date): close} may be
    injected (tests); otherwise daily bars come from bars_store. Returns outcomes written."""
    from src.logic.option_legs import expiry_pnl

    ledger, outcomes, _ = _paths()
    done = {r["id"] for r in _read(outcomes)}
    today = _today_et()
    due = [r for r in _read(ledger) if r["id"] not in done and r["expiry"] < today]
    if not due:
        return 0
    if closes is None:
        from src.tracking.bars_store import fetch_daily
        span = (date.fromisoformat(today) - date.fromisoformat(min(r["expiry"] for r in due))).days + 10
        bars = fetch_daily({r["sym"] for r in due}, days=max(span, 30))
        closes = {(s, b["date"]): float(b["close"]) for s, bs in bars.items() for b in bs}
    n = 0
    with open(outcomes, "a", encoding="utf-8") as fh:
        for r in due:
            close = closes.get((r["sym"], r["expiry"]))
            if close is None or not r.get("max_loss"):
                continue
            pnl = expiry_pnl(r["legs"], close)
            fh.write(json.dumps({"id": r["id"], "sym": r["sym"], "structure": r["structure"], "bias": r["bias"],
                                 "expiry": r["expiry"], "close": close, "pnl_per_share": round(pnl, 4),
                                 "r": round(pnl / r["max_loss"], 3), "ctx": r.get("ctx") or {}}) + "\n")
            n += 1
    return n


def _agg(rs: List[float]) -> Dict[str, Any]:
    n = len(rs)
    mean = statistics.fmean(rs) if rs else None
    status = "UNMEASURED" if n < MEASURED_N else ("MEASURED" if mean > 0 else "MEASURED_NEGATIVE")
    return {"n": n, "win_rate": round(sum(r > 0 for r in rs) / n, 3) if n else None,
            "mean_r": round(mean, 3) if mean is not None else None,
            "median_r": round(statistics.median(rs), 3) if rs else None, "status": status}


def scorecard(write: bool = True) -> Dict[str, Any]:
    _, outcomes, card_path = _paths()
    rows = _read(outcomes)
    card: Dict[str, Any] = {"as_of": datetime.now(timezone.utc).isoformat(), "held_to_expiry": True,
                            "by_structure": {}, "by_structure_bias": {}, "by_gex_confidence": {}}
    for field, key in (("by_structure", lambda r: r["structure"]),
                       ("by_structure_bias", lambda r: f"{r['structure']}|{r['bias']}"),
                       ("by_gex_confidence", lambda r: f"{r['structure']}|{(r.get('ctx') or {}).get('gex_confidence', 'NA')}")):
        groups: Dict[str, List[float]] = {}
        for r in rows:
            groups.setdefault(key(r), []).append(r["r"])
        card[field] = {k: _agg(v) for k, v in sorted(groups.items())}
    if write:
        card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    return card


def measurement(structure: str, bias: str) -> Dict[str, Any]:
    _, _, card_path = _paths()
    try:
        card = json.loads(card_path.read_text(encoding="utf-8"))
    except Exception:
        card = {}
    return (card.get("by_structure_bias") or {}).get(f"{structure}|{bias}") or _agg([])


def is_blocked(structure: str, bias: str) -> bool:
    return measurement(structure, bias)["status"] == "MEASURED_NEGATIVE"


def suggest_and_record(sym: str, bias: str, spot: float, em_dollars: float, ctx: Optional[dict] = None,
                       min_dte: int = 5) -> List[Dict[str, Any]]:
    """`em_dollars` is the 1-day session expected move. Live chain -> validated candidates -> drop proven-negative structures -> record -> return with
    their forward measurement badge. Fail-soft: any data problem returns []."""
    if os.getenv("PYTEST_CURRENT_TEST") or spot <= 0 or em_dollars <= 0:
        return []
    key = (sym, bias, _today_et())
    hit = _SUGGEST_CACHE.get(key)
    if hit and time.time() - hit[0] < (SUGGEST_TTL if hit[1] else SUGGEST_FAIL_TTL):
        return hit[1]
    cands: List[Dict[str, Any]] = []
    try:
        from src.clients.schwab_client import fetch_schwab_option_chain_raw
        from src.logic.option_legs import generate_candidates, quotes_from_schwab

        raw = fetch_schwab_option_chain_raw(sym, strike_count=80, days_out=45)
        exps = sorted((k.split(":")[0], int(k.split(":")[1])) for k in (raw.get("putExpDateMap") or {}))
        # An expiry that spans an earnings print is an IV-crush trade this generator does not model: only expiries
        # strictly BEFORE the next print qualify (a BMO print on the expiry date still lands before its close).
        nxt = _next_earnings(sym)
        expiry, dte = next(((e, d) for e, d in exps if d >= min_dte and (not nxt or e < nxt)), (None, 0))
        if not expiry:
            _SUGGEST_CACHE[key] = (time.time(), [])
            return []
        qspot, quotes = quotes_from_schwab(raw, expiry)
        # ponytail: sqrt-time scaling of the 1-day session EM to the chosen expiry; replace with the chain's own IV if it matters.
        cands = [c for c in generate_candidates(quotes, qspot or spot, bias, em_dollars * math.sqrt(dte))
                 if not is_blocked(c["structure"], bias)]
        record(sym, bias, qspot or spot, em_dollars, expiry, cands, ctx)
        for c in cands:
            c["expiry"] = expiry
            c["measurement"] = measurement(c["structure"], bias)
    except Exception as e:
        logger.debug(f"[{sym}] structure suggestion unavailable: {e}")
        cands = []
    _SUGGEST_CACHE[key] = (time.time(), cands)
    return cands
