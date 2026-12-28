"""
Live position monitoring — the "what are we in, and is it still valid" loop.

Design:
- data/positions.json is the SINGLE SOURCE OF TRUTH for open trades.
- A TradingView ENTRY alert opens a position (upsert into state) and spins up a
  PositionMonitor thread for that ticker.
- A TradingView EXIT alert is routed through `review_tv_exit` (TV Exit Veto Gate):
  checks live broker quotes (Schwab / Tastytrade / Alpaca) to distinguish intra-bar
  wicks from confirmed structural breakdowns, preventing premature liquidations.
- Each monitor thread polls live quotes every N minutes and:
    1. autonomously trails stop to Break-Even when Target 1 is reached (PROFIT_LOCKED),
    2. autonomously closes on confirmed stop breach on live quote,
    3. calls the local LLM for dynamic tactical trade playbook and guidance,
    4. writes last_price + last_eval back into state (Sheets is a mirror).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from src import config
from src.clients.price_client import get_current_price
from src.tracking.position_state import close_position, list_open, open_position, update_position

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(ZoneInfo("America/New_York")).isoformat(timespec="seconds")


# Fill at open (Oct 2026 audit). The entry used to be the TradingView alert level. By the time Gmail
# polling + triage opened the position the tape had often moved: SPY/MSFT/GOOGL were opened and closed
# by the catastrophic breaker in the same second, booking -1.16R..-2.37R against a level that was no
# longer tradeable. The entry is now the live execution quote at open; the alert level is kept as
# alert_price. INTRADAY_FILL_FROM_QUOTE=0 restores the alert-level entry.
def _fill_from_quote_enabled() -> bool:
    return os.getenv("INTRADAY_FILL_FROM_QUOTE", "1").strip().lower() not in ("0", "false", "no", "off")


def _alert_latency_s(alert_ts, now_et: datetime) -> float | None:
    """Seconds from the alert timestamp to now_et; None when missing, unparseable or implausible."""
    s = str(alert_ts or "").strip()
    if not s:
        return None
    try:
        ts = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ZoneInfo("America/New_York"))
    if now_et.tzinfo is None:
        now_et = now_et.replace(tzinfo=ZoneInfo("America/New_York"))
    lat = (now_et - ts).total_seconds()
    return round(lat, 1) if 0 <= lat < 86400 else None


def _resolve_fill(symbol: str, side: str, alert_entry: float | None, stop: float | None) -> dict:
    """Entry fill for a new intraday position.

    Returns {"fill", "source", "through_stop"}. source is "quote" when the live execution quote is
    used, "alert" when it is unavailable (or the feature is off) and the alert level stands in.
    through_stop is True when the quote is already at or beyond the plan stop: no entry with the
    plan's risk existed, so the caller must not open the position.
    """
    out = {"fill": alert_entry, "source": "alert", "through_stop": False}
    if not _fill_from_quote_enabled():
        return out
    try:
        quote = get_current_price(symbol, context="execution")
        quote = float(quote) if quote is not None else None
    except Exception as e:
        logger.debug(f"[fill:{symbol}] execution quote failed: {e}")
        quote = None
    if not quote or quote <= 0:
        return out
    out.update(fill=round(quote, 4), source="quote")
    if stop is not None:
        out["through_stop"] = (quote <= stop) if side == "LONG" else (quote >= stop)
    return out


# Tier 2 catastrophic circuit breaker (skills/exit_management_and_veto.md):
# breach on EITHER >= 1.25x 5m ATR drawdown OR >= 2.5% drawdown from entry
# (30% premium loss for option trades). The dollar distance of the initial
# stop IS 1.25x ATR by construction (see open_position / _tick derivation),
# so the ATR leg is evaluated against that stored distance — not a flat %.
ATR_STOP_MULTIPLIER = 1.25
FLAT_CATASTROPHIC_PCT = 0.025
OPTION_PREMIUM_CATASTROPHIC_PCT = 0.30

# Position sizing: fixed-fractional risk — risk RISK_PCT of notional per trade,
# scaled by conviction grade multiplier (A+ > A > B).
RISK_PCT = 0.01  # 1% of notional per trade
GRADE_MULTIPLIER = {"A+": 1.5, "A": 1.2, "B": 0.8, "C": 0.5}
DEFAULT_QTY = 100.0

# ============================================================================
# THRESHOLD AUDIT TRAIL (Fix #6) — all magic numbers in this file and
# src/tracking/alert_evaluator.py. Each threshold below MUST be validated by
# replaying it against historical data before trusting autonomous operation.
# Replay scripts: scripts/replay_llm.py, scripts/replay_verify.py, scripts/veto_audit.py
#
# | Threshold | Value | Location | Backtest Status |
# |-----------|-------|----------|-----------------|
# | 1.25x ATR stop | ATR_STOP_MULTIPLIER | _catastrophic_stop_distance | UNMEASURED (n=26 live trade_events < 200 floor; 2026-11-30 audit) |
# | 2.5% drawdown | FLAT_CATASTROPHIC_PCT | _catastrophic_breached | CONFIRMED tail-only breaker (n=755 stops: med 0.22%, p90 0.51%, >2.5% = 1/755; 2026-11-30) |
# | 30% premium loss | OPTION_PREMIUM_CATASTROPHIC_PCT | _catastrophic_breached | UNMEASURED (n=26 live trade_events < 200 floor; 2026-11-30 audit) |
# | BE lock: 0.5x ATR x qty | be_trigger | _tick (was $100 flat) | UNMEASURED (n=26 live trade_events < 200 floor; 2026-11-30 audit) |
# | BE buffer: max($0.05, 0.1x ATR) | be_buffer | _tick (was $0.05 flat) | UNMEASURED (n=26 live trade_events < 200 floor; 2026-11-30 audit) |
# | Runner lock: 2.0x ATR x qty | runner_trigger | _tick (was $200 flat) | UNMEASURED (n=26 live trade_events < 200 floor; 2026-11-30 audit) |
# | Midday chop window | 35 min in 11:15-12:45 MT | _tick | CONFIRMED bleed window (n=402 lunch -0.193R / 37.1%W vs n=869 non-lunch -0.044R / 41.7%W; 2026-11-30) |
# | DAY_PAUSE 3-loss | in alert_evaluator.py | evaluate_risk_vetoes | UNMEASURED risk cap (n=24 taken pairs, n=1 post-3-loss; raw stream n=920 -0.072R; kept as loss cap) |
# | Lunch-gate score 88 | in alert_evaluator.py | evaluate_risk_vetoes | CONFIRMED (+0.253R sep: score>=88 n=120 -0.016R / 42.5%W vs <88 n=282 -0.269R / 34.8%W; 2026-11-30) |
# | RVOL 1.8x bypass | in alert_evaluator.py | evaluate_risk_vetoes | UNMEASURED (n=0 in TV intraday alert payloads; 2026-11-30 audit) |
#
# To validate: run each replay script, record pass/fail rate, update this table.
# ============================================================================

# Position sizing: fixed-fractional risk — risk RISK_PCT of notional per trade,
# scaled by conviction grade multiplier (A+ > A > B).
RISK_PCT = 0.01  # 1% of notional per trade
GRADE_MULTIPLIER = {"A+": 1.5, "A": 1.2, "B": 0.8, "C": 0.5}
DEFAULT_QTY = 100.0


def _compute_position_size(
    entry_price: float, atr: float, score: int = 85, grade: str = "A",
) -> float:
    """Fixed-fractional position size: risk dollars / (ATR-based stop distance).

    Risk = RISK_PCT * (entry_price * DEFAULT_QTY) * grade_multiplier.
    Size = risk_dollars / max(atr * ATR_STOP_MULTIPLIER, entry_price * 0.005).
    Falls back to DEFAULT_QTY if inputs are degenerate."""
    try:
        grade_mult = GRADE_MULTIPLIER.get(grade.upper(), 1.0)
        notional = entry_price * DEFAULT_QTY
        risk_dollars = RISK_PCT * notional * grade_mult
        stop_distance = max(atr * ATR_STOP_MULTIPLIER, entry_price * 0.005)
        if stop_distance <= 0:
            return DEFAULT_QTY
        qty = risk_dollars / stop_distance
        return max(round(qty, 2), 1.0)
    except Exception:
        return DEFAULT_QTY


def _catastrophic_stop_distance(rec: dict) -> float | None:
    """Dollar distance of the initial stop from entry — i.e. 1.25x 5m ATR, the
    trade's designed risk budget (see open_position / _tick stop derivation).

    Uses `initial_stop` when present (immutable entry-time value), else `stop`,
    but ONLY while that stop still sits on the original side of entry — once it
    trails through to break-even it no longer represents the risk budget. Falls
    back to a live ATR fetch as last resort."""
    side = str(rec.get("side", "LONG")).upper()
    try:
        entry = float(rec.get("entry_price") or 0)
    except (ValueError, TypeError):
        entry = 0.0
    if entry <= 0:
        return None
    for key in ("initial_stop", "stop"):
        raw = rec.get(key)
        try:
            lvl = float(raw) if raw is not None else None
        except (ValueError, TypeError):
            lvl = None
        if lvl is None or abs(entry - lvl) == 0:
            continue
        on_entry_side = (side == "LONG" and lvl < entry) or (side == "SHORT" and lvl > entry)
        if not on_entry_side:
            break
        return abs(entry - lvl)
    try:
        from src.clients.schwab_client import calculate_intraday_atr
        atr = calculate_intraday_atr(str(rec.get("ticker", "")))
        return ATR_STOP_MULTIPLIER * float(atr) if atr and atr > 0 else None
    except Exception:
        return None


def _catastrophic_breached(rec: dict, price) -> tuple[bool, str]:
    """Tier 2 circuit breaker: OR of the ATR leg and the flat-percent/premium leg.

    - ATR leg: adverse move >= initial-stop distance (1.25x 5m ATR).
    - Percent leg: >= 2.5% adverse move from entry, or >= 30% premium loss for
      instrument_type == OPTION (entry is the premium). The percent leg only
      guards setups whose designed risk budget is WIDER than it — a trade with a
      tighter stop exits at its own stop first, so the flat breaker never
      pre-empts the real stop.
    Returns (breached, reason)."""
    side = str(rec.get("side", "LONG")).upper()
    try:
        entry = float(rec.get("entry_price") or 0) or None
    except (ValueError, TypeError):
        entry = None
    if not entry or entry <= 0 or price is None or not isinstance(price, (int, float)):
        return False, ""

    adverse = (entry - price) if side == "LONG" else (price - entry)

    atr_distance = _catastrophic_stop_distance(rec)

    breached = False
    parts = []
    if atr_distance is not None and adverse >= atr_distance:
        breached = True
        parts.append(f"adverse move ${adverse:.2f} >= 1.25x ATR stop distance ${atr_distance:.2f}")
    pct_threshold = (
        OPTION_PREMIUM_CATASTROPHIC_PCT
        if str(rec.get("instrument_type", "")).upper() == "OPTION"
        else FLAT_CATASTROPHIC_PCT
    )
    drawdown = adverse / entry
    # The flat-percent/premium leg only fires when the stop is NARROWER than
    # the flat percentage threshold — i.e. the trade's real stop would already
    # have been hit before the flat leg could fire. For wide-stop setups the
    # trade continues to its real stop; the ATR leg catches genuine breakouts.
    if drawdown >= pct_threshold and (atr_distance is None or atr_distance < pct_threshold * entry):
        breached = True
        label = "premium loss" if pct_threshold == OPTION_PREMIUM_CATASTROPHIC_PCT else "drawdown from entry"
        parts.append(f"{drawdown*100:.1f}% {label} >= {pct_threshold*100:.0f}%")

    if breached:
        return True, f"Catastrophic breaker: {'; '.join(parts)} (entry ${entry:.2f}, price ${price:.2f})."
    return False, ""


def review_tv_exit(symbol: str, alert: dict) -> dict:
    """Review an incoming TradingView EXIT alert against live broker telemetry and market context.

    Evaluates whether the exit is:
    1. A target hit / profit taking event -> CONFIRM_EXIT.
    2. A catastrophic stop-loss breach (>=1.25x ATR drawdown or >=2.5% / 30% premium
       loss — Tier 2 circuit breaker) -> CONFIRM_EXIT (non-negotiable safety guard).
    3. An intra-bar wick or noise tap where live price is still holding above stop (for LONG)
       or below stop (for SHORT) -> VETO_HOLD.
    4. A confirmed breakdown/breach where live price is confirmed at or beyond stop -> CONFIRM_EXIT.
    """
    symbol = symbol.strip().upper()
    open_positions = list_open()
    rec = open_positions.get(symbol)
    if not rec:
        return {"action": "CONFIRM_EXIT", "reason": f"No open position tracked for {symbol}."}

    side = str(rec.get("side", "LONG")).upper()
    entry = rec.get("entry_price")
    stop = rec.get("stop")
    target = rec.get("target")

    try:
        entry = float(entry) if entry is not None else None
    except (ValueError, TypeError):
        entry = None
    try:
        stop = float(stop) if stop is not None else None
    except (ValueError, TypeError):
        stop = None
    try:
        target = float(target) if target is not None else None
    except (ValueError, TypeError):
        target = None

    # Fetch live broker/market quote
    price = None
    try:
        price = get_current_price(symbol, context="execution")
    except Exception as e:
        logger.debug(f"[review_tv_exit:{symbol}] price fetch failed: {e}")

    # Fallback to alert/market price if live client returned None
    if price is None or not isinstance(price, (int, float)):
        raw_p = alert.get("alert_price") or alert.get("market_price") or alert.get("exit_px")
        try:
            price = float(raw_p) if raw_p is not None else None
        except (ValueError, TypeError):
            price = None

    if price is None or not isinstance(price, (int, float)):
        return {"action": "CONFIRM_EXIT", "reason": "Unable to verify live broker price. Honoring TV exit."}

    action_text = str(alert.get("action") or alert.get("event") or alert.get("act_now") or "").upper()
    exit_why_raw = alert.get("exit_why") or alert.get("act_now") or alert.get("reason") or alert.get("why") or ""
    if not exit_why_raw and isinstance(alert.get("raw_payload"), str):
        try:
            p_obj = json.loads(alert["raw_payload"])
            exit_why_raw = p_obj.get("exit_why") or p_obj.get("act_now") or ""
        except Exception:
            pass
    exit_why = str(exit_why_raw).lower()

    # 1. Structural / Strategy Exits (bias flipped, chop stall, EOD flat, time stop, runner target)
    # Note: "profit lock" is verified against our actual fill price so entry slippage never locks a loss.
    if "profit lock" in exit_why:
        in_profit = entry is None or (side == "LONG" and price > entry) or (side == "SHORT" and price < entry)
        if in_profit:
            return {
                "action": "CONFIRM_EXIT",
                "reason": f"Confirmed profit lock at ${price:.2f} (above fill ${entry or price:.2f}).",
                "current_price": price,
                "stop": stop,
                "target": target,
            }
        return {
            "action": "VETO_HOLD",
            "reason": f"Vetoed underwater profit-lock (${price:.2f} vs fill ${entry:.2f}); holding to stop ${stop or 0:.2f}.",
            "current_price": price,
            "stop": stop,
            "target": target,
        }

    structural_triggers = (
        "bias flipped",
        "chop stall",
        "eod flat",
        "flat (0dte)",
        "time stop",
        "runner target",
        "catastrophe",
        "flatten",
    )
    if any(st in exit_why for st in structural_triggers):
        return {
            "action": "CONFIRM_EXIT",
            "reason": f"Confirmed strategic exit ({exit_why_raw or 'structural exit'}).",
            "current_price": price,
            "stop": stop,
            "target": target,
        }

    # 2. Target hit / profit taking
    is_tp = any(tok in action_text for tok in ("TAKE PROFIT", "TARGET", "TP", "PROFIT")) or "target" in exit_why
    if is_tp or (target is not None and ((side == "LONG" and price >= target) or (side == "SHORT" and price <= target))):
        return {
            "action": "CONFIRM_EXIT",
            "reason": f"Target reached at ${price:.2f} (target=${target or price:.2f}). Locking profit.",
            "current_price": price,
            "stop": stop,
            "target": target,
        }

    # 3. Catastrophic risk safeguard (Tier 2: >=1.25x ATR drawdown OR >=2.5% / 30% premium loss)
    breached, breach_reason = _catastrophic_breached(rec, price)
    if breached:
        return {
            "action": "CONFIRM_EXIT",
            "reason": f"Catastrophic stop safeguard breached — {breach_reason}",
            "current_price": price,
            "stop": stop,
        }

    # 4. Stop evaluation: Intra-bar wick vs confirmed breakdown
    # Only genuine stop events ("stopped", "runner stop", or unclassified stop exits) undergo intra-bar wick veto.
    if stop is not None:
        if side == "LONG":
            if entry is not None and price >= entry:
                return {
                    "action": "CONFIRM_EXIT",
                    "reason": f"Confirmed market/strategy exit. Live price ${price:.2f} >= entry ${entry:.2f}.",
                    "current_price": price,
                    "stop": stop,
                    "target": target,
                }
            if price > stop:
                try:
                    from src.plugins.order_flow_plugin import read_tape
                    tape_verdict = str(read_tape(symbol).get("verdict", "")).lower()
                    if "aggressive selling" in tape_verdict or ("volume accelerating" in tape_verdict and "selling" in tape_verdict):
                        return {
                            "action": "CONFIRM_EXIT",
                            "reason": f"Tape override: aggressive selling with accelerating volume despite price holding above stop. Real distribution, not a wick tap.",
                            "current_price": price,
                            "stop": stop,
                        }
                except Exception as e:
                    logger.debug(f"[review_tv_exit:{symbol}] tape read failed, holding veto: {e}")
                return {
                    "action": "VETO_HOLD",
                    "reason": f"Intra-bar wick noise. Live price ${price:.2f} is holding above stop ${stop:.2f}. Setup structure intact.",
                    "current_price": price,
                    "stop": stop,
                }
            else:
                return {
                    "action": "CONFIRM_EXIT",
                    "reason": f"Confirmed stop breach. Live price ${price:.2f} is at or below stop ${stop:.2f}.",
                    "current_price": price,
                    "stop": stop,
                }
        elif side == "SHORT":
            if entry is not None and price <= entry:
                return {
                    "action": "CONFIRM_EXIT",
                    "reason": f"Confirmed market/strategy exit. Live price ${price:.2f} <= entry ${entry:.2f}.",
                    "current_price": price,
                    "stop": stop,
                    "target": target,
                }
            if price < stop:
                try:
                    from src.plugins.order_flow_plugin import read_tape
                    tape_verdict = str(read_tape(symbol).get("verdict", "")).lower()
                    if "aggressive buying" in tape_verdict or ("volume accelerating" in tape_verdict and "buying" in tape_verdict):
                        return {
                            "action": "CONFIRM_EXIT",
                            "reason": f"Tape override: aggressive buying with accelerating volume despite price holding below stop. Real accumulation, not a wick tap.",
                            "current_price": price,
                            "stop": stop,
                        }
                except Exception as e:
                    logger.debug(f"[review_tv_exit:{symbol}] tape read failed, holding veto: {e}")
                return {
                    "action": "VETO_HOLD",
                    "reason": f"Intra-bar wick noise. Live price ${price:.2f} is holding below stop ${stop:.2f}. Setup structure intact.",
                    "current_price": price,
                    "stop": stop,
                }
            else:
                return {
                    "action": "CONFIRM_EXIT",
                    "reason": f"Confirmed stop breach. Live price ${price:.2f} is at or above stop ${stop:.2f}.",
                    "current_price": price,
                    "stop": stop,
                }

    return {
        "action": "CONFIRM_EXIT",
        "reason": f"Exit confirmed at ${price:.2f}.",
        "current_price": price,
    }


def intraday_regime_blocks_entry(raw_side: str, alert: dict) -> Optional[str]:
    """Block LONG 0DTE entries when SPY <= 20 EMA and intraday tape/VWAP is bearish.

    Allows SHORT / 0DTE Put entries on bearish trend days (20/20 prior 0DTE signals were
    LONG-only into a -9.55% SPY / -17.75% QQQ selloff and lost -9.68R, PF 0.17).
    """
    side_u = str(raw_side or "").upper().strip()
    if side_u not in ("LONG", "BUY", "CALL", "CALLS"):
        return None
    try:
        from src.ui.services.opportunity_service import _spy_above_ema20
        spy_bull = _spy_above_ema20()
    except Exception:
        spy_bull = None
    if spy_bull is not False:
        return None
    ctx = " ".join(str(alert.get(k) or "") for k in ("context", "bias", "verdict", "why_now")).lower()
    # Dealer GEX is descriptive-only and never a gate (AGENTS.md); the block keys off
    # measured tape (SPY vs 20 EMA + VWAP/bearish context), not gamma regime labels.
    if any(m in ctx for m in ("below vwap", "vwap: below", "bear")) or not ctx.strip():
        return "SPY <= 20 EMA & bearish intraday tape — LONG 0DTE blocked (favor 0DTE puts)"
    return None


def _is_exit_event(alert: dict) -> bool:
    """Heuristic: does this alert describe closing/exiting the position?

    TV alerts carry an `event`/`action` like 'EXIT', 'CLOSE', 'TAKE PROFIT',
    'STOP HIT', or a 'CLOSING' flag. We match ONLY the authoritative action/event
    fields (never the free-text body, which could mention "close"/"target" in
    unrelated prose), and require word boundaries so a ticker/strategy name like
    "CLOSED-END" or "TARGET" can't be misread as an exit."""
    action = str(alert.get("action") or alert.get("event") or "").upper().strip()
    if not action:
        return False
    # Exact-token match on the action verb (the field is a single signal word).
    exit_tokens = {
        "EXIT",
        "CLOSE",
        "CLOSING",
        "CLOSED",
        "TAKE PROFIT",
        "STOP HIT",
        "STOPPED",
        "EXIT LONG",
        "EXIT SHORT",
        "FLATTEN",
    }
    tokens = set(re.findall(r"[A-Z][A-Z0-9 ]*", action))
    return bool(tokens & exit_tokens)


class PositionMonitor(threading.Thread):
    """One thread per open ticker. Polls quotes, hard-checks stop/target, and
    asks the local 9B for a playbook (commentary only)."""

    def __init__(self, ticker: str, poll_interval: int = 60, stop_event: threading.Event | None = None):
        super().__init__(name=f"Monitor-{ticker}", daemon=True)
        self.ticker = ticker.upper()
        self.poll_interval = poll_interval
        self._stop = stop_event or threading.Event()
        self._consecutive_price_failures = 0

    def run(self):
        logger.info(f"[monitor:{self.ticker}] started (interval={self.poll_interval}s).")
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:
                logger.warning(f"[monitor:{self.ticker}] tick error: {e}")
            self._stop.wait(self.poll_interval)
        logger.info(f"[monitor:{self.ticker}] stopped.")

    def _tick(self):
        rec = list_open().get(self.ticker)
        if rec is None:
            self._stop.set()
            return

        side = str(rec.get("side", "")).upper()
        stop = rec.get("stop")
        target = rec.get("target")
        entry = rec.get("entry_price")

        try:
            price = get_current_price(self.ticker, context="execution")
        except Exception as e:
            logger.warning(f"[monitor:{self.ticker}] price fetch failed: {e}")
            price = None

        if price is None or not isinstance(price, (int, float)):
            self._consecutive_price_failures += 1
            price = rec.get("last_price")
            if self._consecutive_price_failures >= 3:
                logger.warning(
                    f"[monitor:{self.ticker}] ⚠️ {self._consecutive_price_failures} consecutive price fetch failures — "
                    f"falling back to last_price=${price:.2f} for tier decisions."
                )
        else:
            self._consecutive_price_failures = 0

        breached_stop = False
        hit_target = False
        trailed_stop = False

        if price is not None and isinstance(price, (int, float)):
            # If stop or target were not set, dynamically calculate via Schwab intraday ATR
            if (stop is None or target is None) and entry:
                try:
                    from src.clients.schwab_client import calculate_intraday_atr
                    atr = calculate_intraday_atr(self.ticker)
                except Exception:
                    atr = None
                if not atr or atr <= 0:
                    atr = round(entry * 0.01, 2)
                if stop is None:
                    stop = round(entry - 1.25 * atr, 2) if side == "LONG" else round(entry + 1.25 * atr, 2)
                if target is None:
                    target = round(entry + 1.5 * atr, 2) if side == "LONG" else round(entry - 1.5 * atr, 2)
                update_position(self.ticker, stop=stop, target=target)

            # 0. EOD Force-Flat Rule (0DTE 3:45 PM ET mandatory liquidation)
            from src.tracking.alert_db import get_eastern_now
            now_et = get_eastern_now()
            strat = str(rec.get("strategy") or "").lower()
            opened_at_str = str(rec.get("opened_at") or "")
            opened_before_eod = True
            from src.utils.market_calendar import is_trading_day as _is_td, session_close_hm as _sc_hm

            _is_td_today = _is_td(now_et.date())
            _ch, _cm = _sc_hm(now_et.date())
            _flat_min = _ch * 60 + _cm - 15
            if opened_at_str:
                try:
                    op_dt = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
                    if op_dt.tzinfo is None:
                        op_dt = op_dt.replace(tzinfo=ZoneInfo("America/New_York"))
                    else:
                        op_dt = op_dt.astimezone(ZoneInfo("America/New_York"))
                    if (op_dt.hour * 60 + op_dt.minute) >= _flat_min:
                        opened_before_eod = False
                except Exception:
                    pass

            if strat == "intraday" and opened_before_eod and _is_td_today:
                if (now_et.hour * 60 + now_et.minute) >= _flat_min:
                    logger.info(
                        f"[monitor:{self.ticker}] ⏰ EOD FORCE-FLAT TRIGGERED ({(_flat_min // 60 - 1) % 12 + 1}:{_flat_min % 60:02d} PM ET Rule) — closing position at ${price or entry:.2f}."
                    )
                    close_position(
                        self.ticker,
                        exit_price=price or entry,
                        exit_reason="EOD Force-Flat (0DTE 3:45 PM ET Rule)",
                    )
                    self._stop.set()
                    return

            # 0b. Midday Chop Kill (Tier 4: scratch positions open ≥35 min in 11:15–12:45 MT without Target 1)
            if strat == "intraday" and _is_td_today:
                now_mt = now_et.astimezone(ZoneInfo("America/Denver"))
                if (now_mt.hour == 11 and now_mt.minute >= 15) or (now_mt.hour == 12 and now_mt.minute <= 45):
                    opened_at = rec.get("opened_at")
                    if opened_at:
                        try:
                            op_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                            if op_dt.tzinfo is None:
                                op_dt = op_dt.replace(tzinfo=ZoneInfo("America/New_York"))
                            else:
                                op_dt = op_dt.astimezone(ZoneInfo("America/New_York"))
                            minutes_open = (now_et - op_dt).total_seconds() / 60.0
                            target_hit = target is not None and (
                                (side == "LONG" and price >= float(target)) or
                                (side == "SHORT" and price <= float(target))
                            )
                            if minutes_open >= 35 and not target_hit:
                                logger.info(
                                    f"[monitor:{self.ticker}] ⏰ MIDDAY CHOP KILL (Tier 4) — position open {minutes_open:.0f}m "
                                    f"in 11:15–12:45 MT window without Target 1, closing at ${price or entry:.2f}."
                                )
                                close_position(
                                    self.ticker,
                                    exit_price=price or entry,
                                    exit_reason="Midday Chop Kill (Tier 4: 11:15–12:45 MT, ≥35m without Target 1)",
                                )
                                self._stop.set()
                                return
                        except Exception:
                            pass

            # 1. Catastrophic circuit breaker (Tier 2: >=1.25x ATR drawdown OR >=2.5% / 30% premium loss)
            breached, breach_reason = _catastrophic_breached(rec, price)
            if breached:
                logger.warning(
                    f"[monitor:{self.ticker}] 🛑 CATASTROPHIC RISK SAFEGUARD TRIGGERED ({breach_reason}) — closing position immediately."
                )
                close_position(self.ticker, exit_price=price, exit_reason=f"Catastrophic breaker breached — {breach_reason}")
                self._stop.set()
                return

            # 2. Dynamic Profit Protection & Golden Lock
            scaled_at_t1 = rec.get("scaled_at_t1", False)
            be_locked = rec.get("be_locked", False)
            peak_price = float(rec.get("peak_price") or entry or price)
            eval_reason = ""

            # Compute ATR for threshold scaling (Fix #3/#4/#5: replace flat dollars with ATR-scaled values)
            try:
                from src.clients.schwab_client import calculate_intraday_atr as _atr_fn
                atr = _atr_fn(self.ticker)
            except Exception:
                atr = None
            if not atr or atr <= 0:
                atr = float(rec.get("atr", 0.0) or 0.0)
            if not atr or atr <= 0:
                atr = round(entry * 0.01, 2) if entry and entry > 0 else 1.0
            qty = float(rec.get("remaining_quantity", 100) or 100)
            be_buffer = max(0.05, 0.1 * atr)
            # Initial 1R risk per share: raising the BE trigger from +0.5 ATR to +1.0R (with a 50%
            # partial scale first) prevents premature profit-locks that choked +2R intraday winners
            # down to +0.04R-+0.38R while losers still took -1.2R (0.17 PF across 17 0DTE signals).
            init_stop = rec.get("initial_stop") if rec.get("initial_stop") is not None else stop
            plan_risk_ps = float(rec.get("plan_risk") or 0)
            initial_risk_ps = (
                plan_risk_ps
                if plan_risk_ps > 0
                else (
                    abs(float(entry) - float(init_stop))
                    if (entry and init_stop and abs(float(entry) - float(init_stop)) > 0.01)
                    else float(atr)
                )
            )
            runner_trigger = 2.0 * atr * qty

            # 2a. Track High-Water Mark (Peak Price)
            if side == "LONG":
                if price > peak_price:
                    peak_price = price
                    update_position(self.ticker, peak_price=peak_price)
            elif side == "SHORT":
                if price < peak_price:
                    peak_price = price
                    update_position(self.ticker, peak_price=peak_price)

            # 2b. +1.0R Scale & Breakeven Protection: bank 50% at +1.0R before moving runner stop to BE.
            if entry and entry > 0:
                unrealized_gain = (price - entry) if side == "LONG" else (entry - price)
                unrealized_pnl = unrealized_gain * rec.get("remaining_quantity", 100) * rec.get("multiplier", 1)
                reached_1r = initial_risk_ps > 0 and unrealized_gain >= initial_risk_ps

                if not be_locked and reached_1r:
                    if not scaled_at_t1:
                        try:
                            from src.tracking.position_state import scale_position
                            scale_position(
                                self.ticker,
                                scale_pct=0.5,
                                fill_price=price,
                                atr=atr,
                                reason=f"+1.0R partial scale at ${price:.2f} before BE lock",
                            )
                            scaled_at_t1 = True
                        except Exception as e_sc:
                            logger.debug(f"[monitor:{self.ticker}] +1.0R partial scale skipped: {e_sc}")
                    be_stop = round(float(entry) + be_buffer, 2) if side == "LONG" else round(float(entry) - be_buffer, 2)
                    should_move = (side == "LONG" and (stop is None or float(stop) < be_stop)) or \
                                  (side == "SHORT" and (stop is None or float(stop) > be_stop))
                    if should_move:
                        stop = be_stop
                        trailed_stop = True
                        be_locked = True
                        eval_reason = f"🛡️ +1.0R reached (+${unrealized_pnl:.2f}). Scaled 50% & ratcheted stop to BE+ (${stop})."
                        logger.info(
                            f"[monitor:{self.ticker}] 🛡️ +1.0R REACHED (+${unrealized_pnl:.2f}) — "
                            f"SCALED 50% & RATCHETED STOP TO BREAK-EVEN+ (${stop})."
                        )

            # 2c. Target 1 Reached: Golden Lock (50% scale + trail runner to BE+ max($0.05, 0.1×ATR))
            if side == "LONG":
                if target is not None and price >= float(target):
                    hit_target = True
                    if not scaled_at_t1:
                        from src.tracking.position_state import scale_position
                        scale_position(self.ticker, scale_pct=0.5, fill_price=price, atr=atr, reason=f"Target 1 hit at ${price:.2f} — Golden Lock 50% scale")
                        stop = round(float(entry) + be_buffer, 2) if entry else stop
                        trailed_stop = True
                        eval_reason = f"🎯 Target hit at {price}. Scaled 50%, stop trailed to BE+ (${stop})."
                    elif entry is not None and stop is not None and float(stop) < float(entry):
                        stop = round(float(entry) + be_buffer, 2)
                        trailed_stop = True
                        eval_reason = f"🎯 Target hit at {price}. Stop trailed to BE+ (${stop})."

                # 2d. Post-T1 Runner Protection (Trail at least 65% of peak gains once peak >= 2.0x ATR)
                if scaled_at_t1 and entry:
                    peak_gain = (peak_price - entry)
                    if peak_gain * qty >= runner_trigger:
                        locked_gain = peak_gain * 0.65
                        lock_stop = round(float(entry) + locked_gain, 2)
                        if stop is None or float(stop) < lock_stop:
                            stop = lock_stop
                            trailed_stop = True
                            eval_reason = f"🔒 Runner profit locked (+${peak_gain * rec.get('remaining_quantity', 100) * rec.get('multiplier', 1):.2f} peak). Stop trailed to ${stop:.2f}."
                            logger.info(
                                f"[monitor:{self.ticker}] 🔒 RUNNER PROFIT PROTECTED: Trailed stop to ${stop:.2f} "
                                f"(locking 65% of peak +${peak_gain * rec.get('remaining_quantity', 100) * rec.get('multiplier', 1):.2f} gain)."
                            )

                if stop is not None and price <= float(stop):
                    breached_stop = True

            elif side == "SHORT":
                if target is not None and price <= float(target):
                    hit_target = True
                    if not scaled_at_t1:
                        from src.tracking.position_state import scale_position
                        scale_position(self.ticker, scale_pct=0.5, fill_price=price, atr=atr, reason=f"Target 1 hit at ${price:.2f} — Golden Lock 50% scale")
                        stop = round(float(entry) - be_buffer, 2) if entry else stop
                        trailed_stop = True
                        eval_reason = f"🎯 Target hit at {price}. Scaled 50%, stop trailed to BE+ (${stop})."
                    elif entry is not None and stop is not None and float(stop) > float(entry):
                        stop = round(float(entry) - be_buffer, 2)
                        trailed_stop = True
                        eval_reason = f"🎯 Target hit at {price}. Stop trailed to BE+ (${stop})."

                # 2d. Post-T1 Runner Protection (Trail at least 65% of peak gains once peak >= 2.0x ATR)
                if scaled_at_t1 and entry:
                    peak_gain = (entry - peak_price)
                    if peak_gain * qty >= runner_trigger:
                        locked_gain = peak_gain * 0.65
                        lock_stop = round(float(entry) - locked_gain, 2)
                        if stop is None or float(stop) > lock_stop:
                            stop = lock_stop
                            trailed_stop = True
                            eval_reason = f"🔒 Runner profit locked (+${peak_gain * rec.get('remaining_quantity', 100) * rec.get('multiplier', 1):.2f} peak). Stop trailed to ${stop:.2f}."
                            logger.info(
                                f"[monitor:{self.ticker}] 🔒 RUNNER PROFIT PROTECTED: Trailed stop to ${stop:.2f} "
                                f"(locking 65% of peak +${peak_gain * rec.get('remaining_quantity', 100) * rec.get('multiplier', 1):.2f} gain)."
                            )

                if stop is not None and price >= float(stop):
                    breached_stop = True

        if trailed_stop:
            msg = eval_reason or (f"🎯 Target hit at {price}. Scaled 50%, stop trailed to BE+ (${stop})." if hit_target else f"Stop trailed to ${stop}.")
            logger.info(
                f"[monitor:{self.ticker}] {msg}"
            )
            update_position(
                self.ticker,
                last_price=price,
                stop=stop,
                breached_stop=False,
                be_locked=be_locked,
                peak_price=peak_price,
                last_eval=msg,
                last_eval_at=_now_iso(),
            )
        else:
            update_position(
                self.ticker,
                last_price=price,
                breached_stop=breached_stop,
                be_locked=be_locked,
                peak_price=peak_price,
            )

        if breached_stop:
            logger.warning(
                f"[monitor:{self.ticker}] 🛑 AUTONOMOUS STOP HIT at {price} (stop={stop}) — closing position."
            )
            close_position(self.ticker, exit_price=price, exit_reason=f"Autonomous stop breached at ${price:.2f} (stop=${stop:.2f})")
            self._stop.set()
            return
        elif hit_target:
            logger.info(f"[monitor:{self.ticker}] TARGET HIT at {price} (target={target}).")

        playbook = self._eval_playbook(rec, price)
        if playbook:
            if trailed_stop and msg:
                playbook = f"{msg}\n\n" + playbook
            update_position(self.ticker, last_eval=playbook, last_eval_at=_now_iso())

    def _eval_playbook(self, rec: dict, price) -> str:
        """Build a structured prompt and ask the local 9B for a status playbook.
        Inputs are explicit numbers (no free-form), so the model can't invent
        the quote. Evaluates active trade management and invalidation."""
        if rec.get("strategy") != "Intraday":
            return ""
        try:
            import os

            from src.clients.llm_client import query_local_llm

            rules_path = config.BASE_DIR / "gems" / "revanth-0dte.md"
            if rules_path.exists():
                system_prompt = rules_path.read_text(encoding="utf-8")
            else:
                logger.warning(
                    f"[monitor:{self.ticker}] ⚠️ Gem file not found at {rules_path} — "
                    "playbook LLM running on generic prompt. Check that gems/revanth-0dte.md exists."
                )
                system_prompt = "You are a trading analyst."
            vix = get_current_price("VIX")
            ctx = {
                "ticker": self.ticker,
                "side": rec.get("side"),
                "strategy": rec.get("strategy"),
                "entry_price": rec.get("entry_price"),
                "stop": rec.get("stop"),
                "target": rec.get("target"),
                "current_price": price,
                "vix": vix,
                "opened_at": rec.get("opened_at"),
            }
            user_prompt = (
                "You are actively monitoring an OPEN position. Given the live "
                "numbers below, provide tactical guidance: evaluate if the "
                "trade is still valid, whether to HOLD, TRAIL STOP, or EXIT, and "
                "the precise invalidation level. Output a clear GO/HOLD/EXIT "
                "recommendation and concise status playbook.\n\n" + json.dumps(ctx, indent=2)
            )
            resp = query_local_llm(
                system_prompt,
                user_prompt,
                json_mode=False,
                use_openrouter=False,
                use_tools=False,
                disable_thinking=True,
                model=os.getenv("LOCAL_LLM_MODEL", "gpt-4"),
            )
            return (resp or "").strip()
        except Exception as e:
            logger.warning(f"[monitor:{self.ticker}] playbook LLM failed: {e}")
            return ""


class PositionManager:
    """Owns the queue + the per-ticker monitor threads. The tracker feeds alerts
    in via `route_alert`; the manager opens/closes state and starts/stops
    threads accordingly. On startup, `rehydrate` respawns monitors for anything
    still open (state survives process restarts)."""

    def __init__(self, poll_interval: int = 60):
        self.poll_interval = poll_interval
        self._queue: "queue.Queue" = queue.Queue()
        self._monitors: dict = {}
        self._monitors_lock = threading.Lock()
        self._router_thread = threading.Thread(
            target=self._route_loop, name="PositionRouter", daemon=True
        )
        self._running = False

    def start(self):
        if self._running:
            return
        self._running = True
        self.rehydrate()
        self._router_thread.start()
        logger.info("[manager] PositionManager started.")

    def stop(self):
        self._running = False
        with self._monitors_lock:
            for mon in self._monitors.values():
                mon._stop.set()
            self._monitors.clear()
        logger.info("[manager] PositionManager stopped.")

    def route_alert(self, alert: dict):
        """Producer side: push an alert onto the queue."""
        self._queue.put(alert)

    def handle_exit_alert(self, alert: dict) -> dict:
        """Evaluate TV exit alert through the veto gate and either confirm exit or veto and hold."""
        symbol = (alert.get("symbol") or alert.get("ticker") or "").strip().upper()
        if not symbol:
            return {"action": "CONFIRM_EXIT", "reason": "Missing symbol"}

        decision = review_tv_exit(symbol, alert)
        if decision["action"] == "CONFIRM_EXIT":
            closed = close_position(symbol, exit_price=decision.get("current_price"), exit_reason=decision.get("reason"))
            self._stop_monitor(symbol)
            if closed:
                logger.info(f"[manager] CONFIRMED exit for {symbol} — position closed. Reason: {decision['reason']}")
        else:
            logger.info(f"[manager] 🛡️ VETOED premature TV exit for {symbol} — holding position. Reason: {decision['reason']}")
            update_position(
                symbol,
                last_eval=f"🛡️ VETOED TV EXIT: {decision['reason']}",
                last_eval_at=_now_iso(),
            )
            try:
                from src.tracking.alert_db import record_veto_exit

                pos = list_open().get(symbol) or {}
                record_veto_exit(symbol, price=decision.get("current_price"), stop=pos.get("stop"),
                                 reason=decision.get("reason", ""), trade_id=pos.get("trade_id") or "")
            except Exception as e:
                logger.debug(f"[manager] veto exit logging failed for {symbol}: {e}")
        return decision

    def rehydrate(self):
        """Respawn monitor threads for positions still open in state (e.g. after
        the tracker process was restarted). Only Intraday strategy positions opened today are monitored."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today_str = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

        open_pos = list_open()
        count = 0
        for ticker, rec in open_pos.items():
            # Skip stale prior-day positions
            opened_at = rec.get("opened_at", "")
            if opened_at and opened_at[:10] != today_str:
                continue
            # Skip any position mistakenly saved from a Screener alert
            if str(rec.get("raw_alert", {}).get("subject", "")).lower() == "alert: screener":
                continue
            if rec.get("strategy") == "Intraday":
                self._ensure_monitor(ticker)
                count += 1
        logger.info(f"[manager] rehydrated {count} open Intraday position(s).")

    def _route_loop(self):
        while self._running:
            try:
                alert = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._handle_alert(alert)
            except Exception as e:
                logger.error(f"[manager] alert routing failed: {e}")
            finally:
                self._queue.task_done()

    def _handle_alert(self, alert: dict):
        symbol = (alert.get("symbol") or alert.get("ticker") or "").strip().upper()
        if not symbol:
            return
        strategy = alert.get("strategy", "Intraday")
        if strategy != "Intraday":
            logger.debug(f"[manager] ignoring non-Intraday alert for {symbol} (strategy={strategy}).")
            return

        from src.tracking.paper_0dte import is_pine_early_alert
        if is_pine_early_alert(alert):
            logger.debug(f"[manager] ignoring paper-only Pine EARLY alert for {symbol}.")
            return

        if _is_exit_event(alert):
            self.handle_exit_alert(alert)
            return

        # Determine directional side — NEVER open on NEUTRAL or non-directional signals
        raw_side = str(alert.get("side") or "").upper().strip()
        raw_action = str(alert.get("action") or "").upper().strip()

        if raw_side == "NEUTRAL" or raw_action in ("NEUTRAL", "ALERT", "NONE", "UNKNOWN", ""):
            logger.info(f"[manager] skipping non-directional alert for {symbol} (side={raw_side}, action={raw_action}).")
            return

        if any(tok in raw_action for tok in ("PUT", "SHORT", "SELL", "BEAR")) or any(tok in raw_side for tok in ("PUT", "SHORT", "SELL", "BEAR")):
            side = "SHORT"
        elif any(tok in raw_action for tok in ("CALL", "LONG", "BUY", "BULL")) or any(tok in raw_side for tok in ("CALL", "LONG", "BUY", "BULL")):
            side = "LONG"
        else:
            logger.info(f"[manager] skipping alert for {symbol} with unhandled side/action (action={raw_action}, side={raw_side}).")
            return

        # Ensure stale alerts from prior calendar days never open live intraday positions
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today_et = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        alert_ts = str(alert.get("timestamp") or "")
        if alert_ts and alert_ts[:10] != today_et:
            logger.info(f"[manager] skipping prior-day alert for {symbol} dated {alert_ts} (today is {today_et}).")
            return

        # Parse raw payload if JSON to extract plan/levels
        payload = {}
        raw_p = alert.get("raw_payload") or alert.get("body") or ""
        if raw_p:
            try:
                payload = json.loads(raw_p) if isinstance(raw_p, str) else (raw_p if isinstance(raw_p, dict) else {})
            except Exception:
                payload = {}

        from src.tracking.alert_db import get_canonical_trade_id
        trade_id = get_canonical_trade_id(alert)
        entry_px = payload.get("entry_px") or alert.get("entry_px")
        entry_stop = payload.get("entry_stop") or alert.get("entry_stop")
        entry_t1 = payload.get("entry_t1") or alert.get("entry_t1")

        entry = entry_px or alert.get("alert_price") or alert.get("market_price") or payload.get("price")
        try:
            entry = float(entry) if entry not in (None, "") else None
        except (TypeError, ValueError):
            entry = None

        # Extract stop and target levels from alert or plan string (e.g. "In 165.60 · Stop 165.21 · T1 166.19")
        stop = entry_stop or alert.get("stop") or payload.get("stop")
        target = entry_t1 or alert.get("target") or alert.get("t1") or payload.get("t1") or payload.get("target")
        plan_str = str(alert.get("plan") or payload.get("plan") or "")
        if not stop and plan_str:
            m_stop = re.search(r"\b(?:Stop|SL)\s+([0-9]+(?:\.[0-9]+)?)\b", plan_str, re.IGNORECASE)
            if m_stop:
                try:
                    stop = float(m_stop.group(1))
                except (ValueError, TypeError):
                    pass
        if not target and plan_str:
            m_target = re.search(r"\b(?:T1|Target|TP)\s+([0-9]+(?:\.[0-9]+)?)\b", plan_str, re.IGNORECASE)
            if m_target:
                try:
                    target = float(m_target.group(1))
                except (ValueError, TypeError):
                    pass
        try:
            stop = float(stop) if stop not in (None, "") else None
        except (ValueError, TypeError):
            stop = None
        try:
            target = float(target) if target not in (None, "") else None
        except (ValueError, TypeError):
            target = None

        # Check institutional risk vetoes (Grade-A gate, Weinstein stage, time windows, max exposure)
        from src.tracking.alert_evaluator import evaluate_risk_vetoes, get_eastern_now
        eastern_now = get_eastern_now()
        current_time_et = eastern_now.strftime("%I:%M %p ET")
        score_raw = payload.get("score") or alert.get("score")
        try:
            score_val = int(float(score_raw)) if score_raw not in (None, "") else None
        except (TypeError, ValueError):
            score_val = None
        grade_raw = payload.get("grade") or alert.get("grade")
        grade_val = str(grade_raw).upper() if grade_raw else None
        align_val = str(payload.get("align") or alert.get("align") or "")
        try:
            _rvol_val = float(payload.get("rvol", 0)) if payload.get("rvol") is not None else None
        except (TypeError, ValueError):
            _rvol_val = None

        risk_veto = evaluate_risk_vetoes(
            symbol=symbol,
            action=raw_action,
            score=score_val,
            current_time_et=current_time_et,
            eastern_dt=eastern_now,
            grade=grade_val,
            align=align_val,
            rvol=_rvol_val,
        )
        if risk_veto:
            hdr, pb = risk_veto
            logger.warning(f"[manager] ⛔ RISK VETO for {symbol}: {hdr} — position NOT opened.")
            msg_id = alert.get("message_id")
            if msg_id:
                try:
                    from src.tracking.alert_db import update_alert_llm
                    update_alert_llm(msg_id, hdr, pb, status="PROCESSED")
                except Exception:
                    pass
            # Record vetoed trade in intraday_signals shadow ledger
            try:
                from src.tracking.alert_db import format_llm_verdict, upsert_intraday_signal
                upsert_intraday_signal({
                    "trade_id": trade_id,
                    "ticker": symbol,
                    "date": eastern_now.strftime("%Y-%m-%d"),
                    "entry_ts": alert.get("timestamp") or eastern_now.isoformat(timespec="seconds"),
                    "hour": eastern_now.hour,
                    "grade": grade_val,
                    "score": score_val,
                    "align": align_val,
                    "side": side,
                    "entry_type": "LIMIT",
                    "entry_px": entry,
                    "entry_stop": stop,
                    "entry_t1": target,
                    "veto_reason": hdr,
                    "llm_verdict": format_llm_verdict(risk_veto_header=hdr),
                    "taken": 0,
                })
            except Exception as e_sig:
                logger.debug(f"Failed to record vetoed intraday signal for {symbol}: {e_sig}")
            return

        # AI Verdict Gate: never open a position the AI already vetoed in its persisted triage.
        existing_verdict = str(alert.get("llm_decision") or "")
        if not existing_verdict and payload.get("verdict"):
            existing_verdict = str(payload.get("verdict"))
        if "STAND ASIDE" in existing_verdict.upper() or "DAY PAUSE" in existing_verdict.upper():
            logger.info(f"[manager] 🛡️ AI VETO GATE for {symbol}: persisted verdict '{existing_verdict[:60]}' — position NOT opened.")
            try:
                from src.tracking.alert_db import format_llm_verdict, upsert_intraday_signal
                upsert_intraday_signal({
                    "trade_id": trade_id,
                    "ticker": symbol,
                    "date": eastern_now.strftime("%Y-%m-%d"),
                    "entry_ts": alert.get("timestamp") or eastern_now.isoformat(timespec="seconds"),
                    "hour": eastern_now.hour,
                    "grade": grade_val,
                    "score": score_val,
                    "align": align_val,
                    "side": side,
                    "entry_type": "LIMIT",
                    "entry_px": entry,
                    "entry_stop": stop,
                    "entry_t1": target,
                    "veto_reason": f"AI VETO: {existing_verdict[:100]}",
                    "llm_verdict": format_llm_verdict(decision=existing_verdict),
                    "taken": 0,
                })
            except Exception:
                pass
            return

        # If a position is already open for this symbol, the AI's verdict decides:
        if list_open().get(symbol):
            v_up = existing_verdict.upper()
            if "STAND ASIDE" in v_up or "DAY PAUSE" in v_up:
                try:
                    close_price = get_current_price(symbol, context="execution")
                except Exception:
                    close_price = None
                closed = close_position(
                    symbol,
                    exit_price=close_price,
                    exit_reason=f"AI triage vetoed position ({existing_verdict[:80]})",
                )
                self._stop_monitor(symbol)
                if closed:
                    logger.warning(f"[manager] 🛡️ AI VETO for {symbol}: open position closed at ${closed.get('exit_price')} ({existing_verdict[:60]})")
                return
            elif not ("TAKE" in v_up or "GO" in v_up):
                logger.info(f"[manager] ⏸️ {symbol} already open; verdict '{existing_verdict[:40]}' has no TAKE signal — keeping existing position.")
                return

        # Fill at open: the live execution quote, not the alert level (see _resolve_fill).
        alert_entry = entry
        fill_latency_s = _alert_latency_s(alert.get("timestamp"), eastern_now)
        fill = _resolve_fill(symbol, side, alert_entry, stop)
        if fill["through_stop"]:
            no_fill_reason = (
                f"NO FILL: quote ${fill['fill']:.2f} already through stop ${stop:.2f} "
                f"(alert entry ${alert_entry or 0:.2f}, latency {fill_latency_s if fill_latency_s is not None else 'n/a'}s)"
            )
            logger.warning(f"[manager] ⛔ {symbol}: {no_fill_reason} — position NOT opened.")
            try:
                from src.tracking.alert_db import upsert_intraday_signal
                upsert_intraday_signal({
                    "trade_id": trade_id,
                    "ticker": symbol,
                    "date": eastern_now.strftime("%Y-%m-%d"),
                    "entry_ts": alert.get("timestamp") or eastern_now.isoformat(timespec="seconds"),
                    "hour": eastern_now.hour,
                    "grade": grade_val,
                    "score": score_val,
                    "align": align_val,
                    "side": side,
                    "entry_type": "LIMIT",
                    "entry_px": alert_entry,
                    "entry_stop": stop,
                    "entry_t1": target,
                    "veto_reason": no_fill_reason,
                    "llm_verdict": "GATE:no_fill",
                    "your_fill": fill["fill"],
                    "taken": 0,
                })
            except Exception as e_sig:
                logger.debug(f"Failed to record no-fill intraday signal for {symbol}: {e_sig}")
            return
        if fill["source"] == "quote":
            entry = fill["fill"]
            if alert_entry:
                adverse = (entry - alert_entry) if side == "LONG" else (alert_entry - entry)
                logger.info(
                    f"[manager] {symbol} fill ${entry:.2f} vs alert ${alert_entry:.2f} "
                    f"(adverse {adverse:+.2f}, latency {fill_latency_s}s)"
                )
        elif _fill_from_quote_enabled():
            logger.warning(f"[manager] {symbol}: no execution quote at open — entry is the alert level (unverified fill).")

        # Infallible guarantee: If stop or target are missing, derive via intraday ATR
        if (stop is None or target is None) and entry:
            try:
                from src.clients.schwab_client import calculate_intraday_atr
                atr = calculate_intraday_atr(symbol)
            except Exception:
                atr = None
            if not atr or atr <= 0:
                atr = round(entry * 0.01, 2)
            if stop is None:
                stop = round(entry - 1.25 * atr, 2) if side == "LONG" else round(entry + 1.25 * atr, 2)
            if target is None:
                target = round(entry + 1.5 * atr, 2) if side == "LONG" else round(entry - 1.5 * atr, 2)

        # Compute conviction-based position size
        try:
            from src.clients.schwab_client import calculate_intraday_atr as _atr
            atr_val = _atr(symbol) or round(entry * 0.01, 2) if entry else 0.0
        except Exception:
            atr_val = round(entry * 0.01, 2) if entry else 0.0
        if not atr_val or atr_val <= 0:
            atr_val = round(entry * 0.01, 2) if entry else 1.0
        computed_qty = _compute_position_size(
            entry, atr_val, score=score_val, grade=grade_val,
        )

        open_position(
            symbol,
            side=side,
            strategy=strategy,
            entry_price=entry,
            stop=stop,
            target=target,
            alert_price=alert_entry if alert_entry is not None else entry,
            raw_alert=alert,
            quantity=computed_qty,
            trade_id=trade_id,
            fill_source=fill["source"],
            fill_latency_s=fill_latency_s,
            plan_risk=abs(float(alert_entry or entry) - float(stop)) if stop is not None and entry else None,
        )

        # Record the taken trade in intraday_signals BEFORE the monitor thread starts. The monitor
        # can close on its first poll; if the row did not exist yet, close_position's exit_r found no
        # row to land on and the live R was lost (SPY/MSFT/GOOGL closed in the same second).
        # entry_px stays the alert level (the basis of Pine's R); your_fill is the live fill.
        try:
            from src.tracking.alert_db import upsert_intraday_signal
            upsert_intraday_signal({
                "trade_id": trade_id,
                "ticker": symbol,
                "date": eastern_now.strftime("%Y-%m-%d"),
                "entry_ts": alert.get("timestamp") or eastern_now.isoformat(timespec="seconds"),
                "hour": eastern_now.hour,
                "grade": grade_val,
                "score": score_val,
                "align": align_val,
                "side": side,
                "entry_type": "LIMIT",
                "entry_px": alert_entry if alert_entry is not None else entry,
                "entry_stop": stop,
                "entry_t1": target,
                "veto_reason": None,
                "llm_verdict": "TAKE",
                "your_fill": entry if fill["source"] == "quote" else None,
                "taken": 1,
            })
        except Exception as e_sig:
            logger.debug(f"Failed to record taken intraday signal for {symbol}: {e_sig}")

        self._ensure_monitor(symbol)

        try:
            if grade_val == "A":
                try:
                    from src.tracking.alert_evaluator import format_intraday_entry_push, notify_push
                    push_msg = format_intraday_entry_push(alert, llm_note=existing_verdict or "")
                    notify_push(push_msg)
                except Exception as e_push:
                    logger.debug(f"Failed to emit entry push for {symbol}: {e_push}")
        except Exception as e_push_outer:
            logger.debug(f"Entry push block failed for {symbol}: {e_push_outer}")

    def _ensure_monitor(self, ticker: str):
        ticker = ticker.upper()
        with self._monitors_lock:
            if ticker in self._monitors and self._monitors[ticker].is_alive():
                return
            mon = PositionMonitor(ticker, poll_interval=self.poll_interval)
            self._monitors[ticker] = mon
            mon.start()

    def _stop_monitor(self, ticker: str):
        ticker = ticker.upper()
        with self._monitors_lock:
            mon = self._monitors.pop(ticker, None)
        if mon is not None:
            mon._stop.set()
