"""
src/clients/options_client.py

Live options data for the deep-research tool-calling flow.

The PAID deep-research model drives these tools directly via tool calls:
  1. get_realtime_quote   — live price / day range / 52-week range
  2. fetch_options_chain_tool — live option chain (strikes, bids/asks, greeks,
     volume) for a given direction / strike band / DTE window.

The chain is sourced from Alpaca's LIVE option snapshot endpoint:
    GET https://data.alpaca.markets/v1beta1/options/snapshots/{symbol}
yfinance is retained as a fallback when the Alpaca call fails.

NOTE: Alpaca's chain snapshot does NOT include implied volatility or open
interest inline. IV/OI are intentionally omitted from the Alpaca table; greeks
(delta/gamma/theta/vega) are included when the feed provides them.
"""

import contextvars
import logging
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
_ET = ZoneInfo("America/New_York")


def _et_today() -> date:
    """US options expire on Eastern Time calendar dates, never host-local timezone."""
    return datetime.now(_ET).date()

# Fast in-memory cache for live options chains (TTL: 120s)
_CHAIN_MEM_CACHE: Dict[str, Tuple[float, str]] = {}

# Set by the pipeline (deep_research) so the live tools can fall back to the
# active ticker when the model omits the argument in a tool call.
_ACTIVE_TICKER = None

# Live market-data host for options. Alpaca's option chain lives on the data
# host, not the paper/live trading API. Prefer a dedicated live key when set.
ALPACA_OPTIONS_DATA_HOST = os.getenv("ALPACA_OPTIONS_DATA_HOST", "https://data.alpaca.markets")


def set_active_ticker(ticker: str):
    global _ACTIVE_TICKER
    _ACTIVE_TICKER = ticker


def _alpaca_creds():
    """Options use the live account when a dedicated key is provided, otherwise
    fall back to the general Alpaca credentials."""
    key = (
        os.getenv("ALPACA_OPTIONS_KEY") or os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
    )
    secret = os.getenv("ALPACA_OPTIONS_SECRET") or os.getenv("ALPACA_SECRET_KEY")
    return key, secret


def _safe_int(v) -> int:
    """Coerce volume/values (which can be NaN or numpy types) to int."""
    try:
        if v is None:
            return 0
        f = float(v)
        if f != f:  # NaN check
            return 0
        return int(f)
    except (TypeError, ValueError):
        return 0


def _safe_float(v):
    try:
        if v is None:
            return None
        f = float(v)
        if f != f:
            return None
        return f
    except (TypeError, ValueError):
        return None


def _parse_occ_symbol(symbol: str):
    """Parse an OCC option symbol (root + YYMMDD + C/P + 8-digit strike*1000).
    Parses from the right so variable-length roots are handled correctly."""
    try:
        strike = int(symbol[-8:]) / 1000.0
        otype = "CALL" if symbol[-9] == "C" else "PUT"
        exp_str = symbol[-15:-9]  # YYMMDD
        exp_date = datetime.strptime(exp_str, "%y%m%d").date()
        root = symbol[:-15]
        return root, exp_date, otype, strike
    except Exception:
        return None, None, None, None


# ---------------------------------------------------------------------------
# Alpaca live option chain
# ---------------------------------------------------------------------------
def _alpaca_underlying_last(ticker: str) -> Optional[float]:
    """Get the live underlying last price from Alpaca to anchor a strike band."""
    key, secret = _alpaca_creds()
    if not key or not secret:
        return None
    try:
        url = f"{ALPACA_OPTIONS_DATA_HOST}/v2/stocks/quotes/latest?symbols={ticker}"
        r = requests.get(
            url,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=20,
        )
        if r.status_code != 200:
            return None
        q = r.json().get("quotes", {}).get(ticker)
        if not q:
            return None
        bp = _safe_float(q.get("bp"))
        ap = _safe_float(q.get("ap"))
        if bp and ap:
            return round((bp + ap) / 2, 2)
        return bp or ap
    except Exception as e:
        logger.warning(f"[{ticker}] Alpaca underlying quote failed: {e}")
        return None


_GRID_SINK: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("options_grid_sink", default=None)
_GRID_CACHE: Dict[Tuple[str, str, int, int], Tuple[float, Optional[dict]]] = {}
_GRID_CACHE_TTL = 1800  # one grid fetch per research job and ticker (jobs run well under 30 min)
_INTRADAY_GRID_TTL = 60  # 0-2 DTE chains move intraday and must roll cleanly across midnight


def fetch_chain_grid(ticker: str, min_dte: int = 20, max_dte: int = 800) -> Optional[dict]:
    """Structured chain via the normal routing (Schwab, Tastytrade, Alpaca): {'grid': {(exp, strike): row}, 'spot', 'source'}.
    None when no broker source answers (yfinance has no grid; callers fall back to it themselves)."""
    key = (_et_today().isoformat(), str(ticker).upper(), int(min_dte), int(max_dte))
    ttl = _INTRADAY_GRID_TTL if int(max_dte) <= 2 else _GRID_CACHE_TTL
    hit = _GRID_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    sink: dict = {}
    tok = _GRID_SINK.set(sink)
    try:
        intent = {"direction": "BOTH", "strike_low": 0.0, "strike_high": 1e9, "min_dte": min_dte, "max_dte": max_dte}
        for fetch in (_fetch_schwab_chain, _fetch_tastytrade_chain):
            if fetch(ticker, intent) and sink.get("grid"):
                _GRID_CACHE[key] = (time.time(), sink)
                return sink
            sink.clear()
    finally:
        _GRID_SINK.reset(tok)
    return None


def _render_chain(ticker, grid, all_expiries, direction, explicit_exp, spot, source):
    """Compact markdown chain table (front 2 expiries, 12 strikes nearest spot) from a {(exp, strike): row} grid."""
    sink = _GRID_SINK.get()
    if sink is not None and grid:
        sink.update(grid=grid, spot=spot, source=source)
    if not grid:
        logger.debug(f"[{ticker}] {source} chain came back empty after parsing.")
        return None

    # Filter expiries: exact match (or closest within the fetched window) when explicit_exp is
    # given; otherwise pick up to 4 spanning expiries (front, ~35 DTE, 6-12M LEAPS, 1.5-3Y LEAPS).
    sorted_exp = sorted(list(all_expiries))
    if not sorted_exp:
        return None
    exp_dte = {}
    for v in grid.values():
        exp_dte.setdefault(v["exp"], int(v.get("dte") or 0))
    exp_clean = str(explicit_exp).strip()[:10] if explicit_exp else None
    if exp_clean and exp_clean in all_expiries:
        selected_exp = [exp_clean]
    elif exp_clean:
        try:
            target_d = date.fromisoformat(exp_clean)
            selected_exp = [min(sorted_exp, key=lambda e: abs((date.fromisoformat(e) - target_d).days))]
        except ValueError:
            selected_exp = sorted_exp[:2]
    else:
        picks = [sorted_exp[0]]
        tac = [e for e in sorted_exp if 28 <= exp_dte.get(e, 0) <= 50]
        if tac:
            t_pick = min(tac, key=lambda e: abs(exp_dte.get(e, 0) - 35))
            if t_pick != sorted_exp[0]:
                picks.append(t_pick)
            elif len(sorted_exp) > 1:
                picks.append(sorted_exp[1])
        elif len(sorted_exp) > 1:
            picks.append(sorted_exp[1])
        leaps_1y = [e for e in sorted_exp if 180 <= exp_dte.get(e, 0) <= 420]
        if leaps_1y:
            picks.append(min(leaps_1y, key=lambda e: abs(exp_dte.get(e, 0) - 270)))
        leaps_far = [e for e in sorted_exp if exp_dte.get(e, 0) >= 450]
        if leaps_far:
            picks.append(min(leaps_far, key=lambda e: abs(exp_dte.get(e, 0) - 730)))
        selected_exp = sorted(set(picks))


    # Build rows per expiry: short-dated keeps 12 strikes nearest spot; LEAPS (>=180 DTE)
    # blends ATM + ITM strikes near 0.60-0.85 |delta| so 2027 vs 2028/2029 LEAPS are comparable.
    final_rows = []
    for exp in selected_exp:
        exp_rows = [v for v in grid.values() if v["exp"] == exp]
        by_spot = sorted(exp_rows, key=lambda r: abs(r["strike"] - spot)) if spot else sorted(exp_rows, key=lambda r: r["strike"])
        if exp_dte.get(exp, 0) >= 180 and len(exp_rows) > 12:
            chosen, seen_k = [], set()
            def _add(row):
                if row["strike"] not in seen_k and len(chosen) < 12:
                    chosen.append(row)
                    seen_k.add(row["strike"])
            for td in (0.85, 0.80, 0.70, 0.60):
                cands_c = [r for r in exp_rows if isinstance((r.get("calls") or {}).get("delta"), (int, float))]
                if cands_c:
                    _add(min(cands_c, key=lambda r: abs(float(r["calls"]["delta"]) - td)))
                cands_p = [r for r in exp_rows if isinstance((r.get("puts") or {}).get("delta"), (int, float))]
                if cands_p:
                    _add(min(cands_p, key=lambda r: abs(abs(float(r["puts"]["delta"])) - td)))
            for r in by_spot:
                _add(r)
            exp_rows = chosen
        else:
            exp_rows = by_spot[:12]
        exp_rows.sort(key=lambda r: r["strike"])
        final_rows.extend(exp_rows)

    if not final_rows:
        return None

    if direction == "BOTH":
        header = "| Expiry | DTE | Strike | Call Bid/Ask | Call Mid | Call Delta | Put Bid/Ask | Put Mid | Put Delta | Vol (C/P) |"
        sep    = "|--------|-----|--------|--------------|----------|------------|-------------|---------|-----------|-----------|"
        lines = [header, sep]
        for r in final_rows:
            c = r["calls"] or {}
            p = r["puts"] or {}
            c_ba = f"{c.get('bid', '-')}/{c.get('ask', '-')}" if c else "-"
            p_ba = f"{p.get('bid', '-')}/{p.get('ask', '-')}" if p else "-"
            c_mid = f"{c.get('mid', '-')}" if c else "-"
            p_mid = f"{p.get('mid', '-')}" if p else "-"
            c_d = f"{c.get('delta', '-')}" if c else "-"
            p_d = f"{p.get('delta', '-')}" if p else "-"
            vol_c = c.get("vol", 0)
            vol_p = p.get("vol", 0)
            lines.append(
                f"| {r['exp']} | {r['dte']} | {r['strike']} | {c_ba} | {c_mid} | {c_d} | {p_ba} | {p_mid} | {p_d} | {vol_c}/{vol_p} |"
            )
    else:
        # Single-side table
        is_call = (direction == "CALL")
        header = f"| Expiry | DTE | Strike | {'Call' if is_call else 'Put'} Bid/Ask | Mid | Delta | Vol | OI |"
        sep    = "|--------|-----|--------|--------------|-----|-------|-----|----|"
        lines = [header, sep]
        for r in final_rows:
            side = r["calls"] if is_call else r["puts"]
            if not side:
                continue
            ba = f"{side.get('bid', '-')}/{side.get('ask', '-')}"
            mid = side.get("mid", "-")
            d = side.get("delta", "-")
            vol = side.get("vol", 0)
            oi = side.get("oi", 0)
            lines.append(f"| {r['exp']} | {r['dte']} | {r['strike']} | {ba} | {mid} | {d} | {vol} | {oi} |")

    logger.info(f"[{ticker}] {source} compact options chain table: {len(final_rows)} rows ({direction})")
    return "\n".join(lines)


def _fetch_alpaca_chain(ticker: str, intent: dict) -> Optional[str]:
    """Fetch live options chain from Alpaca's snapshot endpoint. Returns a
    compact, high-density markdown table string (Calls + Puts unified, or single-side),
    filtered to near-the-money liquid strikes and standard monthly expiries."""
    from src.clients import net_health

    if _provider_down("alpaca"):
        return None
    if not net_health.link_up():
        return None
    key, secret = _alpaca_creds()
    if not key or not secret:
        logger.warning("Alpaca options credentials missing.")
        return None
    try:
        direction = str(intent.get("direction", "BOTH")).upper()
        strike_low = float(intent.get("strike_low", 0))
        strike_high = float(intent.get("strike_high", 1e9))
        min_dte = int(intent.get("min_dte", 14))
        max_dte = int(intent.get("max_dte", 120))
        explicit_exp = intent.get("expiration")

        today = _et_today()
        params = {"limit": 1000}
        if direction in ("CALL", "PUT"):
            params["type"] = "call" if direction == "CALL" else "put"
        if strike_low and strike_low > 0:
            params["strike_price_gte"] = strike_low
        if strike_high and strike_high < 1e9:
            params["strike_price_lte"] = strike_high
        if min_dte is not None and min_dte >= 0:
            params["expiration_date_gte"] = (today + timedelta(days=min_dte)).isoformat()
        if max_dte is not None and max_dte >= 0:
            params["expiration_date_lte"] = (today + timedelta(days=max_dte)).isoformat()

        url = f"{ALPACA_OPTIONS_DATA_HOST}/v1beta1/options/snapshots/{ticker}?{urlencode(params)}"
        r = requests.get(
            url,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=15,
        )
        if r.status_code != 200:
            logger.warning(
                f"[{ticker}] Alpaca options snapshot HTTP {r.status_code}: {r.text[:200]}"
            )
            return None

        snapshots = r.json().get("snapshots", {})
        if not snapshots:
            logger.warning(f"[{ticker}] Alpaca returned no option snapshots for the filters.")
            return None

        grid = {}
        all_expiries = set()
        for symbol, snap in snapshots.items():
            root, exp_date, otype, strike = _parse_occ_symbol(symbol)
            if not exp_date or not otype:
                continue
            exp_str = exp_date.isoformat()
            all_expiries.add(exp_str)
            dte = (exp_date - today).days
            q = snap.get("latestQuote", {}) or {}
            bp = _safe_float(q.get("bp"))
            ap = _safe_float(q.get("ap"))
            if bp is None and ap is None:
                continue
            mid = round((bp + ap) / 2, 2) if (bp is not None and ap is not None) else (bp or ap)
            vol = _safe_int((snap.get("dailyBar", {}) or {}).get("v")) or 0
            oi = _safe_int(snap.get("openInterest")) or 0
            g = snap.get("greeks", {}) or {}
            delta = _safe_float(g.get("delta"))

            k = (exp_str, strike)
            if k not in grid:
                grid[k] = {"exp": exp_str, "dte": dte, "strike": strike, "calls": None, "puts": None}
            data_dict = {
                "bid": round(bp, 2) if bp is not None else None,
                "ask": round(ap, 2) if ap is not None else None,
                "mid": mid,
                "delta": round(delta, 3) if delta is not None else None,
                "vol": vol,
                "oi": oi,
            }
            if otype == "CALL":
                grid[k]["calls"] = data_dict
            else:
                grid[k]["puts"] = data_dict

        spot = _alpaca_underlying_last(ticker)
        return _render_chain(ticker, grid, all_expiries, direction, explicit_exp, spot, "Alpaca")
    except Exception as e:
        _note_provider_failure("alpaca", e)
        logger.error(f"[{ticker}] _fetch_alpaca_chain failed: {e}")
        return None


# ---------------------------------------------------------------------------
# yfinance fallback (kept for resilience)
# ---------------------------------------------------------------------------
def _fetch_yfinance_chain(ticker: str, intent: dict) -> Optional[str]:
    """Fetch live options chain for strikes/expiries via yfinance. Returns a
    compact, high-density markdown table string, or None on failure."""
    from src.clients import net_health

    if not net_health.link_up():
        return None
    try:
        import yfinance as yf

        direction = str(intent.get("direction", "BOTH")).upper()
        strike_low = float(intent.get("strike_low", 0))
        strike_high = float(intent.get("strike_high", 1e9))
        min_dte = int(intent.get("min_dte", 14))
        max_dte = int(intent.get("max_dte", 120))

        yf_ticker = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
        all_expiries = yf_ticker.options  # tuple of YYYY-MM-DD strings

        if not all_expiries:
            logger.warning(f"[{ticker}] yfinance returned no options expiries.")
            return None

        today = _et_today()

        relevant_expiries = []
        for exp_str in all_expiries:
            try:
                exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
                dte = (exp_date - today).days
                if min_dte <= dte <= max_dte:
                    relevant_expiries.append((dte, exp_str))
            except Exception:
                continue

        relevant_expiries.sort()
        selected_expiries = relevant_expiries[:2]

        if not selected_expiries:
            logger.warning(f"[{ticker}] No expiries found in {min_dte}-{max_dte} DTE window.")
            return None

        grid = {}
        for dte, exp_str in selected_expiries:
            try:
                chain = yf_ticker.option_chain(exp_str)
                for otype, df in [("CALL", chain.calls), ("PUT", chain.puts)]:
                    if direction in ("CALL", "PUT") and otype != direction:
                        continue
                    df = df[(df["strike"] >= strike_low) & (df["strike"] <= strike_high)].copy()
                    for _, row in df.iterrows():
                        k = (exp_str, row["strike"])
                        if k not in grid:
                            grid[k] = {"exp": exp_str, "dte": dte, "strike": row["strike"], "calls": None, "puts": None}
                        mid = round((row.get("bid", 0) + row.get("ask", 0)) / 2, 2)
                        side_dict = {
                            "bid": round(row.get("bid", 0), 2),
                            "ask": round(row.get("ask", 0), 2),
                            "mid": mid,
                            "vol": _safe_int(row.get("volume")) or 0,
                            "oi": _safe_int(row.get("openInterest")) or 0,
                            "iv": round(row.get("impliedVolatility", 0) * 100, 1),
                        }
                        if otype == "CALL":
                            grid[k]["calls"] = side_dict
                        else:
                            grid[k]["puts"] = side_dict
            except Exception as e:
                logger.warning(f"[{ticker}] Failed to fetch chain for expiry {exp_str}: {e}")

        if not grid:
            logger.warning(f"[{ticker}] Options chain came back empty after filtering.")
            return None

        # Sort and select top strikes
        final_rows = []
        for _, exp_str in selected_expiries:
            exp_rows = [v for v in grid.values() if v["exp"] == exp_str]
            exp_rows = exp_rows[:12]
            exp_rows.sort(key=lambda r: r["strike"])
            final_rows.extend(exp_rows)

        if not final_rows:
            return None

        if direction == "BOTH":
            header = "| Expiry | DTE | Strike | Call Bid/Ask | Call Mid | Put Bid/Ask | Put Mid | Vol (C/P) |"
            sep    = "|--------|-----|--------|--------------|----------|-------------|---------|-----------|"
            lines = [header, sep]
            for r in final_rows:
                c = r["calls"] or {}
                p = r["puts"] or {}
                c_ba = f"{c.get('bid', '-')}/{c.get('ask', '-')}" if c else "-"
                p_ba = f"{p.get('bid', '-')}/{p.get('ask', '-')}" if p else "-"
                c_mid = f"{c.get('mid', '-')}" if c else "-"
                p_mid = f"{p.get('mid', '-')}" if p else "-"
                vol_c = c.get("vol", 0)
                vol_p = p.get("vol", 0)
                lines.append(f"| {r['exp']} | {r['dte']} | {r['strike']} | {c_ba} | {c_mid} | {p_ba} | {p_mid} | {vol_c}/{vol_p} |")
        else:
            is_call = (direction == "CALL")
            header = f"| Expiry | DTE | Strike | {'Call' if is_call else 'Put'} Bid/Ask | Mid | Volume | OI | IV% |"
            sep    = "|--------|-----|--------|--------------|-----|--------|----|-----|"
            lines = [header, sep]
            for r in final_rows:
                side = r["calls"] if is_call else r["puts"]
                if not side:
                    continue
                ba = f"{side.get('bid', '-')}/{side.get('ask', '-')}"
                mid = side.get("mid", "-")
                lines.append(f"| {r['exp']} | {r['dte']} | {r['strike']} | {ba} | {mid} | {side.get('vol', 0)} | {side.get('oi', 0)} | {side.get('iv', 0)}% |")

        logger.info(f"[{ticker}] yfinance compact options chain table: {len(final_rows)} rows")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"[{ticker}] _fetch_yfinance_chain failed: {e}")
        return None


def _fetch_schwab_chain(ticker: str, intent: dict) -> Optional[str]:
    """Live chain from Schwab, rendered as the same compact table as the Alpaca path."""
    if _provider_down("schwab"):
        return None
    try:
        from src.clients.schwab_client import get_schwab_client
        import sys as _sys
        _to_schwab = getattr(_sys.modules.get("src.clients.schwab_client"), "to_schwab_symbol", lambda s: s.replace(".", "/"))

        direction = str(intent.get("direction", "BOTH")).upper()
        strike_low = float(intent.get("strike_low", 0))
        strike_high = float(intent.get("strike_high", 1e9))
        today = _et_today()
        client = get_schwab_client()
        schwab_sym = _to_schwab(ticker)
        min_d = max(int(intent.get("min_dte", 14)), 0)
        max_d = max(int(intent.get("max_dte", 120)), min_d)
        s_count = 60 if (min_d == max_d or max_d >= 180) else 40
        import concurrent.futures
        def _call_schwab_chain():
            # Schwab /chains rejects fromDate <= today with HTTP 400 (see schwab_client.py:559);
            # omitting from_date when min_d == 0 returns today's 0DTE cleanly, then we filter dte below.
            kw = {
                "contract_type": client.Options.ContractType.ALL,
                "strike_count": s_count,
                "to_date": today + timedelta(days=max(max_d, 1)),
            }
            if min_d >= 1:
                kw["from_date"] = today + timedelta(days=min_d)
            return client.get_option_chain(schwab_sym, **kw)
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            r = ex.submit(_call_schwab_chain).result(timeout=5.0)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        if r.status_code != 200:
            logger.warning(f"[{ticker}] Schwab options chain HTTP {r.status_code}")
            return None
        data = r.json()
        grid, all_expiries = {}, set()
        for side_key, otype in (("callExpDateMap", "calls"), ("putExpDateMap", "puts")):
            for exp_key, strikes in (data.get(side_key) or {}).items():
                exp_str = exp_key.split(":")[0]
                dte = (date.fromisoformat(exp_str) - today).days
                if not (min_d <= dte <= max_d):
                    continue
                all_expiries.add(exp_str)
                for strike_s, contracts in strikes.items():
                    strike = float(strike_s)
                    if not contracts or strike < strike_low or strike > strike_high:
                        continue
                    # On monthly OPEX Friday Schwab returns [AM SPX, PM SPXW] at the same strike;
                    # prefer PM-settled SPXW/NDXP so we never quote a dead AM contract during RTH.
                    c = next(
                        (x for x in contracts if str(x.get("settlementType") or "").upper() == "P"
                         or str(x.get("symbol") or "").upper().startswith(("SPXW", "NDXP"))),
                        contracts[0],
                    )
                    bid, ask = _safe_float(c.get("bid")), _safe_float(c.get("ask"))
                    if bid is None and ask is None:
                        continue
                    mid = round((bid + ask) / 2, 2) if bid is not None and ask is not None else (bid or ask)
                    delta = _safe_float(c.get("delta"))
                    gamma = _safe_float(c.get("gamma"))
                    theta = _safe_float(c.get("theta"))
                    vega = _safe_float(c.get("vega"))
                    iv_val = _safe_float(c.get("volatility"))
                    row = grid.setdefault((exp_str, strike), {"exp": exp_str, "dte": dte, "strike": strike, "calls": None, "puts": None})
                    row[otype] = {"bid": round(bid, 2) if bid is not None else None, "ask": round(ask, 2) if ask is not None else None,
                                  "mid": mid, "delta": round(delta, 3) if delta is not None and -1.5 <= delta <= 1.5 else None,
                                  "gamma": round(gamma, 5) if gamma is not None and abs(gamma) < 10 else None,
                                  "theta": round(theta, 4) if theta is not None and abs(theta) < 500 else None,
                                  "vega": round(vega, 4) if vega is not None and abs(vega) < 500 else None,
                                  "iv": round(iv_val, 2) if iv_val is not None and 0 < iv_val < 500 else None,
                                  "vol": _safe_int(c.get("totalVolume")) or 0, "oi": _safe_int(c.get("openInterest")) or 0}
        return _render_chain(ticker, grid, all_expiries, direction, intent.get("expiration"), _safe_float(data.get("underlyingPrice")), "Schwab")
    except Exception as e:
        _note_provider_failure("schwab", e)
        logger.warning(f"[{ticker}] _fetch_schwab_chain failed: {e}")
        return None


def _fetch_tastytrade_chain(ticker: str, intent: dict) -> Optional[str]:
    """Live chain from Tastytrade (REST structure + DXLink quotes), same table as the other sources."""
    if _provider_down("tastytrade"):
        return None
    try:
        from src.clients.tastytrade_client import get_tastytrade_client

        direction = str(intent.get("direction", "BOTH")).upper()
        tt_sym = ticker.upper().strip().lstrip("^$").replace(".", "/")
        if tt_sym.endswith("/X"):
            tt_sym = tt_sym[:-2]
        res = get_tastytrade_client().get_option_chain_quotes(
            tt_sym, min_dte=int(intent.get("min_dte", 14)), max_dte=int(intent.get("max_dte", 120)),
            strike_low=float(intent.get("strike_low", 0)), strike_high=float(intent.get("strike_high", 1e9)),
            expiration=intent.get("expiration"))
        grid, all_expiries = {}, set()
        for r in res["rows"]:
            if r["calls"] is None and r["puts"] is None:
                continue
            all_expiries.add(r["exp"])
            for side in ("calls", "puts"):
                if r[side]:
                    b_v, a_v = _safe_float(r[side].get("bid")), _safe_float(r[side].get("ask"))
                    m_v = _safe_float(r[side].get("mid"))
                    if m_v is None and b_v is not None and a_v is not None:
                        m_v = (b_v + a_v) / 2.0
                    r[side].update({"bid": round(b_v, 2) if b_v is not None else None,
                                    "ask": round(a_v, 2) if a_v is not None else None,
                                    "mid": round(m_v, 2) if m_v is not None else None, "delta": None, "oi": 0})
            grid[(r["exp"], r["strike"])] = r
        return _render_chain(ticker, grid, all_expiries, direction, intent.get("expiration"), res["spot"], "Tastytrade")
    except Exception as e:
        _note_provider_failure("tastytrade", e)
        logger.warning(f"[{ticker}] _fetch_tastytrade_chain failed: {e}")
        return None


def fetch_targeted_chain(ticker: str, intent: dict) -> Optional[str]:
    """Fetch live options chain. Schwab first, then Tastytrade, then yfinance."""
    result = _fetch_schwab_chain(ticker, intent)
    if result:
        return result
    result = _fetch_tastytrade_chain(ticker, intent)
    if result:
        return result
    logger.info(f"[{ticker}] Falling back to yfinance for options chain.")
    return _fetch_yfinance_chain(ticker, intent)


# ---------------------------------------------------------------------------
# Real-time quote (for LLM tool use) — Alpaca first, yfinance fallback
# ---------------------------------------------------------------------------
def _alpaca_52w(ticker: str) -> Optional[tuple]:
    """Return (52w_low, 52w_high) from ~1y of daily bars, or None on failure."""
    key, secret = _alpaca_creds()
    if not key or not secret:
        return None
    try:
        start = (date.today() - timedelta(days=400)).isoformat()
        url = (
            f"{ALPACA_OPTIONS_DATA_HOST}/v2/stocks/bars"
            f"?symbols={ticker}&timeframe=1Day&limit=300&start={start}"
        )
        r = requests.get(
            url,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=2.5,
        )
        if r.status_code != 200:
            return None
        bars = r.json().get("bars", {}).get(ticker, [])
        if not bars:
            return None
        lows = [b["l"] for b in bars if b.get("l") is not None]
        highs = [b["h"] for b in bars if b.get("h") is not None]
        if not lows or not highs:
            return None
        return (round(min(lows), 2), round(max(highs), 2))
    except Exception as e:
        logger.warning(f"[{ticker}] Alpaca 52w bars failed: {e}")
        return None


def _alpaca_quote(ticker: str) -> Optional[str]:
    """Real-time quote from Alpaca's stock snapshot endpoint. Returns a formatted
    block, or None on failure."""
    key, secret = _alpaca_creds()
    if not key or not secret:
        logger.warning("Alpaca options credentials missing.")
        return None
    try:
        url = f"{ALPACA_OPTIONS_DATA_HOST}/v2/stocks/{ticker}/snapshot"
        r = requests.get(
            url,
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            timeout=2.5,
        )
        if r.status_code != 200:
            logger.warning(f"[{ticker}] Alpaca snapshot HTTP {r.status_code}: {r.text[:200]}")
            return None
        j = r.json()
        quote = j.get("latestQuote", {}) or {}
        trade = j.get("latestTrade", {}) or {}
        daily = j.get("dailyBar", {}) or {}
        prev = j.get("prevDailyBar", {}) or {}

        bp = _safe_float(quote.get("bp"))
        ap = _safe_float(quote.get("ap"))
        last = _safe_float(trade.get("p"))
        if last is None and bp and ap:
            last = round((bp + ap) / 2, 2)
        day_low = _safe_float(daily.get("l"))
        day_high = _safe_float(daily.get("h"))
        prev_close = _safe_float(prev.get("c"))
        vol = _safe_int(daily.get("v"))

        yr = _alpaca_52w(ticker)

        import pytz
        from datetime import datetime
        ny_time = datetime.now(pytz.timezone('America/New_York'))
        current_time = ny_time.time()
        
        if ny_time.weekday() >= 5:
            session = "closed"
        elif current_time < datetime.strptime("04:00", "%H:%M").time() or current_time >= datetime.strptime("20:00", "%H:%M").time():
            session = "closed"
        elif current_time < datetime.strptime("09:30", "%H:%M").time():
            session = "pre-market"
        elif current_time < datetime.strptime("16:00", "%H:%M").time():
            session = "intraday"
        else:
            session = "after-hours"

        lines = [
            f"REAL-TIME QUOTE for {ticker} (source: Alpaca, {session}):",
            f"- Last: {last}",
            f"- Bid/Ask: {bp} / {ap}",
            f"- Day Range: {day_low} - {day_high}",
            f"- Previous Close: {prev_close}",
            f"- 52-Week Range: {yr[0]} - {yr[1]}" if yr else "- 52-Week Range: n/a",
            f"- Volume: {vol}",
        ]
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"[{ticker}] _alpaca_quote failed: {e}")
        return None


def _tastytrade_quote(ticker: str) -> Optional[str]:
    """Real-time quote via Tastytrade DXLink stream (fallback)."""
    try:
        from src.clients.tastytrade_client import TastytradeClient
        tt_client = TastytradeClient()
        if os.path.exists(tt_client.token_path) and ticker not in ["SPX", "VIX", "COMP"]:
            tt_quote = tt_client.get_realtime_quote(ticker)
            if tt_quote and tt_quote.get("price"):
                p = tt_quote["price"]
                bp = tt_quote.get("bid")
                ap = tt_quote.get("ask")
                lines = [
                    f"REAL-TIME QUOTE for {ticker} (source: Tastytrade DXLink):",
                    f"- Last: {p:.2f}",
                    f"- Bid/Ask: {bp} / {ap}",
                    f"- Day Range: {tt_quote.get('day_low', 'n/a')} - {tt_quote.get('day_high', 'n/a')}",
                    f"- Volume: {tt_quote.get('volume', 'n/a')}",
                ]
                return "\n".join(lines)
    except Exception as e:
        logger.debug(f"[{ticker}] _tastytrade_quote skipped or failed: {e}")
    return None


def _yfinance_quote(ticker: str) -> Optional[str]:
    """Real-time quote via yfinance (fallback)."""
    try:
        import yfinance as yf

        t = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
        info = t.fast_info
        last = info.get("lastPrice")
        day_high = info.get("dayHigh")
        day_low = info.get("dayLow")
        prev_close = info.get("previousClose")
        yr_high = info.get("yearHigh")
        yr_low = info.get("yearLow")
        try:
            vol = int(t.history(period="1d")["Volume"].iloc[-1])
        except Exception:
            vol = None

        lines = [
            f"REAL-TIME QUOTE for {ticker} (source: yfinance):",
            f"- Last: {last}",
            f"- Bid/Ask: {info.get('bid')} / {info.get('ask')}",
            f"- Day Range: {day_low} - {day_high}",
            f"- Previous Close: {prev_close}",
            f"- 52-Week Range: {yr_low} - {yr_high}",
            f"- Volume: {vol}",
        ]
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"[{ticker}] _yfinance_quote failed: {e}")
        return None


def get_realtime_quote(ticker: str) -> Optional[str]:
    """Return a concise REAL-TIME quote + range block.
    Uses QuoteRouter for high-speed quote generation, falling back to legacy providers.
    Used by LLM tools and deep research pipeline for live pricing."""
    ticker = ticker or _ACTIVE_TICKER
    if not ticker:
        logger.warning("get_realtime_quote called without a ticker and no active ticker set.")
        return None

    # 0. High-speed QuoteRouter fast-path (~200ms, multi-provider)
    try:
        from src.clients.quote_router import quote_router

        router_text = quote_router.format_quote_text(ticker)
        if router_text:
            return router_text
    except Exception as e_qr:
        logger.debug(f"[{ticker}] QuoteRouter format_quote_text failed: {e_qr}")

    # 1. Try Tastytrade Realtime Quote
    tt_result = _tastytrade_quote(ticker)
    if tt_result:
        return tt_result

    # 2. Try Alpaca Realtime Quote
    result = _alpaca_quote(ticker)
    if result:
        return result

    # 3. Fallback to yfinance
    logger.info(f"[{ticker}] Falling back to yfinance for realtime quote.")
    return _yfinance_quote(ticker)


def fetch_options_chain_tool(
    ticker: str,
    direction: str = "BOTH",
    strike_low: float = None,
    strike_high: float = None,
    min_dte: int = 14,
    max_dte: int = 300,
    expiration: Optional[str] = None,
    **kwargs,
) -> Optional[str]:
    """LLM-facing wrapper around fetch_targeted_chain with in-memory TTL caching (120s).
    Derives a tight near-the-money strike range (±12%) from the live underlying spot
    when the model does not supply one. Default direction is 'BOTH' for unified Call+Put tables."""
    import json
    ticker = (ticker or _ACTIVE_TICKER or "").upper()
    if not ticker:
        logger.warning("fetch_options_chain_tool called without a ticker and no active ticker set.")
        return None

    direction = str(direction or "BOTH").upper()
    cache_k = f"{ticker}_{direction}_{min_dte}_{max_dte}_{strike_low}_{strike_high}_{expiration}"
    if cache_k in _CHAIN_MEM_CACHE:
        cached_ts, cached_table = _CHAIN_MEM_CACHE[cache_k]
        if time.time() - cached_ts < 900:
            logger.info(f"[{ticker}] Options chain retrieved from fast memory cache (0ms)")
            return cached_table

    if expiration:
        try:
            exp_clean = str(expiration).strip()[:10]
            exp_d = datetime.strptime(exp_clean, "%Y-%m-%d").date()
            dte = (exp_d - _et_today()).days
            if dte >= 0:
                min_dte = max(0, dte - 5)
                max_dte = dte + 5
        except Exception as e_exp:
            logger.debug(f"Could not parse expiration '{expiration}': {e_exp}")

    if strike_low is None or strike_high is None:
        spot = _alpaca_underlying_last(ticker)
        if not spot:
            try:
                import yfinance as yf
                t = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
                spot = t.fast_info.get("lastPrice")
            except Exception:
                spot = None
        if spot:
            lo_mult, hi_mult = (0.65, 1.35) if int(max_dte or 0) >= 180 else (0.88, 1.12)
            if strike_low is None:
                strike_low = round(spot * lo_mult, 2)
            if strike_high is None:
                strike_high = round(spot * hi_mult, 2)

    intent = {
        "direction": direction,
        "strike_low": strike_low if strike_low is not None else 0.0,
        "strike_high": strike_high if strike_high is not None else 1e9,
        "min_dte": min_dte,
        "max_dte": max_dte,
        "expiration": expiration,
        "key_catalyst_date": None,
        "options_rationale": "Tool-invoked live chain request from deep research model.",
    }
    res = fetch_targeted_chain(ticker, intent)
    if res:
        _CHAIN_MEM_CACHE[cache_k] = (time.time(), res)
        try:
            from src import config
            today_str = date.today().strftime("%Y-%m-%d")
            out_dir = config.BASE_DIR / "data" / "raw" / today_str / ticker.upper()
            out_dir.mkdir(parents=True, exist_ok=True)
            snap_file = out_dir / f"{ticker.upper()}_options_chain_{direction}_{min_dte}_{max_dte}.json"
            snap_file.write_text(json.dumps({
                "ticker": ticker.upper(),
                "direction": direction,
                "min_dte": min_dte,
                "max_dte": max_dte,
                "strike_low": strike_low,
                "strike_high": strike_high,
                "table": res,
            }, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Failed to write options chain snapshot: {e}")
    return res


def format_gex_block(ticker: str, intraday: bool = True) -> str:
    """Net dealer GEX block (src/data/gex.py); falls back to open-interest walls when no IV/OI chain."""
    try:
        from src.data.gex import format_gex_block as _net_gex_block
        net = _net_gex_block(ticker, intraday=intraday)
        if net:
            return net
    except Exception as e:
        logger.debug(f"[{ticker}] net GEX unavailable: {e}")
    try:
        import yfinance as yf
        import pandas as pd

        t = yf.Ticker(ticker.replace('.', '-').replace('/', '-'))
        expiries = t.options
        if not expiries:
            return ""

        calls_list, puts_list = [], []
        for exp in expiries[:4]:  # front 4 expirations
            try:
                opt = t.option_chain(exp)
                if not opt.calls.empty:
                    calls_list.append(opt.calls)
                if not opt.puts.empty:
                    puts_list.append(opt.puts)
            except Exception:
                continue

        if not calls_list or not puts_list:
            return ""

        c_df = pd.concat(calls_list)
        p_df = pd.concat(puts_list)

        c_walls = c_df.groupby("strike")["openInterest"].sum().sort_values(ascending=False).head(3)
        p_walls = p_df.groupby("strike")["openInterest"].sum().sort_values(ascending=False).head(3)

        total_call_oi = c_df["openInterest"].sum()
        total_put_oi = p_df["openInterest"].sum()
        pcr = round(total_put_oi / max(total_call_oi, 1), 2)

        lines = [
            f"--- OPEN-INTEREST WALLS FOR {ticker} (front 4 expiries; not gamma-weighted, descriptive only) ---",
            f"• Put/Call Open Interest Ratio: {pcr}",
            "• Largest put open interest:",
        ]
        for s, oi in p_walls.items():
            lines.append(f"  - Strike ${s:.2f}: {int(oi):,} open contracts")

        lines.append("• Largest call open interest:")
        for s, oi in c_walls.items():
            lines.append(f"  - Strike ${s:.2f}: {int(oi):,} open contracts")

        top_put = p_walls.index[0] if len(p_walls) > 0 else "N/A"
        top_call = c_walls.index[0] if len(c_walls) > 0 else "N/A"
        lines.append(
            f"• Largest-OI strikes: ${top_put} (put) and ${top_call} (call)"
        )
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"[{ticker}] format_gex_block failed: {e}")
        return ""


# ---------------------------------------------------------------------------
# Unified 4-provider quote router (Schwab -> Tastytrade -> Alpaca -> yfinance)
# ---------------------------------------------------------------------------
# Normalized leg/chain interface used by order tickets, the option quote log,
# backend tasks, and the suggested-trades auditor. Every caller that priced
# options used to hardcode exactly one provider; these helpers route across all
# four and tag the result with the provider that answered.

_LEG_CACHE: Dict[Tuple[str, str], Tuple[float, Optional[Dict[str, Any]]]] = {}
_LEG_CACHE_TTL = 60.0
# A provider that times out is dead for the whole pass: without this, every ticker pays the
# Tastytrade 12s + Alpaca 15s connect timeout again (measured: 330s for 489 audit rows).
_PROVIDER_COOLDOWN_UNTIL: Dict[str, float] = {}
_PROVIDER_COOLDOWN_SEC = 300.0


def _provider_down(name: str) -> bool:
    return time.time() < _PROVIDER_COOLDOWN_UNTIL.get(name, 0.0)


def _note_provider_failure(name: str, exc: BaseException) -> None:
    """Trip the cooldown only on connection-level failures, not on a normal empty chain."""
    txt = f"{type(exc).__name__} {exc}".lower()
    if any(k in txt for k in ("timed out", "timeout", "connection", "max retries", "unreachable", "ratelimit", "429")):
        _PROVIDER_COOLDOWN_UNTIL[name] = time.time() + _PROVIDER_COOLDOWN_SEC
        logger.info(f"[options_client] {name} cooling down for {_PROVIDER_COOLDOWN_SEC:.0f}s ({type(exc).__name__})")


def _underlying_spot(ticker: str) -> Optional[float]:
    """Last-resort spot for consumers that need underlyingPrice when the options
    provider's own spot field is missing."""
    try:
        from src.clients.quote_router import get_quote_router

        px = get_quote_router().get_price(ticker)
        return float(px) if px and px > 0 else None
    except Exception:
        return None


def _grid_to_legs(grid: Optional[Dict[str, Any]], expiry: str,
                  ticker: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Normalize a provider grid into per-expiry leg quotes.

    Returns {'provider', 'spot', 'expiry', 'dte', 'legs': {(cp, strike): {...}}}.
    """
    if not grid or not grid.get("grid"):
        return None
    legs: Dict[Tuple[str, float], Dict[str, Any]] = {}
    dte = None
    for (exp, strike), row in grid["grid"].items():
        if exp != expiry:
            continue
        dte = row.get("dte")
        for side, cp in (("calls", "C"), ("puts", "P")):
            q = row.get(side)
            if not q:
                continue
            legs[(cp, float(strike))] = {
                "bid": q.get("bid"), "ask": q.get("ask"), "mid": q.get("mid"),
                "iv": q.get("iv"), "delta": q.get("delta"),
                "gamma": q.get("gamma"), "theta": q.get("theta"), "vega": q.get("vega"),
                "oi": q.get("oi") or 0, "vol": q.get("vol") or 0,
            }
    if not legs:
        return None
    if dte is None:
        try:
            dte = max(0, (date.fromisoformat(expiry) - date.today()).days)
        except Exception:
            dte = 0
    spot = grid.get("spot") or (_underlying_spot(ticker) if ticker else None)
    return {"provider": grid.get("source") or "broker", "spot": spot,
            "expiry": expiry, "dte": dte, "legs": legs}


def _yf_legs(ticker: str, expiry: str) -> Optional[Dict[str, Any]]:
    """yfinance last-resort leg quotes for one expiry."""
    from src.clients import net_health

    if _provider_down("yfinance") or not net_health.link_up():
        return None
    try:
        import concurrent.futures
        import yfinance as yf

        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            ch = ex.submit(lambda: yf.Ticker(ticker.replace(".", "-")).option_chain(expiry)).result(timeout=3.0)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        legs: Dict[Tuple[str, float], Dict[str, Any]] = {}
        for df, cp in ((ch.calls, "C"), (ch.puts, "P")):
            for _, r in df.iterrows():
                bid, ask = _safe_float(r.get("bid")), _safe_float(r.get("ask"))
                if bid is None and ask is None:
                    continue
                mid = round((bid + ask) / 2, 2) if bid is not None and ask is not None else (bid or ask)
                iv = _safe_float(r.get("impliedVolatility"))
                legs[(cp, float(r["strike"]))] = {
                    "bid": bid, "ask": ask, "mid": mid,
                    "iv": round(iv * 100, 1) if iv is not None else None,
                    "delta": None,
                    "oi": _safe_int(r.get("openInterest")),
                    "vol": _safe_int(r.get("volume")),
                }
        if not legs:
            return None
        return {"provider": "yfinance", "spot": None, "expiry": expiry,
                "dte": max(0, (date.fromisoformat(expiry) - _et_today()).days), "legs": legs}
    except Exception as e:
        _note_provider_failure("yfinance", e)
        logger.debug(f"[{ticker}] yfinance legs failed for {expiry}: {e}")
        return None


def get_option_legs(ticker: str, expiry: str, ttl: float = _LEG_CACHE_TTL) -> Optional[Dict[str, Any]]:
    """Leg quotes for ONE expiry across Schwab -> Tastytrade -> Alpaca -> yfinance.

    Returns {'provider', 'spot', 'expiry', 'dte', 'legs': {(cp, strike):
    {'bid','ask','mid','iv','delta','oi','vol'}}} or None when no provider
    quotes the expiry. Short-TTL cached per (ticker, expiry).
    """
    ticker = str(ticker).upper().strip()
    key = (ticker, expiry)
    hit = _LEG_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        dte = (date.fromisoformat(expiry) - _et_today()).days
    except Exception:
        return None
    if dte < 0:
        # An expired contract has no live quote: skip all four providers instead of paying their
        # connect timeouts for a chain that can never price it.
        _LEG_CACHE[key] = (time.time(), None)
        return None
    out = None
    sink: dict = {}
    tok = _GRID_SINK.set(sink)
    try:
        intent = {"direction": "BOTH", "strike_low": 0.0, "strike_high": 1e9,
                  "min_dte": dte, "max_dte": dte, "expiration": expiry}
        for fetch in (_fetch_schwab_chain, _fetch_tastytrade_chain):
            if fetch(ticker, intent) and sink.get("grid"):
                out = _grid_to_legs(sink, expiry, ticker=ticker)
                if out:
                    break
            sink.clear()
    finally:
        _GRID_SINK.reset(tok)
    if out is None:
        out = _yf_legs(ticker, expiry)
    _LEG_CACHE[key] = (time.time(), out)
    return out


def _yf_chain_grid(ticker: str, min_dte: int = 0, max_dte: int = 800) -> Optional[Dict[str, Any]]:
    """yfinance grid in the same normalized shape as the broker sinks."""
    from src.clients import net_health

    if not net_health.link_up():
        return None
    try:
        import yfinance as yf

        t = yf.Ticker(ticker.replace(".", "-"))
        today = _et_today()
        exps = [e for e in (t.options or ()) if min_dte <= (date.fromisoformat(e) - today).days <= max_dte]
        if not exps:
            return None
        grid: Dict[Tuple[str, float], Dict[str, Any]] = {}
        spot = None
        try:
            spot = _safe_float(getattr(getattr(t, "fast_info", None), "last_price", None))
        except Exception:
            spot = None
        for e in exps[:8]:
            try:
                ch = t.option_chain(e)
            except Exception:
                continue
            dte = (date.fromisoformat(e) - today).days
            for df, side in ((ch.calls, "calls"), (ch.puts, "puts")):
                for _, r in df.iterrows():
                    bid, ask = _safe_float(r.get("bid")), _safe_float(r.get("ask"))
                    if bid is None and ask is None:
                        continue
                    row = grid.setdefault((e, float(r["strike"])), {
                        "exp": e, "dte": dte, "strike": float(r["strike"]), "calls": None, "puts": None})
                    iv = _safe_float(r.get("impliedVolatility"))
                    row[side] = {
                        "bid": bid, "ask": ask,
                        "mid": round((bid + ask) / 2, 2) if bid is not None and ask is not None else (bid or ask),
                        "delta": None, "vol": _safe_int(r.get("volume")),
                        "oi": _safe_int(r.get("openInterest")),
                        "iv": round(iv * 100, 1) if iv is not None else None}
            if spot is None:
                try:
                    spot = _safe_float((getattr(ch, "underlying", None) or {}).get("regularMarketPrice"))
                except Exception:
                    pass
        if not grid:
            return None
        return {"grid": grid, "spot": spot, "source": "yfinance"}
    except Exception as e:
        logger.debug(f"[{ticker}] yfinance grid failed: {e}")
        return None


def get_option_chain_grid(ticker: str, min_dte: int = 0, max_dte: int = 800) -> Optional[Dict[str, Any]]:
    """Full normalized chain grid from the first provider that answers:
    Schwab -> Tastytrade -> Alpaca -> yfinance.

    {'grid': {(exp, strike): {'exp','dte','strike','calls'|None,'puts'|None}},
     'spot': float|None, 'source': str}
    """
    res = fetch_chain_grid(ticker, min_dte=int(min_dte), max_dte=int(max_dte))
    if res and res.get("grid"):
        return res
    return _yf_chain_grid(ticker, int(min_dte), int(max_dte))


def grid_to_schwab_chain(grid: Optional[Dict[str, Any]], ticker: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Convert a normalized provider grid into the Schwab get_option_chain()
    response shape (callExpDateMap/putExpDateMap) so legacy consumers
    (option_quote_log, backend_tasks) keep working unchanged."""
    if not grid or not grid.get("grid"):
        return None
    calls_map: Dict[str, Dict[str, list]] = {}
    puts_map: Dict[str, Dict[str, list]] = {}
    for (exp, k), row in grid["grid"].items():
        exp_key = f"{exp}:{row.get('dte') or 0}"
        for side, m in (("calls", calls_map), ("puts", puts_map)):
            q = row.get(side)
            if not q:
                continue
            contract = {
                "bid": q.get("bid"), "ask": q.get("ask"), "mark": q.get("mid"),
                "volatility": q.get("iv"), "delta": q.get("delta"),
                "openInterest": q.get("oi") or 0, "totalVolume": q.get("vol") or 0,
                "daysToExpiration": int(row.get("dte") or 0),
            }
            m.setdefault(exp_key, {}).setdefault(f"{k:.1f}", []).append(contract)
    if not calls_map and not puts_map:
        return None
    spot = grid.get("spot") or (_underlying_spot(ticker) if ticker else None)
    return {"status": "SUCCESS",
            "underlyingPrice": spot or 0.0,
            "callExpDateMap": calls_map, "putExpDateMap": puts_map}


def get_schwab_shaped_chain(ticker: str, expiry: str) -> Optional[Dict[str, Any]]:
    """One expiry's chain in the Schwab response shape from whichever provider answers."""
    res = get_option_legs(ticker, expiry)
    if not res:
        return None
    exp_key = f"{expiry}:{res.get('dte') or 0}"
    calls_map: Dict[str, list] = {}
    puts_map: Dict[str, list] = {}
    for (cp, k), q in res["legs"].items():
        contract = {
            "bid": q.get("bid"), "ask": q.get("ask"), "mark": q.get("mid"),
            "volatility": q.get("iv"), "delta": q.get("delta"),
            "openInterest": q.get("oi") or 0, "totalVolume": q.get("vol") or 0,
            "daysToExpiration": int(res.get("dte") or 0),
        }
        (calls_map if cp == "C" else puts_map).setdefault(f"{k:.1f}", []).append(contract)
    return {"status": "SUCCESS",
            "underlyingPrice": res.get("spot") or _underlying_spot(ticker) or 0.0,
            "callExpDateMap": {exp_key: calls_map}, "putExpDateMap": {exp_key: puts_map}}


def get_chain_frames(ticker: str, expiry: str) -> Optional[Tuple[Any, Any, str]]:
    """(calls_df, puts_df, provider) with strike/bid/ask[/delta] columns for one
    expiry -- the pandas-shaped adapter for order_ticket-style consumers."""
    res = get_option_legs(ticker, expiry)
    if not res:
        return None
    import pandas as pd

    calls = [{"strike": k, **q} for (cp, k), q in res["legs"].items() if cp == "C"]
    puts = [{"strike": k, **q} for (cp, k), q in res["legs"].items() if cp == "P"]
    return pd.DataFrame(calls), pd.DataFrame(puts), str(res["provider"])


def get_option_expiries(ticker: str, min_dte: int = 0, max_dte: int = 800) -> List[str]:
    """All expiries in the DTE window from the first provider that answers."""
    grid = get_option_chain_grid(ticker, min_dte, max_dte)
    if grid and grid.get("grid"):
        return sorted({e for (e, _) in grid["grid"]})
    return []


def quote_option_legs(ticker: str, expiry: str, legs: List[Tuple[str, float]],
                      ttl: float = _LEG_CACHE_TTL) -> Dict[str, Any]:
    """Quote specific legs ('C'/'P', strike) for one expiry across the 4 providers.

    Returns {'provider', 'spot', 'dte', 'quotes': {(cp, strike): q|None},
     'priced': bool}. Priced is True only when every requested leg has a
    positive bid/ask-derived mid -- callers must not treat missing legs as
    real prices."""
    res = get_option_legs(ticker, expiry, ttl=ttl)
    quotes: Dict[Tuple[str, float], Optional[Dict[str, Any]]] = {}
    provider = res["provider"] if res else None
    for cp, k in legs:
        q = (res["legs"].get((cp, float(k))) or (res["legs"].get((cp, round(float(k), 1)))) ) if res else None
        quotes[(cp, float(k))] = q
    priced = bool(res) and all(
        q is not None and (q.get("mid") or 0) > 0 for q in quotes.values())
    return {"provider": provider, "spot": (res or {}).get("spot"),
            "dte": (res or {}).get("dte"), "quotes": quotes, "priced": priced}
