"""
Tastytrade API Client for Cloud Quote Alerts.
Handles OAuth 2.0 automatic token refresh and quote alert CRUD operations.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# Credentials from environment (Strictly never logged/printed)
CLIENT_ID = os.getenv("TASTY_TRADE_CLIENT_ID") or os.getenv("TASTYTRADE_CLIENT_ID")
CLIENT_SECRET = os.getenv("TASTY_TRADE_CLIENT_SECRET") or os.getenv("TASTYTRADE_CLIENT_SECRET")
TOKEN_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "data", "tastytrade_token.json")
ENV_PATH = os.path.join(os.path.dirname(__file__), "..", "..", ".env")
BASE_URL = "https://api.tastytrade.com"
USER_AGENT = "StockResearchAlerts/1.0"


class TastytradeClient:
    def __init__(self):
        self.token_path = os.path.abspath(TOKEN_PATH)
        self.client_id = CLIENT_ID
        self.client_secret = CLIENT_SECRET
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_expiry: float = 0.0
        self._lock = threading.RLock()
        self._quote_token: Optional[Dict[str, Any]] = None
        self._quote_token_at: float = 0.0
        self.last_auth_ok: Optional[bool] = None
        self.last_auth_error: Optional[str] = None

    def _load_tokens(self) -> bool:
        if not os.path.exists(self.token_path):
            self.last_auth_ok = False
            self.last_auth_error = "Token file not found. Run python setup_tastytrade.py."
            logger.warning(f"Tastytrade token file not found at {self.token_path}. Run setup_tastytrade.py first.")
            return False

        try:
            with open(self.token_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.access_token = data.get("access_token")
            self.refresh_token = data.get("refresh_token") or os.getenv("TASTY_TRADE_REFRESH_TOKEN") or os.getenv("TASTYTRADE_REFRESH_TOKEN")
            created_at = data.get("created_at", os.path.getmtime(self.token_path))
            expires_in = data.get("expires_in", 900)
            self.token_expiry = created_at + expires_in
            return bool(self.access_token or self.refresh_token)
        except Exception as e:
            logger.error(f"Failed to load Tastytrade tokens: {e}")
            return False

    def _save_tokens(self, token_data: Dict[str, Any]) -> None:
        token_data["created_at"] = time.time()
        # Preserve permanent refresh token if not in response payload
        if not token_data.get("refresh_token") and self.refresh_token:
            token_data["refresh_token"] = self.refresh_token
        os.makedirs(os.path.dirname(self.token_path), exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump(token_data, f, indent=2)
        self.access_token = token_data.get("access_token")
        self.refresh_token = token_data.get("refresh_token") or self.refresh_token
        self.token_expiry = token_data["created_at"] + token_data.get("expires_in", 900)

    def _read_file_refresh_token(self) -> Optional[str]:
        if not os.path.exists(self.token_path):
            return None
        try:
            with open(self.token_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tok = data.get("refresh_token")
            return str(tok).strip() if tok else None
        except Exception:
            return None

    def _read_env_refresh_token(self) -> Optional[str]:
        try:
            from dotenv import dotenv_values

            env_map = dotenv_values(ENV_PATH) if os.path.exists(ENV_PATH) else {}
            tok = env_map.get("TASTY_TRADE_REFRESH_TOKEN") or env_map.get("TASTYTRADE_REFRESH_TOKEN")
            return str(tok).strip() if tok else None
        except Exception:
            return None

    def _post_token_refresh(self, refresh_token: str):
        token_url = f"{BASE_URL}/oauth/token"
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        payload = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": refresh_token,
        }
        for attempt in range(1, 3):
            try:
                return requests.post(token_url, json=payload, headers=headers, timeout=15), None
            except Exception as e:
                if attempt == 1:
                    logger.warning(f"Tastytrade token refresh attempt 1 failed ({e}); retrying in 1s...")
                    time.sleep(1.0)
                else:
                    return None, str(e)[:160]
        return None, "refresh failed"

    def _apply_refresh_response(self, resp, used_refresh_token: str) -> bool:
        if resp.status_code == 200:
            data = resp.json()
            if not data.get("refresh_token"):
                data["refresh_token"] = used_refresh_token
            self._save_tokens(data)
            self.last_auth_ok = True
            self.last_auth_error = None
            logger.info("Successfully refreshed Tastytrade OAuth access token.")
            return True
        self.last_auth_ok = False
        err_detail = f"HTTP {resp.status_code}: {resp.text[:160]}"
        self.last_auth_error = err_detail
        logger.error(f"Failed to refresh Tastytrade token ({err_detail})")
        return False

    def refresh_access_token(self) -> bool:
        """Exchange refresh token for a fresh 15-minute access token.

        On invalid_grant, re-reads token file (retry once if refresh_token changed),
        otherwise tries TASTY_TRADE_REFRESH_TOKEN from a freshly read env file, saving on success.
        """
        if not self.refresh_token:
            if not self._load_tokens() or not self.refresh_token:
                self.last_auth_ok = False
                self.last_auth_error = "No refresh token available. Run python setup_tastytrade.py."
                logger.error("No refresh token available to renew session.")
                return False

        failed_token = self.refresh_token
        resp, exc_err = self._post_token_refresh(failed_token)
        if resp is None:
            self.last_auth_ok = False
            self.last_auth_error = exc_err
            logger.error(f"Exception while refreshing Tastytrade token: {exc_err}")
            return False

        if self._apply_refresh_response(resp, failed_token):
            return True

        if "invalid_grant" not in (resp.text or "").lower():
            return False

        # Re-read token file; if refresh_token changed, retry once with it.
        file_tok = self._read_file_refresh_token()
        if file_tok and file_tok != failed_token:
            logger.warning("Tastytrade refresh returned invalid_grant; retrying once with updated token file.")
            retry_resp, retry_err = self._post_token_refresh(file_tok)
            if retry_resp is None:
                self.last_auth_ok = False
                self.last_auth_error = retry_err
                return False
            return self._apply_refresh_response(retry_resp, file_tok)

        # Otherwise try TASTY_TRADE_REFRESH_TOKEN from a freshly read .env file (without mutating os.environ).
        env_tok = self._read_env_refresh_token()
        if env_tok and env_tok != failed_token:
            logger.warning("Tastytrade refresh returned invalid_grant; retrying once with refreshed env token.")
            retry_resp, retry_err = self._post_token_refresh(env_tok)
            if retry_resp is None:
                self.last_auth_ok = False
                self.last_auth_error = retry_err
                return False
            return self._apply_refresh_response(retry_resp, env_tok)

        return False

    def get_auth_headers(self) -> Optional[Dict[str, str]]:
        """Return valid Authorization headers, auto-refreshing expired tokens (one refresh at a time)."""
        with self._lock:
            if not self.access_token:
                if not self._load_tokens():
                    return None

            # Refresh token if within 60 seconds of expiring
            if time.time() >= (self.token_expiry - 60):
                logger.info("Tastytrade access token near expiry or expired; refreshing...")
                if not self.refresh_access_token():
                    return None

            return {
                "Authorization": f"Bearer {self.access_token}",
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }

    def get_quote_alerts(self) -> List[Dict[str, Any]]:
        """Fetch all active quote alerts from Tastytrade cloud."""
        headers = self.get_auth_headers()
        if not headers:
            return []

        url = f"{BASE_URL}/quote-alerts"
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                self.last_auth_ok = True
                self.last_auth_error = None
                data = resp.json()
                return data.get("data", {}).get("items", [])
            else:
                if resp.status_code in (401, 403):
                    self.last_auth_ok = False
                    self.last_auth_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
                logger.warning(f"Tastytrade get_quote_alerts returned HTTP {resp.status_code}: {resp.text}")
                return []
        except Exception as e:
            logger.debug(f"Failed to retrieve Tastytrade quote alerts: {e}")
            return []

    def create_quote_alert(
        self,
        symbol: str,
        threshold: float,
        operator: str = "LessThanOrEqualTo",
        field: str = "Last",
        expires_at: Optional[str] = None,
        expires_days: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Create a cloud price alert on Tastytrade with optional custom expiration.

        Args:
            symbol: Ticker symbol (e.g. 'AMZN')
            threshold: Price level (e.g. 265.0)
            operator: 'LessThanOrEqualTo' | 'GreaterThanOrEqualTo' | '<=' | '>='
            field: 'Last' | 'Bid' | 'Ask'
            expires_at: Custom ISO expiration timestamp or 'YYYY-MM-DD' date string.
            expires_days: Days from now until alert expires.
        """
        headers = self.get_auth_headers()
        if not headers:
            return None

        # Normalize operator
        op_norm = "<"
        if operator in (">", ">=", "GreaterThanOrEqualTo", "above", "GT", "GE", "greater_than"):
            op_norm = ">"
        elif operator in ("<", "<=", "LessThanOrEqualTo", "below", "LT", "LE", "less_than"):
            op_norm = "<"

        payload: Dict[str, Any] = {
            "symbol": symbol.strip().upper(),
            "field": field,
            "operator": op_norm,
            "threshold": round(float(threshold), 2),
        }

        # Calculate custom expiration if provided and valid
        from datetime import datetime, timedelta, timezone
        if expires_at:
            clean_exp = str(expires_at).strip()
            if clean_exp.upper() not in ("N/A", "NONE", "NULL", "", "0", "FALSE"):
                if len(clean_exp) == 10 and clean_exp.count("-") == 2:
                    # 'YYYY-MM-DD' format -> set to 20:00 UTC on that date
                    payload["expires-at"] = f"{clean_exp}T20:00:00.000+00:00"
                elif "T" in clean_exp:
                    payload["expires-at"] = clean_exp
        elif expires_days is not None and expires_days > 0:
            exp_dt = datetime.now(timezone.utc) + timedelta(days=expires_days)
            payload["expires-at"] = exp_dt.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")

        url = f"{BASE_URL}/quote-alerts"
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=10)
            if resp.status_code in (200, 201):
                data = resp.json()
                alert_data = data.get("data", {})
                exp_display = alert_data.get("expires-at", "Default 90d")[:10]
                logger.info(
                    f"🔔 [Tastytrade Alert Created] {symbol} {op_norm} ${threshold:.2f} (Expires: {exp_display}, ID: {alert_data.get('alert-external-id', 'N/A')})"
                )
                return alert_data
            else:
                logger.error(f"Failed to create Tastytrade alert for {symbol} (HTTP {resp.status_code}): {resp.text}")
                return None
        except Exception as e:
            logger.error(f"Exception creating Tastytrade alert for {symbol}: {e}")
            return None

    def delete_quote_alert(self, alert_id: str) -> bool:
        """Delete an alert by external ID."""
        headers = self.get_auth_headers()
        if not headers:
            return False

        url = f"{BASE_URL}/quote-alerts/{alert_id}"
        try:
            resp = requests.delete(url, headers=headers, timeout=10)
            if resp.status_code in (200, 204):
                logger.info(f"Deleted Tastytrade quote alert {alert_id}")
                return True
            else:
                logger.warning(f"Failed to delete alert {alert_id}: {resp.text}")
                return False
        except Exception as e:
            logger.error(f"Error deleting alert {alert_id}: {e}")
            return False

    def delete_all_quote_alerts(self) -> int:
        """Delete ALL active quote alerts across all symbols in parallel. Returns count of deleted alerts."""
        alerts = self.get_quote_alerts()
        if not alerts:
            return 0

        import concurrent.futures
        aids = [a.get("alert-external-id") for a in alerts if a.get("alert-external-id")]

        def _del(aid):
            return self.delete_quote_alert(aid)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(_del, aids))
            deleted = sum(1 for r in results if r)

        logger.info(f"Deleted {deleted}/{len(alerts)} quote alerts from Tastytrade.")
        return deleted

    def modify_quote_alert(
        self,
        alert_id: str,
        symbol: str,
        threshold: float,
        operator: str = "<",
        field: str = "Last",
        expires_at: Optional[str] = None,
        expires_days: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Modify an existing quote alert by deleting the old alert and creating the new alert."""
        self.delete_quote_alert(alert_id)
        return self.create_quote_alert(
            symbol=symbol,
            threshold=threshold,
            operator=operator,
            field=field,
            expires_at=expires_at,
            expires_days=expires_days,
        )

    def sync_watch_levels(
        self,
        watch_data: Dict[str, Any],
        custom_expires_at: Optional[str] = None,
        custom_expires_days: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Sync research watch levels into Tastytrade cloud alerts.
        Modifies/updates existing alerts for this ticker so levels are always accurate without duplicates."""
        ticker = watch_data.get("ticker", "").strip().upper()
        if not ticker:
            return []

        shares_plan = watch_data.get("shares_plan", {})
        options_plan = watch_data.get("options_plan", {})
        invalidation = watch_data.get("invalidation", {})

        side = str(watch_data.get("side") or shares_plan.get("side") or "LONG").upper()
        entry_high = shares_plan.get("entry_zone_high") or shares_plan.get("entry_zone_low")
        entry_low = shares_plan.get("entry_zone_low") or entry_high
        breakout_level = shares_plan.get("breakout_level")
        tactical_stop = shares_plan.get("tactical_stop") or invalidation.get("price_level")
        target_1 = shares_plan.get("target_1")
        target_2 = shares_plan.get("target_2")
        entry_type = str(shares_plan.get("entry_type", "LIMIT")).upper()

        # Determine target expiration date (e.g. from recommended options expiry)
        exp_target = custom_expires_at or options_plan.get("expiration")

        # Operators:
        # For Long: Stop Loss is < threshold, Targets are > threshold
        # For Short: Stop Loss is > threshold, Targets are < threshold
        stop_op = ">" if side == "SHORT" else "<"
        target_op = "<" if side == "SHORT" else ">"

        desired_specs = []
        # 1. Pullback limit entry alert
        if (entry_high and float(entry_high) > 0) or (side == "SHORT" and entry_low and float(entry_low) > 0):
            limit_op = ">" if side == "SHORT" else "<"
            limit_thresh = float(entry_low if side == "SHORT" else entry_high)
            desired_specs.append((limit_op, round(limit_thresh, 2), f"Limit Entry ({side})"))

        # 2. Breakout entry alert (if configured)
        if breakout_level and float(breakout_level) > 0:
            bo_op = "<" if side == "SHORT" else ">"
            desired_specs.append((bo_op, round(float(breakout_level), 2), f"Breakout Entry ({side})"))

        # 3. Stop loss alert
        if tactical_stop and float(tactical_stop) > 0:
            desired_specs.append((stop_op, round(float(tactical_stop), 2), "Stop Loss"))

        # 4. Target alerts
        if target_1 and float(target_1) > 0:
            desired_specs.append((target_op, round(float(target_1), 2), "Target 1"))
        if target_2 and float(target_2) > 0:
            desired_specs.append((target_op, round(float(target_2), 2), "Target 2"))

        # Fetch all existing alerts from Tastytrade for this specific ticker
        existing_all = self.get_quote_alerts()
        ticker_alerts = [
            a for a in existing_all
            if a.get("symbol", "").strip().upper() == ticker
        ]

        active_synced_alerts = []
        matched_existing_ids = set()
        unmatched_specs = []

        # Pass 1: Claim all EXACT matches first across all specs (normalizing operator strings)
        def _norm_op(raw_op: str) -> str:
            if str(raw_op) in (">", ">=", "GreaterThanOrEqualTo", "above", "GT", "GE", "greater_than", "GreaterThan"):
                return ">"
            return "<"

        for spec in desired_specs:
            op, target_thresh, label = spec
            exact_match = next(
                (a for a in ticker_alerts if _norm_op(a.get("operator", "")) == op and round(float(a.get("threshold", 0)), 2) == target_thresh and a.get("alert-external-id") not in matched_existing_ids),
                None
            )
            if exact_match:
                matched_existing_ids.add(exact_match.get("alert-external-id"))
                active_synced_alerts.append(exact_match)
            else:
                unmatched_specs.append(spec)

        # Pass 2: Modify remaining stale alerts or create new ones
        for op, target_thresh, label in unmatched_specs:
            stale_match = next(
                (a for a in ticker_alerts if _norm_op(a.get("operator", "")) == op and a.get("alert-external-id") not in matched_existing_ids),
                None
            )

            if stale_match:
                alert_id = stale_match.get("alert-external-id")
                old_thresh = stale_match.get("threshold")
                logger.info(f"[{ticker}] Modifying existing Tastytrade alert {alert_id} ({label}: ${old_thresh} -> ${target_thresh:.2f})")
                new_alert = self.modify_quote_alert(
                    alert_id=alert_id,
                    symbol=ticker,
                    threshold=target_thresh,
                    operator=op,
                    expires_at=exp_target,
                    expires_days=custom_expires_days,
                )
                matched_existing_ids.add(alert_id)
                if new_alert:
                    active_synced_alerts.append(new_alert)
            else:
                # Create brand new alert
                logger.info(f"[{ticker}] Creating new Tastytrade alert ({label}: {op} ${target_thresh:.2f})")
                new_alert = self.create_quote_alert(
                    symbol=ticker,
                    threshold=target_thresh,
                    operator=op,
                    expires_at=exp_target,
                    expires_days=custom_expires_days,
                )
                if new_alert:
                    active_synced_alerts.append(new_alert)

        # Pass 3: Clean up any remaining obsolete alerts for this ticker
        for a in ticker_alerts:
            aid = a.get("alert-external-id")
            if aid and aid not in matched_existing_ids:
                logger.info(f"[{ticker}] Cleaning up obsolete Tastytrade alert {aid} ({a.get('operator')} ${a.get('threshold')})")
                self.delete_quote_alert(aid)

        return active_synced_alerts

    def get_market_metrics(self, symbols: List[str] | str) -> List[Dict[str, Any]]:
        """Fetch IV rank, IV percentile, 30d/60d/90d historical volatility, and beta."""
        headers = self.get_auth_headers()
        if not headers:
            return []

        if isinstance(symbols, list):
            sym_str = ",".join(symbols)
        else:
            sym_str = str(symbols)

        url = f"{BASE_URL}/market-metrics?symbols={sym_str}"
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                return resp.json().get("data", {}).get("items", [])
            else:
                logger.warning(f"Tastytrade market-metrics returned HTTP {resp.status_code}: {resp.text}")
                return []
        except Exception as e:
            logger.debug(f"Error fetching Tastytrade market metrics for {sym_str}: {e}")
            return []

    def _get_quote_token(self) -> Optional[Dict[str, Any]]:
        """DXLink url + token; valid ~24h, cached 20h."""
        with self._lock:
            if self._quote_token and time.time() - self._quote_token_at < 20 * 3600:
                return self._quote_token
        headers = self.get_auth_headers()
        if not headers:
            return None
        try:
            r = requests.get(f"{BASE_URL}/api-quote-tokens", headers=headers, timeout=12)
            if r.status_code != 200:
                return None
            data = r.json().get("data", {})
            if not data.get("dxlink-url") or not data.get("token"):
                return None
            with self._lock:
                self._quote_token, self._quote_token_at = data, time.time()
            return data
        except Exception as e:
            logger.debug(f"Failed to fetch DXLink quote token: {e}")
            return None

    def get_realtime_quotes_batch(self, symbols: List[str], timeout: float = 6.0) -> Dict[str, Dict[str, Any]]:
        """Many symbols over ONE DXLink websocket. Returns {SYMBOL: {bid, ask, price, last_price, prev_close, ...}}."""
        import asyncio
        import math

        import websockets

        syms = list(dict.fromkeys(str(x).upper().strip() for x in symbols if x))
        tok = self._get_quote_token() if syms else None
        if not tok:
            return {}

        fields = {
            "Quote": ["eventSymbol", "bidPrice", "bidSize", "askPrice", "askSize"],
            "Trade": ["eventSymbol", "time", "price", "dayVolume", "extendedTradingHours"],
            "Summary": ["eventSymbol", "prevDayClosePrice", "dayOpenPrice", "dayHighPrice", "dayLowPrice"],
        }

        def _f(v):
            try:
                x = float(v)
                return None if (math.isnan(x) or math.isinf(x)) else x
            except (ValueError, TypeError):
                return None

        raw: Dict[str, Dict[str, Any]] = {s_: {} for s_ in syms}

        def _ingest(data):
            i = 0
            while i < len(data) - 1:
                etype, vals = data[i], data[i + 1]
                i += 2
                names = fields.get(etype)
                if not names or not isinstance(vals, list):
                    continue
                for k in range(0, len(vals) - len(names) + 1, len(names)):
                    row = dict(zip(names, vals[k:k + len(names)]))
                    sym = str(row.get("eventSymbol") or "").upper()
                    if sym in raw:
                        raw[sym].setdefault(etype, {}).update({n: row[n] for n in names[1:]})

        start_time = time.time()
        all_px_at: List[Optional[float]] = [None]

        def _has_px(s_):
            q_, t_ = raw[s_].get("Quote") or {}, raw[s_].get("Trade") or {}
            return bool(_f(t_.get("price")) or _f(q_.get("bidPrice")) or _f(q_.get("askPrice")))

        def _done():
            have_any = sum(1 for s_ in syms if _has_px(s_))
            if have_any >= len(syms):
                # Allow a short grace window after prices arrive for Summary (prevDayClosePrice/OHLC)
                # that lands right behind Trade on DXLink (especially for cash indices SPX/NDX/VIX).
                have_sum = sum(1 for s_ in syms if _f((raw[s_].get("Summary") or {}).get("prevDayClosePrice")))
                if have_sum >= len(syms):
                    return True
                if all_px_at[0] is None:
                    all_px_at[0] = time.time()
                if (time.time() - all_px_at[0]) >= 0.45:
                    return True
            if len(syms) >= 10 and have_any >= len(syms) * 0.90 and (time.time() - start_time) >= 2.0:
                return True
            return False

        async def _run():
            async with websockets.connect(tok["dxlink-url"], open_timeout=8) as ws:
                async def _send(msg):
                    await ws.send(json.dumps(msg))

                await _send({"type": "SETUP", "channel": 0, "version": "0.1-DXF-JS/0.3.0", "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
                deadline = asyncio.get_event_loop().time() + timeout
                state = {"auth_sent": False, "channel": False}

                async def _handshake(msg):
                    mt = msg.get("type")
                    if mt == "AUTH_STATE" and msg.get("state") == "UNAUTHORIZED" and not state["auth_sent"]:
                        state["auth_sent"] = True
                        await _send({"type": "AUTH", "channel": 0, "token": tok["token"]})
                    elif mt == "AUTH_STATE" and msg.get("state") == "AUTHORIZED" and not state["channel"]:
                        state["channel"] = True
                        await _send({"type": "CHANNEL_REQUEST", "channel": 1, "service": "FEED", "parameters": {"contract": "AUTO"}})
                    elif mt == "CHANNEL_OPENED":
                        await _send({"type": "FEED_SETUP", "channel": 1, "acceptAggregationPeriod": 0.1,
                                     "acceptDataFormat": "COMPACT", "acceptEventFields": fields})
                        await _send({"type": "FEED_SUBSCRIPTION", "channel": 1,
                                     "add": [{"type": t, "symbol": s_} for s_ in syms for t in fields]})
                    elif mt == "KEEPALIVE":
                        await _send({"type": "KEEPALIVE", "channel": 0})
                    elif mt == "ERROR":
                        raise RuntimeError(f"DXLink error: {msg.get('message')}")
                while not _done():
                    left = deadline - asyncio.get_event_loop().time()
                    if left <= 0:
                        break
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
                    except asyncio.TimeoutError:
                        break
                    if msg.get("type") == "FEED_DATA":
                        _ingest(msg.get("data") or [])
                    else:
                        await _handshake(msg)

        try:
            try:
                asyncio.get_running_loop()
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(asyncio.run, _run()).result(timeout=timeout + 6)
            except RuntimeError:
                asyncio.run(_run())
        except Exception as e:
            logger.debug(f"DXLink batch quote error for {syms[:5]}: {e}")
            with self._lock:
                self._quote_token = None

        out: Dict[str, Dict[str, Any]] = {}
        now = time.time()
        for sym, ev in raw.items():
            q, t, sm = ev.get("Quote", {}), ev.get("Trade", {}), ev.get("Summary", {})
            bid, ask = _f(q.get("bidPrice")), _f(q.get("askPrice"))
            bid_sz, ask_sz = _f(q.get("bidSize")), _f(q.get("askSize"))
            last = _f(t.get("price"))
            trade_time = _f(t.get("time"))
            trade_time = trade_time / 1000.0 if trade_time and trade_time > 1e11 else (trade_time or 0.0)
            prev = _f(sm.get("prevDayClosePrice"))
            mid = round((bid + ask) / 2.0, 4) if (bid and ask) else (bid or ask)

            tight_book = bool(
                bid and ask and ask >= bid and mid and bid_sz and ask_sz
                and (ask - bid) / mid * 100.0 <= 0.5
            )
            fresh_trade = bool(last and trade_time and now - trade_time <= 180.0)
            # prevDayClosePrice is yesterday's close, never a live price. A fresh print wins; otherwise
            # only a tight two-sided book is a current price. Stale values stay available for display,
            # tagged by price_basis/price_time so trigger code can refuse them.
            if fresh_trade:
                price, price_time, basis = last, trade_time, "trade"
            elif tight_book:
                price, price_time, basis = mid, now, "quote_mid"
            elif last:
                price, price_time, basis = last, trade_time, "stale_trade"
            elif bid and ask:
                price, price_time, basis = mid, 0.0, "wide_mid"
            else:
                price, price_time, basis = mid, 0.0, "quote_one_sided"
            if not price or price <= 0:
                continue
            out[sym] = {
                "symbol": sym, "bid": bid, "ask": ask, "mid": mid, "price": price, "last_price": price,
                "price_time": price_time, "price_basis": basis,
                "is_extended_hours": bool(t.get("extendedTradingHours")),
                "prev_close": prev, "open": _f(sm.get("dayOpenPrice")), "high": _f(sm.get("dayHighPrice")),
                "low": _f(sm.get("dayLowPrice")), "volume": int(_f(t.get("dayVolume")) or 0),
            }
        return out

    def get_realtime_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Single-symbol wrapper over the batch call."""
        return self.get_realtime_quotes_batch([symbol]).get(str(symbol).upper())

    def get_option_chain_quotes(self, symbol: str, min_dte: int = 14, max_dte: int = 120, strike_low: float = 0.0,
                                strike_high: float = 1e9, expiration: Optional[str] = None, n_exp: int = 2,
                                per_exp: int = 12) -> Dict[str, Any]:
        """Nested chain from REST, then live bid/ask for the strikes nearest spot over one DXLink socket.
        Returns {"spot": float|None, "rows": [{exp, dte, strike, calls, puts}]}; calls/puts are {bid, ask, mid, vol} or None."""
        headers = self.get_auth_headers()
        if not headers:
            return {"spot": None, "rows": []}
        r = requests.get(f"{BASE_URL}/option-chains/{symbol.upper()}/nested", headers=headers, timeout=12)
        if r.status_code != 200:
            return {"spot": None, "rows": []}
        items = (r.json().get("data") or {}).get("items") or []
        exps = [e for it in items for e in it.get("expirations", [])]
        exps = [e for e in exps if (e.get("expiration-date") == expiration if expiration else min_dte <= int(e.get("days-to-expiration", -1)) <= max_dte)]
        exps = sorted(exps, key=lambda e: e["expiration-date"])[:1 if expiration else n_exp]
        quote = self.get_realtime_quote(symbol) or {}
        spot = quote.get("last_price")
        picks = []
        for e in exps:
            ks = [k for k in e.get("strikes", []) if strike_low <= float(k["strike-price"]) <= strike_high]
            if spot:
                ks = sorted(ks, key=lambda k: abs(float(k["strike-price"]) - spot))
            picks.extend((e, k) for k in ks[:per_exp])
        syms = [k[f"{side}-streamer-symbol"] for _, k in picks for side in ("call", "put") if k.get(f"{side}-streamer-symbol")]
        q = self.get_realtime_quotes_batch(syms, timeout=8.0) if syms else {}
        rows = []
        for e, k in picks:
            row = {"exp": e["expiration-date"], "dte": int(e["days-to-expiration"]), "strike": float(k["strike-price"]), "calls": None, "puts": None}
            for side, key in (("call", "calls"), ("put", "puts")):
                d = q.get(str(k.get(f"{side}-streamer-symbol", "")).upper())
                if d:
                    row[key] = {"bid": d["bid"], "ask": d["ask"], "mid": d["mid"], "vol": d.get("volume") or 0}
            rows.append(row)
        return {"spot": spot, "rows": rows}

    def get_option_chain_gex_contracts(
        self, symbol: str, max_dte: int = 45, timeout: float = 5.0
    ) -> Optional[tuple]:
        """Fetch live option OI + IV via Tastytrade nested chain + single DXLink socket.
        Returns (contracts, spot) in gex.compute_gex format, or None if unavailable."""
        import asyncio
        import math

        import websockets

        sym = str(symbol or "").upper().strip().lstrip("^$")
        if sym.endswith(".X"):
            sym = sym[:-2]
        headers = self.get_auth_headers()
        if not sym or not headers:
            return None
        r = requests.get(f"{BASE_URL}/option-chains/{sym}/nested", headers=headers, timeout=12)
        if r.status_code != 200:
            return None
        items = (r.json().get("data") or {}).get("items") or []
        if not items:
            return None

        q_spot = self.get_realtime_quote(sym) or {}
        spot = float(q_spot.get("last_price") or 0.0)
        if spot <= 0:
            return None

        exps = []
        for it in items:
            for e in it.get("expirations", []):
                raw_dte = e.get("days-to-expiration")
                dte = int(raw_dte) if raw_dte is not None else -1
                if 0 <= dte <= max_dte:
                    exps.append((dte, str(e.get("settlement-type") or "").upper() == "AM", e))
        if not exps:
            return None

        # Keep all 0-1 DTE + nearest regular monthlies + nearest 2 weeklies (<=~600 syms, <1s on DXLink).
        # ponytail: caps expiries at 8 for SPX/NDX (31 daily expiries); widen if full-term OI skew is needed.
        intra = [x for x in exps if x[0] <= 1]
        regulars = sorted([x for x in exps if x[0] > 1 and x[2].get("expiration-type") == "Regular"], key=lambda x: x[0])[:3]
        weeklies = sorted([x for x in exps if x[0] > 1 and x[2].get("expiration-type") != "Regular"], key=lambda x: x[0])[:3]
        picked = intra + regulars + weeklies

        meta: Dict[str, Dict[str, Any]] = {}
        lo, hi = spot * 0.90, spot * 1.10
        for dte, is_am, e in picked:
            ks = [k for k in e.get("strikes", []) if lo <= float(k["strike-price"]) <= hi]
            ks = sorted(ks, key=lambda k: abs(float(k["strike-price"]) - spot))[:50]
            for k in ks:
                strike = float(k["strike-price"])
                for side, field in (("C", "call-streamer-symbol"), ("P", "put-streamer-symbol")):
                    ss = k.get(field)
                    if ss:
                        meta[str(ss).upper()] = {
                            "raw_sym": ss, "side": side, "strike": strike, "dte": dte, "am_settled": is_am
                        }
        if not meta:
            return None

        tok = self._get_quote_token()
        if not tok:
            return None

        fields = {"Summary": ["eventSymbol", "openInterest"], "Greeks": ["eventSymbol", "volatility"]}
        raw_ev: Dict[str, Dict[str, Any]] = {}
        syms_list = [m["raw_sym"] for m in meta.values()]

        def _num(v):
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else f
            except (TypeError, ValueError):
                return None

        async def _run():
            async with websockets.connect(tok["dxlink-url"], open_timeout=8) as ws:
                async def _send(msg):
                    await ws.send(json.dumps(msg))

                await _send({"type": "SETUP", "channel": 0, "version": "0.1-DXF-JS/0.3.0",
                             "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
                deadline = asyncio.get_event_loop().time() + timeout
                sent_auth = sent_ch = False
                while True:
                    have_both = sum(1 for v in raw_ev.values() if "Summary" in v and "Greeks" in v)
                    if have_both >= len(syms_list) * 0.90:
                        break
                    left = deadline - asyncio.get_event_loop().time()
                    if left <= 0:
                        break
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
                    except asyncio.TimeoutError:
                        break
                    mt = msg.get("type")
                    if mt == "AUTH_STATE" and msg.get("state") == "UNAUTHORIZED" and not sent_auth:
                        sent_auth = True
                        await _send({"type": "AUTH", "channel": 0, "token": tok["token"]})
                    elif mt == "AUTH_STATE" and msg.get("state") == "AUTHORIZED" and not sent_ch:
                        sent_ch = True
                        await _send({"type": "CHANNEL_REQUEST", "channel": 1, "service": "FEED",
                                     "parameters": {"contract": "AUTO"}})
                    elif mt == "CHANNEL_OPENED":
                        await _send({"type": "FEED_SETUP", "channel": 1, "acceptAggregationPeriod": 0.1,
                                     "acceptDataFormat": "COMPACT", "acceptEventFields": fields})
                        await _send({"type": "FEED_SUBSCRIPTION", "channel": 1,
                                     "add": [{"type": t, "symbol": s} for s in syms_list for t in ("Summary", "Greeks")]})
                    elif mt == "KEEPALIVE":
                        await _send({"type": "KEEPALIVE", "channel": 0})
                    elif mt == "FEED_DATA":
                        data = msg.get("data") or []
                        i = 0
                        while i < len(data) - 1:
                            et, vals = data[i], data[i + 1]
                            i += 2
                            ns = fields.get(et)
                            if ns and isinstance(vals, list):
                                for k in range(0, len(vals) - len(ns) + 1, len(ns)):
                                    row = dict(zip(ns, vals[k:k + len(ns)]))
                                    key_s = str(row.get("eventSymbol") or "").upper()
                                    if key_s in meta:
                                        raw_ev.setdefault(key_s, {})[et] = row[ns[1]]

        try:
            try:
                asyncio.get_running_loop()
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(asyncio.run, _run()).result(timeout=timeout + 6)
            except RuntimeError:
                asyncio.run(_run())
        except Exception as e:
            logger.debug(f"[{sym}] Tastytrade DXLink GEX stream error: {e}")
            with self._lock:
                self._quote_token = None
            return None

        out = []
        for k_up, m in meta.items():
            ev = raw_ev.get(k_up) or {}
            oi = _num(ev.get("Summary"))
            iv = _num(ev.get("Greeks"))
            if oi is not None and iv is not None and oi > 0 and iv > 0:
                out.append({
                    "side": m["side"],
                    "strike": m["strike"],
                    "oi": int(oi),
                    "iv": float(iv),
                    "dte": m["dte"],
                    "am_settled": m["am_settled"],
                })
        return (out, spot) if out else None


_CLIENT: Optional[TastytradeClient] = None
_CLIENT_LOCK = threading.Lock()


def get_tastytrade_client() -> TastytradeClient:
    """Process-wide client so token refresh and the quote token are shared, not redone per call."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = TastytradeClient()
        return _CLIENT
