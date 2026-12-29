"""
Suggested Trades Auditor & Attribution Engine
============================================
Maintains a persistent, on-demand SQLite audit table (`suggested_trades_audit`)
tracking every trade recommendation emitted by the research pipeline
(both Options Spreads and Equity Shares).

Provides on-demand evaluation of win/loss metrics, dollar PnL, ROC %,
and historical attribution without running on-the-fly calculations on every request.
"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.tracking.watch_manager import _get_connection, _db_lock, _now_iso

logger = logging.getLogger("suggested_trades_auditor")

_AUDIT_CACHE: Dict[str, tuple[float, dict]] = {}
_AUDIT_CACHE_TTL = 30  # 30 seconds
_REP_DATES_CACHE: Tuple[float, Dict[str, List[str]]] = (0.0, {})
_REP_DATES_TTL = 120.0
_DR_VERDICTS_CACHE: Tuple[str, float, Dict[Tuple[str, str], Tuple[str, str]]] = ("", 0.0, {})


def _get_dr_verdict_index() -> Dict[Tuple[str, str], Tuple[str, str]]:
    """Memoized {(TICKER, YYYY-MM-DD): (verdict_upper, side_upper)} from reports/*/*_watch_levels.json."""
    global _DR_VERDICTS_CACHE
    import os
    from src import config
    rep_root = config.BASE_DIR / "reports"
    root_key = str(rep_root)
    now = time.time()
    if _DR_VERDICTS_CACHE[0] == root_key and _DR_VERDICTS_CACHE[2] and (now - _DR_VERDICTS_CACHE[1]) < _REP_DATES_TTL:
        return _DR_VERDICTS_CACHE[2]
    out: Dict[Tuple[str, str], Tuple[str, str]] = {}
    try:
        if rep_root.exists():
            with os.scandir(rep_root) as top:
                for d in top:
                    if not d.is_dir() or not d.name.startswith("202"):
                        continue
                    try:
                        with os.scandir(d.path) as sub:
                            for f in sub:
                                if f.name.endswith("_watch_levels.json"):
                                    tk = f.name[:-18].upper()
                                    try:
                                        with open(f.path, encoding="utf-8") as fh:
                                            j = json.load(fh)
                                        out[(tk, d.name)] = (
                                            str(j.get("verdict") or "").upper().strip(),
                                            str(j.get("side") or "LONG").upper().strip(),
                                        )
                                    except Exception:
                                        continue
                    except OSError:
                        continue
    except OSError:
        pass
    _DR_VERDICTS_CACHE = (root_key, now, out)
    return out


def _get_report_dates_index() -> Dict[str, List[str]]:
    """Memoized ticker -> sorted report dates via os.scandir (0 per-file stat() calls, outside _db_lock)."""
    global _REP_DATES_CACHE
    now = time.time()
    if _REP_DATES_CACHE[1] and (now - _REP_DATES_CACHE[0]) < _REP_DATES_TTL:
        return _REP_DATES_CACHE[1]
    import os
    from src import config
    idx: Dict[str, set] = {}
    rep_root = config.BASE_DIR / "reports"
    try:
        if rep_root.exists():
            with os.scandir(rep_root) as top:
                for d in top:
                    if not d.is_dir():
                        continue
                    try:
                        with os.scandir(d.path) as sub:
                            for f in sub:
                                nm = f.name
                                if nm.endswith("_report.json"):
                                    idx.setdefault(nm[:-12].upper(), set()).add(d.name)
                                elif nm.endswith("_summary.md"):
                                    idx.setdefault(nm[:-11].upper(), set()).add(d.name)
                    except OSError:
                        continue
    except OSError:
        pass
    out = {k: sorted(v) for k, v in idx.items()}
    _REP_DATES_CACHE = (now, out)
    return out

_MULTIPLIER = 100

# Structures whose entry value is a CREDIT received (bull put spreads, CSPs,
# covered calls, iron condors). Everything else on the books is a debit paid.
_CREDIT_STRUCTS = {
    "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "CASH_SECURED_PUT",
    "COVERED_CALL", "PUT_CREDIT_SPREAD", "CALL_CREDIT_SPREAD", "IRON_CONDOR",
}

_SHADOW_GATES = frozenset({
    "REJECTED_BY_GATE", "WATCH_SHADOW", "CASH_SKIP",
    "WATCH (EVENT RISK)", "GATE_ONLY", "STAND_ASIDE",
})


def index_trade_already_audited(sym: str, today: str, plan: Dict[str, Any]) -> bool:
    """True when this (ticker, day, structure__rule) already has an audit row, i.e. the first-trigger snapshot exists."""
    opt = plan.get("option") or {}
    struct = str(opt.get("structure") or plan.get("structure") or "").upper()
    rule = str(plan.get("rule") or "INDEX_ENGINE").upper()
    if not struct:
        return False
    try:
        with _db_lock:
            with _get_connection() as conn:
                return conn.cursor().execute(
                    "SELECT 1 FROM suggested_trades_audit WHERE ticker=? AND date=? AND trade_structure=? LIMIT 1",
                    (sym.upper(), today, f"{struct}__{rule}")).fetchone() is not None
    except Exception:
        return False


def record_index_trade_to_audit(sym: str, today: str, setup: Dict[str, Any], plan: Dict[str, Any]) -> bool:
    """Persist a TRIGGERED priced Big-4 Index trade (0DTE/Swing Condor or Directional Spread) into
    `suggested_trades_audit` inside research_watch.db so every live index signal is DB-tracked & scored."""
    if not isinstance(plan, dict) or plan.get("state") != "TRIGGERED":
        return False
    opt = plan.get("option") or {}
    if not opt.get("priced"):
        return False
    rule = str(plan.get("rule") or "INDEX_ENGINE").upper()
    struct = str(opt.get("structure") or plan.get("structure") or "").upper()
    spot = float(setup.get("spot") or plan.get("entry") or 0.0)
    if not struct or spot <= 0:
        return False

    from src.tracking.watch_manager import init_watch_db
    init_watch_db()
    is_ic = (struct == "IRON_CONDOR")
    trade_type = "INCOME" if struct in _CREDIT_STRUCTS else "OPTIONS"
    side = "NEUTRAL" if is_ic else str(plan.get("side") or "LONG").upper()
    t_struct_db = f"{struct}__{rule}"
    exp = str(opt.get("expiration") or today)[:10]
    if is_ic:
        long_k = float(opt.get("put_short_strike") or 0.0)
        short_k = float(opt.get("call_short_strike") or 0.0)
        deb_or_cr = float(opt.get("mid_credit") or 0.0)
        lbl = f"{rule} ({opt.get('legs_label') or f'{long_k:g}/{short_k:g}'})"
        stop_v = 0.0
        t1_v = 0.0
    else:
        long_k = float(opt.get("long_strike") or opt.get("strike") or 0.0)
        short_k = float(opt.get("short_strike") or 0.0)
        deb_or_cr = float(opt.get("mid_debit") or opt.get("mid") or 0.0)
        lbl = f"{rule} · {struct} ({long_k:g}/{short_k:g})" if short_k else f"{rule} · {struct} (${long_k:g})"
        stop_v = float(plan.get("stop") or 0.0)
        t1_v = float(plan.get("target_1") or 0.0)
    mp = float(opt.get("max_profit") or 0.0)
    ml = float(opt.get("max_loss") or opt.get("cost_usd") or 0.0)

    try:
        with _db_lock:
            with _get_connection() as conn:
                conn.cursor().execute(
                    """
                    INSERT INTO suggested_trades_audit (
                        ticker, date, side, trade_type, trade_structure, trade_label,
                        entry_type, entry_price, entry_zone_low, entry_zone_high,
                        tactical_stop, target_1, target_2, options_expiration,
                        long_strike, short_strike, target_debit, max_profit, max_loss,
                        last_price, distance_to_entry_pct, status, is_primary, vehicle_tier, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'MARKET', ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, 0.0, 'IN_TRADE', 1, ?, ?)
                    ON CONFLICT(ticker, date, trade_type, trade_structure) DO NOTHING
                    """,
                    (
                        sym.upper(), today, side, trade_type, t_struct_db, lbl,
                        spot, spot, spot, stop_v, t1_v, exp,
                        long_k, short_k, deb_or_cr, mp, ml, spot,
                        "index_0dte" if "0DTE" in rule or "INTRADAY" in rule else "index_swing",
                        _now_iso(),
                    ),
                )
                conn.commit()
        return True
    except Exception as e:
        logger.debug(f"[{sym}] record_index_trade_to_audit skipped: {e}")
        return False


def record_covered_call_to_audit(sym: str, today: str, spot: float, cc: Dict[str, Any]) -> bool:
    """Persist an auto-suggested COVERED_CALL ticket into `suggested_trades_audit` so option_quote_log
    marks it daily and evaluate_all_suggested_trades scores it from suggestion-time credit to expiry."""
    if not isinstance(cc, dict) or str(cc.get("structure") or "").upper() != "COVERED_CALL":
        return False
    strike = float(cc.get("short_strike") or 0.0)
    exp = str(cc.get("expiration") or "")[:10]
    credit = float(cc.get("mid_credit") or 0.0)
    if not sym or strike <= 0 or not exp or credit <= 0 or spot <= 0:
        return False

    from src.tracking.watch_manager import init_watch_db
    init_watch_db()
    contracts = max(1, int(cc.get("contracts") or 1))
    lbl = f"COVERED CALL ({strike:g}C · {exp} · {contracts}x)"
    try:
        with _db_lock:
            with _get_connection() as conn:
                conn.cursor().execute(
                    """
                    INSERT INTO suggested_trades_audit (
                        ticker, date, side, trade_type, trade_structure, trade_label,
                        entry_type, entry_price, entry_zone_low, entry_zone_high,
                        tactical_stop, target_1, target_2, options_expiration,
                        long_strike, short_strike, target_debit, max_profit, max_loss,
                        last_price, distance_to_entry_pct, status, is_primary, vehicle_tier, created_at
                    ) VALUES (?, ?, 'LONG', 'INCOME', 'COVERED_CALL', ?, 'INCOME_ENTRY', ?, ?, ?, 0.0, 0.0, 0.0, ?, NULL, ?, ?, ?, 0.0, ?, 0.0, 'IN_TRADE', 0, 'income_digest', ?)
                    ON CONFLICT(ticker, date, trade_type, trade_structure) DO NOTHING
                    """,
                    (
                        sym.upper(), today, lbl, spot, spot, spot, exp,
                        strike, credit, round(credit * _MULTIPLIER, 2), spot, _now_iso(),
                    ),
                )
                conn.commit()
        return True
    except Exception as e:
        logger.debug(f"[{sym}] record_covered_call_to_audit skipped: {e}")
        return False


_EXPIRY_CLOSE_MEMO: Dict[tuple, Optional[float]] = {}


def _expiry_close(ticker: str, expiry: Optional[str]) -> Optional[float]:
    """Underlying's closing price ON the expiry date (cash/ETF options settle on it), or None if unavailable.

    Settling an expired structure on today's spot instead made every old 0DTE condor read as if the
    underlying had since drifted away from its strikes; only the expiry-day close is the settlement price."""
    e = str(expiry or "")[:10]
    if not e:
        return None
    key = (str(ticker).upper(), e)
    if key not in _EXPIRY_CLOSE_MEMO:
        px = None
        try:
            from src.tracking.execution_validator import get_bars_since_date

            df = get_bars_since_date(key[0], e, allow_network=False)
            if df is not None and not df.empty:
                c_col = next((c for c in df.columns if str(c).lower() == "close"), None)
                for idx, v in zip(df.index, df[c_col] if c_col is not None else []):
                    if str(idx)[:10] == e and float(v or 0) > 0:
                        px = float(v)
        except Exception as ex:
            logger.debug(f"[{ticker}] cached bars lacked expiry close {e}: {ex}")
        if px is None:
            try:
                from datetime import date as _d
                from src.tracking.bars_store import fetch_daily

                days = max((_d.today() - _d.fromisoformat(e)).days + 10, 30)
                for b in fetch_daily([key[0]], days=days).get(key[0], []):
                    if str(b.get("date"))[:10] == e and float(b.get("close") or 0) > 0:
                        px = float(b["close"])
            except Exception as ex:
                logger.debug(f"[{ticker}] expiry close unavailable for {e}: {ex}")
        if px is not None:
            _EXPIRY_CLOSE_MEMO[key] = px
        else:
            return None
    return _EXPIRY_CLOSE_MEMO[key]


def _base_struct(struct: str) -> str:
    s = (struct or "").upper().split("__", 1)[0]
    return {"LEAPS_CALL": "LONG_CALL", "LEAPS_PUT": "LONG_PUT"}.get(s, s)


def _option_structure_net(ticker: str, expiry: Optional[str], long_k: float,
                          short_k: float, struct: str, wing_width: float = 0.0):
    """Net mid per share to BUY the structure right now, via the 4-provider router.

    Long legs count positive, short legs negative -- so a held debit spread reads
    positive and a held credit structure reads negative (cost to close = -net).
    For IRON_CONDOR, `long_k` stores `put_short_strike` and `short_k` stores `call_short_strike`.
    Returns (net_per_share|None, provider|None)."""
    if not expiry:
        return None, None
    st_u = (struct or "").upper()
    if st_u == "IRON_CONDOR" and long_k > 0 and short_k > 0:
        w = wing_width if wing_width > 0 else (2.0 if str(ticker).upper() == "IWM" else 5.0)
        put_short, call_short = float(long_k), float(short_k)
        put_long, call_long = round(put_short - w, 2), round(call_short + w, 2)
        legs = [("P", put_long), ("P", put_short), ("C", call_short), ("C", call_long)]
        try:
            from src.clients.options_client import quote_option_legs
            res = quote_option_legs(ticker, str(expiry)[:10], legs)
        except Exception:
            return None, None
        if not res.get("priced"):
            return None, res.get("provider")
        qs = res["quotes"]
        if len(qs) < 4:
            return None, res.get("provider")
        net_ic = (
            float((qs.get(("P", put_long)) or {}).get("mid") or 0.0)
            - float((qs.get(("P", put_short)) or {}).get("mid") or 0.0)
            - float((qs.get(("C", call_short)) or {}).get("mid") or 0.0)
            + float((qs.get(("C", call_long)) or {}).get("mid") or 0.0)
        )
        return net_ic, res.get("provider")
    cp = "P" if "PUT" in st_u else "C"
    legs = [(cp, k) for k in (long_k, short_k) if k and float(k) > 0]
    if not legs:
        return None, None
    try:
        from src.clients.options_client import quote_option_legs
        res = quote_option_legs(ticker, str(expiry)[:10], legs)
    except Exception:
        return None, None
    if not res.get("priced"):
        return None, res.get("provider")
    net = 0.0
    for (_cp, k), q in res["quotes"].items():
        m = float(q.get("mid") or 0.0)
        if long_k and abs(k - float(long_k)) < 1e-6:
            net += m
        else:
            net -= m
    return net, res.get("provider")


def _mark_vertical_pnl(
    struct: str,
    mark_spot: float,
    long_k: float,
    short_k: float,
    debit: float,
    exit_px: float,
    fill_val: float,
    side: str,
    max_loss: float,
    max_profit: float,
) -> float:
    """P&L for a defined-risk vertical, per contract, marked off the spread's own value.

    The old path scaled the UNDERLYING's point move by max_loss and clamped. That is only coherent
    when the structure is worth at most its risk; when it is not, the clamp saturates and every
    adverse tick reads as an identical max-loss -- including for a spread sitting at full width,
    which is a maximum gain.

    Without an options chain the honest mark is the value floor: intrinsic at worst, width at best,
    with the point where it saturating called out via `notes` by the caller.
    """
    if long_k <= 0 or short_k <= 0 or debit <= 0:
        return 0.0

    from src.logic.strike_validator import vertical_mark_value

    is_call = "CALL" in (struct or "").upper()
    mark = vertical_mark_value(mark_spot, long_k, short_k, debit, is_call, _MULTIPLIER)
    pnl = round(mark - debit * _MULTIPLIER, 2)

    # Clamp to the structure's own payoff. `abs(max_profit or 0.0) or pnl` used to skip the upper
    # clamp entirely whenever max_profit was 0 or unset, so an unbounded mark could be booked.
    risk = abs(debit * _MULTIPLIER)
    payoff = abs(max_profit)
    payoff = risk + payoff if payoff <= 0 else payoff
    return max(-risk, min(pnl, payoff))


def revalidate_impossible_verticals() -> int:
    """Quarantine ledger rows written before the creation-time spread gate existed.

    Rows already in `suggested_trades_audit` were scored by the old underlying-scaled clamp, so a
    spread priced off a stale quote reads as a max-loss trade today. Re-run the same gate and mark
    the failures INVALID_GEOMETRY -- the evaluation loop already skips that status, so they leave
    the R statistics instead of sitting in them as fabricated losses.
    """
    from src.logic.strike_validator import validate_spread_geometry

    quarantined = 0
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            # Drop pre-rename duplicate LONG_CALL/LONG_PUT rows where an identical LEAPS_CALL/LEAPS_PUT exists.
            cursor.execute(
                """
                DELETE FROM suggested_trades_audit
                WHERE trade_structure IN ('LONG_CALL', 'LONG_PUT')
                  AND COALESCE(vehicle_tier, '') = ''
                  AND EXISTS (
                      SELECT 1 FROM suggested_trades_audit b
                      WHERE b.ticker = suggested_trades_audit.ticker
                        AND b.date = suggested_trades_audit.date
                        AND b.trade_structure IN ('LEAPS_CALL', 'LEAPS_PUT')
                        AND ABS(COALESCE(b.long_strike, 0) - COALESCE(suggested_trades_audit.long_strike, 0)) < 1e-6
                        AND COALESCE(b.options_expiration, '') = COALESCE(suggested_trades_audit.options_expiration, '')
                  )
                """
            )
            try:
                rows = cursor.execute(
                    """
                    SELECT id, trade_structure, last_price, entry_price, target_1,
                           long_strike, short_strike, target_debit
                    FROM suggested_trades_audit
                    WHERE trade_type = 'OPTIONS'
                      AND long_strike > 0 AND short_strike > 0
                      AND COALESCE(status, '') != 'INVALID_GEOMETRY'
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                return 0

            for r in rows:
                t = dict(r)
                bstruct = _base_struct(t.get("trade_structure") or "")
                tgt = float(t.get("target_1") or 0.0) or None
                # Validate against entry_price first; if the row was a STALK spread built off live
                # spot while entry_price held the pullback zone, accept when valid at last_price too.
                ep = float(t.get("entry_price") or 0.0)
                lp = float(t.get("last_price") or 0.0)
                ok = any(
                    px > 0 and validate_spread_geometry(
                        bstruct, px, t.get("long_strike"), t.get("short_strike"),
                        t.get("target_debit"), target=tgt)[0]
                    for px in (ep, lp)
                )
                if ok:
                    continue
                cursor.execute(
                    """
                    UPDATE suggested_trades_audit
                    SET status = 'INVALID_GEOMETRY',
                        outcome_notes = ?,
                        r_multiple = NULL,
                        dollar_pnl = 0.0
                    WHERE id = ?
                    """,
                    (
                        "QUARANTINED: impossible vertical geometry (strikes vs spot, or "
                        "intrinsic > debit). Row predates the creation-time gate.",
                        t["id"],
                    ),
                )
                quarantined += 1
            conn.commit()

    if quarantined:
        logger.warning("Quarantined %d impossible options vertical(s) from the audit ledger", quarantined)
    return quarantined


def sync_suggested_trades_from_watch_targets(ticker: Optional[str] = None) -> int:
    """
    Ingest and sync all suggested trade recommendations from `watch_targets`
    into the persistent `suggested_trades_audit` table.
    Determines primary suggested trade vehicle vs secondary alternative.
    `ticker` scopes the pass to one symbol (a single-ticker research run must not
    re-upsert the whole watch list).
    Returns the number of synced trade recommendations.
    """
    scope = (ticker or "").strip().upper() or None
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            if scope:
                targets = cursor.execute(
                    "SELECT * FROM watch_targets WHERE UPPER(ticker) = ?", (scope,)).fetchall()
            else:
                targets = cursor.execute("SELECT * FROM watch_targets").fetchall()

            synced_count = 0
            rejected_geometry: List[str] = []
            for row in targets:
                t = dict(row)
                ticker = (t.get("ticker") or "").strip().upper()
                if not ticker:
                    continue

                date_val = t.get("date") or datetime.now().strftime("%Y-%m-%d")
                side = (t.get("side") or "LONG").upper()
                last_price = float(t.get("last_price") or 0.0)
                dist_pct = float(t.get("distance_to_entry_pct") or 0.0)
                status = (t.get("status") or "STALKING").upper()

                raw = {}
                if t.get("raw_json"):
                    try:
                        raw = json.loads(t["raw_json"])
                    except Exception:
                        pass

                sp = raw.get("shares_plan", {})
                op = raw.get("options_plan", {})

                entry_low = float(t.get("entry_zone_low") or sp.get("entry_zone_low") or 0.0)
                entry_high = float(t.get("entry_zone_high") or sp.get("entry_zone_high") or 0.0)
                breakout_lvl = float(t.get("breakout_level") or sp.get("breakout_level") or 0.0)
                tactical_stop = float(t.get("tactical_stop") or sp.get("tactical_stop") or 0.0)
                target_1 = float(t.get("target_1") or sp.get("target_1") or 0.0)
                target_2 = float(t.get("target_2") or sp.get("target_2") or 0.0)

                # Determine mid entry price (honor entry_type; do not use breakout_lvl for LIMIT entries)
                entry_mode = str(t.get("entry_type") or sp.get("entry_type") or "LIMIT").upper()
                if entry_mode == "BREAKOUT" and breakout_lvl > 0:
                    entry_price = breakout_lvl
                elif entry_low > 0 and entry_high > 0:
                    entry_price = round((entry_low + entry_high) / 2.0, 2)
                elif entry_low > 0:
                    entry_price = entry_low
                elif breakout_lvl > 0:
                    entry_price = breakout_lvl
                else:
                    entry_price = last_price

                # Check for Suggested Options Trade
                opt_struct = (op.get("structure") or t.get("options_structure") or "").strip()
                max_profit = float(op.get("max_profit") or 0.0)
                max_loss = float(op.get("max_loss") or 0.0)
                target_debit = float(op.get("target_debit") or 0.0)
                long_strike = float(op.get("long_strike") or 0.0)
                short_strike = float(op.get("short_strike") or 0.0)
                opt_exp = str(op.get("expiration") or "")

                is_income = opt_struct.upper() in ("COVERED_CALL", "CASH_SECURED_PUT")
                has_actionable_options = not is_income and bool(
                    opt_struct
                    and opt_struct.upper() != "NONE"
                    and (max_profit > 0 or max_loss > 0 or op.get("actionable") is True)
                )

                # Check for Suggested Equity Shares Trade
                sh_entry_type = (sp.get("entry_type") or t.get("entry_type") or "LIMIT").upper()
                is_shares_actionable = bool(
                    sh_entry_type != "NO_ENTRY"
                    and (entry_low > 0 or breakout_lvl > 0 or tactical_stop > 0 or target_1 > 0)
                )

                # Determine Primary Vehicle
                if has_actionable_options and is_shares_actionable:
                    if op.get("actionable") is True or sh_entry_type == "NO_ENTRY":
                        opt_primary = 1
                        sh_primary = 0
                    elif op.get("actionable") is False:
                        opt_primary = 0
                        sh_primary = 1
                    elif 0 < last_price < 20:
                        opt_primary = 0
                        sh_primary = 1
                    else:
                        opt_primary = 1
                        sh_primary = 0
                elif has_actionable_options:
                    opt_primary = 1
                    sh_primary = 0
                elif is_shares_actionable:
                    opt_primary = 0
                    sh_primary = 1
                else:
                    opt_primary = 0
                    sh_primary = 0

                from src.logic.level_validation import check_geometry
                geo_reasons = check_geometry(
                    side=side,
                    entry_type=entry_mode,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    breakout_level=breakout_lvl,
                    stop=tactical_stop,
                    t1=target_1,
                    t2=target_2,
                )
                if geo_reasons:
                    status = "INVALID_GEOMETRY"
                    opt_primary = 0
                    sh_primary = 0

                # Vertical spreads get a creation-time price gate. check_geometry above validates
                # the UNDERLYING's levels; it cannot see that the strikes were picked off a
                # different quote than the entry, which is how a 30-wide AMD spread with a 105
                # intrinsic landed in the ledger as a -$1270 max-loss trade.
                opt_defects: List[str] = []
                if (is_income or has_actionable_options) and opt_struct:
                    # Gate on HAVING TWO STRIKES, not on the word "SPREAD". A structure named
                    # BULL_CALL_VERTICAL skipped validation entirely that way -- and the validator
                    # now refuses unknown or multi-leg structures itself, so this is the right
                    # place to hand it everything two-legged.
                    if long_strike > 0 and short_strike > 0:
                        from src.logic.strike_validator import validate_spread_geometry
                        # Price the structure at the entry the row will be stored with, falling back
                        # to the live print. Entry is the quote the strikes were meant to describe.
                        opt_defects = validate_spread_geometry(
                            opt_struct,
                            entry_price or last_price,
                            long_strike,
                            short_strike,
                            target_debit,
                        )[1]
                        if opt_defects:
                            status = "INVALID_GEOMETRY"
                            opt_primary = 0
                            sh_primary = 0

                # 1. Insert/Update Options / Income Trade
                #
                # Defective verticals are NOT skipped here. `and not opt_defects` made the whole
                # insert unreachable for exactly the rows the gate rejects, so a bad structure
                # vanished instead of being recorded as INVALID_GEOMETRY -- invisible to the ledger,
                # to the quarantine counts, and to anyone asking why a candidate vanished.
                if is_income or has_actionable_options:
                    struct_clean = opt_struct.replace("_", " ").upper()
                    strike_label = f" ({long_strike:g}/{short_strike:g})" if (long_strike and short_strike) else ""
                    trade_label = f"{struct_clean}{strike_label}"
                    trade_type_val = "INCOME" if is_income else "OPTIONS"
                    entry_type_val = "INCOME_ENTRY" if is_income else "OPTIONS_ENTRY"
                    status_val = "INCOME" if is_income else status

                    cursor.execute(
                        """
                        INSERT INTO suggested_trades_audit (
                            ticker, date, side, trade_type, trade_structure, trade_label,
                            entry_type, entry_price, entry_zone_low, entry_zone_high,
                            tactical_stop, target_1, target_2, options_expiration,
                            long_strike, short_strike, target_debit, max_profit, max_loss,
                            last_price, distance_to_entry_pct, status, is_primary, created_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?
                        )
                        ON CONFLICT(ticker, date, trade_type, trade_structure) DO UPDATE SET
                            side = excluded.side,
                            trade_label = excluded.trade_label,
                            entry_type = excluded.entry_type,
                            entry_price = excluded.entry_price,
                            entry_zone_low = excluded.entry_zone_low,
                            entry_zone_high = excluded.entry_zone_high,
                            tactical_stop = excluded.tactical_stop,
                            target_1 = excluded.target_1,
                            target_2 = excluded.target_2,
                            options_expiration = excluded.options_expiration,
                            long_strike = excluded.long_strike,
                            short_strike = excluded.short_strike,
                            target_debit = excluded.target_debit,
                            max_profit = excluded.max_profit,
                            max_loss = excluded.max_loss,
                            last_price = excluded.last_price,
                            distance_to_entry_pct = excluded.distance_to_entry_pct,
                            status = CASE
                                WHEN excluded.status = 'INVALID_GEOMETRY' THEN 'INVALID_GEOMETRY'
                                WHEN suggested_trades_audit.status IN ('TARGET_HIT','COMPLETED','RECOVERY_EXIT','TIME_EXIT','STOP_BREACHED','STOPPED','GAP_STOP','IN_TRADE')
                                    THEN suggested_trades_audit.status
                                ELSE excluded.status
                            END,
                            is_primary = excluded.is_primary
                        """,
                        (
                            ticker, date_val, side, trade_type_val, opt_struct.upper(), trade_label,
                            entry_type_val, entry_price, entry_low, entry_high,
                            tactical_stop, target_1, target_2, opt_exp,
                            long_strike, short_strike, target_debit, max_profit, max_loss,
                            last_price, dist_pct, status_val, opt_primary, _now_iso(),
                        ),
                    )
                    synced_count += 1
                    if opt_defects:
                        # Recorded and flagged, with the reasons on the row itself, rather than
                        # silently never inserted.
                        cursor.execute(
                            "UPDATE suggested_trades_audit SET outcome_notes = ? "
                            "WHERE ticker = ? AND date = ? AND trade_structure = ?",
                            (
                                "QUARANTINED: " + " | ".join(opt_defects),
                                ticker, date_val, opt_struct.upper(),
                            ),
                        )
                        rejected_geometry.append(f"{ticker} {opt_struct}")

                # 2. Insert/Update Equity Shares Trade
                if is_shares_actionable:
                    sh_label = f"EQUITY SHARES ({sh_entry_type.replace('_', ' ')})"
                    cursor.execute(
                        """
                        INSERT INTO suggested_trades_audit (
                            ticker, date, side, trade_type, trade_structure, trade_label,
                            entry_type, entry_price, entry_zone_low, entry_zone_high,
                            tactical_stop, target_1, target_2, options_expiration,
                            long_strike, short_strike, target_debit, max_profit, max_loss,
                            last_price, distance_to_entry_pct, status, is_primary, created_at
                        ) VALUES (
                            ?, ?, ?, 'EQUITY', 'SHARES', ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, NULL,
                            NULL, NULL, NULL, NULL, NULL,
                            ?, ?, ?, ?, ?
                        )
                        ON CONFLICT(ticker, date, trade_type, trade_structure) DO UPDATE SET
                            side = excluded.side,
                            trade_label = excluded.trade_label,
                            entry_type = excluded.entry_type,
                            entry_price = excluded.entry_price,
                            entry_zone_low = excluded.entry_zone_low,
                            entry_zone_high = excluded.entry_zone_high,
                            tactical_stop = excluded.tactical_stop,
                            target_1 = excluded.target_1,
                            target_2 = excluded.target_2,
                            last_price = excluded.last_price,
                            distance_to_entry_pct = excluded.distance_to_entry_pct,
                            status = CASE
                                WHEN excluded.status = 'INVALID_GEOMETRY' THEN 'INVALID_GEOMETRY'
                                WHEN suggested_trades_audit.status IN ('TARGET_HIT','COMPLETED','RECOVERY_EXIT','TIME_EXIT','STOP_BREACHED','STOPPED','GAP_STOP','IN_TRADE')
                                    THEN suggested_trades_audit.status
                                ELSE excluded.status
                            END,
                            is_primary = excluded.is_primary
                        """,
                        (
                            ticker, date_val, side, sh_label,
                            sh_entry_type, entry_price, entry_low, entry_high,
                            tactical_stop, target_1, target_2,
                            last_price, dist_pct, status, sh_primary, _now_iso(),
                        ),
                    )
                    synced_count += 1

                # 3. Options-menu tiers + ticket alternative -- the contract engine's
                # real suggested vehicles, which the legacy options_plan path above
                # never saw. One row per structure, flagged paper for the tiers the
                # menu itself labels as unproven ideas.
                om = raw.get("options_menu") or {}
                alt = raw.get("option_alternative") or (raw.get("ticket") or {}).get("option_alternative") or {}
                menu_items = [
                    (tier, om[tier]) for tier in
                    ("tactical_spread", "leaps", "income_or_csp", "covered_call", "weekly_covered_call")
                    if isinstance(om.get(tier), dict)
                    and str(om[tier].get("structure") or "").upper() not in ("", "NONE")
                ]
                if isinstance(alt, dict) and str(alt.get("structure") or "").upper() not in ("", "NONE"):
                    menu_items.append(("option_alternative", alt))
                try:
                    _dw_p = raw.get("datawindow") or {}
                    em_pct = float(raw.get("em_pct") or _dw_p.get("Exp Move Pct 21b") or 0.0) or None
                except (TypeError, ValueError):
                    em_pct = None
                _seen_structs: set = set()
                for tier, m in menu_items:
                    mstruct = str(m.get("structure") or "").upper()
                    m_income = mstruct in _CREDIT_STRUCTS or mstruct == "COVERED_CALL"
                    m_long = float(m.get("long_strike") or 0.0)
                    m_short = float(m.get("short_strike") or 0.0)
                    m_px = float(m.get("mid_debit") or m.get("target_debit")
                                 or m.get("mid_credit") or 0.0)
                    if m_px <= 0 and m.get("cost_usd"):
                        m_px = float(m["cost_usd"]) / 100.0
                    m_maxp = float(m.get("max_profit") or 0.0)
                    m_maxl = float(m.get("max_loss") or m.get("cost_usd") or 0.0)
                    m_exp = str(m.get("expiration") or "")
                    m_defects: List[str] = []
                    if m_long > 0 and m_short > 0:
                        from src.logic.strike_validator import validate_spread_geometry
                        # Drift is judged against the live spot, never the pullback limit: passing
                        # entry_price inflated the apparent strike distance and quarantined valid
                        # high-beta spreads. The plan's own target widens the short-leg band.
                        m_defects = validate_spread_geometry(
                            mstruct, last_price or entry_price, m_long, m_short, m_px,
                            exp_move_pct=float(em_pct or 0.0) or None,
                            target=target_1 or None)[1]
                    m_status = "INVALID_GEOMETRY" if m_defects else ("INCOME" if m_income else status)
                    m_primary = opt_primary if tier in ("tactical_spread", "option_alternative") else 0
                    m_label = f"{mstruct.replace('_', ' ')}"
                    if m_long and m_short:
                        m_label += f" ({m_long:g}/{m_short:g})"
                    elif m_short:
                        m_label += f" ({m_short:g})"
                    elif m_long:
                        m_label += f" ({m_long:g})"
                    # Give LEAPS its own clean structure name so tactical_spread and leaps never
                    # collide on UNIQUE(ticker, date, trade_type, trade_structure) or emit ugly suffixes.
                    if tier == "leaps" and mstruct in ("LONG_CALL", "LONG_PUT"):
                        m_key = "LEAPS_CALL" if mstruct == "LONG_CALL" else "LEAPS_PUT"
                    else:
                        m_key = mstruct if mstruct not in _seen_structs else f"{mstruct}_{tier.upper()}"
                    _seen_structs.add(m_key)
                    # Actionable / ENTER* directional options are entered immediately at market/next-open
                    # (not waiting on an underlying share pullback that may never print).
                    verdict_up = str(t.get("verdict") or raw.get("verdict") or "").upper()
                    opt_immed = bool(m.get("actionable")) or verdict_up.startswith("ENTER")
                    m_etype = "INCOME_ENTRY" if m_income else ("NEXT_OPEN" if opt_immed else "OPTIONS_ENTRY")
                    cursor.execute(
                        """
                        INSERT INTO suggested_trades_audit (
                            ticker, date, side, trade_type, trade_structure, trade_label,
                            entry_type, entry_price, entry_zone_low, entry_zone_high,
                            tactical_stop, target_1, target_2, options_expiration,
                            long_strike, short_strike, target_debit, max_profit, max_loss,
                            last_price, distance_to_entry_pct, status, is_primary, vehicle_tier, created_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?
                        )
                        ON CONFLICT(ticker, date, trade_type, trade_structure) DO UPDATE SET
                            side = excluded.side,
                            trade_label = excluded.trade_label,
                            entry_type = excluded.entry_type,
                            entry_price = excluded.entry_price,
                            entry_zone_low = excluded.entry_zone_low,
                            entry_zone_high = excluded.entry_zone_high,
                            tactical_stop = excluded.tactical_stop,
                            target_1 = excluded.target_1,
                            target_2 = excluded.target_2,
                            options_expiration = excluded.options_expiration,
                            long_strike = excluded.long_strike,
                            short_strike = excluded.short_strike,
                            target_debit = excluded.target_debit,
                            max_profit = excluded.max_profit,
                            max_loss = excluded.max_loss,
                            last_price = excluded.last_price,
                            distance_to_entry_pct = excluded.distance_to_entry_pct,
                            status = CASE
                                WHEN excluded.status = 'INVALID_GEOMETRY' THEN 'INVALID_GEOMETRY'
                                WHEN suggested_trades_audit.status IN ('TARGET_HIT','COMPLETED','RECOVERY_EXIT','TIME_EXIT','STOP_BREACHED','STOPPED','GAP_STOP','IN_TRADE')
                                    THEN suggested_trades_audit.status
                                ELSE excluded.status
                            END,
                            is_primary = excluded.is_primary
                        """,
                        (
                            ticker, date_val, side,
                            "INCOME" if m_income else "OPTIONS", m_key, m_label,
                            m_etype,
                            entry_price, entry_low, entry_high,
                            tactical_stop, target_1, target_2, m_exp,
                            m_long or None, m_short or None, m_px or None,
                            m_maxp or None, m_maxl or None,
                            last_price, dist_pct, m_status, m_primary, tier, _now_iso(),
                        ),
                    )
                    synced_count += 1
                    if m_defects:
                        cursor.execute(
                            "UPDATE suggested_trades_audit SET outcome_notes = ? "
                            "WHERE ticker = ? AND date = ? AND trade_structure = ?",
                            ("QUARANTINED: " + " | ".join(m_defects), ticker, date_val, m_key),
                        )
                        rejected_geometry.append(f"{ticker} {mstruct}")
                    if m_key in ("LEAPS_CALL", "LEAPS_PUT"):
                        # Clean up any pre-rename duplicate where the same LEAPS leg was stored as LONG_CALL/LONG_PUT.
                        cursor.execute(
                            "DELETE FROM suggested_trades_audit WHERE ticker = ? AND date = ? "
                            "AND trade_structure = ? AND COALESCE(vehicle_tier, '') = '' "
                            "AND ABS(COALESCE(long_strike, 0) - ?) < 1e-6 AND COALESCE(options_expiration, '') = ?",
                            (ticker, date_val, mstruct, m_long, m_exp),
                        )

                # 4. Layered tranches -> one LAYERED_L<n> row per limit/market rung so
                # each fill level gets its own lifecycle, alert and R accounting.
                # IMPORTANT: use layers["stop"] / layers["target_1"] (e.g. EW $95.67 below $98.40-$97.68
                # rungs), NEVER the outer SHARES tactical_stop ($99.81, which sat ABOVE the limit rungs!).
                layers_obj = sp.get("layers") or {}
                l_stop = float(layers_obj.get("stop") or tactical_stop or 0.0)
                l_t1 = float(layers_obj.get("target_1") or target_1 or 0.0)
                max_tr_n = 0
                for tr in (layers_obj.get("tranches") or []):
                    try:
                        tn = int(tr.get("n") or 0)
                        tpx = float(tr.get("price") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if tn <= 0 or tpx <= 0:
                        continue
                    max_tr_n = max(max_tr_n, tn)
                    ttype = str(tr.get("type") or "LIMIT").upper()
                    tstruct = f"LAYERED_L{tn}"
                    tr_st = str(tr.get("status") or "ARMED").upper()
                    tpx_eff = float(tr.get("fill_price") or tpx) if tr_st == "FILLED" else tpx
                    tlabel = f"LAYER {tn} {ttype} @ {tpx_eff:.2f} ({int(tr.get('shares') or 0)} sh)"
                    bad_rung = (
                        (side == "LONG" and ((l_stop > 0 and tpx_eff <= l_stop) or (l_t1 > 0 and l_t1 <= tpx_eff)))
                        or (side == "SHORT" and ((l_stop > 0 and tpx_eff >= l_stop) or (l_t1 > 0 and l_t1 >= tpx_eff)))
                    )
                    if tr_st in ("DEFERRED", "CANCELED"):
                        tstatus = "NOT_FILLED"
                    elif tr_st == "FILLED":
                        tstatus = "IN_TRADE"
                    else:
                        tstatus = "INVALID_GEOMETRY" if (geo_reasons or bad_rung) else status
                    tdist = round(((last_price - tpx_eff) / tpx_eff) * 100, 2) if last_price > 0 else None
                    cursor.execute(
                        """
                        INSERT INTO suggested_trades_audit (
                            ticker, date, side, trade_type, trade_structure, trade_label,
                            entry_type, entry_price, entry_zone_low, entry_zone_high,
                            tactical_stop, target_1, target_2, options_expiration,
                            long_strike, short_strike, target_debit, max_profit, max_loss,
                            last_price, distance_to_entry_pct, status, is_primary, created_at
                        ) VALUES (
                            ?, ?, ?, 'EQUITY', ?, ?,
                            ?, ?, ?, ?,
                            ?, ?, ?, NULL,
                            NULL, NULL, NULL, NULL, NULL,
                            ?, ?, ?, 0, ?
                        )
                        ON CONFLICT(ticker, date, trade_type, trade_structure) DO UPDATE SET
                            side = excluded.side,
                            trade_label = excluded.trade_label,
                            entry_type = excluded.entry_type,
                            entry_price = excluded.entry_price,
                            entry_zone_low = excluded.entry_zone_low,
                            entry_zone_high = excluded.entry_zone_high,
                            tactical_stop = excluded.tactical_stop,
                            target_1 = excluded.target_1,
                            target_2 = excluded.target_2,
                            last_price = excluded.last_price,
                            distance_to_entry_pct = excluded.distance_to_entry_pct,
                            status = CASE WHEN excluded.status = 'INVALID_GEOMETRY' THEN 'INVALID_GEOMETRY'
                                          WHEN suggested_trades_audit.status = 'INVALID_GEOMETRY' AND excluded.status != 'INVALID_GEOMETRY' THEN excluded.status
                                          ELSE suggested_trades_audit.status END
                        """,
                        (
                            ticker, date_val, side, tstruct, tlabel,
                            "MARKET_STARTER" if ttype == "MARKET" else "LIMIT",
                            tpx, tpx, tpx,
                            l_stop, l_t1, target_2,
                            last_price, tdist, tstatus, _now_iso(),
                        ),
                    )
                    synced_count += 1
                if max_tr_n > 0:
                    cursor.execute(
                        "DELETE FROM suggested_trades_audit WHERE ticker = ? AND date = ? "
                        "AND trade_structure LIKE 'LAYERED_L%' AND status = 'STALKING' "
                        "AND CAST(SUBSTR(trade_structure, 10) AS INTEGER) > ?",
                        (ticker, date_val, max_tr_n),
                    )

            # Every watch target must be accounted for in the audit table: a dossier whose levels fail
            # geometry (or that carries none) records an explicit NO_PLAN row instead of vanishing.
            _scope_sql = " AND UPPER(w.ticker) = ?" if scope else ""
            cursor.execute(
                f"""
                INSERT OR IGNORE INTO suggested_trades_audit (
                    ticker, date, side, trade_type, trade_structure, trade_label, entry_type,
                    entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1, target_2,
                    status, is_primary, outcome_notes, created_at
                )
                SELECT w.ticker, w.date, COALESCE(w.side, 'LONG'), 'NONE', 'NO_PLAN', 'No tracked vehicle',
                       'NO_ENTRY', w.entry_zone_high, w.entry_zone_low, w.entry_zone_high,
                       w.tactical_stop, w.target_1, w.target_2,
                       CASE WHEN COALESCE(w.status, '') = 'SKIPPED_NO_PLAN' THEN 'NOT_FILLED' ELSE 'STALKING' END,
                       1, 'audit placeholder: no tradeable geometry', ?
                FROM watch_targets w
                WHERE NOT EXISTS (SELECT 1 FROM suggested_trades_audit a WHERE a.ticker = w.ticker){_scope_sql}
                """,
                ((_now_iso(), scope) if scope else (_now_iso(),)),
            )
            # A placeholder is only a marker, never a trade: drop it the moment a real vehicle exists
            # on the SAME (ticker, date) so historical skip dates stay accounted for.
            cursor.execute(
                "DELETE FROM suggested_trades_audit WHERE trade_type = 'NONE' AND EXISTS ("
                "  SELECT 1 FROM suggested_trades_audit b"
                "  WHERE b.ticker = suggested_trades_audit.ticker AND b.date = suggested_trades_audit.date"
                "    AND b.trade_type != 'NONE')"
            )
            conn.commit()
            if rejected_geometry:
                logger.warning(
                    "%d vertical(s) quarantined for impossible geometry: %s",
                    len(rejected_geometry), ", ".join(rejected_geometry[:5]),
                )
            return synced_count


_LAST_HEAVY_BACKFILL_TS: float = 0.0


def evaluate_all_suggested_trades(refresh_quotes: bool = False, window: int = 100) -> Dict[str, Any]:
    """
    On-demand calculation and persistent DB update for all suggested trades.
    Computes exact dollar PnL, ROC %, and outcome notes for each trade,
    persisting results to SQLite.
    """
    global _LAST_HEAVY_BACKFILL_TS
    # 0. Persist latest empirical rule & vehicle measurement verdicts into SQLite `empirical_rule_registry`
    try:
        from src.tracking.forward_log import sync_empirical_registry_to_db
        sync_empirical_registry_to_db()
    except Exception:
        pass

    # 1. Throttle heavy filesystem report-menu backfill & vertical revalidation to once per 15m (or explicit refresh)
    now_bf = time.time()
    run_heavy_maint = refresh_quotes or ((now_bf - _LAST_HEAVY_BACKFILL_TS) >= 900.0)
    if run_heavy_maint:
        _LAST_HEAVY_BACKFILL_TS = now_bf
        try:
            from src import config as _cfg
            if str(getattr(__import__("src.tracking.watch_manager", fromlist=["DB_PATH"]), "DB_PATH", "")) == str(_cfg.research_watch_db_path()):
                backfill_missing_report_menus()
        except Exception as _e_sr:
            logger.debug(f"backfill_missing_report_menus notice: {_e_sr}")
    sync_suggested_trades_from_watch_targets()
    if run_heavy_maint:
        revalidate_impossible_verticals()

    # Also evaluate append-only suggestions ledger
    try:
        from src.tracking.suggestion_scorer import evaluate_all_suggestions
        evaluate_all_suggestions()
    except Exception as e_sugg:
        logger.debug(f"evaluate_all_suggestions notice: {e_sugg}")

    eval_time = _now_iso()
    today_str = eval_time[:10]

    # Snapshot the rows under the lock, then release it. Bar fetches and option-chain HTTP calls
    # used to run inside _db_lock (a measured 69s hold on 467 rows); they now run unlocked and the
    # writes land in one short transaction at the end.
    with _db_lock:
        with _get_connection() as conn:
            rows = [dict(r) for r in conn.cursor().execute(
                "SELECT * FROM suggested_trades_audit ORDER BY date DESC, ticker ASC").fetchall()]
            try:
                atr_map = {(r[0], r[1]): r[2] for r in conn.cursor().execute(
                    "SELECT ticker, date, atr_at_signal FROM suggestions WHERE atr_at_signal IS NOT NULL").fetchall()}
                lane_map = {
                    (r[0], r[1]): str(r[2] or "")
                    for r in conn.cursor().execute(
                        "SELECT ticker, date, setup_lane FROM suggestions WHERE setup_lane IS NOT NULL "
                        "ORDER BY CASE WHEN gate_status = 'PASS' THEN 1 ELSE 0 END ASC"
                    ).fetchall()
                }
            except sqlite3.OperationalError:
                # A minimal test DB may not carry the suggestions ledger; the ATR/lane are optional.
                atr_map = {}
                lane_map = {}

    _quote_memo: Dict[tuple, tuple] = {}
    TERMINAL = ("TARGET_HIT", "COMPLETED", "STOP_BREACHED", "STOPPED", "GAP_STOP", "TIME_EXIT", "RECOVERY_EXIT")

    def _expired(expiry, frozen_mid) -> bool:
        """An expired contract with no frozen mark cannot be priced live: skip all four providers."""
        e = str(expiry or "")[:10]
        return bool(e) and e < today_str and frozen_mid is None

    # Pre-warm unique active (ticker, expiry) option legs concurrently with strict 4s timeout (never 60s+ sequential!)
    _active_opt_keys = sorted({
        (str(t.get("ticker") or "").upper(), str(t.get("options_expiration") or "")[:10])
        for t in rows
        if (t.get("trade_type") or "").upper() in ("OPTIONS", "INCOME")
        and (t.get("status") or "").upper() not in (*TERMINAL, "INVALID_GEOMETRY", "NOT_FILLED", "EXPIRED", "MISSED_RUNAWAY")
        and str(t.get("options_expiration") or "")[:10] >= today_str
        and not t.get("exit_option_mid")
    })
    if _active_opt_keys and not os.getenv("PYTEST_CURRENT_TEST"):
        import concurrent.futures as _cf_opt
        from src.clients.options_client import get_option_legs as _gol

        _opool = _cf_opt.ThreadPoolExecutor(max_workers=8)
        try:
            _futs = [_opool.submit(_gol, tk, exp, 120) for tk, exp in _active_opt_keys[:80]]
            for _f in _futs:
                try:
                    _f.result(timeout=4.0)
                except Exception:
                    pass
        finally:
            _opool.shutdown(wait=False, cancel_futures=True)

    def _net_cached(ticker: str, expiry, long_k: float, short_k: float, struct: str):
        e_str = str(expiry or "")[:10]
        if e_str and e_str < today_str:
            return None, None
        key = (ticker, e_str, float(long_k or 0), float(short_k or 0), str(struct or ""))
        if key not in _quote_memo:
            _quote_memo[key] = _option_structure_net(ticker, expiry, long_k, short_k, struct)
        return _quote_memo[key]

    # Warm daily OHLC bars once via batch Alpaca REST (<1s for 400 tickers); DO NOT follow up with
    # 400 individual _warm_bars calls that fall through to 2.5s yfinance timeouts on unbatchable symbols!
    live_tickers = {t["ticker"] for t in rows if t.get("ticker") and (t.get("status") or "").upper() != "INVALID_GEOMETRY"}
    if live_tickers and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from datetime import timedelta as _td_b
            from src.tracking.execution_validator import prefetch_bars_batch

            prefetch_bars_batch(list(live_tickers)[:400], (datetime.now() - _td_b(days=120)).strftime("%Y-%m-%d"))
        except Exception:
            pass
    # Count LAYERED_L* rungs per (ticker, date) so each 1/N tranche carries 1/N of the position's 1R budget
    # instead of triple-counting a single 3-tranche stop-out as -3.00R!
    layer_rung_counts: Dict[Tuple[str, str], int] = {}
    for _rt in rows:
        if str(_rt.get("trade_structure") or "").upper().startswith("LAYERED_L"):
            _rk = ((_rt.get("ticker") or "").upper(), str(_rt.get("date") or "")[:10])
            layer_rung_counts[_rk] = layer_rung_counts.get(_rk, 0) + 1

    updates: List[tuple] = []

    for t in rows:
        row_id = t["id"]
        if str(t.get("mark_provider") or "").lower() == "condor_live":
            continue
        trade_type = (t.get("trade_type") or "EQUITY").upper()
        struct = _base_struct(t.get("trade_structure") or "SHARES")
        side = (t.get("side") or "LONG").upper()
        status = (t.get("status") or "STALKING").upper()
        if status == "INVALID_GEOMETRY":
            if t.get("r_multiple") is not None or float(t.get("dollar_pnl") or 0.0) != 0.0 or (trade_type == "EQUITY" and t.get("exit_date") is not None):
                updates.append(("INVALID_GEOMETRY", None, t.get("outcome_notes") or "QUARANTINED",
                                eval_time, 0.0, 0.0, 0.0, None, None, "INVALID_GEOMETRY", None, None, None, None, row_id))
            continue
        if trade_type == "NONE":
            if status == "NO_QUOTE":
                updates.append(("STALKING", None, "No trade plan (CASH_SKIP / watch-only)",
                                eval_time, 0.0, 0.0, 0.0, None, None, "STALKING", None, None, None, None, row_id))
            continue
        spot = float(t.get("last_price") or 0.0)
        # Always prefer the latest closed bar close from warm bar cache so last_price is never frozen on a week-old quote
        if not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from datetime import timedelta as _td_sp
                from src.tracking.execution_validator import get_bars_since_date as _gbsd

                _b_fb = _gbsd(t["ticker"], (datetime.now() - _td_sp(days=15)).strftime("%Y-%m-%d"), allow_network=False)
                if _b_fb is not None and not _b_fb.empty:
                    _c_col = next((c for c in _b_fb.columns if str(c).lower() == "close"), None)
                    if _c_col is not None and float(_b_fb[_c_col].iloc[-1] or 0.0) > 0:
                        spot = float(_b_fb[_c_col].iloc[-1])
            except Exception:
                pass

        entry = float(t.get("entry_price") or 0.0)
        entry_low = float(t.get("entry_zone_low") or 0.0)
        entry_high = float(t.get("entry_zone_high") or 0.0)
        stop = float(t.get("tactical_stop") or 0.0)
        t1 = float(t.get("target_1") or 0.0)
        dist_pct = float(t.get("distance_to_entry_pct") or 0.0)

        max_prof = float(t.get("max_profit") or 0.0)
        max_loss = float(t.get("max_loss") or 0.0)
        long_k = float(t.get("long_strike") or 0.0)
        short_k = float(t.get("short_strike") or 0.0)
        debit = float(t.get("target_debit") or 0.0)

        dollar_pnl = 0.0
        roc_pct = 0.0
        notes = ""
        fill_date = None
        fill_price = None
        exit_date = None
        exit_mid = None
        mark_provider = None
        frozen_mid = t.get("exit_option_mid")
        frozen_prov = t.get("mark_provider")

        is_options = (trade_type == "OPTIONS")
        is_income = (trade_type == "INCOME")

        # Quarantine impossible stored geometries before scoring (e.g. upside-down equity entry<=stop,
        # missing strikes/expiration, <=$0.10 garbage debit like RBRK +9R, or $5 strike on $90 MRVL).
        ref_ep = entry or entry_high or entry_low
        if trade_type == "EQUITY" and ref_ep > 0 and stop > 0:
            if (side == "LONG" and ref_ep <= stop) or (side == "SHORT" and ref_ep >= stop):
                updates.append(("INVALID_GEOMETRY", None, f"QUARANTINED: {side} entry ${ref_ep:.2f} vs stop ${stop:.2f}",
                                eval_time, 0.0, 0.0, 0.0, None, None, "INVALID_GEOMETRY", None, None, None, None, row_id))
                continue
        if is_options:
            bad_opt = []
            if struct not in _CREDIT_STRUCTS and 0.0 < debit <= 0.10:
                bad_opt.append(f"implausible debit ${debit:.2f}")
            if spot > 20.0 and 0.0 < long_k < 0.25 * spot:
                bad_opt.append(f"strike ${long_k:.2f} < 25% of spot ${spot:.2f}")
            if bad_opt:
                updates.append(("INVALID_GEOMETRY", None, "QUARANTINED: " + "; ".join(bad_opt),
                                eval_time, 0.0, 0.0, 0.0, None, None, "INVALID_GEOMETRY", None, None, None, None, row_id))
                continue

        from src.logic.actionable_gate import BOTTOM_FISH_HOLD_BARS, BOTTOM_FISH_LANES, MEAN_REVERSION_LANES, MEAN_REVERSION_MAX_BARS
        from src.tracking.execution_validator import evaluate_setup_lifecycle
        e_type = str(t.get("entry_type") or "LIMIT").upper()
        bo_lvl = float(t.get("breakout_level") or 0.0)
        s_lane = lane_map.get((t.get("ticker"), t.get("date")), "").upper().strip()
        hold_bars = MEAN_REVERSION_MAX_BARS if s_lane in MEAN_REVERSION_LANES else (BOTTOM_FISH_HOLD_BARS if s_lane in BOTTOM_FISH_LANES else 21)
        # A defined-risk vertical's loss is capped by its strikes, not by the underlying's intraday
        # wick: 56% of stopped equity longs bounced straight back. Score it on the daily close and on
        # the spread's own max loss. Swing shares get the measured two-stage exit (50% at +1.5R).
        is_leaps = bool(
            is_options
            and ("LEAPS" in str(t.get("trade_structure") or "").upper()
                 or str(t.get("vehicle_tier") or "").lower() == "leaps")
        )
        is_dr_vertical = bool(
            is_options and long_k > 0 and short_k > 0 and max_loss > 0
            and struct in ("BULL_CALL_SPREAD", "BEAR_PUT_SPREAD", "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD",
                           "LONG_CALL", "LONG_PUT")
        )
        is_debit_dr = bool(
            (is_dr_vertical or is_leaps)
            and struct not in _CREDIT_STRUCTS
        )
        is_0dte_idx = str(t.get("vehicle_tier") or "").lower() == "index_0dte"
        use_close_only_stop = bool(is_dr_vertical or is_leaps or (trade_type == "EQUITY" and s_lane not in MEAN_REVERSION_LANES))
        eval_res = evaluate_setup_lifecycle(
            ticker=t["ticker"],
            setup_date=t.get("date") or "",
            side="LONG" if side == "NEUTRAL" else side,
            entry_type=e_type,
            entry_low=entry_low,
            entry_high=entry_high,
            breakout_level=bo_lvl,
            # Defined-risk DEBIT verticals, LEAPS, & neutral Iron Condors have strike-capped max loss:
            # do NOT stop them out early on an underlying equity stop.
            stop_loss=0.0 if (is_debit_dr or struct == "IRON_CONDOR") else stop,
            target_1=t1,
            target_2=float(t.get("target_2") or 0.0),
            live_price=spot,
            current_status=status,
            max_holding_bars=90 if is_leaps else hold_bars,
            skip_setup_bar=False if is_0dte_idx else True,
            setup_lane=s_lane or None,
            # Swing shares & defined-risk spreads use daily-close stops (with -1.5R intraday circuit breaker
            # on shares) so 10-minute wick stop-hunts don't shake out winners like WAB/KMI before V-rebounds.
            close_only_stop=use_close_only_stop,
            catastrophic_r=1.5 if (trade_type == "EQUITY" and s_lane not in MEAN_REVERSION_LANES) else None,
            scale_at_r=None if (is_options or is_income or s_lane in MEAN_REVERSION_LANES) else 1.5,
        )
        status = eval_res["status"]
        if eval_res["was_filled"] and entry <= 0:
            entry = eval_res["fill_price"]

        r_mult: Optional[float] = None
        fill_val = float(eval_res.get("fill_price") or entry or 0.0)
        if fill_val > 0 and stop > 0:
            risk_amt = (fill_val - stop) if side == "LONG" else (stop - fill_val)
            if risk_amt <= 0:
                risk_amt = None
        else:
            risk_amt = None

        is_cc_overwrite = is_income and struct.startswith("COVERED_CALL")
        was_filled = is_cc_overwrite or bool(eval_res.get("was_filled")) or (str(t.get("status") or "").upper() == "IN_TRADE")
        if was_filled:
            fill_date = eval_res.get("fill_date") or t.get("fill_date")
            _ev_fp = float(eval_res.get("fill_price") or 0.0)
            fill_price = _ev_fp if _ev_fp > 0 else (float(t.get("fill_price") or 0.0) or (entry if entry > 0 else None))
        if was_filled and status in ("IN_TRADE", "IN_ZONE") and not is_dr_vertical and not is_leaps and not is_income and spot > 0:
            if not use_close_only_stop and stop > 0 and ((side == "LONG" and spot <= stop) or (side == "SHORT" and spot >= stop)):
                status = "STOP_BREACHED"
                eval_res["exit_price"] = stop
                exit_date = exit_date or today_str
            elif t1 > 0 and ((side == "LONG" and spot >= t1) or (side == "SHORT" and spot <= t1)):
                status = "TARGET_HIT"
                eval_res["exit_price"] = t1
                exit_date = exit_date or today_str
        if was_filled and eval_res.get("r_scaled") is not None and float(eval_res["r_scaled"]) >= 0.1 and status in ("STOP_BREACHED", "STOPPED"):
            status = "COMPLETED"
        if was_filled and status in TERMINAL and not exit_date:
            exit_date = eval_res.get("exit_date")
        exit_px = eval_res.get("exit_price")
        if exit_px is None or exit_px <= 0:
            exit_px = t1 if status in ("TARGET_HIT", "COMPLETED") else stop

        if is_income:
            # Short premium: the entry value is the credit received. The lifecycle is credit
            # capture, not an equity stop: +50% captured closes the trade, a doubled buyback or an
            # underlying stop breach is the loss. A closed row keeps its frozen exit mark.
            credit = debit if debit > 0 else (max_prof / _MULTIPLIER if max_prof > 0 else 0.0)
            if status in TERMINAL and frozen_mid is not None:
                buyback, provider = float(frozen_mid), (frozen_prov or "frozen")
            elif str(t.get("options_expiration") or "")[:10] and str(t.get("options_expiration"))[:10] < today_str:
                # Expired short premium: intrinsic settlement at the EXPIRY-DAY close (0 when OTM, >0 when ITM),
                # or None if the plan never filled / the close is unavailable. A stale frozen mark on a row that
                # never reached a terminal status must not keep it unpriced forever, so frozen_mid is ignored here.
                settle_px = None if not was_filled else _expiry_close(t["ticker"], t.get("options_expiration"))
                if settle_px is None and was_filled and status in TERMINAL and exit_px and exit_px > 0:
                    settle_px = exit_px
                if not was_filled:
                    buyback, provider = None, "expired"
                elif settle_px is None:
                    buyback, provider = None, "no-expiry-close"
                else:
                    if struct == "IRON_CONDOR" and settle_px > 0 and long_k > 0 and short_k > 0:
                        # long_k = put_short_strike, short_k = call_short_strike; symmetric wing from credit + max_loss
                        w_ic = round((max_loss / _MULTIPLIER) + credit, 2) if max_loss > 0 else (2.0 if t["ticker"] == "IWM" else 5.0)
                        p_intr = max(0.0, long_k - settle_px) - max(0.0, (long_k - w_ic) - settle_px)
                        c_intr = max(0.0, settle_px - short_k) - max(0.0, settle_px - (short_k + w_ic))
                        buyback, provider = round(max(0.0, p_intr + c_intr), 2), "expired"
                    elif settle_px > 0 and short_k > 0:
                        is_call_inc = "CALL" in struct
                        s_intr = max(0.0, (settle_px - short_k) if is_call_inc else (short_k - settle_px))
                        l_intr = (max(0.0, (settle_px - long_k) if is_call_inc else (long_k - settle_px))
                                  if long_k > 0 else 0.0)
                        buyback, provider = round(max(0.0, s_intr - l_intr), 2), "expired"
                    else:
                        buyback, provider = 0.0, "expired"
            else:
                net_now, provider = _net_cached(t["ticker"], t.get("options_expiration"), long_k, short_k, struct)
                buyback = -net_now if net_now is not None else None
            if not was_filled:
                status = "STALKING" if status not in ("NOT_FILLED", "MISSED_RUNAWAY", "INVALIDATED", "GAP_STOP") else status
                r_mult = None
                dollar_pnl = 0.0
                notes = f"Income {status}: awaiting underlying zone entry (never filled)"
            elif buyback is not None and credit > 0:
                gain = credit - buyback
                captured = round(100.0 * gain / credit, 1) if credit else 0.0
                btc_pct = 75.0 if is_cc_overwrite else 50.0
                if captured >= btc_pct:
                    status = "TARGET_HIT"
                elif captured <= -100.0 or (status in ("STOP_BREACHED", "STOPPED", "GAP_STOP") and captured < 0):
                    status = "STOP_BREACHED"
                elif provider == "expired":
                    # Held to expiry: settle cleanly instead of leaving a dead contract IN_TRADE forever.
                    status = "TARGET_HIT" if gain > 0 else "STOP_BREACHED"
                else:
                    status = "IN_TRADE"
                dollar_pnl = round(gain * _MULTIPLIER, 2)
                if long_k > 0 and max_loss > 0:
                    risk_ps = max_loss / _MULTIPLIER
                else:
                    risk_ps = credit if credit > 0 else None
                r_mult = round(gain / risk_ps, 2) if risk_ps else None
                notes = (f"Income {status}: credit {credit:.2f} -> buyback {buyback:.2f} "
                         f"({captured:.0f}% captured, mid via {provider})")
                mark_provider = provider
                if status in TERMINAL and frozen_mid is None:
                    exit_date, exit_mid = (str(t.get("options_expiration"))[:10] if provider == "expired" else today_str), buyback
            else:
                status = "IN_TRADE" if was_filled else "STALKING"
                r_mult = None
                notes = ("Income expired unfilled: the plan was never entered" if provider == "expired"
                         else "Income structure: no provider quote; unpriced")
                dollar_pnl = 0.0
        elif was_filled:
            opt_risk_ps = (max_loss / _MULTIPLIER) if max_loss > 0 else debit
            eff_risk = risk_amt if (risk_amt is not None and risk_amt > 0) else (opt_risk_ps if (is_options and opt_risk_ps > 0) else None)
            if eff_risk is not None and eff_risk > 0:
                if status in TERMINAL:
                    px_exit_eff = exit_px if (exit_px and exit_px > 0) else spot
                    gain = (px_exit_eff - fill_val) if side == "LONG" else (fill_val - px_exit_eff)
                    r_mult = round(gain / eff_risk, 2)
                    notes = f"{status}: {r_mult:+.2f}R at ${px_exit_eff:.2f} vs fill ${fill_val:.2f}"
                elif status in ("IN_TRADE", "IN_ZONE"):
                    gain = (spot - fill_val) if side == "LONG" else (fill_val - spot)
                    r_mult = round(gain / eff_risk, 2)
                    notes = f"Active trade: {r_mult:+.2f}R at ${spot:.2f} vs fill ${fill_val:.2f}"
                else:
                    r_mult = None
                    notes = f"{status}: in trade"

                if r_mult is not None:
                    if is_options:
                        if status in TERMINAL and frozen_mid is not None:
                            net_now, provider = float(frozen_mid), (frozen_prov or "frozen")
                        elif _expired(t.get("options_expiration"), frozen_mid):
                            # Expired contract: price it off the plan, never off a dead provider chain.
                            net_now, provider = None, "expired"
                        else:
                            net_now, provider = _net_cached(t["ticker"], t.get("options_expiration"),
                                                            long_k, short_k, struct)
                        is_credit = struct in _CREDIT_STRUCTS
                        if net_now is not None and debit > 0:
                            if is_credit:
                                dollar_pnl = round((debit + net_now) * _MULTIPLIER, 2)
                            else:
                                dollar_pnl = round((net_now - debit) * _MULTIPLIER, 2)
                            notes += f" (mid via {provider})"
                            mark_provider = provider
                            if status in TERMINAL and frozen_mid is None:
                                exit_date, exit_mid = today_str, net_now
                        elif long_k > 0 and short_k > 0:
                            dollar_pnl = _mark_vertical_pnl(
                                struct=struct,
                                mark_spot=exit_px if status in TERMINAL else spot,
                                long_k=long_k,
                                short_k=short_k,
                                debit=debit,
                                exit_px=exit_px,
                                fill_val=fill_val,
                                side=side,
                                max_loss=max_loss,
                                max_profit=max_prof,
                            )
                            notes += " (spread mark)"
                        else:
                            # Single-leg call/put without a live chain quote: mark by delta x underlying move
                            # (floored at intrinsic - debit) instead of assuming a -4% equity stop wipes 100%
                            # of a deep-ITM LEAP or clamping max_prof=0 winners to $0.
                            mark_px = exit_px if (status in TERMINAL and exit_px and exit_px > 0) else spot
                            is_call_leg = "CALL" in struct
                            u_move = (mark_px - fill_val) if is_call_leg else (fill_val - mark_px)
                            raw_tstruct = str(t.get("trade_structure") or "").upper()
                            delta_est = 0.80 if ("LEAPS" in raw_tstruct or (fill_val > 0 and debit >= 0.15 * fill_val)) else 0.55
                            est_pnl = u_move * delta_est * _MULTIPLIER
                            if long_k > 0 and debit > 0 and mark_px > 0:
                                intr = max(0.0, (mark_px - long_k) if is_call_leg else (long_k - mark_px))
                                est_pnl = max(est_pnl, (intr - debit) * _MULTIPLIER)
                            hi_cap = max_prof if max_prof > 0 else float("inf")
                            dollar_pnl = round(max(-max_loss, min(hi_cap, est_pnl)), 2) if max_loss > 0 else round(est_pnl, 2)
                            notes += f" (delta ~{delta_est:.2f} est)"
                        # Settle expired defined-risk debit spreads/LEAPS cleanly at expiry instead of leaving them IN_TRADE forever
                        if is_debit_dr and status in ("IN_TRADE", "IN_ZONE") and _expired(t.get("options_expiration"), frozen_mid):
                            status = "TARGET_HIT" if (dollar_pnl or 0.0) > 0 else "STOP_BREACHED"
                            exit_date = exit_date or str(t.get("options_expiration") or today_str)[:10]
                            notes += " | settled at expiration"
                    else:
                        import re as _re
                        _m_sh = _re.search(r"\((\d+)\s*sh\)", str(t.get("trade_label") or ""))
                        _sh_qty = float(_m_sh.group(1)) if _m_sh and int(_m_sh.group(1)) > 0 else max(1.0, round(500.0 / risk_amt))
                        dollar_pnl = round(r_mult * risk_amt * _sh_qty, 2)
            else:
                r_mult = None
                notes = f"{status} with invalid geometry (risk <= 0)"
        else:
            r_mult = None
            ev_notes = str(eval_res.get("notes") or "")
            if ev_notes.startswith("Not taken:"):
                notes = ev_notes
            elif status in ("INVALIDATED", "GAP_STOP", "NOT_FILLED", "MISSED_RUNAWAY"):
                notes = f"{status} before fill: no R (never filled)"
            else:
                notes = f"Stalking: {dist_pct:+.1f}% from entry zone"

        if spot <= 0 and status not in (*TERMINAL, "INCOME", "NO_QUOTE"):
            status = "NO_QUOTE"
            notes = f"{status}: no live quote available"
            r_mult = None
            # dollar_pnl was computed above from spot=0.0, which for a vertical means "worth zero"
            # -- a fabricated full max loss on a row we simply have no price for. Clear it.
            dollar_pnl = 0.0

        # Defined-risk vertical: take +75% of max profit and never wait for the underlying's T1.
        # The spread's payoff saturates long before a +14% swing target, which is why verticals
        # measured +0.83R / +1.11R while the same theses as shares stopped out.
        if is_dr_vertical and was_filled and dollar_pnl is not None and max_prof > 0:
            if dollar_pnl >= 0.75 * max_prof and status not in ("NO_QUOTE",):
                status = "TARGET_HIT"
                notes = f"TARGET_HIT: +{dollar_pnl / max_prof * 100:.0f}% of max profit (${dollar_pnl:.0f})"
                exit_date = exit_date or today_str
                exit_mid = exit_mid if exit_mid is not None else None

        # r_multiple and dollar_pnl must agree. For a vertical the old code derived r_multiple from
        # the UNDERLYING's point move while dollar_pnl came from the spread, so one row could report
        # r=-1.00 next to $0.00. Derive both from the spread for options rows and say so in the notes.
        # IMPORTANT: never run share/debit-option compute_r on INCOME rows — INCOME already derived
        # both dollar_pnl and r_mult from option credit capture (overwriting caused +$2,820 CSP wins
        # to report -1.00R!).
        if was_filled and r_mult is not None and not is_income:
            row_atr = atr_map.get((t["ticker"], t.get("date")))
            if row_atr is None:
                try:
                    from src.logic.level_validation import _compute_atr14_from_bars
                    row_atr = _compute_atr14_from_bars(t["ticker"], t.get("date"))
                except Exception:
                    row_atr = None

            from src.tracking.r_calculator import compute_r
            unit_tag = "option" if (is_options and debit > 0) else "share"
            px_for_r = exit_px if status in TERMINAL else spot
            r_calc = compute_r(
                unit=unit_tag,
                entry=fill_val,
                exit_px=px_for_r,
                stop=stop,
                side=side,
                atr=row_atr,
                debit=debit if is_options else None,
                dollar_pnl=dollar_pnl if is_options else None,
            )
            if r_calc is not None:
                r_mult = r_calc
            if not is_options and eval_res.get("r_scaled") is not None and status in TERMINAL:
                r_mult = round(float(eval_res["r_scaled"]), 2)
                import re as _re2
                _m_sh2 = _re2.search(r"\((\d+)\s*sh\)", str(t.get("trade_label") or ""))
                _sh_q2 = float(_m_sh2.group(1)) if _m_sh2 and int(_m_sh2.group(1)) > 0 else (max(1.0, round(500.0 / risk_amt)) if risk_amt and risk_amt > 0 else 100.0)
                dollar_pnl = round(r_mult * (risk_amt or 0.0) * _sh_q2, 2)
                if status == "COMPLETED":
                    notes = f"SCALED +1.5R -> BE: {r_mult:+.2f}R net (fill ${fill_val:.2f})"
            if str(t.get("trade_structure") or "").upper().startswith("LAYERED_L") and r_mult is not None:
                n_rungs = max(1, layer_rung_counts.get(((t.get("ticker") or "").upper(), str(t.get("date") or "")[:10]), 1))
                if n_rungs > 1:
                    r_mult = round(float(r_mult) / n_rungs, 2)
                    notes += f" | tranche 1/{n_rungs} of 1R budget"
            if is_options and debit > 0:
                notes += " | R from spread value, not the underlying"

        # The contractual risk unit for a defined-risk vertical is its max loss, and for a long LEAP
        # is its premium paid (debit * 100), not the underlying's tight swing stop distance.
        if is_dr_vertical and was_filled and dollar_pnl is not None and max_loss > 0:
            r_mult = round(dollar_pnl / max_loss, 2)
        elif is_leaps and was_filled and dollar_pnl is not None and debit > 0:
            r_mult = round(dollar_pnl / (debit * _MULTIPLIER), 2)

        if was_filled and dollar_pnl is not None:
            cap_base = (
                max_loss if (is_income and max_loss > 0)
                else ((debit * _MULTIPLIER) if ((is_options or is_income) and debit > 0)
                      else (fill_val * 100.0 if fill_val > 0 else 0.0))
            )
            if cap_base > 0:
                roc_pct = round(dollar_pnl / cap_base * 100.0, 2)

        updates.append((status, r_mult, notes, eval_time, dollar_pnl, roc_pct, round(spot, 4) if spot > 0 else 0.0,
                        fill_date, fill_price, status, exit_date, exit_date, exit_mid, mark_provider, row_id))

    if updates:
        with _db_lock:
            with _get_connection() as conn:
                conn.cursor().executemany(
                    """
                    UPDATE suggested_trades_audit
                    SET status = ?, r_multiple = ?, outcome_notes = ?, evaluated_at = ?, dollar_pnl = ?, roc_pct = ?,
                        last_price = COALESCE(NULLIF(?, 0), last_price),
                        fill_date = ?,
                        fill_price = ?,
                        exit_date = CASE WHEN trade_type = 'EQUITY' OR ? = 'IN_TRADE' THEN ? ELSE COALESCE(exit_date, ?) END,
                        exit_option_mid = COALESCE(exit_option_mid, ?),
                        mark_provider = COALESCE(mark_provider, ?)
                    WHERE id = ?
                    """,
                    updates,
                )
                conn.commit()

    return get_audit_summary(tab="ALL", window=window, _from_evaluate=True)


def backfill_missing_report_menus() -> int:
    """Repair watch_targets rows whose raw_json is empty or whose options_structure is NONE from
    the on-disk report artifacts. A card pre-population path used to write flat columns only, which
    left valid menus (e.g. COLB/FIVE/HQY/MOH/NTRS) stranded inside `reports/<date>/*.json`.

    Also ingests every `reports/<date>/<TICKER>_report.json` that never reached SQLite at all: a
    swing-gate CASH_SKIP dropped the whole dossier, so 42 of 126 researched names had zero tracked
    vehicles. A FAVORABLE 1Y/MULTI_YEAR dossier becomes `LONG_TERM_WATCH` (actionable=0, never PASS).
    """
    from src import config

    rep_root = config.BASE_DIR / "reports"
    fixed = 0
    ingested = 0
    # 1) Snapshot current DB keys under a brief read lock, then release before touching disk.
    with _db_lock:
        with _get_connection() as conn:
            cursor = conn.cursor()
            rows = [dict(r) for r in cursor.execute(
                "SELECT ticker, date, raw_json, options_structure FROM watch_targets").fetchall()]
            have_aud = {(r[0].upper(), str(r[1])[:10]) for r in cursor.execute(
                "SELECT DISTINCT ticker, date FROM suggested_trades_audit WHERE ticker IS NOT NULL AND date IS NOT NULL")}
            try:
                have_sug = {(r[0].upper(), str(r[1])[:10]) for r in cursor.execute(
                    "SELECT DISTINCT ticker, date FROM suggestions WHERE ticker IS NOT NULL AND date IS NOT NULL")}
            except sqlite3.OperationalError:
                have_sug = None

    # 2) Perform ALL disk globbing, JSON parsing, and Black-Scholes math completely UNLOCKED.
    menu_updates: List[tuple] = []
    wt_upserts: List[tuple] = []
    shadow_upserts: List[tuple] = []
    sug_inserts: List[tuple] = []
    aud_sh_inserts: List[tuple] = []
    aud_ph_inserts: List[tuple] = []

    for t in rows:
        ticker, date_str = t["ticker"], (t.get("date") or "")[:10]
        try:
            raw = json.loads(t.get("raw_json") or "{}")
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        has_menu = bool(raw.get("options_menu"))
        struct = str(t.get("options_structure") or "NONE").upper()
        if has_menu and struct not in ("", "NONE"):
            continue
        payload = None
        for cand in (rep_root / date_str / f"{ticker}_watch_levels.json",
                     rep_root / date_str / f"{ticker}_report.json"):
            if cand.exists():
                try:
                    payload = json.loads(cand.read_text(encoding="utf-8"))
                    break
                except Exception:
                    continue
        if not isinstance(payload, dict):
            continue
        menu = payload.get("options_menu") or {}
        if not menu:
            continue
        if not payload.get("shares_plan") and isinstance(payload.get("plan"), dict):
            payload["shares_plan"] = payload["plan"]
        try:
            from src.logic.options_menu import promote_primary_option
            plan = promote_primary_option(menu, side=str(payload.get("side") or "LONG"))
        except Exception:
            plan = {}
        merged = {**payload, **{k: v for k, v in raw.items() if v}}
        merged["options_menu"] = menu
        menu_updates.append((json.dumps(merged, default=str), plan.get("structure") or "NONE",
                             plan.get("summary") or "", ticker))
        fixed += 1

    known_dates = {(r["ticker"] or "").upper(): (r.get("date") or "")[:10] for r in rows}
    all_reports = sorted(rep_root.glob("*/*_report.json"))
    for rep in all_reports:
        tk = rep.name.replace("_report.json", "").upper()
        rep_d = rep.parent.name[:10]
        if tk in known_dates and rep_d <= known_dates[tk]:
            continue
        try:
            payload = json.loads(rep.read_text(encoding="utf-8"))
        except Exception:
            continue
        wl_f = rep.parent / f"{tk}_watch_levels.json"
        if wl_f.exists():
            try:
                wl_j = json.loads(wl_f.read_text(encoding="utf-8"))
                payload = {**payload, **{k: v for k, v in wl_j.items() if v is not None}}
            except Exception:
                pass
        hz = payload.get("horizons") or {}
        long_fav = any((hz.get(k) or {}).get("stance") == "FAVORABLE" for k in ("1Y", "MULTI_YEAR"))
        plan = payload.get("shares_plan") or payload.get("plan") or {}
        stop = float(plan.get("tactical_stop") or 0.0)
        ver_u = str(payload.get("verdict") or "CASH_SKIP").upper()
        gate_failed = bool(payload.get("level_gate_rejected") or (payload.get("audit") or {}).get("fails"))
        has_valid_plan = (
            stop > 0
            and bool(plan.get("target_1"))
            and not gate_failed
            and not any(x in ver_u for x in ("SKIP", "CUT", "REJECT", "AVOID", "NO_TRADE"))
        )
        status = "STALKING" if has_valid_plan else ("LONG_TERM_WATCH" if (long_fav and stop > 0) else "SKIPPED_NO_PLAN")
        known_dates[tk] = rep_d
        menu = payload.get("options_menu") or {}
        opt = {}
        try:
            from src.logic.options_menu import promote_primary_option
            opt = promote_primary_option(menu, side=str(payload.get("side") or "LONG")) or {}
        except Exception:
            opt = {}
        wt_upserts.append((
            tk, rep.parent.name, str(payload.get("verdict") or "CASH_SKIP"), str(payload.get("side") or "LONG"),
            str(plan.get("entry_type") or "LIMIT"), plan.get("entry_zone_low"), plan.get("entry_zone_high"),
            stop or None, plan.get("target_1"), plan.get("target_2"), status,
            opt.get("structure") or "NONE", opt.get("summary") or "", _now_iso(),
            json.dumps({"report_ingested": True, "options_menu": menu, "shares_plan": plan}, default=str),
        ))
        ingested += 1

    from datetime import timedelta as _td
    from src.logic.options_menu import _bs_call
    for rep in all_reports:
        tk = rep.name.replace("_report.json", "").upper()
        d_rep = rep.parent.name[:10]
        try:
            payload = json.loads(rep.read_text(encoding="utf-8"))
        except Exception:
            continue
        hz = payload.get("horizons") or {}
        st_1m = (hz.get("1M") or {}).get("stance")
        ca_txt = " ".join(str(x) for x in (payload.get("case_against") or [])).lower()
        st4_di = (("stage 4" in ca_txt or "stage-4" in ca_txt or "declining stage" in ca_txt)
                  and ("di-" in ca_txt or "di minus" in ca_txt))
        if not (st_1m == "UNFAVORABLE" or st4_di):
            continue
        asof = payload.get("as_of") or {}
        spot_r = float(asof.get("live_price") or asof.get("close") or 0.0)
        if spot_r < 5.0:
            continue
        step = 1.0 if spot_r < 50 else (2.5 if spot_r < 150 else (5.0 if spot_r < 400 else 10.0))
        lk = round(round(spot_r / step) * step, 2)
        sk = round(min(lk - step, round((spot_r * 0.92) / step) * step), 2)
        if not (0 < sk < lk):
            continue
        width = round(lk - sk, 2)
        hv_pct = float((payload.get("quant") or {}).get("hv20") or 38.0)
        iv_est = max(0.22, min(2.0, hv_pct / 100.0))
        yrs = 35.0 / 365.0
        bs_deb = (_bs_call(spot_r, lk, iv_est, yrs) + lk) - (_bs_call(spot_r, sk, iv_est, yrs) + sk)
        deb = round(min(width * 0.85, max(0.10, bs_deb)), 2)
        try:
            exp_d = (datetime.strptime(d_rep, "%Y-%m-%d") + _td(days=35)).strftime("%Y-%m-%d")
        except Exception:
            continue
        s_stop = round(spot_r * 1.04, 2)
        lbl = f"BEAR PUT SPREAD ({lk:g}/{sk:g}) [SHADOW_SHORT · BS HV20 {hv_pct:.0f}%]"
        shadow_upserts.append((
            tk, d_rep, lbl, spot_r, spot_r, round(spot_r * 1.01, 2), s_stop, sk,
            exp_d, lk, sk, deb, round((width - deb) * 100.0, 2), round(deb * 100.0, 2),
            spot_r, _now_iso(),
        ))

    dr_pairs: Dict[tuple, Path] = {}
    for pat, suf in (("*/*_watch_levels.json", "_watch_levels.json"),
                     ("*/*_report.json", "_report.json"),
                     ("*/*_arbitration.md", "_arbitration.md")):
        for fp in sorted(rep_root.glob(pat)):
            key_td = (fp.name.replace(suf, "").upper(), fp.parent.name[:10])
            dr_pairs.setdefault(key_td, fp)

    known_td = {((r["ticker"] or "").upper(), (r.get("date") or "")[:10]) for r in rows}
    for (tk, d_str), fp in sorted(dr_pairs.items()):
        if (tk, d_str) in known_td:
            continue
        if (tk, d_str) in have_aud and (have_sug is None or (tk, d_str) in have_sug):
            continue
        doc: Dict[str, Any] = {}
        try:
            if fp.name.endswith(".json"):
                doc = json.loads(fp.read_text(encoding="utf-8")) or {}
            else:
                from src.logic.report_level_extractor import extract_watch_levels_from_report
                doc = extract_watch_levels_from_report(tk, d_str) or {}
        except Exception:
            doc = {}
        sp = doc.get("shares_plan") or doc.get("plan") or {}
        side_d = str(doc.get("side") or sp.get("side") or "LONG").upper()
        verd_d = str(doc.get("verdict") or "CASH_SKIP")
        zl = float(sp.get("entry_zone_low") or 0.0) or None
        zh = float(sp.get("entry_zone_high") or 0.0) or None
        st_p = float(sp.get("tactical_stop") or 0.0) or None
        t1_p = float(sp.get("target_1") or 0.0) or None
        t2_p = float(sp.get("target_2") or 0.0) or None
        spot_d = float(((doc.get("as_of") or {}).get("live_price"))
                       or ((doc.get("as_of") or {}).get("close")) or zh or zl or 0.0) or None
        if have_sug is not None and (tk, d_str) not in have_sug:
            gs = "REJECTED_BY_GATE" if (verd_d.upper() == "CASH_SKIP" or doc.get("level_gate_rejected")) else "WATCH_SHADOW"
            sug_inserts.append((
                tk, d_str, side_d, str(sp.get("entry_type") or "LIMIT"), zl, zh, st_p, t1_p, t2_p,
                verd_d, gs, spot_d, "historical dossier backfill", _now_iso(),
            ))
        if (tk, d_str) not in have_aud:
            valid_sh = bool(st_p and t1_p and (zl or zh) and ((side_d == "LONG" and st_p < (zh or zl) < t1_p)
                                                              or (side_d == "SHORT" and t1_p < (zl or zh) < st_p)))
            if valid_sh:
                ep = round(((zl or zh) + (zh or zl)) / 2.0, 2)
                aud_sh_inserts.append((
                    tk, d_str, side_d, str(sp.get("entry_type") or "LIMIT"), ep, zl, zh, st_p, t1_p, t2_p,
                    spot_d, _now_iso(),
                ))
            else:
                aud_ph_inserts.append((tk, d_str, side_d, st_p, t1_p, spot_d, _now_iso()))
            ingested += 1

    # 3) Commit all computed changes in ONE fast write transaction (<50ms lock hold).
    if menu_updates or wt_upserts or shadow_upserts or sug_inserts or aud_sh_inserts or aud_ph_inserts:
        with _db_lock:
            with _get_connection() as conn:
                cursor = conn.cursor()
                if menu_updates:
                    cursor.executemany(
                        "UPDATE watch_targets SET raw_json = ?, options_structure = ?, options_summary = ? WHERE ticker = ?",
                        menu_updates,
                    )
                if wt_upserts:
                    cursor.executemany(
                        """
                        INSERT INTO watch_targets (ticker, date, verdict, side, entry_type,
                            entry_zone_low, entry_zone_high, tactical_stop, target_1, target_2, status, actionable,
                            options_structure, options_summary, options_actionable, updated_at, is_active, raw_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, 1, ?)
                        ON CONFLICT(ticker) DO UPDATE SET
                            date = excluded.date,
                            verdict = excluded.verdict,
                            side = excluded.side,
                            entry_type = excluded.entry_type,
                            entry_zone_low = excluded.entry_zone_low,
                            entry_zone_high = excluded.entry_zone_high,
                            tactical_stop = excluded.tactical_stop,
                            target_1 = excluded.target_1,
                            target_2 = excluded.target_2,
                            status = CASE
                                WHEN watch_targets.user_taken = 1 THEN watch_targets.status
                                WHEN watch_targets.status = 'IN_TRADE'
                                     AND excluded.status = 'STALKING'
                                     AND UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%SKIP%'
                                     AND UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%CUT%'
                                     AND UPPER(COALESCE(excluded.verdict, '')) NOT LIKE '%REJECT%'
                                THEN 'IN_TRADE'
                                ELSE excluded.status
                            END,
                            fill_price = CASE
                                WHEN watch_targets.date != excluded.date AND COALESCE(watch_targets.user_taken, 0) = 0 AND excluded.status != 'IN_TRADE' THEN NULL
                                ELSE watch_targets.fill_price
                            END,
                            options_structure = excluded.options_structure,
                            options_summary = excluded.options_summary,
                            updated_at = excluded.updated_at,
                            is_active = 1,
                            raw_json = excluded.raw_json
                        """,
                        wt_upserts,
                    )
                if shadow_upserts:
                    cursor.executemany(
                        """
                        INSERT INTO suggested_trades_audit (
                            ticker, date, side, trade_type, trade_structure, trade_label, entry_type,
                            entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1,
                            options_expiration, long_strike, short_strike, target_debit,
                            max_profit, max_loss, last_price, status, is_primary, vehicle_tier, created_at
                        ) VALUES (?, ?, 'SHORT', 'OPTIONS', 'BEAR_PUT_SPREAD', ?, 'NEXT_OPEN',
                                  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'STALKING', 0, 'shadow_short', ?)
                        ON CONFLICT(ticker, date, trade_type, trade_structure) DO UPDATE SET
                            trade_label = excluded.trade_label,
                            target_debit = excluded.target_debit,
                            max_profit = excluded.max_profit,
                            max_loss = excluded.max_loss,
                            exit_option_mid = NULL
                        """,
                        shadow_upserts,
                    )
                if sug_inserts:
                    cursor.executemany(
                        "INSERT INTO suggestions (ticker, date, source, side, entry_type, entry_low, entry_high, "
                        "stop, target_1, target_2, verdict, gate_status, kind, spot_at_signal, notes, created_at) "
                        "VALUES (?, ?, 'contract', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?)",
                        sug_inserts,
                    )
                if aud_sh_inserts:
                    cursor.executemany(
                        "INSERT OR IGNORE INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, "
                        "trade_label, entry_type, entry_price, entry_zone_low, entry_zone_high, tactical_stop, target_1, "
                        "target_2, last_price, status, is_primary, created_at) "
                        "VALUES (?, ?, ?, 'EQUITY', 'SHARES', 'EQUITY SHARES', ?, ?, ?, ?, ?, ?, ?, ?, 'STALKING', 1, ?)",
                        aud_sh_inserts,
                    )
                if aud_ph_inserts:
                    cursor.executemany(
                        "INSERT OR IGNORE INTO suggested_trades_audit (ticker, date, side, trade_type, trade_structure, "
                        "trade_label, entry_type, tactical_stop, target_1, last_price, status, is_primary, outcome_notes, created_at) "
                        "VALUES (?, ?, ?, 'NONE', 'NO_PLAN', 'No tracked vehicle', 'NO_ENTRY', ?, ?, ?, 'NOT_FILLED', 1, "
                        "'audit placeholder: historical skip/no geometry', ?)",
                        aud_ph_inserts,
                    )
                conn.commit()
    if fixed:
        logger.info("backfilled %d watch_targets option menu(s) from report artifacts", fixed)
    if ingested:
        logger.info("ingested %d untracked research dossier(s) into watch_targets", ingested)
        sync_suggested_trades_from_watch_targets()
    return fixed + ingested


def get_audit_summary(
    tab: str = "ALL",
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 10,
    window: int = 100,
    force_sync: bool = False,
    primary_only: bool = False,
    sort: str = "date_desc",
    _from_evaluate: bool = False,
) -> Dict[str, Any]:
    """
    Returns pre-computed summary metrics, tab counts, pagination, and trade audit records
    directly from SQLite. Runs instantaneously on demand.
    """
    if force_sync:
        sync_suggested_trades_from_watch_targets()
        _AUDIT_CACHE.clear()

    from src.tracking import watch_manager as _wm
    cache_key = f"{_wm.DB_PATH}:{tab}:{search or ''}:{page}:{page_size}:{window}:{int(bool(primary_only))}:{sort}"
    now = time.time()
    if cache_key in _AUDIT_CACHE:
        cached_ts, cached_result = _AUDIT_CACHE[cache_key]
        if now - cached_ts < _AUDIT_CACHE_TTL:
            return cached_result

    try:
        w_val = int(window) if window is not None else 100
    except Exception:
        w_val = 100

    def _load_snapshot():
        with _db_lock:
            with _get_connection() as conn:
                cursor = conn.cursor()
                trades = [
                    dict(r) for r in cursor.execute(
                        "SELECT * FROM suggested_trades_audit ORDER BY date DESC, ticker ASC"
                    ).fetchall()
                ]
                has_prim = any(int(t.get("is_primary") or 0) == 1 for t in trades)
                if not has_prim and w_val > 0 and trades:
                    has_prim = cursor.execute(
                        "SELECT 1 FROM suggested_trades_audit WHERE is_primary = 1 LIMIT 1"
                    ).fetchone() is not None
                try:
                    g_map, lane_map = {}, {}
                    try:
                        s_rows = cursor.execute(
                            "SELECT ticker, date, gate_status, setup_lane FROM suggestions "
                            "WHERE gate_status IS NOT NULL OR setup_lane IS NOT NULL "
                            "ORDER BY CASE WHEN source IN ('contract','judge','earnings_drift') THEN 2 "
                            "              WHEN gate_status = 'PASS' THEN 1 ELSE 0 END ASC"
                        ).fetchall()
                    except sqlite3.OperationalError:
                        s_rows = cursor.execute(
                            "SELECT ticker, date, gate_status, setup_lane FROM suggestions "
                            "WHERE gate_status IS NOT NULL OR setup_lane IS NOT NULL "
                            "ORDER BY CASE WHEN gate_status = 'PASS' THEN 1 ELSE 0 END ASC"
                        ).fetchall()
                    for r in s_rows:
                        k = (r[0], r[1])
                        if r[2]:
                            g_map[k] = str(r[2]).upper().strip()
                        if r[3]:
                            lane_map[k] = str(r[3]).upper().strip()
                except sqlite3.OperationalError:
                    g_map, lane_map = {}, {}
                try:
                    v_map = {
                        (r[0], r[1]): str(r[2] or "").upper().strip()
                        for r in cursor.execute(
                            "SELECT ticker, date, verdict FROM watch_targets WHERE verdict IS NOT NULL"
                        ).fetchall()
                    }
                except sqlite3.OperationalError:
                    v_map = {}
                # Prospective zero-lookahead Deep Research Veto Lift: Approved vs Vetoed/Rejected dossiers
                vl: Dict[str, Any] = {"approved_n": 0, "vetoed_n": 0, "approved_alpha_pct": None,
                                      "vetoed_alpha_pct": None, "lift_alpha_pct": None,
                                      "approved_r": None, "vetoed_r": None, "lift_r": None, "ready": False}
                app_a, vet_a = [], []
                try:
                    for ver, veto, a10 in cursor.execute(
                        "SELECT UPPER(COALESCE(verdict,'')), UPPER(COALESCE(veto,'')), (h10 - spy10) * 100.0 "
                        "FROM research_pattern_lab WHERE verdict IS NOT NULL AND h10 IS NOT NULL AND spy10 IS NOT NULL "
                        "AND LOWER(COALESCE(chosen_side,'long')) = 'long'"
                    ).fetchall():
                        if any(k in ver for k in ("SKIP", "CUT", "REJECT", "STAND_ASIDE")) or veto in ("HARD_FUNDAMENTAL", "EVENT_RISK"):
                            vet_a.append(float(a10))
                        elif ver.startswith("ENTER") or ver in ("ARMED", "STALK"):
                            app_a.append(float(a10))
                except sqlite3.OperationalError:
                    pass
                app_r, vet_r = [], []
                try:
                    for gs, ver, rn in cursor.execute(
                        "SELECT UPPER(COALESCE(gate_status,'')), UPPER(COALESCE(verdict,'')), r_net "
                        "FROM suggestions WHERE source IN ('contract', 'judge') AND r_net IS NOT NULL"
                    ).fetchall():
                        if gs in ("REJECTED_BY_GATE", "WATCH_SHADOW", "CASH_SKIP") or any(k in ver for k in ("SKIP", "CUT", "REJECT", "EVENT RISK")):
                            vet_r.append(float(rn))
                        elif gs == "PASS" or ver.startswith("ENTER") or ver == "ARMED":
                            app_r.append(float(rn))
                except sqlite3.OperationalError:
                    pass
                # Prefer the larger matched sample (suggestions r_net) until research_pattern_lab has >=10 per bucket
                use_alpha = len(app_a) >= 10 and len(vet_a) >= 10
                n_app = len(app_a) if use_alpha else len(app_r)
                n_vet = len(vet_a) if use_alpha else len(vet_r)
                ma = round(sum(app_a) / len(app_a), 2) if app_a else None
                mv = round(sum(vet_a) / len(vet_a), 2) if vet_a else None
                mr_a = round(sum(app_r) / len(app_r), 2) if app_r else None
                mr_v = round(sum(vet_r) / len(vet_r), 2) if vet_r else None
                vl = {
                    "approved_n": n_app,
                    "vetoed_n": n_vet,
                    "approved_alpha_pct": ma,
                    "vetoed_alpha_pct": mv,
                    "lift_alpha_pct": round(ma - mv, 2) if (use_alpha and ma is not None and mv is not None) else None,
                    "approved_r": mr_a,
                    "vetoed_r": mr_v,
                    "lift_r": round(mr_a - mr_v, 2) if (mr_a is not None and mr_v is not None) else None,
                    "ready": (n_app + n_vet) >= 50 and n_app >= 10 and n_vet >= 10,
                }
                return trades, has_prim, g_map, lane_map, v_map, vl

    all_trades, has_trades, gate_map, lane_map, wt_verdict_map, veto_lift = _load_snapshot()
    if not has_trades and not _from_evaluate:
        evaluate_all_suggested_trades(window=window)
        all_trades, _, gate_map, lane_map, wt_verdict_map, veto_lift = _load_snapshot()


    def _is_shadow(tr: Dict[str, Any]) -> bool:
        k = (tr.get("ticker"), tr.get("date"))
        gs = gate_map.get(k, "")
        if gs in _SHADOW_GATES:
            return True
        return not gs and wt_verdict_map.get(k, "") in _SHADOW_GATES

    for tr in all_trades:
        k = (tr.get("ticker"), tr.get("date"))
        tr["gate_status"] = gate_map.get(k)
        raw_ln = lane_map.get(k, "")
        if not raw_ln or raw_ln == "WATCH_SHADOW":
            raw_ln = "SHORT_CEILING" if str(tr.get("side") or "").upper() == "SHORT" else "DEEP_DISCRETIONARY"
        tr["setup_lane"] = raw_ln
        # Heal sync-clobbered rows on read: if sync overwrote a filled trade's status with EXPIRED/INVALIDATED
        # while evaluate_all_suggested_trades already recorded the terminal outcome in outcome_notes + r_multiple,
        # restore the true status; otherwise clear phantom dollar_pnl on genuinely unfilled rows.
        st_cur = str(tr.get("status") or "").upper()
        onotes = str(tr.get("outcome_notes") or "")
        if st_cur in ("EXPIRED", "INVALIDATED") and tr.get("r_multiple") is not None:
            if onotes.startswith("TARGET_HIT:"):
                tr["status"] = "TARGET_HIT"
            elif onotes.startswith("RECOVERY_EXIT:"):
                tr["status"] = "RECOVERY_EXIT"
            elif onotes.startswith("SCALED"):
                tr["status"] = "COMPLETED"
            elif onotes.startswith("TIME_EXIT:"):
                tr["status"] = "TIME_EXIT"
            elif onotes.startswith("STOP_BREACHED:"):
                tr["status"] = "COMPLETED" if float(tr["r_multiple"]) >= 0.1 else "STOP_BREACHED"
            elif onotes.startswith("Active trade:"):
                tr["status"] = "IN_TRADE"
        elif tr.get("r_multiple") is None and st_cur in ("STALKING", "NOT_FILLED", "MISSED_RUNAWAY", "INVALIDATED", "EXPIRED"):
            tr["dollar_pnl"] = 0.0

    # Market-relative alpha: the real test is beating the index over the SAME window, not the sign
    # of a raw R. Shares only -- their R converts to a return exactly through the plan's own risk
    # (r x risk%), while an option's premium return needs a live mark.
    spy_closes: Dict[str, float] = {}
    spy_opens: Dict[str, float] = {}
    try:
        from src.tracking.execution_validator import get_bars_since_date
        _df = get_bars_since_date("SPY", "2026-08-01")
        if _df is not None and not _df.empty:
            _col = next((c for c in _df.columns if str(c).lower() == "close"), None)
            _ocol = next((c for c in _df.columns if str(c).lower() == "open"), None)
            if _col is not None:
                spy_closes = {str(i)[:10]: float(v) for i, v in _df[_col].items() if float(v or 0) > 0}
            if _ocol is not None:
                spy_opens = {str(i)[:10]: float(v) for i, v in _df[_ocol].items() if float(v or 0) > 0}
    except Exception as e:
        logger.debug(f"SPY bars unavailable for alpha: {e}")
    if not spy_closes:
        try:
            from src.tracking.alert_setups import _tracking_dir, _unpickle_compat
            _vp = _tracking_dir() / "alert_bars_v2.pkl"
            if _vp.exists():
                _sb = (_unpickle_compat(_vp.read_bytes()).get("bars") or {}).get("SPY") or {}
                if isinstance(_sb, dict) and "date" in _sb and "close" in _sb:
                    spy_closes = {str(d)[:10]: float(c) for d, c in zip(_sb["date"], _sb["close"]) if float(c or 0) > 0}
                    if "open" in _sb:
                        spy_opens = {str(d)[:10]: float(o) for d, o in zip(_sb["date"], _sb["open"]) if float(o or 0) > 0}
        except Exception:
            pass
    _spy_dates = sorted(spy_closes)
    today_iso = _now_iso()[:10]

    def _spy_ret(d0: str, d1: str, at_open: bool = False) -> Optional[float]:
        if not _spy_dates:
            return None
        start = next((d for d in _spy_dates if d >= d0), None)
        end = next((d for d in reversed(_spy_dates) if d <= d1), None)
        if not start or not end:
            return None
        px0 = spy_opens.get(start) if (at_open and spy_opens.get(start, 0) > 0) else spy_closes.get(start)
        px1 = spy_closes.get(end)
        if not px0 or px0 <= 0 or not px1 or px1 <= 0:
            return None
        return (px1 / px0 - 1.0) * 100.0

    for tr in all_trades:
        tr["alpha_vs_spy_pct"] = None
        if (tr.get("trade_type") or "").upper() != "EQUITY" or tr.get("r_multiple") is None:
            continue
        entry_px = float(tr.get("fill_price") or tr.get("entry_price") or 0.0)
        stop_px = float(tr.get("tactical_stop") or 0.0)
        if entry_px <= 0 or stop_px <= 0 or entry_px == stop_px:
            continue
        st_u = str(tr.get("status") or "").upper()
        end_d = str(tr.get("exit_date") or "")[:10]
        if not end_d:
            if st_u in ("IN_TRADE", "IN_ZONE"):
                end_d = today_iso
            else:
                continue  # Never compare a closed historical trade without exit_date against today's SPY!
        risk_pct = abs(entry_px - stop_px) / entry_px
        trade_ret = float(tr["r_multiple"]) * risk_pct * 100.0
        start_d = str(tr.get("fill_date") or tr.get("date") or "")[:10]
        _et_u = str(tr.get("entry_type") or "").upper().strip()
        _ln_u = str(tr.get("setup_lane") or "").upper().strip()
        # Next-open models (NEXT_OPEN, MARKET, and RSI2 lanes) fill at the session open, so compare SPY from open.
        filled_at_open = _et_u in ("NEXT_OPEN", "MARKET") or _ln_u in ("RSI2", "RSI2_PULLBACK")
        spy_ret = _spy_ret(start_d, end_d, at_open=filled_at_open)
        if spy_ret is not None:
            tr["alpha_vs_spy_pct"] = round(trade_ret - spy_ret, 2)

    # Classify origin pool so conditional STALK watchlist shelves (-38R in crash waterfalls) and
    # unresearched mechanical RSI2 scans (-52.8R) never masquerade as Deep-Research ENTER calls.
    dr_idx = _get_dr_verdict_index()
    has_dr_match = bool(dr_idx) and any(
        ((t.get("ticker") or "").upper(), (t.get("date") or "")[:10]) in dr_idx for t in all_trades
    )
    for tr in all_trades:
        k_dr = ((tr.get("ticker") or "").upper(), (tr.get("date") or "")[:10])
        if _is_shadow(tr):
            tr["origin_pool"] = "SHADOW"
        elif not has_dr_match:
            tr["origin_pool"] = "DR_APPROVED"
        elif k_dr in dr_idx:
            v_dr, s_dr = dr_idx[k_dr]
            if any(w in v_dr for w in ("SKIP", "CUT", "REJECT", "STAND_ASIDE", "EVENT RISK")):
                tr["origin_pool"] = "SHADOW"
            elif v_dr.startswith("ENTER") or v_dr == "ARMED" or s_dr == "SHORT":
                tr["origin_pool"] = "DR_APPROVED"
            else:
                tr["origin_pool"] = "DR_STALK"
        elif str(tr.get("vehicle_tier") or "").startswith("index_"):
            # Triggered Big-4 Index Engine trades (e.g. MEASURED 0DTE Condor) belong in the primary approved pool
            tr["origin_pool"] = "DR_APPROVED"
        else:
            tr["origin_pool"] = "MECH_SCAN"

    tab_upper_kpi = (tab or "ALL").upper()
    if w_val > 0:
        seen_by_pool: Dict[str, set] = {}
        windowed_trades: List[Dict[str, Any]] = []
        for tr in all_trades:
            op = str(tr.get("origin_pool") or "DR_APPROVED")
            bucket = op if tab_upper_kpi in ("DR_APPROVED", "DR_STALK") else ("DR" if op in ("DR_APPROVED", "DR_STALK") else op)
            ktd = ((tr.get("ticker") or "").upper(), (tr.get("date") or "")[:10])
            seen_set = seen_by_pool.setdefault(bucket, set())
            if ktd in seen_set:
                windowed_trades.append(tr)
            elif len(seen_set) < w_val:
                if tr.get("status") != "INVALID_GEOMETRY" and tr.get("trade_type") != "NONE":
                    seen_set.add(ktd)
                windowed_trades.append(tr)
        all_trades = windowed_trades

    primary_trades = [t for t in all_trades if int(t.get("is_primary") or 0) == 1] or all_trades

    valid_statuses = {"TARGET_HIT", "COMPLETED", "STOP_BREACHED", "STOPPED", "GAP_STOP", "NOT_FILLED", "IN_TRADE", "IN_ZONE", "RECOVERY_EXIT", "TIME_EXIT", "STALKING", "MISSED_RUNAWAY", "INVALIDATED"}
    shadow_trades = [t for t in primary_trades if t.get("status") in valid_statuses
                     and t.get("trade_type") not in ("INCOME", "NONE") and t.get("origin_pool") == "SHADOW"]
    dr_stalk_trades = [t for t in primary_trades if t.get("status") in valid_statuses
                       and t.get("trade_type") not in ("INCOME", "NONE") and t.get("origin_pool") == "DR_STALK"]
    mech_scan_trades = [t for t in primary_trades if t.get("status") in valid_statuses
                        and t.get("trade_type") not in ("INCOME", "NONE") and t.get("origin_pool") == "MECH_SCAN"]

    if tab_upper_kpi in ("DR_APPROVED", "DR_STALK", "MECH_SCAN", "SHADOW"):
        active_pools = {tab_upper_kpi}
    else:
        # Default Deep Research view: Approved + Stalk DR dossiers (excludes unresearched MECH_SCAN & SHADOW)
        active_pools = {"DR_APPROVED", "DR_STALK"} if has_dr_match else {"DR_APPROVED"}

    kpi_trades = [t for t in primary_trades if t.get("status") in valid_statuses
                  and t.get("trade_type") not in ("INCOME", "NONE") and t.get("origin_pool") in active_pools]

    resolved_statuses = {"TARGET_HIT", "COMPLETED", "STOP_BREACHED", "STOPPED", "GAP_STOP", "RECOVERY_EXIT", "TIME_EXIT"}
    won_trades = [t for t in kpi_trades if t["status"] in resolved_statuses and t.get("r_multiple") is not None and float(t["r_multiple"]) >= 0.1]
    lost_trades = [t for t in kpi_trades if t["status"] in resolved_statuses and t.get("r_multiple") is not None and float(t["r_multiple"]) <= -0.1]
    scratch_trades = [t for t in kpi_trades if t["status"] in resolved_statuses and t.get("r_multiple") is not None and abs(float(t["r_multiple"])) < 0.1]
    active_trades = [t for t in kpi_trades if t["status"] in ("IN_TRADE", "IN_ZONE")]
    stalking_trades = [t for t in kpi_trades if t["status"] in ("STALKING", "MISSED_RUNAWAY", "NOT_FILLED", "INVALIDATED")]

    invalid_trades = [t for t in all_trades if t.get("status") in ("INVALID_GEOMETRY", "NO_QUOTE")]
    invalid_count = len(invalid_trades)

    won_count = len(won_trades)
    lost_count = len(lost_trades)
    scratch_count = len(scratch_trades)
    active_count = len(active_trades)
    stalking_count = len(stalking_trades)
    resolved_count = won_count + lost_count + scratch_count

    won_r = sum(float(t["r_multiple"] or 0.0) for t in won_trades)
    lost_r = sum(float(t["r_multiple"] or 0.0) for t in lost_trades)
    scratch_r = sum(float(t["r_multiple"] or 0.0) for t in scratch_trades)
    floating_r = sum(float(t["r_multiple"] or 0.0) for t in active_trades if t.get("r_multiple") is not None)
    net_r = round(won_r + lost_r + scratch_r + floating_r, 2)

    net_dollar = round(sum(float(t.get("dollar_pnl") or 0.0) for t in kpi_trades), 2)

    resolved_win_rate = round((won_count / resolved_count * 100.0), 1) if resolved_count > 0 else 0.0
    abs_lost = abs(lost_r)
    profit_factor = round(won_r / abs_lost, 2) if abs_lost > 0 else (99.0 if won_r > 0 else 0.0)
    avg_win = round(won_r / won_count, 2) if won_count > 0 else 0.0
    avg_loss = round(lost_r / lost_count, 2) if lost_count > 0 else 0.0

    latest_eval = all_trades[0].get("evaluated_at") or _now_iso() if all_trades else _now_iso()

    shadow_net_r = round(sum(float(t.get("r_multiple") or 0.0) for t in shadow_trades if t.get("r_multiple") is not None), 2)
    _alphas = [t["alpha_vs_spy_pct"] for t in kpi_trades if t.get("alpha_vs_spy_pct") is not None]
    mean_alpha = round(sum(_alphas) / len(_alphas), 2) if _alphas else None
    beat_spy_pct = round(100.0 * sum(1 for a in _alphas if a > 0) / len(_alphas), 1) if _alphas else None

    summary = {
        "window": window,
        "total_trades": len(kpi_trades),
        "total_primary_all": len(primary_trades),
        "shadow_rejected_count": len(shadow_trades),
        "shadow_net_r": shadow_net_r,
        "dr_stalk_count": len(dr_stalk_trades),
        "mech_scan_count": len(mech_scan_trades),
        "mean_alpha_vs_spy_pct": mean_alpha,
        "beat_spy_pct": beat_spy_pct,
        "alpha_sample": len(_alphas),
        "veto_lift": veto_lift,
        "total_vehicles": len(all_trades),
        "won_count": won_count,
        "lost_count": lost_count,
        "scratch_count": scratch_count,
        "resolved_count": resolved_count,
        "active_count": active_count,
        "actionable_count": active_count,
        "stalking_count": stalking_count,
        "invalid_count": invalid_count,
        "total_won": round(won_r, 2),
        "total_lost": round(lost_r, 2),
        "total_floating": round(floating_r, 2),
        "net_profit": net_r,
        "net_dollar": net_dollar,
        "resolved_win_rate": resolved_win_rate,
        "win_rate_pct": resolved_win_rate,
        "profit_factor": profit_factor,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "last_evaluated_at": latest_eval,
    }

    # Calculate Tab Counts across ALL or Window
    tab_counts = {
        "all": len(all_trades),
        "options": sum(1 for t in all_trades if t.get("trade_type") == "OPTIONS"),
        "shares": sum(1 for t in all_trades if t.get("trade_type") == "EQUITY" and not str(t.get("trade_structure") or "").startswith("LAYERED")),
        "layered": sum(1 for t in all_trades if str(t.get("trade_structure") or "").startswith("LAYERED")),
        "income": sum(1 for t in all_trades if t.get("trade_type") == "INCOME"),
        "short": sum(1 for t in all_trades if str(t.get("side") or "").upper() == "SHORT"),
        "dr_approved": sum(1 for t in all_trades if t.get("origin_pool") == "DR_APPROVED"),
        "dr_stalk": sum(1 for t in all_trades if t.get("origin_pool") == "DR_STALK"),
        "mech_scan": sum(1 for t in all_trades if t.get("origin_pool") == "MECH_SCAN"),
        "shadow": sum(1 for t in all_trades if t.get("origin_pool") == "SHADOW"),
        "invalid": invalid_count,
        "won": won_count,
        "stopped": lost_count,
        "in_profit": sum(1 for t in all_trades if t.get("status") != "INVALID_GEOMETRY" and t.get("r_multiple") is not None and float(t["r_multiple"]) > 0.0),
        "in_loss": sum(1 for t in all_trades if t.get("status") != "INVALID_GEOMETRY" and t.get("r_multiple") is not None and float(t["r_multiple"]) < 0.0),
        "scratch": scratch_count,
        "active": active_count,
        "stalking": stalking_count,
    }

    # Per-vehicle-family KPIs: LAYERED_L1..L3 rungs on the same (ticker, date) represent ONE position
    # scaled across tranches (total risk = 1R), so group LAYERED by (ticker, date) instead of triple-counting stops!
    by_vehicle: Dict[str, Dict[str, Any]] = {}
    layered_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for t in all_trades:
        if t.get("trade_type") == "NONE":
            continue
        if t.get("origin_pool") not in active_pools:
            continue
        struct = str(t.get("trade_structure") or "").upper()
        if struct.startswith("LAYERED"):
            ktd = ((t.get("ticker") or "").upper(), (t.get("date") or "")[:10])
            layered_groups.setdefault(ktd, []).append(t)
            continue
        if t.get("trade_type") == "INCOME":
            fam = "INCOME"
        elif str(t.get("side") or "").upper() == "SHORT":
            fam = "SHORT"
        elif t.get("trade_type") == "OPTIONS":
            fam = "DIRECTIONAL_OPTIONS"
        else:
            fam = "SHARES"
        b = by_vehicle.setdefault(fam, {"count": 0, "won": 0, "lost": 0, "scratch": 0,
                                        "active": 0, "net_r": 0.0, "floating_r": 0.0, "net_dollar": 0.0})
        b["count"] += 1
        r = t.get("r_multiple")
        if t.get("status") in ("IN_TRADE", "IN_ZONE"):
            b["active"] += 1
            if r is not None:
                b["floating_r"] = round(b["floating_r"] + float(r), 2)
        elif r is not None and t.get("status") in resolved_statuses:
            rf = float(r)
            b["net_r"] = round(b["net_r"] + rf, 2)
            if rf >= 0.1:
                b["won"] += 1
            elif rf <= -0.1:
                b["lost"] += 1
            else:
                b["scratch"] += 1
        b["net_dollar"] = round(b["net_dollar"] + float(t.get("dollar_pnl") or 0.0), 2)

    if layered_groups:
        lb = by_vehicle.setdefault("LAYERED", {"count": 0, "won": 0, "lost": 0, "scratch": 0,
                                               "active": 0, "net_r": 0.0, "floating_r": 0.0, "net_dollar": 0.0})
        for _ktd, rungs in layered_groups.items():
            lb["count"] += 1
            n_rg = max(1, len(rungs))
            lb["net_dollar"] = round(lb["net_dollar"] + sum(float(x.get("dollar_pnl") or 0.0) for x in rungs), 2)
            # Normalize legacy unscaled rungs (where outcome_notes lacks 'tranche 1/') by 1/n_rg so 1 stop = -1R, never -3R
            def _rung_r(x: Dict[str, Any]) -> float:
                rv = float(x["r_multiple"])
                return rv if "tranche 1/" in str(x.get("outcome_notes") or "") else (rv / n_rg)
            active_rungs = [x for x in rungs if x.get("status") in ("IN_TRADE", "IN_ZONE")]
            res_rungs = [x for x in rungs if x.get("r_multiple") is not None and x.get("status") in resolved_statuses]
            if active_rungs:
                lb["active"] += 1
                lb["floating_r"] = round(lb["floating_r"] + sum(_rung_r(x) for x in active_rungs if x.get("r_multiple") is not None), 2)
                if res_rungs:
                    lb["net_r"] = round(lb["net_r"] + sum(_rung_r(x) for x in res_rungs), 2)
            elif res_rungs:
                pos_r = round(sum(_rung_r(x) for x in res_rungs), 2)
                lb["net_r"] = round(lb["net_r"] + pos_r, 2)
                if pos_r >= 0.1:
                    lb["won"] += 1
                elif pos_r <= -0.1:
                    lb["lost"] += 1
                else:
                    lb["scratch"] += 1
    for fam, b in by_vehicle.items():
        b["net_r"] = round(b["net_r"] + b["floating_r"], 2)
        resolved = b["won"] + b["lost"] + b["scratch"]
        b["win_rate_pct"] = round(100.0 * b["won"] / resolved, 1) if resolved else 0.0

    # Per-setup-pattern KPIs across primary KPI trades (plus Short primary rows) so the user sees
    # WHICH pattern (RSI2, RR_SETUP, OVERSOLD, EARNINGS_DRIFT, COIL, DEEP_DISCRETIONARY, SHORT) made or lost money.
    by_pattern: Dict[str, Dict[str, Any]] = {}
    for t in kpi_trades:
        pat = str(t.get("setup_lane") or "DEEP_DISCRETIONARY").upper()
        pb = by_pattern.setdefault(pat, {"count": 0, "won": 0, "lost": 0, "active": 0, "net_r": 0.0})
        pb["count"] += 1
        rv = t.get("r_multiple")
        if t.get("status") in ("IN_TRADE", "IN_ZONE"):
            pb["active"] += 1
            if rv is not None:
                pb["net_r"] = round(pb["net_r"] + float(rv), 2)
        elif rv is not None and t.get("status") in resolved_statuses:
            rf = float(rv)
            pb["net_r"] = round(pb["net_r"] + rf, 2)
            if rf >= 0.1:
                pb["won"] += 1
            elif rf <= -0.1:
                pb["lost"] += 1
    for pat, pb in by_pattern.items():
        res_p = pb["won"] + pb["lost"]
        pb["win_rate_pct"] = round(100.0 * pb["won"] / res_p, 1) if res_p else 0.0

    legs_per_td: Dict[Tuple[str, str], int] = {}
    for tr in all_trades:
        if tr.get("status") != "INVALID_GEOMETRY":
            ktd = ((tr.get("ticker") or "").upper(), (tr.get("date") or "")[:10])
            legs_per_td[ktd] = legs_per_td.get(ktd, 0) + 1
    for tr in all_trades:
        ktd = ((tr.get("ticker") or "").upper(), (tr.get("date") or "")[:10])
        tr["extra_legs"] = max(0, legs_per_td.get(ktd, 1) - 1)

    # Filter rows by tab & search query for pagination table
    filtered_trades = [t for t in all_trades if t.get("status") != "INVALID_GEOMETRY"] if tab_upper_kpi not in ("INVALID", "INVALID_GEOMETRY") else all_trades

    tab_upper = (tab or "ALL").upper()
    if tab_upper == "OPTIONS":
        filtered_trades = [t for t in filtered_trades if t.get("trade_type") == "OPTIONS"]
    elif tab_upper in ("SHARES", "EQUITY"):
        filtered_trades = [t for t in filtered_trades if t.get("trade_type") == "EQUITY"
                           and not str(t.get("trade_structure") or "").startswith("LAYERED")]
    elif tab_upper == "LAYERED":
        filtered_trades = [t for t in filtered_trades if str(t.get("trade_structure") or "").startswith("LAYERED")]
    elif tab_upper == "SHORT":
        filtered_trades = [t for t in filtered_trades if str(t.get("side") or "").upper() == "SHORT"]
    elif tab_upper == "DR_APPROVED":
        filtered_trades = [t for t in filtered_trades if t.get("origin_pool") == "DR_APPROVED"]
    elif tab_upper == "DR_STALK":
        filtered_trades = [t for t in filtered_trades if t.get("origin_pool") == "DR_STALK"]
    elif tab_upper == "MECH_SCAN":
        filtered_trades = [t for t in filtered_trades if t.get("origin_pool") == "MECH_SCAN"]
    elif tab_upper == "SHADOW":
        filtered_trades = [t for t in filtered_trades if t.get("origin_pool") == "SHADOW"]
    elif tab_upper == "INCOME":
        filtered_trades = [t for t in filtered_trades if t.get("trade_type") == "INCOME"]
    elif tab_upper in ("INVALID", "INVALID_GEOMETRY"):
        filtered_trades = [t for t in filtered_trades if t.get("status") in ("INVALID_GEOMETRY", "NO_QUOTE")]
    elif tab_upper in ("IN_PROFIT", "PROFIT"):
        filtered_trades = [t for t in filtered_trades if t.get("r_multiple") is not None and float(t["r_multiple"]) > 0.0]
    elif tab_upper in ("IN_LOSS", "LOSS"):
        filtered_trades = [t for t in filtered_trades if t.get("r_multiple") is not None and float(t["r_multiple"]) < 0.0]
    elif tab_upper in ("WON", "TARGET_HIT"):
        filtered_trades = [t for t in filtered_trades if t["status"] in resolved_statuses and t.get("r_multiple") is not None and float(t["r_multiple"]) >= 0.1]
    elif tab_upper in ("STOPPED", "INVALIDATED"):
        filtered_trades = [t for t in filtered_trades if t["status"] in resolved_statuses and t.get("r_multiple") is not None and float(t["r_multiple"]) <= -0.1]
    elif tab_upper in ("ACTIVE", "IN_TRADE", "IN_ZONE"):
        filtered_trades = [t for t in filtered_trades if t["status"] in ("IN_TRADE", "IN_ZONE")]
    elif tab_upper == "STALKING":
        filtered_trades = [t for t in filtered_trades if t["status"] not in ("TARGET_HIT", "COMPLETED", "STOP_BREACHED", "STOPPED", "IN_TRADE", "IN_ZONE", "RECOVERY_EXIT", "TIME_EXIT")
                           and (t.get("trade_type") or "") != "NONE"]

    if search and search.strip():
        sq = search.strip().upper()
        filtered_trades = [
            t for t in filtered_trades
            if sq in (t.get("ticker") or "").upper()
            or sq in (t.get("date") or "").upper()
            or sq in (t.get("trade_label") or "").upper()
            or sq in (t.get("outcome_notes") or "").upper()
            or sq in (t.get("status") or "").upper()
            or sq in (t.get("setup_lane") or "").upper()
        ]

    if primary_only and tab_upper not in ("OPTIONS", "LAYERED", "INCOME", "INVALID", "INVALID_GEOMETRY") and not (search and search.strip()):
        filtered_trades = [t for t in filtered_trades if int(t.get("is_primary") or 0) == 1]

    eff_sort = (sort or "date_desc").lower()
    if eff_sort == "date_desc" and tab_upper in ("IN_PROFIT", "PROFIT", "WON"):
        eff_sort = "r_desc"
    elif eff_sort == "date_desc" and tab_upper in ("IN_LOSS", "LOSS", "STOPPED"):
        eff_sort = "r_asc"
    if eff_sort == "r_desc":
        filtered_trades = sorted(filtered_trades, key=lambda x: (x.get("r_multiple") is not None, float(x.get("r_multiple") or -999.0)), reverse=True)
    elif eff_sort == "r_asc":
        filtered_trades = sorted(filtered_trades, key=lambda x: (x.get("r_multiple") is None, float(x.get("r_multiple") if x.get("r_multiple") is not None else 999.0)))
    elif eff_sort == "pnl_desc":
        filtered_trades = sorted(filtered_trades, key=lambda x: (x.get("r_multiple") is not None, float(x.get("dollar_pnl") or -1e9)), reverse=True)
    elif eff_sort == "filled_first":
        filtered_trades = sorted(filtered_trades, key=lambda x: (x.get("r_multiple") is not None, str(x.get("date") or "")), reverse=True)

    total_items = len(filtered_trades)
    page_size = max(1, min(page_size, 200))
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * page_size
    end_idx = min(start_idx + page_size, total_items)
    paged_trades = filtered_trades[start_idx:end_idx]

    # Attach associated Deep Research report date so every row links straight to its dossier.
    try:
        rep_dates = _get_report_dates_index()
        for tr in paged_trades:
            tk = (tr.get("ticker") or "").upper()
            ds = rep_dates.get(tk) or []
            d0 = (tr.get("date") or "")[:10]
            tr["has_deep_research"] = bool(ds)
            tr["report_date"] = d0 if d0 in ds else (ds[-1] if ds else None)
    except Exception:
        pass

    pagination = {
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "total_items": total_items,
        "start_index": start_idx + 1 if total_items > 0 else 0,
        "end_index": end_idx,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "window": window,
    }

    forward_lanes = None
    try:
        from src.tracking.forward_log import load_forward_lane_scorecard
        forward_lanes = load_forward_lane_scorecard()
    except Exception:
        pass

    result = {
        "success": True,
        "summary": summary,
        "tab_counts": tab_counts,
        "by_vehicle": by_vehicle,
        "by_pattern": by_pattern,
        "forward_lanes": forward_lanes,
        "pagination": pagination,
        "trades": paged_trades,
    }
    _AUDIT_CACHE[cache_key] = (time.time(), result)
    return result
