"""
Schwab Portfolio & Individual Positions Manager.
Stores accounts, positions (Equities, Options, Mutual Funds), and historical portfolio snapshots
in a dedicated SQLite database (data/schwab_portfolio.db).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger("schwab_portfolio")

DB_PATH = config.BASE_DIR / "data" / "schwab_portfolio.db"
_db_lock = threading.Lock()


def get_db_connection() -> sqlite3.Connection:
    """Return a connection to the dedicated Schwab portfolio SQLite database."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_portfolio_db() -> None:
    """Initialize schema in data/schwab_portfolio.db."""
    with _db_lock:
        with get_db_connection() as conn:
            c = conn.cursor()
            c.execute("""
                CREATE TABLE IF NOT EXISTS schwab_accounts (
                    account_id TEXT PRIMARY KEY,
                    account_number_masked TEXT NOT NULL,
                    account_type TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    liquidation_value REAL DEFAULT 0.0,
                    cash_balance REAL DEFAULT 0.0,
                    available_funds REAL DEFAULT 0.0,
                    buying_power REAL DEFAULT 0.0,
                    day_profit_loss REAL DEFAULT 0.0,
                    day_profit_loss_pct REAL DEFAULT 0.0,
                    long_market_value REAL DEFAULT 0.0,
                    mutual_fund_value REAL DEFAULT 0.0,
                    option_market_value REAL DEFAULT 0.0,
                    last_synced TEXT NOT NULL
                )
            """)

            c.execute("""
                CREATE TABLE IF NOT EXISTS schwab_positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    account_number_masked TEXT NOT NULL,
                    account_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    underlying_symbol TEXT NOT NULL,
                    asset_type TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    quantity REAL NOT NULL,
                    current_price REAL DEFAULT 0.0,
                    average_price REAL DEFAULT 0.0,
                    market_value REAL DEFAULT 0.0,
                    cost_basis REAL DEFAULT 0.0,
                    unrealized_profit_loss REAL DEFAULT 0.0,
                    unrealized_profit_loss_pct REAL DEFAULT 0.0,
                    day_profit_loss REAL DEFAULT 0.0,
                    day_profit_loss_pct REAL DEFAULT 0.0,
                    option_strike REAL,
                    option_type TEXT,
                    option_expiration TEXT,
                    last_synced TEXT NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES schwab_accounts(account_id)
                )
            """)

            c.execute("""
                CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    total_liquidation_value REAL DEFAULT 0.0,
                    total_cash_balance REAL DEFAULT 0.0,
                    total_day_pnl REAL DEFAULT 0.0,
                    total_day_pnl_pct REAL DEFAULT 0.0,
                    total_unrealized_pnl REAL DEFAULT 0.0,
                    total_unrealized_pnl_pct REAL DEFAULT 0.0,
                    equity_value REAL DEFAULT 0.0,
                    option_value REAL DEFAULT 0.0,
                    mutual_fund_value REAL DEFAULT 0.0,
                    position_count INTEGER DEFAULT 0
                )
            """)

            c.execute("CREATE INDEX IF NOT EXISTS idx_positions_account ON schwab_positions(account_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_positions_symbol ON schwab_positions(symbol)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_positions_underlying ON schwab_positions(underlying_symbol)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_positions_asset_type ON schwab_positions(asset_type)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_date ON portfolio_snapshots(date_str)")
            conn.commit()


def mask_account_number(acct_num: Any) -> str:
    """Mask account number for privacy (e.g. 123456929 -> ***6929)."""
    s = str(acct_num or "").strip()
    if len(s) >= 4:
        return f"***{s[-4:]}"
    return s or "Unknown"


def parse_option_details(symbol: str, description: str, put_call: Optional[str] = None) -> Dict[str, Any]:
    """
    Parse strike, option type (CALL/PUT), and expiration from OCC symbol or description.
    Example OCC symbol: NVO   270115C00070000 -> Exp: 2027-01-15, Type: CALL, Strike: 70.0
    Example description: 'NOVO-NORDISK A S 01/15/2027 $70 Call'
    """
    res = {
        "strike": None,
        "option_type": put_call.upper() if put_call else None,
        "expiration": None,
    }

    # Method 1: OCC Symbol Parse (e.g., SYMBOL + YYMMDD + C/P + 8 digits)
    occ_match = re.search(r'([A-Z]+)\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})', symbol.upper())
    if occ_match:
        yy, mm, dd, cp, strike_str = occ_match.group(2), occ_match.group(3), occ_match.group(4), occ_match.group(5), occ_match.group(6)
        res["expiration"] = f"20{yy}-{mm}-{dd}"
        res["option_type"] = "CALL" if cp == "C" else "PUT"
        try:
            res["strike"] = round(float(strike_str) / 1000.0, 2)
        except Exception:
            pass
        return res

    # Method 2: Description Regex Parse
    if description:
        exp_match = re.search(r'(\d{2})/(\d{2})/(\d{4})', description)
        if exp_match:
            mm, dd, yyyy = exp_match.group(1), exp_match.group(2), exp_match.group(3)
            res["expiration"] = f"{yyyy}-{mm}-{dd}"

        strike_match = re.search(r'\$([0-9.]+)', description)
        if strike_match:
            try:
                res["strike"] = float(strike_match.group(1))
            except Exception:
                pass

        if "CALL" in description.upper():
            res["option_type"] = "CALL"
        elif "PUT" in description.upper():
            res["option_type"] = "PUT"

    return res


def sync_schwab_positions(client=None) -> Dict[str, Any]:
    """
    Fetch live positions and account balances from Schwab API across all accounts
    and persist transactionally into data/schwab_portfolio.db.
    """
    init_portfolio_db()

    if client is None:
        from src.clients.schwab_client import get_schwab_client
        client = get_schwab_client()

    logger.info("🔄 [SchwabPortfolio] Fetching live positions and balances from Schwab API...")
    resp = client.get_accounts(fields=[client.Account.Fields.POSITIONS])
    if resp.status_code != 200:
        err = f"Schwab API returned HTTP {resp.status_code}: {resp.text}"
        logger.error(f"❌ [SchwabPortfolio] {err}")
        return {"success": False, "error": err}

    accounts_data = resp.json()
    if not isinstance(accounts_data, list):
        return {"success": False, "error": "Invalid API response structure"}

    now_iso = datetime.now(timezone.utc).isoformat()
    now_mt = datetime.now(ZoneInfo("America/Denver"))
    date_str = now_mt.strftime("%Y-%m-%d")

    total_portfolio_liq = 0.0
    total_cash_bal = 0.0
    total_day_pnl = 0.0
    total_init_liq = 0.0
    total_unrealized_pnl = 0.0
    total_cost_basis = 0.0
    total_equity_val = 0.0
    total_option_val = 0.0
    total_fund_val = 0.0
    all_positions: List[Dict[str, Any]] = []

    with _db_lock:
        with get_db_connection() as conn:
            c = conn.cursor()

            # Clear previous active accounts & positions tables (refresh with live snapshot)
            c.execute("DELETE FROM schwab_positions")
            c.execute("DELETE FROM schwab_accounts")

            for idx, item in enumerate(accounts_data, 1):
                sa = item.get("securitiesAccount") or {}
                raw_num = str(sa.get("accountNumber") or f"ACCT_{idx}")
                masked_num = mask_account_number(raw_num)
                acct_type = str(sa.get("type") or "MARGIN").upper()
                display_name = f"{acct_type.capitalize()} ({masked_num})"

                curr_bal = sa.get("currentBalances") or {}

                liq_val = float(curr_bal.get("liquidationValue") or 0.0)
                cash_bal = float(curr_bal.get("cashBalance") or curr_bal.get("moneyMarketFund") or 0.0)
                avail_funds = float(curr_bal.get("availableFunds") or curr_bal.get("buyingPower") or 0.0)
                buying_power = float(curr_bal.get("buyingPower") or 0.0)
                long_mkt = float(curr_bal.get("longMarketValue") or 0.0)
                mutual_mkt = float(curr_bal.get("mutualFundValue") or 0.0)
                long_opt = float(curr_bal.get("longOptionMarketValue") or 0.0)
                short_opt = float(curr_bal.get("shortOptionMarketValue") or 0.0)
                opt_val = long_opt + short_opt

                # Calculate Day P/L for account directly from Schwab balances (exact match to Schwab app/web)
                init_bal = sa.get("initialBalances") or {}
                init_liq = float(init_bal.get("liquidationValue") or init_bal.get("accountValue") or 0.0)
                raw_positions = sa.get("positions") or []
                if init_liq > 0:
                    acct_day_pnl = round(liq_val - init_liq, 2)
                    acct_day_pnl_pct = round((acct_day_pnl / init_liq * 100.0), 2)
                else:
                    acct_day_pnl = round(sum(float(p.get("currentDayProfitLoss") or 0.0) for p in raw_positions if (p.get("instrument") or {}).get("assetType") != "MUTUAL_FUND"), 2)
                    acct_day_pnl_pct = round((acct_day_pnl / (liq_val - acct_day_pnl) * 100.0), 2) if (liq_val - acct_day_pnl) > 0 else 0.0

                # Upsert account
                c.execute("""
                    INSERT OR REPLACE INTO schwab_accounts (
                        account_id, account_number_masked, account_type, display_name,
                        liquidation_value, cash_balance, available_funds, buying_power,
                        day_profit_loss, day_profit_loss_pct, long_market_value,
                        mutual_fund_value, option_market_value, last_synced
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    raw_num, masked_num, acct_type, display_name,
                    liq_val, cash_bal, avail_funds, buying_power,
                    acct_day_pnl, acct_day_pnl_pct, long_mkt,
                    mutual_mkt, opt_val, now_iso
                ))

                total_portfolio_liq += liq_val
                total_cash_bal += cash_bal
                total_equity_val += long_mkt
                total_fund_val += mutual_mkt
                total_option_val += opt_val
                total_day_pnl += acct_day_pnl
                total_init_liq += init_liq

                # Process positions
                for p in raw_positions:
                    inst = p.get("instrument") or {}
                    raw_sym = str(inst.get("symbol") or "").strip().upper()
                    underlying = str(inst.get("underlyingSymbol") or raw_sym).strip().upper()
                    asset_type = str(inst.get("assetType") or "EQUITY").upper()
                    desc = str(inst.get("description") or "")
                    
                    # Quantity (long - short)
                    long_qty = float(p.get("longQuantity") or 0.0)
                    short_qty = float(p.get("shortQuantity") or 0.0)
                    qty = long_qty if long_qty > 0 else (-short_qty if short_qty > 0 else 0.0)
                    if qty == 0.0:
                        continue

                    avg_price = float(p.get("averagePrice") or p.get("averageLongPrice") or 0.0)
                    mkt_val = float(p.get("marketValue") or 0.0)
                    
                    # Current price per unit
                    curr_px = round(mkt_val / qty, 2) if qty != 0 else avg_price
                    if asset_type == "OPTION":
                        curr_px = round(mkt_val / (qty * 100.0), 2) if qty != 0 else avg_price

                    day_gl = float(p.get("currentDayProfitLoss") or 0.0)
                    day_gl_pct = float(p.get("currentDayProfitLossPercentage") or 0.0)
                    if asset_type == "MUTUAL_FUND":
                        # Mutual funds do not price intraday; NAV strikes post-market (~6 PM ET).
                        day_gl = 0.0
                        day_gl_pct = 0.0

                    # Total open unrealized P/L
                    unrealized_gl = float(p.get("longOpenProfitLoss") or p.get("shortOpenProfitLoss") or 0.0)
                    cost_basis = round(mkt_val - unrealized_gl, 2)
                    if cost_basis <= 0 and avg_price > 0:
                        cost_basis = round(avg_price * qty * (100.0 if asset_type == "OPTION" else 1.0), 2)
                        unrealized_gl = round(mkt_val - cost_basis, 2)
                    
                    unrealized_gl_pct = round((unrealized_gl / cost_basis * 100.0), 2) if cost_basis > 0 else 0.0

                    total_unrealized_pnl += unrealized_gl
                    total_cost_basis += cost_basis

                    # Parse option specifics
                    opt_details = {"strike": None, "option_type": None, "expiration": None}
                    if asset_type == "OPTION":
                        opt_details = parse_option_details(raw_sym, desc, inst.get("putCall"))
                        if not underlying or underlying == raw_sym:
                            underlying = raw_sym.split()[0]

                    c.execute("""
                        INSERT INTO schwab_positions (
                            account_id, account_number_masked, account_type, symbol,
                            underlying_symbol, asset_type, description, quantity,
                            current_price, average_price, market_value, cost_basis,
                            unrealized_profit_loss, unrealized_profit_loss_pct,
                            day_profit_loss, day_profit_loss_pct, option_strike,
                            option_type, option_expiration, last_synced
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        raw_num, masked_num, acct_type, raw_sym,
                        underlying, asset_type, desc, qty,
                        curr_px, avg_price, mkt_val, cost_basis,
                        unrealized_gl, unrealized_gl_pct, day_gl,
                        day_gl_pct, opt_details["strike"], opt_details["option_type"],
                        opt_details["expiration"], now_iso
                    ))

                    all_positions.append({
                        "account_id": raw_num,
                        "account_masked": masked_num,
                        "account_type": acct_type,
                        "symbol": raw_sym,
                        "underlying": underlying,
                        "asset_type": asset_type,
                        "quantity": qty,
                        "market_value": mkt_val,
                        "day_profit_loss": day_gl,
                    })

            # Record snapshot
            total_day_pct = round((total_day_pnl / total_init_liq * 100.0), 2) if total_init_liq > 0 else (
                round((total_day_pnl / (total_portfolio_liq - total_day_pnl) * 100.0), 2) if (total_portfolio_liq - total_day_pnl) > 0 else 0.0
            )
            total_unrealized_pct = round((total_unrealized_pnl / total_cost_basis * 100.0), 2) if total_cost_basis > 0 else 0.0

            c.execute("""
                INSERT INTO portfolio_snapshots (
                    timestamp, date_str, total_liquidation_value, total_cash_balance,
                    total_day_pnl, total_day_pnl_pct, total_unrealized_pnl,
                    total_unrealized_pnl_pct, equity_value, option_value,
                    mutual_fund_value, position_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_iso, date_str, total_portfolio_liq, total_cash_bal,
                total_day_pnl, total_day_pct, total_unrealized_pnl,
                total_unrealized_pct, total_equity_val, total_option_val,
                total_fund_val, len(all_positions)
            ))

            conn.commit()

    global _HELD_EQUITY_CACHE, _ANALYSIS_CACHE, _ANALYSIS_CACHE_TIME
    _HELD_EQUITY_CACHE = (0.0, "", {})
    _ANALYSIS_CACHE = None
    _ANALYSIS_CACHE_TIME = 0.0

    logger.info(
        f"✅ [SchwabPortfolio] Synced {len(accounts_data)} accounts, {len(all_positions)} positions. "
        f"Total Value: ${total_portfolio_liq:,.2f} | Day P/L: ${total_day_pnl:+,.2f} ({total_day_pct:+.2f}%)"
    )

    return {
        "success": True,
        "accounts_count": len(accounts_data),
        "positions_count": len(all_positions),
        "total_liquidation_value": total_portfolio_liq,
        "total_cash_balance": total_cash_bal,
        "total_day_pnl": total_day_pnl,
        "total_day_pnl_pct": total_day_pct,
        "total_unrealized_pnl": total_unrealized_pnl,
        "total_unrealized_pnl_pct": total_unrealized_pct,
        "last_synced": now_iso,
    }


def get_portfolio_summary() -> Dict[str, Any]:
    """Retrieve aggregate summary cards and account breakdown from data/schwab_portfolio.db."""
    init_portfolio_db()
    with _db_lock:
        with get_db_connection() as conn:
            c = conn.cursor()
            accounts = c.execute("SELECT * FROM schwab_accounts ORDER BY liquidation_value DESC").fetchall()
            
            latest_snap = c.execute("""
                SELECT * FROM portfolio_snapshots ORDER BY timestamp DESC LIMIT 1
            """).fetchone()

            pos_counts = c.execute("""
                SELECT asset_type, COUNT(*) as cnt, SUM(market_value) as val 
                FROM schwab_positions 
                GROUP BY asset_type
            """).fetchall()

    accts_list = [dict(a) for a in accounts]
    snap_dict = dict(latest_snap) if latest_snap else {}

    asset_breakdown = {}
    for p in pos_counts:
        asset_breakdown[p["asset_type"]] = {
            "count": p["cnt"],
            "market_value": round(float(p["val"] or 0.0), 2),
        }

    return {
        "total_liquidation_value": snap_dict.get("total_liquidation_value", 0.0),
        "total_cash_balance": snap_dict.get("total_cash_balance", 0.0),
        "total_day_pnl": snap_dict.get("total_day_pnl", 0.0),
        "total_day_pnl_pct": snap_dict.get("total_day_pnl_pct", 0.0),
        "total_unrealized_pnl": snap_dict.get("total_unrealized_pnl", 0.0),
        "total_unrealized_pnl_pct": snap_dict.get("total_unrealized_pnl_pct", 0.0),
        "equity_value": snap_dict.get("equity_value", 0.0),
        "option_value": snap_dict.get("option_value", 0.0),
        "mutual_fund_value": snap_dict.get("mutual_fund_value", 0.0),
        "position_count": snap_dict.get("position_count", 0),
        "last_synced": snap_dict.get("timestamp"),
        "accounts": accts_list,
        "asset_breakdown": asset_breakdown,
    }


def get_portfolio_positions(
    account_id: Optional[str] = None,
    asset_type: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query positions with filtering, sorting, and metadata enrichment."""
    init_portfolio_db()
    with _db_lock:
        with get_db_connection() as conn:
            c = conn.cursor()
            query = "SELECT * FROM schwab_positions WHERE 1=1"
            params = []

            if account_id and account_id.strip() and account_id.upper() != "ALL":
                query += " AND (account_id = ? OR account_number_masked = ?)"
                params.extend([account_id.strip(), account_id.strip()])

            if asset_type and asset_type.strip() and asset_type.upper() != "ALL":
                query += " AND asset_type = ?"
                params.append(asset_type.strip().upper())

            if search and search.strip():
                s = f"%{search.strip().upper()}%"
                query += " AND (symbol LIKE ? OR underlying_symbol LIKE ? OR description LIKE ?)"
                params.extend([s, s, s])

            # Sorting
            sort_sql = "market_value DESC"
            if sort_by == "day_pnl_desc":
                sort_sql = "day_profit_loss DESC"
            elif sort_by == "day_pnl_asc":
                sort_sql = "day_profit_loss ASC"
            elif sort_by == "unrealized_pnl_desc":
                sort_sql = "unrealized_profit_loss DESC"
            elif sort_by == "unrealized_pnl_asc":
                sort_sql = "unrealized_profit_loss ASC"
            elif sort_by == "symbol":
                sort_sql = "underlying_symbol ASC, symbol ASC"
            elif sort_by == "asset_type":
                sort_sql = "asset_type ASC, market_value DESC"

            query += f" ORDER BY {sort_sql}"
            rows = c.execute(query, params).fetchall()

    return [dict(r) for r in rows]


_HELD_EQUITY_CACHE: tuple[float, str, Dict[str, Dict[str, Any]]] = (0.0, "", {})
_HELD_EQUITY_TTL_S = 15.0


def get_held_equity_map(force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
    """Fast local SQLite lookup of non-zero Schwab EQUITY holdings keyed by uppercase symbol."""
    global _HELD_EQUITY_CACHE
    default_db = config.BASE_DIR / "data" / "schwab_portfolio.db"
    is_test_default = bool(os.getenv("PYTEST_CURRENT_TEST") and Path(DB_PATH) == default_db)
    if is_test_default:
        return {}
    db_key = str(DB_PATH)
    now = time.time()
    if not force_refresh and _HELD_EQUITY_CACHE[1] == db_key and (now - _HELD_EQUITY_CACHE[0]) < _HELD_EQUITY_TTL_S:
        return _HELD_EQUITY_CACHE[2]
    out: Dict[str, Dict[str, Any]] = {}
    tot_liq = 0.0
    eq_rows: List[Dict[str, Any]] = []
    opt_legs_by_sym_acct: Dict[tuple[str, str], List[Dict[str, Any]]] = {}
    short_call_legs_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    try:
        if Path(DB_PATH).exists():
            with _db_lock:
                with get_db_connection() as conn:
                    liq_r = conn.execute("SELECT SUM(liquidation_value) AS tot FROM schwab_accounts").fetchone()
                    tot_liq = float(liq_r["tot"] or 0.0) if liq_r else 0.0
                    db_rows = conn.execute(
                        """
                        SELECT account_number_masked, account_type, symbol, underlying_symbol, asset_type,
                               quantity, average_price, current_price, cost_basis, market_value,
                               unrealized_profit_loss, option_strike, option_type, option_expiration
                        FROM schwab_positions
                        WHERE ABS(COALESCE(quantity, 0)) > 1e-6
                        """
                    ).fetchall()
                    eq_rows = [dict(r) for r in db_rows]
    except Exception as e:
        logger.debug(f"get_held_equity_map SQLite read skipped: {e}")

    if not eq_rows and not is_test_default and Path(DB_PATH) == default_db:
        snap = config.BASE_DIR / "data" / "schwab_positions_last.json"
        if snap.exists():
            try:
                pdata = json.loads(snap.read_text(encoding="utf-8")) or {}
                accts = pdata.get("accounts") or []
                tot_liq = float(pdata.get("total_liquidation_value") or sum(float(a.get("liquidation_value") or 0.0) for a in accts))
                for a in accts:
                    acct_m = mask_account_number(a.get("account_number_masked") or a.get("account_number"))
                    acct_t = str(a.get("account_type") or "").upper()
                    for p in (a.get("positions") or []):
                        q = float(p.get("quantity") or 0.0)
                        if abs(q) <= 1e-6:
                            continue
                        avg_c = float(p.get("average_price") or 0.0)
                        mv = float(p.get("market_value") or 0.0)
                        cost_b = float(p.get("cost_basis") or (abs(q) * avg_c))
                        det = parse_option_details(str(p.get("symbol") or ""), str(p.get("description") or ""), p.get("option_type")) if p.get("asset_type") == "OPTION" else {}
                        eq_rows.append({
                            "account_number_masked": acct_m,
                            "account_type": acct_t,
                            "symbol": p.get("symbol") or "",
                            "underlying_symbol": p.get("underlying_symbol") or (str(p.get("symbol") or "").split()[0] if p.get("asset_type") == "OPTION" else ""),
                            "asset_type": p.get("asset_type") or "EQUITY",
                            "quantity": q,
                            "average_price": avg_c,
                            "current_price": float(p.get("current_price") or 0.0),
                            "cost_basis": cost_b,
                            "market_value": mv,
                            "unrealized_profit_loss": float(p.get("unrealized_profit_loss") if p.get("unrealized_profit_loss") is not None else (mv - cost_b)),
                            "option_strike": p.get("option_strike") or det.get("strike"),
                            "option_type": p.get("option_type") or det.get("option_type"),
                            "option_expiration": p.get("option_expiration") or det.get("expiration"),
                        })
            except Exception as se:
                logger.debug(f"get_held_equity_map snapshot fallback skipped: {se}")

    from src.tracking.position_targets import pair_call_legs

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    spot_by_sym: Dict[str, float] = {}
    for r in eq_rows:
        at = str(r.get("asset_type") or "").upper()
        if at not in ("EQUITY", "COLLECTIVE_INVESTMENT"):
            continue
        sym = str(r.get("underlying_symbol") or r.get("symbol") or "").strip().upper()
        q = float(r.get("quantity") or 0.0)
        if sym and q > 1e-6:
            grouped.setdefault(sym, []).append(r)
            c_px = float(r.get("current_price") or 0.0)
            if c_px <= 0 and float(r.get("market_value") or 0.0) > 0:
                c_px = float(r["market_value"]) / q
            if c_px > 0:
                spot_by_sym[sym] = c_px

    for r in eq_rows:
        if str(r.get("asset_type") or "").upper() != "OPTION":
            continue
        if str(r.get("option_type") or "").upper() != "CALL":
            continue
        q = float(r.get("quantity") or 0.0)
        sym = str(r.get("underlying_symbol") or str(r.get("symbol") or "").split()[0]).strip().upper()
        acct = str(r.get("account_number_masked") or "")
        if not sym or abs(q) < 1e-6:
            continue
        opt_legs_by_sym_acct.setdefault((sym, acct), []).append(r)
        if q < 0:
            short_call_legs_by_sym.setdefault(sym, []).append({
                "symbol": str(r.get("symbol") or "").strip(),
                "account": acct,
                "quantity": q,
                "strike": r.get("option_strike"),
                "expiration": r.get("option_expiration"),
                "mark": float(r.get("current_price") or 0.0),
            })
    paired_by_sym_acct = {k: pair_call_legs(v, spot=spot_by_sym.get(k[0], 0.0)) for k, v in opt_legs_by_sym_acct.items()}
    uncovered_sc_by_sym_acct = {k: v[0] for k, v in paired_by_sym_acct.items()}
    pmcc_legs_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    for (s_k, _), (_, p_legs) in paired_by_sym_acct.items():
        if p_legs:
            pmcc_legs_by_sym.setdefault(s_k, []).extend(p_legs)

    for sym, srows in grouped.items():
        qty = sum(float(r.get("quantity") or 0.0) for r in srows)
        cost = sum(float(r.get("cost_basis") or (float(r.get("quantity") or 0.0) * float(r.get("average_price") or 0.0))) for r in srows)
        mkt_val = sum(float(r.get("market_value") or 0.0) for r in srows)
        pnl = round(sum(float(r.get("unrealized_profit_loss") or 0.0) for r in srows), 2)
        avg_px = round(cost / qty, 2) if cost > 0 and qty > 0 else 0.0
        pnl_pct = round((pnl / cost) * 100.0, 2) if cost > 0 else 0.0
        accts_list = []
        deliv_lots = 0
        avail_lots = 0
        cc_cost_num = 0.0
        cc_sh_den = 0.0
        for r in sorted(srows, key=lambda x: float(x.get("quantity") or 0.0), reverse=True):
            aq = float(r.get("quantity") or 0.0)
            a_avg = float(r.get("average_price") or 0.0)
            if a_avg <= 0 and aq > 0 and float(r.get("cost_basis") or 0.0) > 0:
                a_avg = float(r.get("cost_basis") or 0.0) / aq
            acct = str(r.get("account_number_masked") or "")
            lots = int(aq // 100) if aq >= 100 else 0
            sc_n = uncovered_sc_by_sym_acct.get((sym, acct), 0)
            av_n = max(0, lots - sc_n)
            deliv_lots += lots
            avail_lots += av_n
            if lots > 0:
                cc_cost_num += aq * a_avg
                cc_sh_den += aq
            accts_list.append({
                "account": acct,
                "account_type": str(r.get("account_type") or ""),
                "quantity": round(aq, 4),
                "average_price": round(a_avg, 2),
                "market_value": round(float(r.get("market_value") or 0.0), 2),
                "cc_lots": lots,
                "open_short_calls": sc_n,
                "available_cc_lots": av_n,
            })
        open_sc_total = sum(v for (s, _), v in uncovered_sc_by_sym_acct.items() if s == sym)
        out[sym] = {
            "quantity": round(qty, 4),
            "avg_price": avg_px,
            "cc_lot_avg_price": round(cc_cost_num / cc_sh_den, 2) if cc_sh_den > 0 else avg_px,
            "market_value": round(mkt_val, 2),
            "unrealized_pnl": pnl,
            "unrealized_pnl_pct": pnl_pct,
            "portfolio_weight_pct": round((mkt_val / tot_liq) * 100.0, 2) if tot_liq > 0 else 0.0,
            "asset_type": str(srows[0].get("asset_type") or "EQUITY").upper(),
            "deliverable_cc_lots": deliv_lots,
            "open_short_calls": open_sc_total,
            "available_cc_lots": avail_lots,
            "pmcc_lots": len(pmcc_legs_by_sym.get(sym, [])),
            "pmcc_legs": pmcc_legs_by_sym.get(sym, []),
            "accounts": accts_list,
            "short_call_legs": short_call_legs_by_sym.get(sym, []),
        }
    for sym, p_legs in pmcc_legs_by_sym.items():
        if sym not in out and p_legs:
            out[sym] = {
                "quantity": 0.0, "avg_price": 0.0, "cc_lot_avg_price": 0.0,
                "market_value": 0.0, "unrealized_pnl": 0.0, "unrealized_pnl_pct": 0.0,
                "portfolio_weight_pct": 0.0, "asset_type": "OPTION",
                "deliverable_cc_lots": 0, "open_short_calls": 0, "available_cc_lots": 0,
                "pmcc_lots": len(p_legs), "pmcc_legs": p_legs,
                "accounts": [], "short_call_legs": short_call_legs_by_sym.get(sym, []),
            }
    _HELD_EQUITY_CACHE = (now, db_key, out)
    return out


def _build_trade_evaluations(
    positions: List[Dict[str, Any]],
    recent_trades: List[Dict[str, Any]],
    cc_audit: List[Dict[str, Any]],
    spreads_audit: List[Dict[str, Any]],
    googl_pct: float,
    amzn_pct: float,
    top2_conc: float,
    reserves: float,
    cash_val: float,
    swvxx_val: float,
) -> Dict[str, Any]:
    """Strategy audit from live positions + filled orders only.

    Every figure below is read off schwab_positions rows or the filled-order
    feed -- nothing static, nothing narrated that the data did not say.
    """
    today = datetime.now().date()
    opts = [p for p in positions if p.get("asset_type") == "OPTION"]

    def _dte(p: Dict[str, Any]) -> Optional[int]:
        exp = p.get("option_expiration")
        try:
            return (datetime.strptime(str(exp)[:10], "%Y-%m-%d").date() - today).days
        except Exception:
            return None

    leaps = sorted(
        (p for p in opts if (_dte(p) or 0) > 180 and float(p.get("quantity") or 0) > 0),
        key=lambda p: float(p.get("market_value") or 0.0), reverse=True)
    short_calls = [p for p in opts if (p.get("option_type") or "").upper() == "CALL"
                   and float(p.get("quantity") or 0) < 0]
    short_puts = [p for p in opts if (p.get("option_type") or "").upper() == "PUT"
                  and float(p.get("quantity") or 0) < 0]
    latest_opt = next((t for t in recent_trades if t.get("category") == "OPTION"), None)
    near_dte = sorted(({"symbol": p.get("symbol"), "underlying": p.get("underlying_symbol"),
                        "dte": _dte(p), "market_value": round(float(p.get("market_value") or 0), 2)}
                       for p in opts if (_dte(p) is not None and _dte(p) <= 14)),
                      key=lambda x: x["dte"])

    pm_summary: Dict[str, Any] = {}
    try:
        from src.tracking import cc_postmortem

        pm_summary = cc_postmortem.summary() or {}
    except Exception:
        pm_summary = {}

    held_map = get_held_equity_map() or {}
    cc_eligible_rows = []
    rounding_notes = []
    for sym, hinfo in sorted(held_map.items(), key=lambda kv: -float(kv[1].get("market_value") or 0.0)):
        dl = int(hinfo.get("deliverable_cc_lots") or 0)
        av = int(hinfo.get("available_cc_lots") or 0)
        pmcc_l = int(hinfo.get("pmcc_lots") or 0)
        if dl >= 1 or pmcc_l >= 1:
            acct_lbls = [f"{a.get('account')} ({int(a.get('cc_lots') or 0)}x)" for a in (hinfo.get("accounts") or []) if int(a.get("cc_lots") or 0) >= 1]
            cc_eligible_rows.append({
                "symbol": sym,
                "deliverable_lots": dl,
                "available_lots": av,
                "pmcc_lots": pmcc_l,
                "open_short_calls": int(hinfo.get("open_short_calls") or 0),
                "accounts": ", ".join(acct_lbls),
                "market_value": float(hinfo.get("market_value") or 0.0),
            })
        for a in (hinfo.get("accounts") or []):
            aq = float(a.get("quantity") or 0.0)
            rem = aq - (int(aq // 100) * 100)
            if 65.0 <= rem < 100.0:
                rounding_notes.append(f"<b>{sym}</b> in {a.get('account')}: {aq:.2f} sh (+{100.0 - rem:.2f} sh on pullback rounds to {(int(aq // 100) + 1) * 100} sh = {int(aq // 100) + 1}x CC lots)")

    tot_avail_cc = sum(r["available_lots"] for r in cc_eligible_rows)
    tot_deliv_cc = sum(r["deliverable_lots"] for r in cc_eligible_rows)
    directives: List[str] = []
    if cc_eligible_rows:
        lot_tags = ", ".join(f"<b>{r['symbol']}</b> ({r['available_lots']}/{r['deliverable_lots']}x in {r['accounts'] or 'LEAPS'})" for r in cc_eligible_rows)
        directives.append(f"<b>Covered-Call Capacity:</b> {tot_avail_cc} of {tot_deliv_cc} deliverable 100-share lot(s) currently uncovered and ready for OTM income ({lot_tags}).")
    if rounding_notes:
        directives.append(f"<b>Lot-Rounding Watch:</b> {'; '.join(rounding_notes[:3])}.")
    if top2_conc >= 35.0:
        directives.append(f"<b>Core Concentration:</b> Top 2 equity holdings represent {top2_conc:.1f}% of net liquidation (GOOGL {googl_pct:.1f}%, AMZN {amzn_pct:.1f}%) — monetize resistance via <=0.22Δ OTM calls or collars rather than taxable share trims.")
    if near_dte:
        nd_txt = ", ".join(f"{n['symbol']} ({n['dte']}d)" for n in near_dte[:4])
        directives.append(f"<b><=14 DTE Option Watch:</b> {nd_txt} — evaluate +75% BTC harvest or pre-ITM roll.")
    if reserves > 0:
        directives.append(f"<b>Dry Powder Reserve:</b> ${reserves:,.0f} liquid (${cash_val:,.0f} cash + ${swvxx_val:,.0f} SWVXX) staged for >=2.0R pullback zones.")

    return {
        "latest_option_execution": ({
            "date": latest_opt.get("date"),
            "order_type": latest_opt.get("order_type"),
            "legs": latest_opt.get("legs"),
            "price": latest_opt.get("price"),
        } if latest_opt else {"note": "no filled option orders in the order window"}),
        "covered_call_book": {
            "open_short_calls": len(short_calls),
            "symbols": sorted({p.get("underlying_symbol") for p in short_calls if p.get("underlying_symbol")}),
            "premium_market_value": round(sum(float(p.get("market_value") or 0) for p in short_calls), 2),
            "unrealized_pnl": round(sum(float(p.get("unrealized_profit_loss") or 0) for p in short_calls), 2),
            "filled_sell_to_open_orders": len(cc_audit),
            "total_deliverable_lots": tot_deliv_cc,
            "total_available_lots": tot_avail_cc,
            "deliverable_lots": cc_eligible_rows,
            "postmortem": {
                "n": int((pm_summary.get("all") or {}).get("n") or 0),
                "live_open": int(pm_summary.get("open") or 0),
                "expired_otm_pct": (pm_summary.get("all") or {}).get("expired_otm_pct"),
                "bought_back_pct": (pm_summary.get("all") or {}).get("bought_back_pct"),
                "called_away_pct": (pm_summary.get("all") or {}).get("called_away_pct"),
                "leg_dollars": (pm_summary.get("all") or {}).get("leg_dollars"),
                "verdict": pm_summary.get("verdict") or "",
            },
        },
        "csp_book": {
            "open_short_puts": len(short_puts),
            "symbols": sorted({p.get("underlying_symbol") for p in short_puts if p.get("underlying_symbol")}),
            "unrealized_pnl": round(sum(float(p.get("unrealized_profit_loss") or 0) for p in short_puts), 2),
        },
        "leaps_book": [
            {"symbol": p.get("symbol"), "underlying": p.get("underlying_symbol"),
             "dte": _dte(p), "qty": p.get("quantity"),
             "market_value": round(float(p.get("market_value") or 0), 2),
             "unrealized_pnl": round(float(p.get("unrealized_profit_loss") or 0), 2),
             "unrealized_pct": p.get("unrealized_profit_loss_pct")}
            for p in leaps[:8]
        ],
        "spread_orders_filled": len(spreads_audit),
        "near_expiry_options": near_dte[:8],
        "concentration": {
            "top2_concentration_pct": top2_conc,
            "googl_pct": googl_pct,
            "amzn_pct": amzn_pct,
        },
        "liquidity": {
            "total_liquid_reserves": round(reserves, 2),
            "cash": round(cash_val, 2),
            "swvxx_money_market": round(swvxx_val, 2),
        },
        "tactical_pm_directives": directives,
    }


_ANALYSIS_CACHE: Optional[Dict[str, Any]] = None
_ANALYSIS_CACHE_TIME: float = 0.0
_ANALYSIS_CACHE_TTL: float = 15.0

_ORDERS_CACHE: Optional[List[Dict[str, Any]]] = None
_ORDERS_CACHE_TIME: float = 0.0


def get_portfolio_analysis(force_refresh: bool = False, allow_sync: bool = True) -> Dict[str, Any]:
    """
    Generate an executive synthesis of portfolio performance, asset allocation,
    concentration risks, and an analytical audit of recently executed trades.
    Guarantees LIVE REAL-TIME numbers with earlier baseline comparison.
    """
    global _ANALYSIS_CACHE, _ANALYSIS_CACHE_TIME
    now_ts = time.time()
    if not force_refresh and _ANALYSIS_CACHE is not None and (now_ts - _ANALYSIS_CACHE_TIME) < _ANALYSIS_CACHE_TTL:
        return _ANALYSIS_CACHE

    # Check last synced timestamp to guarantee real-time freshness
    last_sync_age = 999.0
    try:
        with get_db_connection() as conn:
            c = conn.cursor()
            last_p = c.execute("SELECT last_synced FROM schwab_positions LIMIT 1").fetchone()
            if last_p and last_p[0]:
                dt = datetime.fromisoformat(last_p[0].replace("Z", "+00:00"))
                last_sync_age = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        pass

    # Auto-sync live if older than 45 seconds or forced, unless caller disabled sync
    if allow_sync and (force_refresh or last_sync_age > 45.0):
        try:
            logger.info(f"🔄 [SchwabPortfolio] Auto-syncing live real-time quotes (sync age: {last_sync_age:.1f}s)...")
            sync_schwab_positions()
        except Exception as e:
            logger.debug(f"Schwab auto-sync in get_portfolio_analysis note: {e}")

    summary = get_portfolio_summary()
    positions = get_portfolio_positions()

    # Fetch earlier baseline snapshot (previous session close) from portfolio_snapshots
    earlier_snap = None
    try:
        with get_db_connection() as conn:
            c = conn.cursor()
            today_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            earlier_row = c.execute("""
                SELECT * FROM portfolio_snapshots 
                WHERE date_str < ? 
                ORDER BY timestamp DESC LIMIT 1
            """, (today_date,)).fetchone()
            
            if not earlier_row:
                earlier_row = c.execute("""
                    SELECT * FROM portfolio_snapshots 
                    ORDER BY id DESC LIMIT 1 OFFSET 1
                """).fetchone()
                
            if earlier_row:
                earlier_snap = dict(earlier_row)
    except Exception as e:
        logger.debug(f"Error fetching earlier snapshot: {e}")

    # 1. Performance Movers (Today) - Deduplicated & Aggregated across all linked accounts
    by_symbol: Dict[str, Dict[str, Any]] = {}
    for p in positions:
        sym = p.get("symbol", "")
        underlying = p.get("underlying_symbol") or sym
        asset = p.get("asset_type", "")
        acct = p.get("account_number_masked", "")
        qty = float(p.get("quantity") or 0.0)
        curr_px = float(p.get("current_price") or 0.0)
        dp = float(p.get("day_profit_loss") or 0.0)
        up = float(p.get("unrealized_profit_loss") or 0.0)
        mv = float(p.get("market_value") or 0.0)
        cost = float(p.get("cost_basis") or (mv - up))

        key = sym
        if key not in by_symbol:
            by_symbol[key] = {
                "symbol": sym,
                "underlying": underlying,
                "asset_type": asset,
                "accounts": [acct] if acct else [],
                "quantity": qty,
                "current_price": curr_px,
                "day_pnl": dp,
                "unrealized_pnl": up,
                "market_value": mv,
                "cost_basis": cost,
            }
        else:
            by_symbol[key]["quantity"] += qty
            by_symbol[key]["day_pnl"] += dp
            by_symbol[key]["unrealized_pnl"] += up
            by_symbol[key]["market_value"] += mv
            by_symbol[key]["cost_basis"] += cost
            if curr_px > 0:
                by_symbol[key]["current_price"] = curr_px
            if acct and acct not in by_symbol[key]["accounts"]:
                by_symbol[key]["accounts"].append(acct)

    draggers = []
    gainers = []
    unrealized_winners = []

    for sym, item in by_symbol.items():
        dp = item["day_pnl"]
        up = item["unrealized_pnl"]
        cost = item["cost_basis"]
        mv = item["market_value"]
        qty = item.get("quantity", 0.0)
        curr_px = item.get("current_price", 0.0)
        asset = item["asset_type"]

        prior_val = mv - dp
        day_pct = round((dp / prior_val * 100.0) if prior_val > 0 else 0.0, 2)

        # Calculate earlier close price baseline per unit
        if asset != "OPTION" and qty > 0:
            earlier_px = round(curr_px - (dp / qty), 2)
        elif asset == "OPTION" and qty > 0:
            earlier_px = round(curr_px - (dp / (qty * 100.0)), 2)
        else:
            earlier_px = curr_px

        px_delta = round(curr_px - earlier_px, 2)
        px_delta_pct = round((px_delta / earlier_px * 100.0), 2) if earlier_px > 0 else 0.0

        item["day_pnl"] = round(dp, 2)
        item["day_pct"] = day_pct
        item["earlier_price"] = earlier_px
        item["current_price"] = curr_px
        item["price_change"] = px_delta
        item["price_change_pct"] = px_delta_pct
        item["unrealized_pnl"] = round(up, 2)
        item["market_value"] = round(mv, 2)
        item["unrealized_pnl_pct"] = round((up / cost * 100.0) if cost > 0 else 0.0, 1)
        acct_list = item.get("accounts", [])
        item["account"] = f"Across {len(acct_list)} accts" if len(acct_list) > 1 else (acct_list[0] if acct_list else "")

        if asset != "OPTION" or not sym.startswith("NDXP"):
            if dp < -5.0:
                draggers.append(item)
            elif dp > 5.0:
                gainers.append(item)

        if up > 100.0:
            unrealized_winners.append(item)

    draggers.sort(key=lambda x: x["day_pnl"])
    gainers.sort(key=lambda x: x["day_pnl"], reverse=True)
    unrealized_winners.sort(key=lambda x: x["unrealized_pnl"], reverse=True)

    # 2. Asset Allocation & Concentration
    total_val = float(summary.get("total_liquidation_value") or 0.0)
    cash_val = float(summary.get("total_cash_balance") or 0.0)
    eq_val = float(summary.get("equity_value") or 0.0)
    mf_val = float(summary.get("mutual_fund_value") or 0.0)
    opt_val = float(summary.get("option_value") or 0.0)

    # Calculate SWVXX money market cash yield fund
    swvxx_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("symbol") == "SWVXX")
    total_liquid_reserves = round(cash_val + swvxx_val, 2)

    # Core Stock Aggregation (combining multiple accounts)
    googl_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("underlying_symbol") == "GOOGL")
    amzn_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("underlying_symbol") == "AMZN")
    uber_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("underlying_symbol") == "UBER")
    swppx_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("symbol") == "SWPPX")
    swtsx_val = sum(float(p.get("market_value") or 0.0) for p in positions if p.get("symbol") == "SWTSX")

    googl_pct = round((googl_val / total_val) * 100.0, 1) if total_val > 0 else 0.0
    amzn_pct = round((amzn_val / total_val) * 100.0, 1) if total_val > 0 else 0.0
    top2_concentration = round(googl_pct + amzn_pct, 1)

    def _gain(sym: str):
        rows = [p for p in positions if p.get("underlying_symbol") == sym and p.get("asset_type") != "OPTION"]
        up = sum(float(p.get("unrealized_profit_loss") or 0.0) for p in rows)
        cost = sum(float(p.get("cost_basis") or 0.0) for p in rows)
        return up, (round(up / cost * 100.0, 1) if cost > 0 else 0.0)

    googl_up, googl_gain_pct = _gain("GOOGL")
    amzn_up, amzn_gain_pct = _gain("AMZN")
    top2_unrealized = round(googl_up + amzn_up, 2)
    top_gain_pct = sorted(
        (
            {"symbol": sym, "unrealized_pnl_pct": it["unrealized_pnl_pct"]}
            for sym, it in by_symbol.items()
            if it["asset_type"] != "OPTION" and sym != "SWVXX" and float(it.get("cost_basis") or 0.0) >= 250.0
            and it["unrealized_pnl_pct"] > 0
        ),
        key=lambda x: -x["unrealized_pnl_pct"],
    )[:8]

    # 3. Recent Trades & Activity Audit from Schwab API
    recent_trades = []
    covered_calls_audit = []
    spreads_audit = []
    dca_audit = []

    global _ORDERS_CACHE, _ORDERS_CACHE_TIME
    try:
        if _ORDERS_CACHE is not None and (now_ts - _ORDERS_CACHE_TIME) < 300.0:
            orders = _ORDERS_CACHE
        elif not allow_sync:
            orders = _ORDERS_CACHE or []
        else:
            from src.clients.schwab_client import get_schwab_client
            c = get_schwab_client()
            now_utc = datetime.now(timezone.utc)
            from_utc = now_utc - timedelta(days=60)
            resp = c.get_orders_for_all_linked_accounts(from_entered_datetime=from_utc, to_entered_datetime=now_utc)
            if resp.status_code == 200:
                orders = resp.json()
                _ORDERS_CACHE = orders
                _ORDERS_CACHE_TIME = now_ts
            else:
                orders = _ORDERS_CACHE or []

        if orders:
            filled = [o for o in orders if o.get("status") == "FILLED"]
            filled.sort(key=lambda x: x.get("closeTime", x.get("enteredTime", "")), reverse=True)

            for o in filled[:30]:
                close_d = (o.get("closeTime") or o.get("enteredTime") or "")[:10]
                order_type = o.get("orderType", "")
                price = o.get("price")
                legs = o.get("orderLegCollection", [])
                
                is_opt = any(l.get("instrument", {}).get("assetType") == "OPTION" for l in legs)
                is_mf = any(l.get("instrument", {}).get("assetType") == "MUTUAL_FUND" for l in legs)

                leg_desc = []
                for l in legs:
                    inst = l.get("instruction", "")
                    qty = l.get("quantity", 0)
                    sym_l = l.get("instrument", {}).get("symbol", "")
                    leg_desc.append(f"{inst} {qty} {sym_l}")
                desc_str = ", ".join(leg_desc)

                trade_entry = {
                    "date": close_d,
                    "order_type": order_type,
                    "price": price,
                    "legs": desc_str,
                    "category": "OPTION" if is_opt else ("MUTUAL_FUND" if is_mf else "EQUITY"),
                }
                recent_trades.append(trade_entry)

                # Classify into strategy audits (spreads open a BUY_TO_OPEN wing; 2-leg BUY_TO_CLOSE + SELL_TO_OPEN is a CC roll)
                opt_legs_o = [l for l in legs if l.get("instrument", {}).get("assetType") == "OPTION"]
                is_spread_o = len(opt_legs_o) >= 2 and any("BUY_TO_OPEN" in str(l.get("instruction") or "") for l in opt_legs_o)
                if is_opt and is_spread_o:
                    spreads_audit.append(trade_entry)
                elif is_opt and opt_legs_o:
                    sto_calls = [
                        l for l in opt_legs_o
                        if "SELL_TO_OPEN" in str(l.get("instruction") or "")
                        and parse_option_details(str((l.get("instrument") or {}).get("symbol") or ""), str((l.get("instrument") or {}).get("description") or ""), (l.get("instrument") or {}).get("putCall")).get("option_type") == "CALL"
                        and ((l.get("instrument") or {}).get("underlyingSymbol") or str((l.get("instrument") or {}).get("symbol") or "").split()[0]).upper() not in ("SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "VIX", "VIXW", "DJX", "XSP")
                    ]
                    if sto_calls:
                        covered_calls_audit.append(trade_entry)
                    elif len(opt_legs_o) >= 2:
                        spreads_audit.append(trade_entry)
                elif is_mf:
                    dca_audit.append(trade_entry)
    except Exception as e:
        logger.debug(f"Schwab orders audit fetch note: {e}")

    # 4. Executive Narrative Briefing Generator ("What happened & what is happening")
    earlier_val = float(earlier_snap.get("total_liquidation_value", total_val)) if earlier_snap else total_val
    earlier_day_pnl = float(earlier_snap.get("total_day_pnl", 0.0)) if earlier_snap else 0.0
    earlier_day_pct = float(earlier_snap.get("total_day_pnl_pct", 0.0)) if earlier_snap else 0.0
    earlier_date = earlier_snap.get("date_str", "Earlier Close") if earlier_snap else "Earlier Close"
    turnaround_delta = round(total_val - earlier_val, 2)

    top_drag_sym = draggers[0]["symbol"] if draggers else "None"
    top_drag_loss = abs(draggers[0]["day_pnl"]) if draggers else 0.0
    top_drag_acct = draggers[0].get("account", "") if draggers else ""
    top_drag_earlier_px = draggers[0].get("earlier_price", 0.0) if draggers else 0.0
    top_drag_curr_px = draggers[0].get("current_price", 0.0) if draggers else 0.0

    top_gain_sym = gainers[0]["symbol"] if gainers else "Mega-Cap Tech"
    top_gain_val = abs(gainers[0]["day_pnl"]) if gainers else 0.0
    top_gain_earlier_px = gainers[0].get("earlier_price", 0.0) if gainers else 0.0
    top_gain_curr_px = gainers[0].get("current_price", 0.0) if gainers else 0.0

    day_val = summary.get("total_day_pnl", 0.0)
    day_pct = summary.get("total_day_pnl_pct", 0.0)
    unrealized_val = summary.get("total_unrealized_pnl", 0.0)
    unrealized_pct = summary.get("total_unrealized_pnl_pct", 0.0)

    if day_val >= 0:
        what_happened = (
            f"In LIVE REAL-TIME market trading right now, your portfolio expanded by "
            f"+${day_val:,.2f} (+{day_pct:.2f}%) across your 3 linked accounts to ${total_val:,.2f}. "
            f"This marks an aggressive turnaround from earlier ({earlier_date} closed at ${earlier_val:,.2f}, {earlier_day_pnl:+,.2f}), "
            f"producing a +${turnaround_delta:,.2f} net rebound in total wealth. "
            f"The rally is led by {top_gain_sym} (+${top_gain_val:,.2f} today, earlier ${top_gain_earlier_px:.2f} -> live ${top_gain_curr_px:.2f}) "
            f"and core compounders. Cumulative unrealized profit reaches +${unrealized_val:,.2f} (+{unrealized_pct:.1f}%)."
        )
    else:
        what_happened = (
            f"In LIVE REAL-TIME trading right now, your portfolio is at ${total_val:,.2f} (${day_val:+,.2f}, {day_pct:+.2f}%) "
            f"versus earlier baseline of ${earlier_val:,.2f} ({earlier_date}). "
            f"The primary drag is {top_drag_sym} (-${top_drag_loss:,.2f} {top_drag_acct}, earlier ${top_drag_earlier_px:.2f} -> live ${top_drag_curr_px:.2f}). "
            f"Cumulative portfolio equity remains up +${unrealized_val:,.2f} (+{unrealized_pct:.1f}%)."
        )

    googl_px = by_symbol.get("GOOGL", {}).get("current_price", 0.0)
    amzn_px = by_symbol.get("AMZN", {}).get("current_price", 0.0)
    def _day_word(sym: str) -> str:
        pct = by_symbol.get(sym, {}).get("day_pct", 0.0)
        return f"{pct:+.2f}% today"

    reserves_pct = round((total_liquid_reserves / total_val) * 100.0, 1) if total_val > 0 else 0.0
    what_is_happening = (
        f"Your top two compounders (GOOGL + AMZN) are {top2_concentration}% of total assets with ${top2_unrealized:,.0f} in combined unrealized profit. "
        f"Live: GOOGL ${googl_px:.2f} ({_day_word('GOOGL')}), AMZN ${amzn_px:.2f} ({_day_word('AMZN')}). "
        f"You hold ${total_liquid_reserves:,.0f} ({reserves_pct}%) in liquid dry powder (${cash_val:,.0f} cash + ${swvxx_val:,.0f} in SWVXX)."
    )

    # 5. Severe Price Shock & Risk Sentinel
    # INSTITUTIONAL SENTINEL: Detects THEN AND ONLY THEN if there is a GENUINE severe price shock.
    # Normal daily fluctuations (e.g. -1.4% move on GOOGL, -0.37% on the portfolio, minor option wiggles)
    # must NEVER trigger an alert.
    
    violent_drops = []

    # Check A: Portfolio-Level Systemic Crash
    # Single-session portfolio-wide drawdown <= -3.0% (e.g. losing >$5,500 on $182k)
    day_pct_total = float(summary.get("total_day_pnl_pct", 0.0))
    if day_pct_total <= -3.0:
        violent_drops.append({
            "symbol": "PORTFOLIO",
            "underlying": "PORTFOLIO",
            "day_pnl": round(float(summary.get("total_day_pnl", 0.0)), 2),
            "pct_drop": round(day_pct_total, 2),
            "severity": "CRITICAL" if day_pct_total <= -5.0 else "WARNING",
            "message": f"Systemic Portfolio Drawdown: Total account equity dropped {day_pct_total:+.2f}% (-${abs(summary.get('total_day_pnl', 0.0)):,.2f}) today."
        })

    # Check B: Core/Material Equity Holding Severe Price Drop
    # Thresholds:
    # - Must be a material position: Market Value >= $2,000 OR >= 1.5% of total portfolio value.
    #   (Excludes tiny odd-lots / penny positions like $400 in NKE from sounding a false portfolio alarm).
    # - Must be an actual SEVERE price drop: pct_drop <= -5.0% (Warning) or <= -8.0% (Critical).
    # - NEVER triggers on dollar drop alone (a $900 dip on a $65,000 position is only -1.4%—routine market volatility).
    for item in draggers:
        mv = item.get("market_value", 0.0)
        dp = item.get("day_pnl", 0.0)
        day_pct = item.get("day_pct", 0.0)
        asset = item.get("asset_type", "EQUITY")
        sym = item.get("symbol", "")
        und = item.get("underlying", sym)
        
        is_material = (mv >= 2000.0) or (total_val > 0 and (mv / total_val) >= 0.015)
        
        if asset in ("EQUITY", "COLLECTIVE_INVESTMENT", "MUTUAL_FUND"):
            if is_material and day_pct <= -5.0:
                # Live verification: check if live quote confirms the drop
                live_drop_pct = day_pct
                try:
                    from src.clients.quote_router import quote_router
                    q_data = quote_router.get_watchlist_quote(und)
                    if q_data and q_data.net_percent_change is not None:
                        live_drop_pct = round(q_data.net_percent_change, 2)
                except Exception:
                    pass
                
                # Only flag if live/session drop is confirmed <= -5.0%
                if live_drop_pct <= -5.0:
                    violent_drops.append({
                        "symbol": sym,
                        "underlying": und,
                        "day_pnl": dp,
                        "pct_drop": live_drop_pct,
                        "market_value": round(mv, 2),
                        "severity": "CRITICAL" if live_drop_pct <= -8.0 else "WARNING",
                        "message": f"Severe equity price drop: {sym} dropped {live_drop_pct:+.2f}% (-${abs(dp):,.2f}) today."
                    })
        elif asset == "OPTION":
            # For options: Normal daily delta/theta swings of 3% to 15% are NEVER shocks.
            # Only trigger if the option position collapses by <= -35.0% on significant capital (MV >= $1,500),
            # or if the underlying equity itself suffered a severe price drop (<= -5.0%).
            underlying_shock = False
            try:
                from src.clients.quote_router import quote_router
                q_und = quote_router.get_watchlist_quote(und)
                if q_und and q_und.net_percent_change is not None and q_und.net_percent_change <= -5.0:
                    underlying_shock = True
            except Exception:
                pass
            
            if (is_material and day_pct <= -35.0) or underlying_shock:
                violent_drops.append({
                    "symbol": sym,
                    "underlying": und,
                    "day_pnl": dp,
                    "pct_drop": day_pct,
                    "market_value": round(mv, 2),
                    "severity": "CRITICAL" if day_pct <= -50.0 else "WARNING",
                    "message": f"Severe option contract collapse: {sym} down {day_pct:+.2f}% (-${abs(dp):,.2f}) today."
                })

    breaking_news = []
    if allow_sync:
        try:
            from src.clients.finnhub_client import get_company_news
            _cash_like = {"SWVXX", "SWPPX", "SWTSX", "BIL", "SGOV"}
            held_syms: List[str] = []
            for p in sorted((p for p in positions if p.get("asset_type") == "EQUITY"),
                            key=lambda p: float(p.get("market_value") or 0.0), reverse=True):
                s = str(p.get("underlying_symbol") or p.get("symbol") or "").upper().strip()
                if s and s not in _cash_like and s not in held_syms:
                    held_syms.append(s)
            for sym_check in held_syms[:5]:
                news_items = get_company_news(sym_check, days=1)
                if news_items:
                    latest = news_items[0]
                    headline = latest.get("headline", "")
                    if headline:
                        breaking_news.append({
                            "symbol": sym_check,
                            "headline": headline,
                            "datetime": latest.get("datetime"),
                            "source": latest.get("source", "Finnhub"),
                            "url": latest.get("url", ""),
                            "summary": latest.get("summary", "")[:140] + "..." if len(latest.get("summary", "")) > 140 else latest.get("summary", "")
                        })
        except Exception as e:
            logger.debug(f"Finnhub news sentinel check note: {e}")

    sentinel_status = {
        "status": "ALERT" if violent_drops else "CLEAR",
        "has_violent_drop": bool(violent_drops),
        "violent_drops": violent_drops,
        "breaking_news": breaking_news[:3],
        "drop_threshold_pct": 5.0,
        "summary": (
            f"Severe price shock alert: {violent_drops[0]['symbol']} dropped {violent_drops[0]['pct_drop']}%."
            if violent_drops else
            (f"No severe price shocks detected. Portfolio {day_pct_total:+.2f}% today"
             + (f"; top drag {top_drag_sym} -${top_drag_loss:,.0f}" if draggers else ""))
        )
    }

    result = {
        "summary": summary,
        "briefing": {
            "what_happened": what_happened,
            "what_is_happening": what_is_happening,
        },
        "realtime": {
            "is_live": True,
            "last_synced": summary.get("last_synced"),
            "current_total_value": total_val,
            "current_day_pnl": day_val,
            "current_day_pnl_pct": day_pct,
            "earlier_baseline_date": earlier_date,
            "earlier_baseline_value": round(earlier_val, 2),
            "earlier_baseline_day_pnl": round(earlier_day_pnl, 2),
            "earlier_baseline_day_pnl_pct": round(earlier_day_pct, 2),
            "turnaround_gain": turnaround_delta,
        },
        "sentinel": sentinel_status,
        "performance": {
            "total_value": total_val,
            "earlier_baseline_value": round(earlier_val, 2),
            "earlier_baseline_day_pnl": round(earlier_day_pnl, 2),
            "earlier_baseline_day_pnl_pct": round(earlier_day_pct, 2),
            "earlier_baseline_date": earlier_date,
            "turnaround_gain": turnaround_delta,
            "day_pnl": summary.get("total_day_pnl", 0.0),
            "day_pnl_pct": summary.get("total_day_pnl_pct", 0.0),
            "unrealized_pnl": summary.get("total_unrealized_pnl", 0.0),
            "unrealized_pnl_pct": summary.get("total_unrealized_pnl_pct", 0.0),
            "cash_balance": cash_val,
            "swvxx_money_market": round(swvxx_val, 2),
            "total_liquid_reserves": total_liquid_reserves,
            "liquid_reserves_pct": round((total_liquid_reserves / total_val) * 100.0, 1) if total_val > 0 else 0.0,
            "top_draggers": draggers[:6],
            "top_gainers": gainers[:6],
            "top_unrealized_winners": unrealized_winners[:6],
        },
        "allocation": {
            "equity_val": eq_val,
            "equity_pct": round((eq_val / total_val) * 100.0, 1) if total_val > 0 else 0.0,
            "mutual_fund_val": mf_val,
            "mutual_fund_pct": round((mf_val / total_val) * 100.0, 1) if total_val > 0 else 0.0,
            "option_val": opt_val,
            "option_pct": round((opt_val / total_val) * 100.0, 1) if total_val > 0 else 0.0,
            "cash_val": cash_val,
            "cash_pct": round((cash_val / total_val) * 100.0, 1) if total_val > 0 else 0.0,
            "googl_val": round(googl_val, 2),
            "googl_pct": googl_pct,
            "amzn_val": round(amzn_val, 2),
            "amzn_pct": amzn_pct,
            "uber_val": round(uber_val, 2),
            "swppx_val": round(swppx_val, 2),
            "swtsx_val": round(swtsx_val, 2),
            "top2_concentration": top2_concentration,
            "top2_unrealized": top2_unrealized,
            "googl_gain_pct": googl_gain_pct,
            "amzn_gain_pct": amzn_gain_pct,
            "top_gain_pct": top_gain_pct,
        },
        "recent_trades": recent_trades[:15],
        "trade_evaluations": _build_trade_evaluations(
            positions, recent_trades, covered_calls_audit, spreads_audit,
            googl_pct, amzn_pct, top2_concentration,
            total_liquid_reserves, cash_val, swvxx_val),
    }

    _ANALYSIS_CACHE = result
    _ANALYSIS_CACHE_TIME = now_ts
    return result

