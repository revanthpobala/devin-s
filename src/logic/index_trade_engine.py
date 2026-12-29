"""index_trade_engine.py — deterministic intraday + swing trade structure for the Big 4 ETFs.

Honesty contract (repo rule: nothing claims an edge without an empirical replay):

  * Intraday triggers (ORH/ORL break vs VWAP + RVOL) ship UNMEASURED -- no multi-year 5m
    corpus exists in this repo. Triggered plans are written to the cockpit alert stream and
    forward-logged (INDEX_INTRADAY_STRUCT); they never fire an ENTRY push or ticket.
  * Swing rules earn MEASURED only when ``data/research/index_rule_labels.json`` marks them
    as having passed the 4-era replay gate (scripts/research/index_setup_study.py). A
    measured trigger persists a NEXT_OPEN option-spread ticket and fires one ENTRY push.
    Unmeasured swing triggers are forward-logged (INDEX_SWING_UNMEASURED).
  * Missing bars / chains / quotes degrade to WAIT/unavailable -- never fabricated levels.
  * All option structures are priced from live legs; an unpriced structure is reported
    unpriced, never invented.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")


def _as_et(dt: Optional[datetime] = None) -> datetime:
    """Normalize optional/naive datetimes into America/New_York without host-timezone shift."""
    if dt is None:
        return datetime.now(ET)
    return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)

INDEX_ETFS = ("SPY", "QQQ", "IWM", "SMH")
# Cash-index plans ride alongside the Big 4 (price-only OR/GEX/swing; no volume tape so VWAP/RVOL stay None).
CASH_INDEX_PLANS = ("SPX",)
INDEX_PLAN_SYMBOLS = INDEX_ETFS + CASH_INDEX_PLANS
_YF_INDEX_MAP = {"SPX": "^SPX", "NDX": "^NDX", "VIX": "^VIX", "RUT": "^RUT"}

STRUCT_TTL_SEC = 30.0
DAILY_TTL_SEC = 600.0
IVR_TTL_SEC = 600.0
EXPIRY_TTL_SEC = 600.0
LABELS_TTL_SEC = 60.0

MIN_RVOL = 1.2
MIN_BREAKOUT_RVOL = 1.5  # same-time-of-day impulse on one of the last two completed 5m bars
MIDDAY_MIN_RVOL = 1.5   # 11:00-14:45 ET quality floor (skills/execution_timing_gates.md rule 4.1 proxy for score>=85)
MIDDAY_MIN_RR = 2.0
MIN_RR = 1.5
MIN_STOP_PCT = 0.0015   # stop must be at least ~0.15% away from entry to be a real level

RULE_LABELS_PATH = config.BASE_DIR / "data" / "research" / "index_rule_labels.json"
ALERT_STRATEGY = "Index Engine"

_STRUCT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_DAILY_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_IVR_CACHE: Dict[str, Tuple[float, Optional[float]]] = {}
_VOL_CACHE: Dict[str, Tuple[float, Dict[str, Optional[float]]]] = {}
_IVR_LOCK = threading.Lock()
_EXPIRY_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_LABELS_CACHE: List[Any] = [0.0, {}]
_FIRED: set = set()  # (sym, rule, side, date) dispatched this process

MEASURED_RULES = ("INDEX_RSI2_PULLBACK_LONG", "INDEX_20EMA_TREND_LONG", "INDEX_BEAR_RALLY_SHORT")


# ---------------------------------------------------------------- indicators

def _rsi(closes: List[float], period: int = 2) -> Optional[float]:
    """Connors-style RSI: simple mean of up/down moves over the last `period` bars."""
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(-period, 0):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses <= 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / period) / (losses / period)
    return round(100.0 - 100.0 / (1.0 + rs), 1)


def _sma(vals: List[float], n: int) -> Optional[float]:
    return round(sum(vals[-n:]) / n, 4) if len(vals) >= n else None


def _ema_series(vals: List[float], n: int) -> List[float]:
    k = 2.0 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else (v - e) * k + e
        out.append(e)
    return out


def _atr(bars: List[Dict[str, Any]], n: int = 14) -> Optional[float]:
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(-n, 0):
        h, l, pc = float(bars[i]["high"]), float(bars[i]["low"]), float(bars[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return round(sum(trs) / n, 4) if trs else None


# ---------------------------------------------------------------- data access

def _m5_bars(sym: str, today_str: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(today's RTH 5m bars, all prior-session RTH 5m bars in the lookback), oldest first."""
    from src.clients.schwab_client import get_intraday_candles
    from src.tracking.candle_service import _normalize_intraday

    raw = _normalize_intraday(get_intraday_candles(sym, frequency=5, lookback_bars=1000, lookback_days=10))
    today_bars = [b for b in raw if b["date"] == today_str and b["session"] == "RTH"]
    prior_bars = [b for b in raw if b["date"] and b["date"] < today_str and b["session"] == "RTH"]
    return today_bars, prior_bars


def _completed_5m_bars(bars: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """Drop the still-forming 5m bar. Schwab/yfinance `datetime` is the bar start in epoch ms."""
    cutoff_ms = now.timestamp() * 1000.0
    out = []
    for b in bars or []:
        ms = b.get("datetime")
        if not ms:
            out.append(b)  # hand-built/test bars carry no provider timestamp
            continue
        try:
            end_ms = float(ms) + 300000.0
        except (TypeError, ValueError):
            out.append(b)
            continue
        if end_ms <= cutoff_ms:
            out.append(b)
    return out


def _bar_minute_of_day(b: Dict[str, Any]) -> Optional[int]:
    ts = str(b.get("ts") or "")
    if len(ts) >= 16:
        try:
            return int(ts[-5:-3]) * 60 + int(ts[-2:])
        except ValueError:
            pass
    ms = b.get("datetime")
    if ms:
        try:
            dt = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).astimezone(ET)
            return dt.hour * 60 + dt.minute
        except (TypeError, ValueError, OSError):
            pass
    return None


def _median(vals: List[float]) -> Optional[float]:
    xs = []
    for v in vals or []:
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if x > 0:
            xs.append(x)
    xs.sort()
    n = len(xs)
    if not n:
        return None
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0


def _volume_context(today_bars: List[Dict[str, Any]], prior_bars: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    """Time-of-day volume baseline: cumulative participation plus the latest 5m impulse.

    `rvol` is today's completed-bar cumulative volume divided by the *median* cumulative
    volume through the same minute across prior sessions. `bar_rvol` is the latest completed
    5m bar divided by the median volume of that exact minute-of-day. `breakout_rvol` is the
    best of the last two completed bars, so one opening print cannot validate a later break.
    """
    done_today = _completed_5m_bars(today_bars, now)
    if not done_today:
        return {}
    last = done_today[-1]
    last_min = _bar_minute_of_day(last)
    if last_min is None:
        return {}

    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for b in prior_bars or []:
        d = b.get("date")
        if d:
            by_date.setdefault(d, []).append(b)

    cum_baselines, bar_baselines = [], []
    profiles: Dict[str, Dict[int, float]] = {}
    range_profiles: Dict[str, Dict[int, float]] = {}
    for d, bars in by_date.items():
        prof: Dict[int, float] = {}
        rprof: Dict[int, float] = {}
        for b in bars:
            m = _bar_minute_of_day(b)
            try:
                v = float(b.get("volume") or 0.0)
                rng = float(b.get("high") or 0.0) - float(b.get("low") or 0.0)
            except (TypeError, ValueError):
                v = rng = 0.0
            if m is not None and v > 0:
                prof[m] = v
            if m is not None and rng > 0:
                rprof[m] = rng
        if not prof:
            continue
        profiles[d] = prof
        range_profiles[d] = rprof
        cum = sum(v for m, v in prof.items() if m <= last_min)
        if cum > 0:
            cum_baselines.append(cum)
        if prof.get(last_min):
            bar_baselines.append(prof[last_min])

    out: Dict[str, Any] = {
        "volume_bars": len(done_today),
        "rvol_baseline_sessions": len(cum_baselines),
    }
    try:
        today_cum = sum(float(b.get("volume") or 0.0) for b in done_today)
        last_vol = float(last.get("volume") or 0.0)
    except (TypeError, ValueError):
        return out

    med_cum = _median(cum_baselines)
    if med_cum:
        out["rvol"] = round(today_cum / med_cum, 2)
        out["rvol_baseline_volume"] = int(round(med_cum))
    med_bar = _median(bar_baselines)
    if med_bar:
        out["bar_rvol"] = round(last_vol / med_bar, 2)
        out["bar_rvol_baseline"] = int(round(med_bar))

    impulse_ratios, long_impulses, short_impulses = [], [], []
    for tb in done_today[-2:]:
        m = _bar_minute_of_day(tb)
        if m is None:
            continue
        vals = [prof[m] for prof in profiles.values() if prof.get(m)]
        med = _median(vals)
        try:
            v = float(tb.get("volume") or 0.0)
            o, h, l, c = (float(tb.get(k) or 0.0) for k in ("open", "high", "low", "close"))
        except (TypeError, ValueError):
            continue
        if not (med and v > 0):
            continue
        vratio = v / med
        impulse_ratios.append(vratio)

        rvals = [prof[m] for prof in range_profiles.values() if prof.get(m)]
        rmed = _median(rvals)
        rng = h - l
        rratio = rng / rmed if rmed else None
        close_pos = (c - l) / rng if rng > 0 else 0.5
        directional_range = rratio is not None and rratio >= 1.2
        if vratio >= MIN_BREAKOUT_RVOL and directional_range:
            if c > o and close_pos >= 0.65:
                long_impulses.append(vratio)
            elif c < o and close_pos <= 0.35:
                short_impulses.append(vratio)
    if impulse_ratios:
        out["breakout_rvol"] = round(max(impulse_ratios), 2)
    out["long_impulse_rvol"] = round(max(long_impulses), 2) if long_impulses else None
    out["short_impulse_rvol"] = round(max(short_impulses), 2) if short_impulses else None
    return out


def _annotate_or_event_volume(ev: Dict[str, Any], today_bars: List[Dict[str, Any]],
                              prior_bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Attach same-time-of-day volume ratios to the exact OR break/reclaim/continuation bars."""
    if not ev or "side" not in ev:
        return ev or {"state": "NO_BREAK"}
    minute_vols: Dict[int, List[float]] = {}
    for b in prior_bars or []:
        m = _bar_minute_of_day(b)
        try:
            v = float(b.get("volume") or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if m is not None and v > 0:
            minute_vols.setdefault(m, []).append(v)
    medians = {m: _median(vals) for m, vals in minute_vols.items()}
    by_ts = {b.get("ts"): b for b in today_bars or [] if b.get("ts")}

    out = dict(ev)
    for ts_key, out_key in (("break_ts", "break_vol_rvol"),
                            ("reclaim_ts", "reclaim_vol_rvol"),
                            ("continuation_ts", "continuation_vol_rvol")):
        b = by_ts.get(ev.get(ts_key))
        if not b:
            continue
        m = _bar_minute_of_day(b)
        med = medians.get(m)
        try:
            v = float(b.get("volume") or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if med and v > 0:
            out[out_key] = round(v / med, 2)
    return out


def _yf_daily_bars(sym: str) -> List[Dict[str, Any]]:
    """Last-resort daily bars (same source the research studies use) when Schwab/CSV are down."""
    try:
        import yfinance as yf

        df = yf.download(_YF_INDEX_MAP.get(sym.upper(), sym), period="2y", interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return []
        if getattr(df.columns, "nlevels", 1) > 1:
            df = df.copy()
            df.columns = [c[0] for c in df.columns]
        out: List[Dict[str, Any]] = []
        for idx, row in df.iterrows():
            out.append({"date": str(idx)[:10], "open": float(row["Open"]), "high": float(row["High"]),
                        "low": float(row["Low"]), "close": float(row["Close"]),
                        "volume": int(row["Volume"] or 0)})
        return out
    except Exception as e:
        logger.debug(f"[{sym}] yfinance daily fallback failed: {e}")
        return []


def _valid_daily(bars: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Drop unfinalized/placeholder candles, non-NYSE trading dates, and duplicates (keep last per date)."""
    from src.utils.market_calendar import is_trading_day

    by_date: Dict[str, Dict[str, Any]] = {}
    undated: List[Dict[str, Any]] = []
    for b in bars or []:
        try:
            c, h, lo = float(b.get("close")), float(b.get("high")), float(b.get("low"))
        except (TypeError, ValueError):
            continue
        if not (c > 0 and h > 0 and lo > 0 and c == c and h == h and lo == lo):
            continue
        ds = str(b.get("date") or "")[:10]
        if not ds:
            undated.append(b)
            continue
        try:
            if not is_trading_day(date.fromisoformat(ds)):
                continue
        except ValueError:
            pass
        by_date[ds] = b
    return [by_date[d] for d in sorted(by_date)] + undated


def _daily_bars(sym: str) -> List[Dict[str, Any]]:
    """Daily bars from the first source that returns usable candles -- a non-empty but
    all-zero/NaN response must not poison the chain (it did, blanking SMA200/ATR)."""
    from src.tracking.candle_service import _daily_bars_fallback, _schwab_daily_candles

    hit = _DAILY_CACHE.get(sym)
    if hit and (time.time() - hit[0]) < DAILY_TTL_SEC:
        return hit[1]
    sources = (
        lambda: _schwab_daily_candles(sym, 260),
        lambda: _daily_bars_fallback(sym, 260),
        lambda: _yf_daily_bars(sym),
    )
    bars: List[Dict[str, Any]] = []
    for fetch in sources:
        try:
            got = _valid_daily(fetch())
        except Exception as e:
            logger.debug(f"[{sym}] daily source failed: {e}")
            continue
        if len(got) > len(bars):
            bars = got
        if len(got) >= 60:
            break
    _DAILY_CACHE[sym] = (time.time(), bars)
    return bars


def prefetch_ivr_batch(syms: Tuple[str, ...] = INDEX_ETFS) -> None:
    """Populate Tastytrade IV Rank for all index ETFs in a single HTTP request."""
    now_ts = time.time()
    with _IVR_LOCK:
        stale = [
            s for s in syms
            if s not in _IVR_CACHE
            or (now_ts - _IVR_CACHE[s][0]) >= (IVR_TTL_SEC if _IVR_CACHE[s][1] is not None else 45.0)
        ]
        if not stale:
            return
        metrics: Dict[str, Any] = {}
        try:
            from src.clients.quote_router import get_quote_router

            metrics = get_quote_router().enrich_with_tastytrade_metrics(list(syms)) or {}
        except Exception as e:
            logger.debug(f"batch tastytrade IVR fetch failed: {e}")
        stamp = time.time()
        for s in syms:
            m = metrics.get(s) or {}
            val = m.get("iv_rank")
            if val is not None:
                _IVR_CACHE[s] = (stamp, float(val))
                _VOL_CACHE[s] = (stamp, {
                    "iv_rank": float(val),
                    "iv_percentile": float(m["iv_percentile"]) if m.get("iv_percentile") is not None else None,
                    "hv30": float(m["hv30"]) if m.get("hv30") is not None else None,
                })
            elif s in _IVR_CACHE and _IVR_CACHE[s][1] is not None:
                # Retain last known IVR on transient provider failure; back off 45s before retrying.
                _IVR_CACHE[s] = (stamp - IVR_TTL_SEC + 45.0, _IVR_CACHE[s][1])
            else:
                _IVR_CACHE[s] = (stamp, None)
                if m.get("hv30") is not None or m.get("iv_percentile") is not None:
                    _VOL_CACHE[s] = (stamp, {
                        "iv_rank": None,
                        "iv_percentile": float(m["iv_percentile"]) if m.get("iv_percentile") is not None else None,
                        "hv30": float(m["hv30"]) if m.get("hv30") is not None else None,
                    })


def _ivr(sym: str) -> Optional[float]:
    now_ts = time.time()
    hit = _IVR_CACHE.get(sym)
    if hit and (now_ts - hit[0]) < (IVR_TTL_SEC if hit[1] is not None else 45.0):
        return hit[1]
    prefetch_ivr_batch((sym,) if sym not in INDEX_ETFS else INDEX_ETFS)
    return (_IVR_CACHE.get(sym) or (0.0, None))[1]


def _swing_expiries(sym: str) -> List[str]:
    hit = _EXPIRY_CACHE.get(sym)
    if hit and (time.time() - hit[0]) < EXPIRY_TTL_SEC:
        return hit[1]
    exps: List[str] = []
    try:
        from src.clients.options_client import get_option_expiries

        exps = get_option_expiries(sym, 14, 45) or []
    except Exception as e:
        logger.debug(f"[{sym}] swing expiry fetch failed: {e}")
    _EXPIRY_CACHE[sym] = (time.time(), exps)
    return exps


def _chain_iv_skew(legs: Optional[Dict[str, Any]], spot: float) -> Tuple[Optional[float], Optional[float]]:
    """Return (atm_iv_pct, skew_25d_pts) from a single expiry's leg dict; (None, None) when absent."""
    if not legs or not legs.get("legs") or spot <= 0:
        return None, None
    lmap = legs["legs"]
    strikes = sorted({k for (_, k) in lmap})
    if not strikes:
        return None, None
    atm = min(strikes, key=lambda k: abs(k - spot))
    atm_ivs = [
        float(q["iv"]) for q in (lmap.get(("C", atm)), lmap.get(("P", atm)))
        if q and q.get("iv") is not None and 0 < float(q["iv"]) < 500
    ]
    atm_iv = round(sum(atm_ivs) / len(atm_ivs), 1) if atm_ivs else None
    p25 = [
        (abs(float(q["delta"]) + 0.25), float(q["iv"]))
        for (cp, _), q in lmap.items()
        if cp == "P" and q.get("delta") is not None and q.get("iv") is not None
        and -0.35 <= float(q["delta"]) <= -0.15 and 0 < float(q["iv"]) < 500
    ]
    c25 = [
        (abs(float(q["delta"]) - 0.25), float(q["iv"]))
        for (cp, _), q in lmap.items()
        if cp == "C" and q.get("delta") is not None and q.get("iv") is not None
        and 0.15 <= float(q["delta"]) <= 0.35 and 0 < float(q["iv"]) < 500
    ]
    skew_25d = round(min(p25)[1] - min(c25)[1], 1) if (p25 and c25) else None
    return atm_iv, skew_25d


def _net_greeks(weighted_legs: List[Tuple[int, Optional[Dict[str, Any]]]]) -> Optional[Dict[str, float]]:
    """Per-contract net Greeks from (qty_sign, leg_quote) pairs; only emits fields present on ALL legs."""
    if not weighted_legs or any(not q for _, q in weighted_legs):
        return None
    out: Dict[str, float] = {}
    for field, out_key, scale, ndigits in (
        ("delta", "delta", 1.0, 3),
        ("gamma", "gamma", 1.0, 4),
        ("theta", "theta_usd", 100.0, 2),
        ("vega", "vega_usd", 100.0, 2),
    ):
        if all(q.get(field) is not None for _, q in weighted_legs):
            out[out_key] = round(sum(qty * float(q[field]) for qty, q in weighted_legs) * scale, ndigits)
    return out if "delta" in out else None


def _vol_context(sym: str, st: Dict[str, Any], ivr: Optional[float], vix: Optional[float],
                 swing_exp: Optional[str] = None, spot: float = 0.0) -> Dict[str, Any]:
    """Descriptive volatility telemetry (never a trade gate): compares 30-day IV vs HV30 (apples-to-apples),
    surfaces front-expiry ATM IV/skew/EM%, VIX band, and intraday price-range expansion."""
    hit = _VOL_CACHE.get(sym)
    vm = hit[1] if (hit and (time.time() - hit[0]) < IVR_TTL_SEC) else {}
    em = st.get("em") or {}
    hv30 = vm.get("hv30")
    iv_pct = vm.get("iv_percentile")
    em_pct = (round(float(em["dollar"]) / float(em["anchor"]) * 100.0, 2)
              if em.get("priced") and em.get("dollar") and em.get("anchor") else None)
    atm_iv_30d = skew_30d = None
    if swing_exp and spot > 0 and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from src.clients.options_client import get_option_legs

            atm_iv_30d, skew_30d = _chain_iv_skew(get_option_legs(sym, swing_exp), spot)
        except Exception:
            atm_iv_30d = skew_30d = None
    iv_hv = round(atm_iv_30d - hv30, 1) if (atm_iv_30d is not None and hv30 is not None) else None
    vrp_label = None
    if iv_hv is not None:
        vrp_label = "RICH_IV" if iv_hv >= 5.0 else ("CHEAP_IV" if iv_hv <= -3.0 else "FAIR")
    vix_band = None
    if vix is not None:
        try:
            from src.ui.services.deploy_planner import vix_pace

            vb = vix_pace(float(vix))
            vix_band = vb.get("range") if vb else None
        except Exception:
            vix_band = None
    return {
        "iv_rank": ivr if ivr is not None else vm.get("iv_rank"),
        "iv_percentile": iv_pct,
        "hv30": hv30,
        "front_dte": em.get("dte"),
        "atm_iv_0dte": em.get("atm_iv"),
        "skew_25d_0dte": em.get("skew_25d"),
        "atm_iv_30d": atm_iv_30d,
        "skew_25d_30d": skew_30d,
        "iv_hv_spread": iv_hv,
        "vrp_label": vrp_label,
        "em_pct": em_pct,
        "vix": round(float(vix), 2) if vix is not None else None,
        "vix_band": vix_band,
        "range_expanding": bool(st.get("range_expanding")),
        "descriptive_only": True,
    }


def _session_em(sym: str, spot: float, anchor: Optional[float] = None,
                now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Live 0DTE/1DTE ATM straddle expected move; session [low, high] anchored to day_open."""
    if spot <= 0:
        return None
    base_px = anchor if (anchor and anchor > 0) else spot
    try:
        from src.clients.options_client import get_option_expiries, get_option_legs

        exps = get_option_expiries(sym, 0, 1)
        if not exps:
            return None
        now_et = _as_et(now)
        after_settle = (now_et.hour, now_et.minute) >= (16, 15)
        fallback_unpriced: Optional[Dict[str, Any]] = None
        for exp in exps:
            legs = get_option_legs(sym, exp)
            if not legs or not legs.get("legs"):
                fallback_unpriced = fallback_unpriced or {"expiration": exp, "dte": None, "priced": False}
                continue
            if after_settle and legs.get("dte") == 0:
                continue
            strikes = sorted({k for (cp, k) in legs["legs"]})
            if not strikes:
                fallback_unpriced = fallback_unpriced or {"expiration": exp, "dte": legs.get("dte"), "priced": False}
                continue
            atm = min(strikes, key=lambda k: abs(k - spot))
            cm = (legs["legs"].get(("C", atm)) or {}).get("mid") or 0.0
            pm = (legs["legs"].get(("P", atm)) or {}).get("mid") or 0.0
            if cm <= 0 or pm <= 0:
                fallback_unpriced = {"expiration": exp, "dte": legs.get("dte"), "strike": atm, "priced": False}
                continue
            em = round(cm + pm, 2)
            atm_iv, skew_25d = _chain_iv_skew(legs, spot)
            return {
                "expiration": exp, "dte": legs.get("dte"), "strike": atm, "priced": True,
                "dollar": em, "anchor": round(base_px, 2),
                "low": round(base_px - em, 2), "high": round(base_px + em, 2),
                "call_mid": cm, "put_mid": pm,
                "em_pct": round(em / base_px * 100.0, 2) if base_px > 0 else None,
                "atm_iv": atm_iv, "skew_25d": skew_25d,
            }
        return fallback_unpriced
    except Exception as e:
        logger.debug(f"[{sym}] session EM pricing failed: {e}")
        return None


def _atm_leg(sym: str, spot: float, expiry: str, cp: str) -> Optional[Dict[str, Any]]:
    """ATM or 1-strike ITM single leg (Rule 3.2: delta ~0.50-0.60, never OTM lotto) with positive mid."""
    try:
        from src.clients.options_client import get_option_legs

        legs = get_option_legs(sym, expiry)
        if not legs:
            return None
        cands = [(k, q) for (c, k), q in legs["legs"].items() if c == cp and (q.get("mid") or 0) > 0]
        if not cands:
            return None
        itm = [kq for kq in cands if (kq[0] <= spot if cp == "C" else kq[0] >= spot)]
        k, q = min(itm or cands, key=lambda kq: abs(kq[0] - spot))
        return {
            "structure": "LONG_CALL" if cp == "C" else "LONG_PUT",
            "expiration": expiry, "dte": legs.get("dte"),
            "strike": k, "mid": round(float(q["mid"]), 2),
            "cost_usd": round(float(q["mid"]) * 100, 2),
            "delta": q.get("delta"), "priced": True,
        }
    except Exception as e:
        logger.debug(f"[{sym}] ATM leg quote failed: {e}")
        return None


def _intraday_option(
    sym: str, side: str, entry: float, t1: float, stop: float, expiry: Optional[str], iv_rank: Optional[float]
) -> Optional[Dict[str, Any]]:
    """IVR-aware intraday structure per skills/options_spread_architect.md (spread when IVR >= 50)."""
    if not expiry:
        return None
    if iv_rank is not None and iv_rank >= 50:
        sp = _pick_spread(sym, expiry, "BULL_CALL_SPREAD" if side == "LONG" else "BEAR_PUT_SPREAD", entry, t1, stop)
        if sp.get("priced"):
            return sp
    return _atm_leg(sym, entry, expiry, "C" if side == "LONG" else "P")


def load_rule_labels() -> Dict[str, Any]:
    """Measured-rule verdicts from scripts/research/index_rule_study.py output; {} -> all UNMEASURED."""
    ts, cached = _LABELS_CACHE
    if cached is not None and (time.time() - ts) < LABELS_TTL_SEC:
        return cached
    data: Dict[str, Any] = {}
    try:
        if RULE_LABELS_PATH.exists():
            data = json.loads(RULE_LABELS_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug(f"index_rule_labels read failed: {e}")
    _LABELS_CACHE[0], _LABELS_CACHE[1] = time.time(), data
    return data


def rule_is_measured(rule: str) -> bool:
    return bool((load_rule_labels().get("rules") or {}).get(rule, {}).get("measured"))


def rule_is_blocked(rule: str) -> bool:
    """True when the empirical replay proved this rule NEGATIVE out-of-sample.

    A rule with a MEASURED_NEGATIVE verdict (e.g. `INDEX_0DTE_CONDOR` at -0.257R over 611 Alpaca
    5m sessions, or `INDEX_RSI2_PULLBACK_LONG` at a -1.02R median over 3,319 fills) must never
    emit TRIGGERED. Fail-closed: only an explicit measured=False + enough sample blocks it.
    """
    blk = (load_rule_labels().get("rules") or {}).get(rule) or {}
    if blk.get("measured") is True:
        return False
    ov = blk.get("overall") or {}
    n = int(ov.get("n") or 0)
    mean_r = ov.get("mean_r")
    return bool(n >= 200 and mean_r is not None and float(mean_r) <= 0)


def attach_measurement(plan: Dict[str, Any], sym: Optional[str] = None) -> Dict[str, Any]:
    """Attach the unified empirical measurement badge ({status, badge, n, win_rate, mean_r}) to a plan.

    Reads `index_rule_labels.json` / `vehicle_rule_labels.json` / `forward_lane_scorecard.json` via
    `forward_log.get_lane_measurement()` so the UI shows real `MEASURED · 65%W · +0.86R · n=822`
    numbers instead of a hardcoded UNMEASURED pill. Cash-index plans (not in the Big-4 ETF study
    universe) keep the safety guard while explicitly tagging the badge as an ETF proxy.
    """
    if not isinstance(plan, dict):
        return plan
    rule = str(plan.get("rule") or plan.get("setup_type") or "").upper()
    if not rule:
        return plan
    try:
        from src.tracking.forward_log import get_lane_measurement

        meas = dict(get_lane_measurement(rule) or {})
        if sym and str(sym).upper() in CASH_INDEX_PLANS:
            meas["badge"] = f"{meas.get('badge') or meas.get('status') or ''} · ETF proxy".strip(" ·")
            src_lbl = str(meas.get("source") or "").strip()
            meas["source"] = f"{src_lbl} (Big-4 ETF proxy)" if src_lbl else "Big-4 ETF proxy"
            meas["proxy_for"] = str(sym).upper()
        plan["measurement"] = meas
        # Only let the label claim MEASURED when the registry proved it.
        if plan["measurement"].get("status") == "MEASURED":
            plan["measured"] = True
            plan["verdict"] = "MEASURED"
            plan["conviction"] = max(int(plan.get("conviction") or 4), 8)
        elif plan["measurement"].get("status") == "MEASURED_NEGATIVE" or rule_is_blocked(rule):
            # Proven negative-EV OOS rules never emit TRIGGERED or auto-push; keep reference levels visible as ARMED.
            plan["measured"] = False
            plan["verdict"] = "MEASURED_NEGATIVE"
            plan["conviction"] = min(int(plan.get("conviction") or 4), 2)
            if plan.get("state") == "TRIGGERED":
                plan["state"] = "ARMED"
                plan["blocked_by_measurement"] = True
                if plan.get("entry") is not None:
                    plan.setdefault("armed_entry", plan["entry"])
                if plan.get("side"):
                    plan.setdefault("armed_side", plan["side"])
    except Exception as e:
        logger.debug(f"[{rule}] measurement attach skipped: {e}")
    return plan


# ---------------------------------------------------------------- structure

def _or_event_state(bars: List[Dict[str, Any]], or_high: Optional[float], or_low: Optional[float],
                    now: Optional[datetime] = None) -> Dict[str, Any]:
    """Track the first post-OR close outside the range and whether it failed/reclaimed.

    Pine-level events are close-based: a wick through the level is noise, a close outside
    starts the break, and a close back inside converts it into a failed break. Once a
    failed break makes a new extreme, continuation owns the state for the rest of the scan.
    """
    out: Dict[str, Any] = {"state": "NO_BREAK"}
    if now is not None:
        bars = _completed_5m_bars(bars, now)
    if not or_high or not or_low or len(bars) <= 3:
        return out
    orh, orl = float(or_high), float(or_low)
    for b in bars[3:]:
        try:
            c, h, l = float(b["close"]), float(b["high"]), float(b["low"])
        except Exception:
            continue
        ts = b.get("ts")
        if "side" not in out:
            if c < orl:
                out.update({"state": "BREAKDOWN_OPEN", "side": "SHORT", "level": orl,
                            "break_close": round(c, 4), "break_ts": ts, "extreme": round(l, 4)})
            elif c > orh:
                out.update({"state": "BREAKOUT_OPEN", "side": "LONG", "level": orh,
                            "break_close": round(c, 4), "break_ts": ts, "extreme": round(h, 4)})
            continue
        if out["side"] == "SHORT":
            if out["state"] == "BREAKDOWN_OPEN":
                out["extreme"] = round(min(float(out["extreme"]), l), 4)
                if c >= float(out["level"]):
                    out.update({"state": "FAILED_BREAKDOWN", "reclaim_close": round(c, 4), "reclaim_ts": ts})
            elif out["state"] == "FAILED_BREAKDOWN" and c < float(out["extreme"]):
                out.update({"state": "BREAKDOWN_CONTINUATION", "continuation_close": round(c, 4), "continuation_ts": ts})
        else:
            if out["state"] == "BREAKOUT_OPEN":
                out["extreme"] = round(max(float(out["extreme"]), h), 4)
                if c <= float(out["level"]):
                    out.update({"state": "FAILED_BREAKOUT", "reclaim_close": round(c, 4), "reclaim_ts": ts})
            elif out["state"] == "FAILED_BREAKOUT" and c > float(out["extreme"]):
                out.update({"state": "BREAKOUT_CONTINUATION", "continuation_close": round(c, 4), "continuation_ts": ts})
    return out


def _structure(sym: str, now: datetime, spot: float, force: bool = False) -> Dict[str, Any]:
    """5m session structure (30s cache): VWAP, 15m OR, HOD/LOD, RVOL, 15m trend, session EM."""
    hit = _STRUCT_CACHE.get(sym)
    if hit and not force and (time.time() - hit[0]) < STRUCT_TTL_SEC:
        st_hit = hit[1]
        # Same-day RTH structure stays as reference after 16:00 ET, but the session itself is closed.
        if st_hit.get("session") == "RTH" and not _is_rth(now):
            st_hit = {**st_hit, "session": "CLOSED"}
        return st_hit

    today_str = now.strftime("%Y-%m-%d")
    st: Dict[str, Any] = {"symbol": sym, "asof": now.isoformat(), "session": "CLOSED"}
    try:
        today_bars, prev_bars = _m5_bars(sym, today_str)
    except Exception as e:
        logger.debug(f"[{sym}] 5m bar fetch failed: {e}")
        today_bars, prev_bars = [], []

    if today_bars:
        pv = vv = 0.0
        for b in today_bars:
            tp = (b["high"] + b["low"] + b["close"]) / 3.0
            pv += tp * b["volume"]
            vv += b["volume"]
        st["vwap"] = round(pv / vv, 4) if vv > 0 else None
        st["day_open"] = round(today_bars[0]["open"], 4)
        st["hod"] = round(max(b["high"] for b in today_bars), 4)
        st["lod"] = round(min(b["low"] for b in today_bars), 4)
        st["last_close"] = round(today_bars[-1]["close"], 4)
        day_range = st["hod"] - st["lod"]
        st["range_pos_pct"] = round(max(0.0, min(100.0, (spot - st["lod"]) / day_range * 100.0)), 1) if day_range > 0 else None
        volume_bars = _completed_5m_bars(today_bars, now)
        st["session_volume"] = int(sum(b["volume"] for b in volume_bars))
        or_bars = today_bars[:3]  # 09:30, 09:35, 09:40 -> OR defined at 09:45 ET
        st["or_defined"] = len(or_bars) >= 3
        st["or_high"] = round(max(b["high"] for b in or_bars), 4) if or_bars else None
        st["or_low"] = round(min(b["low"] for b in or_bars), 4) if or_bars else None
        ev = _or_event_state(today_bars, st.get("or_high"), st.get("or_low"), now=now)
        st["or_event"] = _annotate_or_event_volume(ev, today_bars, prev_bars)
        st.update(_volume_context(today_bars, prev_bars, now))

        closes = [b["close"] for b in today_bars]
        if len(closes) >= 4 and st.get("vwap"):
            drift = closes[-1] - closes[-4]
            if drift > 0 and closes[-1] > st["vwap"]:
                st["trend_15m"] = "UP"
            elif drift < 0 and closes[-1] < st["vwap"]:
                st["trend_15m"] = "DOWN"
            else:
                st["trend_15m"] = "FLAT"
        if len(volume_bars) >= 6:
            recent = sum(b["volume"] for b in volume_bars[-6:-1]) / 5.0
            st["vol_expanding"] = bool(recent > 0 and volume_bars[-1]["volume"] > 1.2 * recent)
            recent_rng = sum((b["high"] - b["low"]) for b in volume_bars[-6:-1]) / 5.0
            last_rng = volume_bars[-1]["high"] - volume_bars[-1]["low"]
            st["range_expanding"] = bool(recent_rng > 0 and last_rng > 1.2 * recent_rng)
        seq_5m = (prev_bars[-12:] if prev_bars else []) + today_bars
        if len(seq_5m) >= 2:
            trs_5m = [
                max(seq_5m[i]["high"] - seq_5m[i]["low"],
                    abs(seq_5m[i]["high"] - seq_5m[i - 1]["close"]),
                    abs(seq_5m[i]["low"] - seq_5m[i - 1]["close"]))
                for i in range(1, len(seq_5m))
            ]
            w_5m = trs_5m[-12:]
            st["atr_5m"] = round(sum(w_5m) / len(w_5m), 4)
        st["session"] = "RTH"
        st["session_date"] = today_str
    elif hit and hit[1].get("session_date") == today_str and hit[1].get("or_high"):
        # Preserve same-day RTH structure across transient 5m bar timeouts instead of wiping OR/VWAP
        for k in ("vwap", "day_open", "hod", "lod", "last_close", "session_volume", "or_defined",
                  "or_high", "or_low", "or_event", "rvol", "bar_rvol", "breakout_rvol",
                  "long_impulse_rvol", "short_impulse_rvol",
                  "rvol_baseline_sessions", "volume_bars", "trend_15m", "vol_expanding", "range_expanding", "atr_5m", "session", "session_date"):
            if k in hit[1]:
                st[k] = hit[1][k]

    if st.get("session") == "RTH" and not _is_rth(now):
        # Today's bars exist but RTH has ended: keep levels, label the session honestly.
        st["session"] = "CLOSED"

    try:
        st["em"] = _session_em(sym, spot, anchor=st.get("day_open"), now=now)
    except Exception:
        st["em"] = None

    _STRUCT_CACHE[sym] = (time.time(), st)
    return st


# ---------------------------------------------------------------- timing gates

def _is_monthly_opex(d: date) -> bool:
    """Third Friday of the month, computed locally (no calendar/provider dependency)."""
    first = d.replace(day=1)
    third = first + timedelta(days=((4 - first.weekday()) % 7) + 14)
    return d == third


def timing_gate(now_et: datetime, trend_15m: Optional[str] = None, vol_expanding: bool = False,
                range_pos_pct: Optional[float] = None) -> Dict[str, Any]:
    """skills/execution_timing_gates.md windows. `allowed` means entries are permitted in this
    window subject to the min_rvol/min_rr quality floors it returns."""
    from src.utils.market_calendar import is_trading_day, session_close_hm

    is_opex = _is_monthly_opex(now_et.date())
    base = {"min_rvol": MIN_RVOL, "min_rr": MIN_RR, "is_monthly_opex": is_opex}
    if now_et.weekday() >= 5:
        return {**base, "code": "CLOSED", "label": "Weekend", "allowed": False,
                "why": "Market closed (weekend)"}
    if not is_trading_day(now_et.date()):
        return {**base, "code": "CLOSED", "label": "Holiday", "allowed": False,
                "why": "Market closed (NYSE holiday)"}
    hm = now_et.hour * 60 + now_et.minute
    ch, cm = session_close_hm(now_et.date())
    close_hm = ch * 60 + cm
    if hm >= close_hm:
        return {**base, "code": "CLOSED", "label": "After close", "allowed": False,
                "why": f"Regular session closed at {ch:02d}:{cm:02d} ET"}
    if hm < 570:
        return {**base, "code": "PRE_MARKET", "label": "Pre-market", "allowed": False,
                "why": "Waiting for 09:30 ET open"}
    if hm < 585:
        return {**base, "code": "OR_FORMING", "label": "09:30-09:45 OR formation", "allowed": False,
                "why": "15m Opening Range still forming; wait for ORH/ORL (gate 4.3)"}
    if hm < 660:
        return {**base, "code": "MORNING", "label": "Morning window (09:45-11:00)", "allowed": True,
                "why": "Morning momentum window"}
    if hm < 885:
        return {**base, "code": "MIDDAY", "label": "Midday gate (11:00-14:45)", "allowed": True,
                "min_rvol": MIDDAY_MIN_RVOL, "min_rr": MIDDAY_MIN_RR,
                "why": "Midday entries require elevated quality: RVOL >= 1.5 and R:R >= 2.0 (gate 4.1)"}
    if hm < 900:
        if is_opex and range_pos_pct is not None and range_pos_pct < 35.0:
            return {**base, "code": "OPEX_FLUSH", "label": "Monthly OpEx MOC flush (14:45-15:50)",
                    "allowed": False,
                    "why": "Monthly OpEx MOC gamma flush (14:45-15:50 ET): wait for 15:53 ET or next-session 09:45 OR+VWAP reclaim"}
        accel = trend_15m in ("UP", "DOWN") and bool(vol_expanding)
        return {**base, "code": "POWER", "label": "14:45-15:00 index trend exception", "allowed": accel,
                "why": "Accelerating 15m trend with expanding volume (gate 4.2)" if accel
                else "Index trend exception needs an accelerating 15m trend and expanding volume (gate 4.2)"}
    return {**base, "code": "CUTOFF", "label": ">= 15:00 ET entry cutoff", "allowed": False,
            "why": "No new 0DTE entries after 15:00 ET; flat by 15:45 ET (gate 4.4)"}


# ---------------------------------------------------------------- gex context

def _gex_bias(spot: float, gex: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Descriptive dealer-gamma context for a plan (GEX is unmeasured in this repo).

    bias: EXPANSION_UP | EXPANSION_DOWN (short gamma, spot outside the flip on the move side)
          PINNED (long gamma inside the walls) | NEUTRAL | UNKNOWN (no chain)."""
    g = gex or {}
    regime = str(g.get("regime") or "UNKNOWN").upper()
    flip = g.get("gamma_flip")
    cw, pw = g.get("call_wall"), g.get("put_wall")
    out: Dict[str, Any] = {
        "regime": regime, "gamma_flip": flip, "call_wall": cw, "put_wall": pw,
        "bias": "UNKNOWN", "tailwind": None,
        "flip_dist_pct": round((spot - float(flip)) / float(flip) * 100, 2)
        if flip and spot > 0 else None,
    }
    if regime == "SHORT_GAMMA" and flip:
        out["bias"] = "EXPANSION_UP" if spot >= float(flip) else "EXPANSION_DOWN"
        out["tailwind"] = "LONG" if out["bias"] == "EXPANSION_UP" else "SHORT"
    elif regime == "LONG_GAMMA":
        inside = (pw is not None and cw is not None and float(pw) <= spot <= float(cw))
        out["bias"] = "PINNED" if inside else "NEUTRAL"
        out["tailwind"] = "FADE" if inside else None
    elif regime != "UNKNOWN":
        out["bias"] = "NEUTRAL"
    return out


# ---------------------------------------------------------------- intraday plan

def _cap_t1(side: str, entry: float, raw_t1: float, em: Optional[Dict[str, Any]],
            gx: Dict[str, Any]) -> Tuple[float, bool]:
    """Cap T1 inside session EM (when entry itself sits inside EM) and intraday GEX wall."""
    t1 = raw_t1
    if em and em.get("priced"):
        hi, lo = em.get("high"), em.get("low")
        if side == "LONG" and hi is not None and entry < float(hi):
            t1 = min(t1, float(hi))
        elif side == "SHORT" and lo is not None and entry > float(lo):
            t1 = max(t1, float(lo))
    wall = gx.get("call_wall") if side == "LONG" else gx.get("put_wall")
    wall_capped = False
    if wall is not None:
        w = float(wall)
        if side == "LONG" and entry < w < t1:
            t1, wall_capped = w, True
        elif side == "SHORT" and t1 < w < entry:
            t1, wall_capped = w, True
    return round(t1, 2), wall_capped


def _is_rth(now_et: datetime) -> bool:
    from src.utils.market_calendar import is_rth_et

    return is_rth_et(now_et)


def _next_session_plan(sym: str, spot: float, st: Dict[str, Any], gx: Dict[str, Any],
                       swing: Dict[str, Any], gate: Dict[str, Any], rth_open: bool,
                       sgx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Conditional level branches for the NEXT session (after-close / pre-market prep).

    Every branch is anchored to a real level -- last session's H/L/C, its VWAP, or a GEX wall --
    and a branch whose geometry cannot clear min_rr is dropped, never softened. Descriptive only:
    these are conditional levels, not signals (UNMEASURED)."""
    live = bool(st.get("session_date")) and st.get("hod") and st.get("lod")
    lc = float(st.get("last_close") or 0.0) if live else 0.0
    if live and lc > 0 and float(st["lod"]) <= lc <= float(st["hod"]):
        # Today's RTH session is the reference for tomorrow's PDC/PDH/PDL, even when the daily
        # bar is still unfinalized (Schwab returns it with a 0 close until it settles).
        pdc, pdh, pdl = lc, st.get("hod"), st.get("lod")
    else:
        # No trustworthy intraday close (bars down / inconsistent): daily bars beat a stale spot
        pdc, pdh, pdl = swing.get("pdc"), swing.get("pdh"), swing.get("pdl")
    vwap, atr = st.get("vwap"), swing.get("atr14")
    min_rr = gate.get("min_rr") or MIN_RR
    out: Dict[str, Any] = {
        "state": "NEXT_SESSION", "setup_type": "NEXT_SESSION", "branches": [], "rejected": [],
        "pdc": pdc, "pdh": pdh, "pdl": pdl, "next_vwap": vwap,
        "why": "Next-session prep: conditional level branches (UNMEASURED, no push)",
    }
    if not (pdc and pdh and pdl):
        out["why"] = "Daily bars unavailable for next-session levels"
        return out
    if not atr or float(atr) <= 0:
        # A stop placed without a real ATR is noise-width and produces fake R:R -- refuse it.
        out["why"] = "Daily ATR unavailable; no reliable stop distance for next-session branches"
        return out
    buf = max(0.20 * (float(pdh) - float(pdl)), float(atr) * 0.10, float(pdc) * 0.0035)
    max_target = max(float(atr) * 4.0, float(pdc) * 0.06)
    pw, cw = gx.get("put_wall"), gx.get("call_wall")
    spw, scw = (sgx or {}).get("put_wall"), (sgx or {}).get("call_wall")
    bias = gx.get("bias")

    def _target(side: str, entry: float, wall: Optional[float],
                swing_wall: Optional[float] = None) -> Tuple[Optional[float], str]:
        """Any GEX wall (0-1DTE or 45DTE swing) strictly in the trade's path blocks further
        projection: cap at the nearest wall in front of entry instead of projecting through it."""
        dir_sign = 1 if side == "LONG" else -1
        in_path = [float(w) for w in (wall, swing_wall)
                   if w is not None and (float(w) - entry) * dir_sign > 0]
        if in_path:
            return min(in_path, key=lambda w: abs(w - entry)), "wall"
        proj = entry + 1.5 * float(atr) if side == "LONG" else entry - 1.5 * float(atr)
        return proj, "1.5ATR"

    def _add(label: str, side: str, entry: float, stop: float, wall: Optional[float],
             swing_wall: Optional[float], wall_name: str, note: str) -> None:
        if entry is None or stop is None:
            return
        t1, kind = _target(side, entry, wall, swing_wall)
        if t1 is None:
            return
        risk = abs(entry - stop)
        reward = (t1 - entry) if side == "LONG" else (entry - t1)
        rr = round(reward / risk, 2) if risk > 0 else 0.0
        row = {"label": label, "side": side, "entry": round(entry, 2), "stop": round(stop, 2),
               "target_1": round(float(t1), 2), "rr": rr, "target_basis": kind}
        if risk < float(pdc) * MIN_STOP_PCT or reward <= 0:
            out["rejected"].append({**row, "reason": "no room to target"})
            return
        if abs(float(t1) - entry) > max_target:
            out["rejected"].append({**row, "reason": "target too far to be a real level"})
            return
        if rr < min_rr:
            reason = (f"blocked by {wall_name} ${float(t1):g}; R:R {rr} < {min_rr} floor"
                      if kind == "wall" else f"R:R {rr} < {min_rr} floor")
            out["rejected"].append({**row, "reason": reason})
            return
        target_txt = f"target {wall_name} ${float(t1):g}" if kind == "wall" else "target 1.5ATR projection"
        out["branches"].append({**row, "why": f"{note}; {target_txt}"})

    # 1. Fade the retest of last session's VWAP (target: nearest put wall in path, else 1.5 ATR)
    if vwap and float(vwap) > float(pdc):
        _add("SHORT RETEST", "SHORT", float(vwap), float(pdh) + buf, pw, spw, "put wall",
             f"fade retest of VWAP ${float(vwap):.2f}; invalidation above PDH ${float(pdh):.2f}")
    # 2. Breakdown continuation through last session's low
    _add("SHORT BREAKDOWN", "SHORT", float(pdl) - buf, float(pdl) + buf, pw, spw, "put wall",
         f"break below PDL ${float(pdl):.2f}; fail-back stop above it")
    # 3. Reclaim of last session's high (counter-regime note when dealers are in -GEX downside)
    note = f"reclaim above PDH ${float(pdh):.2f}"
    if bias == "EXPANSION_DOWN":
        note += "; counter-regime (-GEX downside tailwind)"
    _add("LONG RECLAIM", "LONG", float(pdh) + buf, float(pdh) - buf, cw, scw, "call wall", note)
    if not out["branches"]:
        out["why"] = (f"No next-session branch clears {min_rr}R from PDC ${float(pdc):.2f} "
                      f"(PDH ${float(pdh):.2f} / PDL ${float(pdl):.2f}, walls {pw}/{cw})")
    return out

def _intraday_plan(sym: str, spot: float, st: Dict[str, Any], gate: Dict[str, Any],
                   gex: Optional[Dict[str, Any]] = None, iv_rank: Optional[float] = None,
                   swing: Optional[Dict[str, Any]] = None, rth_open: bool = False,
                   swing_gex: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    measured = rule_is_measured("INDEX_INTRADAY_STRUCT")
    gx = _gex_bias(spot, gex)
    em = st.get("em") or {}
    day_open0 = st.get("day_open")
    em_used_pct = (round(abs(spot - day_open0) / float(em["dollar"]) * 100, 0)
                   if em.get("priced") and day_open0 and em.get("dollar") else None)
    import os as _os
    kalshi_odds = None
    if sym.upper() in ("SPY", "SPX", "QQQ", "NDX", "NDXP") and not _os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from src.clients.kalshi_client import fetch_index_intraday_odds

            ko = fetch_index_intraday_odds(sym)
            if ko.get("available"):
                kalshi_odds = ko
        except Exception:
            kalshi_odds = None
    base: Dict[str, Any] = {
        "rule": "INDEX_INTRADAY_STRUCT", "horizon": "0-2 DTE", "measured": measured,
        "verdict": "MEASURED" if measured else "UNMEASURED",
        "conviction": 8 if measured else 4, "state": "WAIT", "side": None,
        "vwap": st.get("vwap"), "or_high": st.get("or_high"), "or_low": st.get("or_low"),
        "rvol": st.get("rvol"), "bar_rvol": st.get("bar_rvol"), "breakout_rvol": st.get("breakout_rvol"),
        "long_impulse_rvol": st.get("long_impulse_rvol"), "short_impulse_rvol": st.get("short_impulse_rvol"),
        "rvol_baseline_sessions": st.get("rvol_baseline_sessions"), "volume_bars": st.get("volume_bars"),
        "time_box": "Flat by 15:45 ET",
        "gex_bias": gx["bias"], "gex_regime": gx["regime"], "gamma_flip": gx["gamma_flip"],
        "call_wall": gx["call_wall"], "put_wall": gx["put_wall"],
        "kalshi_odds": kalshi_odds,
        "flip_dist_pct": gx["flip_dist_pct"], "em_used_pct": em_used_pct,
    }
    if not gate["allowed"]:
        if gate["code"] in ("CUTOFF", "PRE_MARKET", "CLOSED") and swing:
            sgx = _gex_bias(spot, swing_gex) if swing_gex else {}
            return {**base, **_next_session_plan(sym, spot, st, gx, swing, gate, rth_open, sgx=sgx)}
        if gate["code"] == "OR_FORMING":
            exp_open = em.get("expiration")
            if not exp_open and spot > 0 and not _os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    from src.clients.options_client import get_option_expiries

                    exps_o = get_option_expiries(sym, 0, 1)
                    exp_open = exps_o[0] if exps_o else None
                except Exception:
                    exp_open = None
            vwap_o = st.get("vwap")
            d_open = st.get("day_open")
            if vwap_o is not None:
                fav_o = "SHORT" if (spot < float(vwap_o) and (not d_open or spot < float(d_open))) else "LONG"
            elif d_open is not None and float(d_open) > 0:
                fav_o = "SHORT" if spot < float(d_open) else "LONG"
            else:
                fav_o = "LONG"
            if spot > 0:
                a5_open = st.get("atr_5m")
                em_d_open = float(em["dollar"]) if (em.get("priced") and em.get("dollar")) else 0.0
                if a5_open:
                    from src.tracking.trade_rules import compute_dynamic_stop
                    dyn_o = compute_dynamic_stop(
                        entry=spot, atr=float(a5_open), side=fav_o, horizon="INTRADAY",
                        vwap=vwap_o, session_lod=st.get("lod"), session_hod=st.get("hod"),
                        em_dollar=em_d_open, setup_type="OPENING_DRIVE",
                    )
                    o_stop, o_basis = dyn_o["stop"], dyn_o["basis"]
                else:
                    raw_stop = (min(float(vwap_o or spot), float(st.get("lod") or spot * 0.996)) if fav_o == "LONG"
                                else max(float(vwap_o or spot), float(st.get("hod") or spot * 1.004)))
                    if abs(spot - raw_stop) < spot * 0.003:
                        raw_stop = spot * (0.996 if fav_o == "LONG" else 1.004)
                    o_stop, o_basis = round(raw_stop, 2), "OPEN_LOD_VWAP (5m close)"
                o_risk = abs(spot - o_stop)
                o_raw_t1 = spot + (2.0 * o_risk if fav_o == "LONG" else -2.0 * o_risk)
                o_t1, _ = _cap_t1(fav_o, spot, o_raw_t1, em, gx)
                o_rr = round(abs(o_t1 - spot) / o_risk, 2) if o_risk > 0 else None
                o_trig = round(float((st.get("hod") if fav_o == "LONG" else st.get("lod")) or spot), 2)
                o_opt = _intraday_option(sym, fav_o, spot, o_t1, o_stop, exp_open, iv_rank) if exp_open else None
                menu = ({"call": _atm_leg(sym, spot, exp_open, "C"), "put": _atm_leg(sym, spot, exp_open, "P")}
                        if exp_open else None)
                return {
                    **base, "state": "WAIT", "setup_type": "OPENING_DRIVE",
                    "armed_side": fav_o, "armed_entry": o_trig,
                    "stop": o_stop, "stop_basis": o_basis, "stop_mode": "5M_CLOSE", "catastrophic_r": 1.75,
                    "target_1": o_t1, "rr": o_rr,
                    "option": o_opt, "zero_dte_menu": menu,
                    "why": "15m Opening Range still forming (09:30-09:45 ET); live 0DTE Opening Drive contracts priced",
                }
            return {**base, "why": "15m Opening Range still forming"}
        return {**base, "state": "BLOCKED", "gate_code": gate["code"], "why": gate["why"]}
    if not st.get("or_defined"):
        return {**base, "why": "5m session bars unavailable"}

    is_cash = sym in CASH_INDEX_PLANS
    vwap, orh, orl = st.get("vwap"), st.get("or_high"), st.get("or_low")
    if (vwap is None and not is_cash) or not orh or not orl or orl >= orh:
        return {**base, "why": "OR / VWAP structure unavailable"}

    or_mid = (orh + orl) / 2.0
    or_width = orh - orl
    rvol = st.get("rvol")
    exp = em.get("expiration")
    base.update({"trigger_long": orh, "trigger_short": orl})
    if is_cash and vwap is None:
        base["no_volume_tape"] = True

    # 1. Inside Opening Range: check +GEX Pinned Wall Fade, V-Shaped Capitulation Reclaim, else pre-arm OR break
    if orl < spot <= orh:
        pw, cw = gx.get("put_wall"), gx.get("call_wall")
        if vwap is not None and gx["bias"] == "PINNED" and rvol is not None and rvol >= gate["min_rvol"]:
            fade_side = None
            if pw is not None and float(pw) <= spot <= float(pw) * 1.002 and vwap > spot:
                fade_side, f_stop, f_t1 = "LONG", round(float(pw) - max(0.25 * or_width, spot * MIN_STOP_PCT), 2), round(min(vwap, orh), 2)
            elif cw is not None and float(cw) * 0.998 <= spot <= float(cw) and vwap < spot:
                fade_side, f_stop, f_t1 = "SHORT", round(float(cw) + max(0.25 * or_width, spot * MIN_STOP_PCT), 2), round(max(vwap, orl), 2)
            if fade_side:
                f_entry = round(spot, 2)
                f_risk = abs(f_entry - f_stop)
                f_rr = round(abs(f_t1 - f_entry) / f_risk, 2) if f_risk >= MIN_STOP_PCT * f_entry else 0.0
                if f_rr >= gate["min_rr"]:
                    w_val = float(pw) if fade_side == "LONG" else float(cw)
                    return {
                        **base, "state": "TRIGGERED", "setup_type": "GEX_WALL_FADE", "side": fade_side,
                        "entry": f_entry, "trigger": w_val, "stop": f_stop, "target_1": f_t1, "rr": f_rr,
                        "option": _intraday_option(sym, fade_side, f_entry, f_t1, f_stop, exp, iv_rank),
                        "why": f"+GEX pinned wall fade at {'put' if fade_side == 'LONG' else 'call'} wall ${w_val:g} toward VWAP ${vwap:.2f} (RVOL {rvol:.1f}x)",
                    }
        # V-shaped recovery reclaim: washed-out prior daily RSI(2) <= 10 reclaiming VWAP + upper range / prior close
        sw_rsi2 = (swing or {}).get("rsi2")
        sw_pdc = (swing or {}).get("pdc")
        v_reclaim = (
            vwap is not None
            and sw_rsi2 is not None and float(sw_rsi2) <= 10.0
            and spot > vwap
            and ((st.get("range_pos_pct") or 0) >= 55.0 or (sw_pdc and spot > float(sw_pdc) * 1.005))
            and (rvol is not None and rvol >= gate["min_rvol"])
        )
        if v_reclaim:
            v_entry = round(spot, 2)
            if st.get("atr_5m"):
                from src.tracking.trade_rules import compute_dynamic_stop
                dyn_v = compute_dynamic_stop(
                    entry=v_entry, atr=float(st["atr_5m"]), side="LONG", horizon="INTRADAY",
                    or_low=orl, or_high=orh, vwap=vwap, session_lod=st.get("lod"),
                    em_dollar=float(em["dollar"]) if (em.get("priced") and em.get("dollar")) else None,
                    wall=gx.get("put_wall"), setup_type="V_RECLAIM_LONG",
                )
                v_stop = dyn_v["stop"]
            else:
                v_stop = round(min(vwap, or_mid), 2)
            v_risk = v_entry - v_stop
            if v_risk >= MIN_STOP_PCT * v_entry:
                v_t1, _ = _cap_t1("LONG", v_entry, v_entry + 2.0 * v_risk, em, gx)
                v_rr = round((v_t1 - v_entry) / v_risk, 2)
                if v_rr >= gate["min_rr"]:
                    return {
                        **base, "state": "TRIGGERED", "setup_type": "V_RECLAIM_LONG", "side": "LONG",
                        "entry": v_entry, "trigger": round(vwap, 2), "stop": v_stop,
                        "stop_mode": "5M_CLOSE", "catastrophic_r": 1.75,
                        "target_1": v_t1, "rr": v_rr,
                        "option": _intraday_option(sym, "LONG", v_entry, v_t1, v_stop, exp, iv_rank),
                        "why": f"V-shaped recovery reclaim above VWAP ${vwap:.2f} off RSI(2)={float(sw_rsi2):.0f} washout (RVOL {rvol:.1f}x)",
                    }
        ev = st.get("or_event") or {}
        if ev.get("state") in ("FAILED_BREAKDOWN", "FAILED_BREAKOUT"):
            failed_down = ev["state"] == "FAILED_BREAKDOWN"
            level = float(ev.get("level") or (orl if failed_down else orh))
            extreme = float(ev.get("extreme") or spot)
            conf_px = float(vwap) if vwap is not None else or_mid
            conf_txt = (f"VWAP reclaim at ${conf_px:.2f}" if vwap is not None
                        else f"OR mid reclaim at ${conf_px:.2f} (cash index: no VWAP/volume tape)")
            bear_txt = (f"losing VWAP at ${conf_px:.2f}" if vwap is not None
                        else f"losing OR mid at ${conf_px:.2f} (cash index: no VWAP/volume tape)")
            if failed_down:
                why = (f"OR low ${level:.2f} broke to ${extreme:.2f} and price reclaimed the level; "
                       f"the downside break is unconfirmed. Short continuation re-arms only below ${extreme:.2f}; "
                       f"bounce confirmation is a {conf_txt}.")
            else:
                why = (f"OR high ${level:.2f} broke to ${extreme:.2f} and price fell back inside; "
                       f"the upside break is unconfirmed. Long continuation re-arms only above ${extreme:.2f}; "
                       f"bearish confirmation is {bear_txt}.")
            return {**base, "state": "WAIT", "setup_type": ev["state"], "or_event": ev,
                    "confirmation_level": round(conf_px, 2), "invalidation_level": round(extreme, 2),
                    "why": why}

        fav = gx["tailwind"] if gx["tailwind"] in ("LONG", "SHORT") else ("LONG" if spot >= or_mid else "SHORT")
        trig = round(orh if fav == "LONG" else orl, 2)
        if st.get("atr_5m"):
            from src.tracking.trade_rules import compute_dynamic_stop
            dyn_p = compute_dynamic_stop(
                entry=trig, atr=float(st["atr_5m"]), side=fav, horizon="INTRADAY",
                or_low=orl, or_high=orh, vwap=vwap,
                em_dollar=float(em["dollar"]) if (em.get("priced") and em.get("dollar")) else None,
                setup_type="OR_BREAK",
            )
            p_stop = dyn_p["stop"]
        else:
            stop_ref = min(vwap, or_mid) if (fav == "LONG" and vwap is not None) else (
                max(vwap, or_mid) if vwap is not None else or_mid
            )
            p_stop = round(stop_ref, 2)
        p_risk = (trig - p_stop) if fav == "LONG" else (p_stop - trig)
        preview: Dict[str, Any] = {"setup_type": "OR_BREAK_ARMED", "armed_side": fav, "armed_entry": trig}
        if p_risk >= MIN_STOP_PCT * trig:
            p_raw = trig + 2.0 * p_risk if fav == "LONG" else trig - 2.0 * p_risk
            p_t1, _ = _cap_t1(fav, trig, p_raw, em, gx)
            p_rr = round(((p_t1 - trig) if fav == "LONG" else (trig - p_t1)) / p_risk, 2)
            if p_rr >= gate["min_rr"]:
                preview.update({"stop": p_stop, "target_1": p_t1, "rr": p_rr,
                                "option": _intraday_option(sym, fav, trig, p_t1, p_stop, exp, iv_rank) if exp else None})
        vol_note = ("cash index (no volume/VWAP tape — levels only)"
                    if (is_cash and vwap is None) else f"RVOL >= {gate['min_rvol']}x")
        return {**base, **preview, "state": "ARMED",
                "why": f"Inside OR ${orl:.2f}-${orh:.2f}; armed {fav} break {'above' if fav == 'LONG' else 'below'} ${trig:.2f} on {vol_note}"}

    # 2. Outside Opening Range: require RVOL + VWAP alignment
    side = "LONG" if spot > orh else "SHORT"
    base["side"] = side
    ev = st.get("or_event") or {}
    if ev.get("state") in ("FAILED_BREAKDOWN", "FAILED_BREAKOUT") and ev.get("extreme") is not None:
        extreme = float(ev["extreme"])
        conf_px = float(vwap) if vwap is not None else or_mid
        return {**base, "state": "WAIT", "setup_type": ev["state"], "or_event": ev,
                "confirmation_level": round(conf_px, 2), "invalidation_level": round(extreme, 2),
                "why": (f"Price is retesting the failed OR break, but has not closed a new {'low' if side == 'SHORT' else 'high'} "
                        f"past ${extreme:.2f}; continuation is still unconfirmed.")}
    breakout_rvol = st.get("breakout_rvol")
    impulse_key = "long_impulse_rvol" if side == "LONG" else "short_impulse_rvol"
    side_impulse = st.get(impulse_key)
    has_directional_context = "long_impulse_rvol" in st or "short_impulse_rvol" in st
    if rvol is None and breakout_rvol is None and side_impulse is None:
        why_novol = (f"OR {side} cross on cash index (no volume tape — VWAP/RVOL n/a; price levels only)"
                     if is_cash else f"OR {side} cross but time-of-day RVOL baseline unavailable")
        return {**base, "state": "ARMED", "why": why_novol}
    if has_directional_context:
        impulse_ok = side_impulse is not None
    elif breakout_rvol is not None:
        # Legacy/stale structures without range/close-location context keep the coarser proxy.
        impulse_ok = float(breakout_rvol) >= MIN_BREAKOUT_RVOL
    else:
        impulse_ok = False
    volume_ok = impulse_ok or (
        not has_directional_context and breakout_rvol is None and rvol is not None and float(rvol) >= gate["min_rvol"]
    )
    if not volume_ok:
        sess = f"session RVOL {float(rvol):.1f}x" if rvol is not None else "session RVOL n/a"
        if side_impulse is not None:
            impulse = f"directional impulse RVOL {float(side_impulse):.1f}x"
        elif breakout_rvol is not None:
            impulse = f"no directional impulse (best 5m RVOL {float(breakout_rvol):.1f}x)"
        else:
            impulse = "directional impulse RVOL n/a"
        return {**base, "state": "ARMED",
                "why": f"OR {side} cross without volume confirmation: {sess}, {impulse}; need a range/close-confirmed directional impulse >= {MIN_BREAKOUT_RVOL}x"}

    vwap_ok = spot > vwap if side == "LONG" else spot < vwap
    if not vwap_ok:
        return {**base, "state": "ARMED", "why": f"OR {side} cross without VWAP confirmation (${vwap:.2f})"}

    # 3. Late-chase & Session EM Exhaustion guard -> emit resting VWAP/OR retest plan instead of chasing
    day_open = st.get("day_open") or spot
    or_edge = orh if side == "LONG" else orl
    chase_dist = (spot - or_edge) if side == "LONG" else (or_edge - spot)
    em_dollar = float(em["dollar"]) if (em.get("priced") and em.get("dollar")) else 0.0
    max_chase = max(or_width * 0.75, em_dollar * 0.35 if em_dollar > 0 else spot * 0.004)
    traveled = (spot - day_open) if side == "LONG" else (day_open - spot)
    em_exhausted = bool(em_dollar > 0 and traveled >= em_dollar)

    if em_exhausted or chase_dist > max_chase:
        retest = round(max(orh, vwap) if side == "LONG" else min(orl, vwap), 2)
        buf = max(or_width * 0.5, retest * MIN_STOP_PCT)
        r_stop = round(
            (min(vwap, or_mid) if min(vwap, or_mid) < retest else retest - buf) if side == "LONG"
            else (max(vwap, or_mid) if max(vwap, or_mid) > retest else retest + buf),
            2,
        )
        r_risk = abs(retest - r_stop)
        ext = st.get("hod") if side == "LONG" else st.get("lod")
        r_raw = (max(float(ext or spot), retest + 2.0 * r_risk) if side == "LONG"
                 else min(float(ext or spot), retest - 2.0 * r_risk))
        r_t1, _ = _cap_t1(side, retest, r_raw, None, gx)
        r_rr = round(((r_t1 - retest) if side == "LONG" else (retest - r_t1)) / r_risk, 2) if r_risk > 0 else None
        st_code = "EXHAUSTED_EM" if em_exhausted else "ARMED"
        why_prefix = (f"Already traveled ${traveled:.2f} >= session EM ${em_dollar:.2f}"
                      if em_exhausted else f"Extended ${chase_dist:.2f} past OR {side} (${or_edge:.2f})")
        if r_rr is None or r_rr < gate["min_rr"]:
            return {**base, "state": "STAND_ASIDE" if not em_exhausted else st_code,
                    "why": f"{why_prefix}; retest near ${retest:.2f} leaves R:R {r_rr or 0:.2f} < {gate['min_rr']}x"}
        return {
            **base, "state": st_code, "setup_type": "VWAP_RETEST",
            "retest_entry": retest, "stop": r_stop, "target_1": r_t1, "rr": r_rr,
            "option": _intraday_option(sym, side, retest, r_t1, r_stop, exp, iv_rank) if exp else None,
            "why": f"{why_prefix}; wait for retest near ${retest:.2f} (stop ${r_stop:.2f}, T1 ${r_t1:.2f})",
        }

    # 4. Actionable OR Breakout inside chase band & session EM
    entry = round(spot, 2)
    if st.get("atr_5m"):
        from src.tracking.trade_rules import compute_dynamic_stop
        dyn_b = compute_dynamic_stop(
            entry=entry, atr=float(st["atr_5m"]), side=side, horizon="INTRADAY",
            or_low=orl, or_high=orh, vwap=vwap, em_dollar=em_dollar or None, setup_type="OR_BREAK",
        )
        stop, stop_basis = dyn_b["stop"], dyn_b["basis"]
    else:
        stop = round(min(vwap, or_mid), 2) if side == "LONG" else round(max(vwap, or_mid), 2)
        stop_basis = "VWAP_OR_MID (5m close)"
    risk = (entry - stop) if side == "LONG" else (stop - entry)
    if risk <= 0 or risk < MIN_STOP_PCT * entry:
        return {**base, "state": "STAND_ASIDE", "side": side,
                "why": f"Stop geometry too thin ({risk:.2f} at {entry:.2f}) for a real level"}

    raw_t1 = round(entry + 2.0 * risk, 2) if side == "LONG" else round(entry - 2.0 * risk, 2)
    t1, wall_capped = _cap_t1(side, entry, raw_t1, em, gx)
    wall = gx.get("call_wall") if side == "LONG" else gx.get("put_wall")
    rr = round(((t1 - entry) if side == "LONG" else (entry - t1)) / risk, 2)
    if rr < gate["min_rr"]:
        cap = "wall" if wall_capped else "session EM"
        return {**base, "state": "EXHAUSTED_EM" if (em and em.get("priced")) else "STAND_ASIDE",
                "side": side, "entry": entry, "stop": stop, "target_1": t1, "rr": rr,
                "why": f"T1 {t1:.2f} capped by {cap}; R:R {rr} < {gate['min_rr']} required"}

    bias_note = {
        "EXPANSION_UP": "dealer tailwind LONG (-GEX above flip)",
        "EXPANSION_DOWN": "dealer tailwind SHORT (-GEX below flip)",
        "PINNED": "counter-regime: +GEX pinning inside walls favors fade, demand quick T1",
    }.get(gx["bias"], "")
    if gx["bias"] == "EXPANSION_UP" and side != "LONG":
        bias_note = "headwind: -GEX expansion is upside, short fights dealer flow"
    elif gx["bias"] == "EXPANSION_DOWN" and side != "SHORT":
        bias_note = "headwind: -GEX expansion is downside, long fights dealer flow"

    option = _intraday_option(sym, side, entry, t1, stop, exp, iv_rank)
    return {
        **base, "state": "TRIGGERED", "setup_type": "OR_BREAK", "entry": entry,
        "trigger": orh if side == "LONG" else orl,
        "stop": stop, "stop_basis": stop_basis, "stop_mode": "5M_CLOSE", "catastrophic_r": 1.75,
        "target_1": t1, "rr": rr,
        "wall_capped": wall_capped,
        "em_low": em.get("low"), "em_high": em.get("high"),
        "em_dollar": em.get("dollar"), "em_priced": bool(em.get("priced")),
        "option": option,
        "why": (f"OR {side} break on RVOL {rvol:.1f}x + VWAP "
                f"{'above' if side == 'LONG' else 'below'} confirmation"
                + (f"; T1 capped at {'call' if side == 'LONG' else 'put'} wall {float(wall):g}" if wall_capped and wall is not None else "")
                + (f"; {bias_note}" if bias_note else "")),
    }


# ---------------------------------------------------------------- swing & condor pricing

def condor_math(
    put_long_k: float, put_short_k: float, call_short_k: float, call_long_k: float,
    mid_pl: float, mid_ps: float, mid_cs: float, mid_cl: float,
    min_credit_pct: float = 0.20,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """4-leg Iron Condor math from live leg mids: (numbers, None) or (None, reason)."""
    if not (put_long_k < put_short_k < call_short_k < call_long_k):
        return None, f"bad condor ordering: {put_long_k:g}/{put_short_k:g}P · {call_short_k:g}/{call_long_k:g}C"
    put_w = round(put_short_k - put_long_k, 4)
    call_w = round(call_long_k - call_short_k, 4)
    if abs(put_w - call_w) > 1e-4:
        return None, f"asymmetric condor wings ({put_w:g}P vs {call_w:g}C)"
    max_w = max(put_w, call_w)
    put_cr = mid_ps - mid_pl
    call_cr = mid_cs - mid_cl
    credit = put_cr + call_cr
    if put_cr <= 0 or call_cr <= 0:
        return None, f"wing credit non-positive (put {put_cr:.2f}, call {call_cr:.2f})"
    if not (0 < credit < max_w):
        return None, f"bad condor credit {credit:.2f} vs width {max_w:.2f}"
    if credit / max_w < min_credit_pct:
        return None, f"credit/width {credit / max_w:.0%} below {min_credit_pct:.0%}"
    max_loss = round((max_w - credit) * 100, 2)
    return {
        "put_long_strike": put_long_k,
        "put_short_strike": put_short_k,
        "call_short_strike": call_short_k,
        "call_long_strike": call_long_k,
        "legs_label": f"{put_long_k:g}/{put_short_k:g}P · {call_short_k:g}/{call_long_k:g}C",
        "wing_width": round(max_w, 2),
        "put_credit": round(put_cr, 2),
        "call_credit": round(call_cr, 2),
        "mid_credit": round(credit, 2),
        "take_profit_debit": round(credit * 0.50, 2),
        "max_profit": round(credit * 100, 2),
        "max_loss": max_loss,
        "cost_usd": max_loss,
        "lower_breakeven": round(put_short_k - credit, 2),
        "upper_breakeven": round(call_short_k + credit, 2),
        "credit_pct_width": round(credit / max_w * 100, 1),
        "r_at_t1": round(credit / (max_w - credit), 2),
    }, None


def _pick_condor(
    sym: str, exp: str, spot: float, floor_px: float, ceiling_px: float,
    min_credit_pct: float = 0.20, max_loss_cap: Optional[float] = None,
) -> Dict[str, Any]:
    """Choose symmetric 4-leg Iron Condor strikes strictly outside [floor_px, ceiling_px] and price live."""
    from src.clients.options_client import get_option_legs

    legs = get_option_legs(sym, exp)
    if not legs or not legs.get("legs"):
        return {"structure": "IRON_CONDOR", "expiration": exp, "priced": False, "why": "no chain"}
    strikes = sorted({k for (_, k) in legs["legs"]})

    def _quote_ok(cp: str, k: float) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        q = legs["legs"].get((cp, k)) or {}
        m = float(q.get("mid") or 0.0)
        if m <= 0:
            return None, None, None, None
        b, a = q.get("bid"), q.get("ask")
        bf = af = None
        if b is not None and a is not None:
            bf, af = float(b or 0.0), float(a or 0.0)
            if bf <= 0 or af <= 0 or af < bf or (af - bf) / m > 0.35:
                return None, None, None, None
        d = q.get("delta")
        return m, (float(d) if d is not None else None), bf, af

    put_cands = [k for k in strikes if k <= floor_px and _quote_ok("P", k)[0] is not None]
    call_cands = [k for k in strikes if k >= ceiling_px and _quote_ok("C", k)[0] is not None]
    if len(put_cands) < 2 or len(call_cands) < 2:
        return {"structure": "IRON_CONDOR", "expiration": exp, "dte": legs.get("dte"),
                "priced": False, "why": f"insufficient strikes outside ${floor_px:.2f}-${ceiling_px:.2f}"}

    # Step outward if short leg delta exceeds 0.30 so tight walls never sell ATM gamma
    # (wider strike cap for $5-grid cash indices like SPX so % distance matches ETFs).
    max_delta_steps = 8 if spot >= 2000 else 3
    min_ps_idx = max(1, len(put_cands) - 1 - max_delta_steps)
    ps_idx = len(put_cands) - 1
    while ps_idx > min_ps_idx:
        _, d_p, _, _ = _quote_ok("P", put_cands[ps_idx])
        if d_p is None or abs(d_p) <= 0.30:
            break
        ps_idx -= 1
    max_cs_idx = min(len(call_cands) - 2, max_delta_steps)
    cs_idx = 0
    while cs_idx < max_cs_idx:
        _, d_c, _, _ = _quote_ok("C", call_cands[cs_idx])
        if d_c is None or abs(d_c) <= 0.30:
            break
        cs_idx += 1

    ps, cs = put_cands[ps_idx], call_cands[cs_idx]
    mps, _, bps, _ = _quote_ok("P", ps)
    mcs, _, bcs, _ = _quote_ok("C", cs)
    if mps is None or mcs is None or ps >= cs:
        return {"structure": "IRON_CONDOR", "expiration": exp, "dte": legs.get("dte"),
                "priced": False, "why": "short wings unpriced or crossed"}

    if spot >= 2000:
        widths = (5.0, 10.0, 15.0, 20.0, 25.0, 50.0)
    else:
        widths = (5.0, 2.5, 3.0, 2.0, 1.0, 10.0) if spot >= 350 else (2.0, 2.5, 3.0, 1.0, 5.0)
    last_why = "no matching symmetric long wings"
    over_budget_fallback: Optional[Dict[str, Any]] = None
    for w in widths:
        pl = next((k for k in reversed(put_cands[:ps_idx]) if abs((ps - k) - w) < 1e-4), None)
        cl = next((k for k in call_cands[cs_idx + 1:] if abs((k - cs) - w) < 1e-4), None)
        if pl is None or cl is None:
            continue
        mpl, _, _, apl = _quote_ok("P", pl)
        mcl, _, _, acl = _quote_ok("C", cl)
        if mpl is None or mcl is None:
            continue
        nat_cr = None
        if bps is not None and apl is not None and bcs is not None and acl is not None:
            nat_cr = round((bps - apl) + (bcs - acl), 2)
            if nat_cr <= 0:
                last_why = f"natural 4-leg bid/ask credit non-positive (${nat_cr:.2f})"
                continue
        nums, why = condor_math(pl, ps, cs, cl, mpl, mps, mcs, mcl, min_credit_pct=min_credit_pct)
        if nums is not None:
            if nat_cr is not None:
                nums["natural_credit"] = nat_cr
            greeks = _net_greeks([
                (1, legs["legs"].get(("P", pl))), (-1, legs["legs"].get(("P", ps))),
                (-1, legs["legs"].get(("C", cs))), (1, legs["legs"].get(("C", cl))),
            ])
            cand = {"structure": "IRON_CONDOR", "expiration": exp, "dte": legs.get("dte"), **nums,
                    **({"greeks": greeks} if greeks else {}), "priced": True}
            if max_loss_cap is None or float(nums["max_loss"]) <= max_loss_cap:
                return cand
            over_budget_fallback = over_budget_fallback or cand
        else:
            last_why = why or last_why

    if over_budget_fallback is not None:
        return over_budget_fallback
    return {"structure": "IRON_CONDOR", "expiration": exp, "dte": legs.get("dte"),
            "put_short_strike": ps, "call_short_strike": cs, "priced": False, "why": last_why}


def _pick_spread(sym: str, exp: str, structure: str, spot: float, t1: float, stop: float) -> Dict[str, Any]:
    """Choose strikes for a defined-risk structure (verticals or 4-leg IRON_CONDOR) and price live."""
    if str(structure or "").upper() == "IRON_CONDOR":
        lo, hi = (min(stop, t1), max(stop, t1))
        return _pick_condor(sym, exp, spot, lo, hi)
    from src.clients.options_client import get_option_legs
    from src.logic.order_ticket import spread_math

    legs = get_option_legs(sym, exp)
    if not legs or not legs.get("legs"):
        return {"structure": structure, "expiration": exp, "priced": False, "why": "no chain"}
    strikes = sorted({k for (cp, k) in legs["legs"]})

    def _mid(cp: str, k: float) -> Optional[float]:
        q = legs["legs"].get((cp, k)) or {}
        m = q.get("mid") or 0.0
        return float(m) if m > 0 else None

    lk = sk = None
    if structure == "BULL_CALL_SPREAD":
        lk = max((k for k in strikes if k <= spot), default=None)
        sk = max((k for k in strikes if lk and lk < k <= t1), default=None)
        cp = "C"
    elif structure == "BULL_PUT_SPREAD":
        sk = max((k for k in strikes if k < stop), default=None)
        lk = max((k for k in strikes if sk and k < sk), default=None)
        cp = "P"
    elif structure == "BEAR_PUT_SPREAD":
        lk = min(strikes, key=lambda k: abs(k - spot)) if strikes else None
        sk = min((k for k in strikes if lk and t1 <= k < lk), default=None)
        cp = "P"
    elif structure == "BEAR_CALL_SPREAD":
        sk = min((k for k in strikes if k > stop), default=None)
        lk = min((k for k in strikes if sk and k > sk), default=None)
        cp = "C"
    else:
        return {"structure": structure, "expiration": exp, "priced": False, "why": f"{structure} unsupported"}
    if lk is None or sk is None:
        return {"structure": structure, "expiration": exp, "priced": False, "why": "no strikes bracketing stop/target"}
    ml, ms = _mid(cp, lk), _mid(cp, sk)
    if ml is None or ms is None:
        return {"structure": structure, "expiration": exp, "long_strike": lk, "short_strike": sk,
                "priced": False, "why": "leg missing or unpriced"}
    nums, why = spread_math(structure, lk, sk, ml, ms, t1, stop)
    if nums is None:
        return {"structure": structure, "expiration": exp, "long_strike": lk, "short_strike": sk,
                "priced": False, "why": why}
    greeks = _net_greeks([(1, legs["legs"].get((cp, lk))), (-1, legs["legs"].get((cp, sk)))])
    return {"structure": structure, "expiration": exp, "dte": legs.get("dte"),
            "long_strike": lk, "short_strike": sk, **nums,
            **({"greeks": greeks} if greeks else {}),
            "cost_usd": nums["max_loss"], "priced": True}


def _closed_daily_bars(sym: str, now: datetime, rth_open: bool) -> List[Dict[str, Any]]:
    bars = _daily_bars(sym)
    today_str = now.strftime("%Y-%m-%d")
    return [b for b in bars if b["date"] < today_str] if rth_open else bars

def _structure_state(close: float, pdl: float, pdh: float, low_20: Optional[float],
                     high_20: Optional[float], sma200: Optional[float],
                     sma20: Optional[float]) -> Dict[str, Any]:
    """Where price sits versus the levels a trader actually calls 'support' -- descriptive facts only."""
    def _dist(lvl: Optional[float]) -> Optional[float]:
        return round((close - lvl) / lvl * 100, 2) if lvl else None

    broke_pdl = close < pdl
    broke_20d_low = bool(low_20 and close < low_20)
    broke_pdh = close > pdh
    if broke_pdl and broke_20d_low:
        state = "BROKE_PDL_AND_20D_LOW"
    elif broke_pdl:
        state = "BROKE_PDL"
    elif broke_20d_low:
        state = "BROKE_20D_LOW"
    elif broke_pdh:
        state = "BROKE_PDH"
    else:
        state = "INSIDE_PRIOR_RANGE"
    vs = []
    if sma200:
        vs.append(f"{'below' if close < sma200 else 'above'} 200SMA {sma200:.2f}")
    if sma20:
        vs.append(f"{'below' if close < sma20 else 'above'} 20SMA {sma20:.2f}")
    return {
        "state": state,
        "close": round(close, 2),
        "prior_low": pdl, "prior_high": pdh,
        "low_20": low_20, "high_20": high_20,
        "pct_vs_prior_low": _dist(pdl), "pct_vs_20d_low": _dist(low_20),
        "pct_vs_200sma": _dist(sma200),
        "below_200sma": (close < sma200) if sma200 else None,
        "below_20sma": (close < sma20) if sma20 else None,
        "read": f"{state.replace('_', ' ').lower()} ({'; '.join(vs)})" if vs else state.replace("_", " ").lower(),
    }


def _swing_plan(sym: str, spot: float, now: datetime, rth_open: bool,
                st: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base: Dict[str, Any] = {"horizon": "14-45 DTE", "state": "FLAT", "side": None, "why": ""}
    closed = _closed_daily_bars(sym, now, rth_open)
    today_str = now.strftime("%Y-%m-%d")
    if (not rth_open and st and st.get("session_date") == today_str
            and st.get("hod") and st.get("lod") and st.get("last_close")
            and (not closed or closed[-1]["date"] < today_str)):
        # Today's Schwab daily bar carries a 0 close until it settles; complete it from the real
        # RTH session so the swing lane evaluates today's close instead of yesterday's stale bar.
        closed = closed + [{"date": today_str, "open": st.get("day_open") or st["last_close"],
                            "high": st["hod"], "low": st["lod"], "close": st["last_close"], "volume": 0}]
    if closed:
        last = closed[-1]
        base.update({"pdh": round(float(last["high"]), 2), "pdl": round(float(last["low"]), 2),
                     "pdc": round(float(last["close"]), 2)})
    if len(closed) < 205:
        return {**base, "state": "WAIT", "why": f"Insufficient daily bars for SMA200 context ({len(closed)})"}

    closes = [float(b["close"]) for b in closed]
    ema20s = _ema_series(closes, 20)
    sma200, sma50, sma5 = _sma(closes, 200), _sma(closes, 50), _sma(closes, 5)
    sma20 = _sma(closes, 20)
    win = closed[-20:]
    low_20 = round(min(float(b["low"]) for b in win), 2) if win else None
    high_20 = round(max(float(b["high"]) for b in win), 2) if win else None
    prior = closed[-2] if len(closed) >= 2 else closed[-1]
    pdl_prev = round(float(prior["low"]), 2)
    pdh_prev = round(float(prior["high"]), 2)
    ema20, ema20_prev = ema20s[-1], ema20s[-6]
    atr = _atr(closed, 14)
    rsi2 = _rsi(closes, 2)
    sig = closed[-1]
    c, h, lo = float(sig["close"]), float(sig["high"]), float(sig["low"])
    base.update({
        "signal_date": sig["date"], "signal_close": round(c, 2), "rsi2": rsi2,
        "sma200": round(sma200, 2) if sma200 else None,
        "sma50": round(sma50, 2) if sma50 else None,
        "sma20": round(sma20, 2) if sma20 else None,
        "ema20": round(ema20, 2), "atr14": round(atr, 2) if atr else None,
        "iv_rank": _ivr(sym),
        "low_20": low_20, "high_20": high_20,
        "prior_low": pdl_prev, "prior_high": pdh_prev,
        "structure": _structure_state(c, pdl_prev, pdh_prev, low_20, high_20, sma200, sma20),
    })
    if not atr or rsi2 is None:
        return {**base, "state": "WAIT", "why": "ATR/RSI2 unavailable on daily bars"}

    rule = side = None
    entry_override = None
    stop = t1 = 0.0
    if sma200 and c > sma200 and rsi2 < 10:
        rule, side = "INDEX_RSI2_PULLBACK_LONG", "LONG"
        stop, t1 = c - 1.5 * atr, c + 1.5 * (1.5 * atr)
    elif sma50 and sma200 and c > sma50 > sma200 and lo <= ema20 and ema20 > ema20_prev and rsi2 < 25:
        rule, side = "INDEX_20EMA_TREND_LONG", "LONG"
        stop, t1 = c - 1.25 * atr, c + 2.0 * atr
    elif sma200 and c < sma200 and rsi2 <= 5.0 and spot > c * 1.005 and spot > pdl_prev:
        # V-shaped capitulation reclaim: extreme 2-bar washout (RSI2 <= 5) below SMA200 actively reclaiming prior low & close
        rule, side = "INDEX_CAPITULATION_RECLAIM_LONG", "LONG"
        entry_override = round(spot, 2)
        stop = min(lo, float(low_20 or lo)) - 0.5 * atr
        t1 = max(ema20, spot + 1.5 * max(spot - stop, atr))
    elif sma200 and c < sma200 and (rsi2 > 85 or (h >= ema20 and ema20 < ema20_prev and c < ema20)):
        rule, side = "INDEX_BEAR_RALLY_SHORT", "SHORT"
        stop, t1 = c + 1.5 * atr, c - 2.25 * atr
    if not rule:
        ctx = f"RSI2 {rsi2:.0f}, close ${c:.2f} vs SMA200 ${sma200:.2f}" if sma200 else "no SMA200"
        watch = ""
        if sma200 and c < sma200:
            if rsi2 <= 10.0:
                watch = (f"; capitulation watch (RSI2 {rsi2:.0f}): reclaim above prior low ${pdl_prev:.2f} & close ${c:.2f}"
                         f" -> V-recovery call spread toward EMA20 ${ema20:.2f}; failed rally into EMA20 -> bear-rally short")
            else:
                watch = (f"; watch: rally into EMA20 ${ema20:.2f} with rejection (RSI2 > 85 or high >= EMA20 while falling)"
                         f" -> bear-rally short; reclaim of SMA200 ${sma200:.2f} flips bias")
        elif sma200:
            watch = f"; watch: RSI2 < 10 pullback holding SMA200 ${sma200:.2f} -> pullback long"
        return {**base, "why": f"No index swing signal on last closed bar ({ctx}){watch}"}

    entry = entry_override if entry_override is not None else round(c, 2)
    stop, t1 = round(stop, 2), round(t1, 2)
    risk = (entry - stop) if side == "LONG" else (stop - entry)
    # Never emit a plan whose levels cannot exist (zero/garbage bar, inverted stop/target)
    if entry <= 0 or atr <= 0 or stop <= 0 or t1 <= 0 or risk <= 0:
        return {**base, "state": "WAIT", "why": "Daily bar/ATR invalid -- no real levels to plan from"}
    if (side == "LONG" and not (stop < entry < t1)) or (side == "SHORT" and not (t1 < entry < stop)):
        return {**base, "state": "WAIT", "why": "Stop/target geometry inverted -- plan rejected"}
    rr = round(abs(t1 - entry) / risk, 2) if risk > 0 else 0.0
    measured = rule_is_measured(rule)
    ivr = base["iv_rank"]
    # V-recovery capitulation bounce always buys convex BULL_CALL_SPREAD upside rather than capping gain with short puts
    credit = bool(ivr is not None and ivr >= 50) and rule != "INDEX_CAPITULATION_RECLAIM_LONG"
    structure = (("BULL_PUT_SPREAD" if credit else "BULL_CALL_SPREAD") if side == "LONG"
                 else ("BEAR_CALL_SPREAD" if credit else "BEAR_PUT_SPREAD"))
    option: Dict[str, Any] = {"structure": structure, "priced": False, "why": "no expiry in 14-45 DTE"}
    exps = _swing_expiries(sym)
    if exps:
        exp = min(exps, key=lambda e: abs((date.fromisoformat(e) - now.date()).days - 30))
        option = _pick_spread(sym, exp, structure, entry, t1, stop)
    return {
        **base, "rule": rule, "state": "TRIGGERED", "side": side,
        "measured": measured, "verdict": "MEASURED" if measured else "UNMEASURED",
        "conviction": 8 if measured else 4,
        "entry": entry,
        "entry_method": "INTRADAY_RECLAIM" if rule == "INDEX_CAPITULATION_RECLAIM_LONG" else "NEXT_OPEN",
        "stop": stop, "target_1": t1, "rr": rr,
        # NOTE: do not clobber base["structure"] (the market-structure dict) with the spread
        # name — the spread name already lives in option["structure"].
        "iv_rank": ivr,
        "option": option,
        "exit_rule": "reclaim entry; stop/T1 (EMA20) or 14 bars" if rule == "INDEX_CAPITULATION_RECLAIM_LONG" else "next-open entry; stop/T1 or 21 bars",
        "why": f"{rule.replace('INDEX_', '').replace('_', ' ')} on {sig['date']} close "
               f"(RSI2 {rsi2:.0f}, {'credit' if credit else 'debit'} structure, IVR {ivr if ivr is not None else 'n/a'})",
    }


# ---------------------------------------------------------------- orchestration

def _size_option_contracts(
    max_loss_usd: float, equity: Optional[float] = None,
    dry_powder: Optional[float] = None, vix: Optional[float] = None,
) -> Tuple[Optional[int], Optional[float], Optional[float], Optional[float], Optional[float]]:
    """Shared risk-budget sizer: returns (contracts, risk_usd, budget_usd, tranche_usd, deploy_pct)."""
    deploy_pct = None
    try:
        from src.ui.services.deploy_planner import vix_pace

        pace = vix_pace(vix)
        deploy_pct = (pace or {}).get("deploy_pct")
    except Exception:
        pass
    tranche = round(dry_powder * deploy_pct, 2) if (dry_powder and deploy_pct) else None
    limits = [x for x in ((equity * 0.005) if equity else None, (equity * 0.025) if equity else None, tranche) if x]
    budget = round(min(limits), 2) if limits else None
    if max_loss_usd <= 0:
        return None, None, budget, tranche, deploy_pct
    if budget is not None:
        cts = max(0, int(budget // max_loss_usd))
    else:
        cts = 1
    return cts, round(cts * max_loss_usd, 2), budget, tranche, deploy_pct


def _condor_0dte_plan(
    sym: str, spot: float, now: datetime, st: Dict[str, Any], gate: Dict[str, Any],
    gex: Optional[Dict[str, Any]] = None, iv_rank: Optional[float] = None,
    vix: Optional[float] = None, equity: Optional[float] = None, dry_powder: Optional[float] = None,
) -> Dict[str, Any]:
    """0DTE (or 1DTE fallback) Iron Condor plan anchored strictly outside 0DTE Call/Put Walls + 15m OR."""
    measured = rule_is_measured("INDEX_0DTE_CONDOR")
    gx = _gex_bias(spot, gex)
    em = st.get("em") or {}
    day_open = st.get("day_open")
    em_dollar = float(em["dollar"]) if (em.get("priced") and em.get("dollar")) else 0.0
    em_used_pct = round(abs(spot - day_open) / em_dollar * 100, 0) if (em_dollar > 0 and day_open) else None
    exp = em.get("expiration")
    dte = em.get("dte")
    horizon = "1DTE" if dte == 1 else "0DTE"
    hm = now.hour * 60 + now.minute

    base: Dict[str, Any] = {
        "rule": "INDEX_0DTE_CONDOR", "horizon": horizon, "measured": measured,
        "verdict": "MEASURED" if measured else "UNMEASURED",
        "conviction": 7 if measured else 4, "state": "WAIT", "side": "CONDOR",
        "structure": "IRON_CONDOR", "time_box": "50% credit take-profit or flat by 15:30 ET",
        "gex_bias": gx["bias"], "gex_regime": gx["regime"], "gamma_flip": gx["gamma_flip"],
        "call_wall": gx["call_wall"], "put_wall": gx["put_wall"],
        "or_high": st.get("or_high"), "or_low": st.get("or_low"), "em_used_pct": em_used_pct,
        "iv_rank": iv_rank,
    }
    if not gate.get("allowed"):
        if gate.get("code") == "OR_FORMING" and spot > 0:
            # 09:30-09:45 ET at the open: price provisional 0DTE condor wings outside early range + walls so contracts are visible right at the bell
            pw_o, cw_o = gx.get("put_wall"), gx.get("call_wall")
            open_buf = max(spot * 0.004, 0.35 * em_dollar)
            lod_o = float(st["lod"]) if st.get("lod") else (spot - open_buf)
            hod_o = float(st["hod"]) if st.get("hod") else (spot + open_buf)
            fl_o = round(min([lod_o, spot - open_buf] + ([float(pw_o)] if pw_o is not None and float(pw_o) <= spot else [])), 2)
            ce_o = round(max([hod_o, spot + open_buf] + ([float(cw_o)] if cw_o is not None and float(cw_o) >= spot else [])), 2)
            _, _, pre_b, _, _ = _size_option_contracts(1.0, equity, dry_powder, vix)
            exp_o = exp
            if not exp_o and not os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    from src.clients.options_client import get_option_expiries

                    exps_o = get_option_expiries(sym, 0, 1)
                    exp_o = exps_o[0] if exps_o else None
                except Exception:
                    exp_o = None
            opt_o = (_pick_condor(sym, exp_o, spot, fl_o, ce_o, min_credit_pct=0.20, max_loss_cap=pre_b)
                     if exp_o else {"structure": "IRON_CONDOR", "priced": False, "why": "no 0DTE/1DTE expiry"})
            if opt_o.get("dte") is not None:
                base["horizon"] = "1DTE" if int(opt_o["dte"]) == 1 else f"{int(opt_o['dte'])}DTE"
            base.update({"floor_anchor": fl_o, "ceiling_anchor": ce_o, "option": opt_o})
            if opt_o.get("priced"):
                cts_o, risk_o, bgt_o, tr_o, _ = _size_option_contracts(float(opt_o["max_loss"]), equity, dry_powder, vix)
                ps_o, cs_o = opt_o["put_short_strike"], opt_o["call_short_strike"]
                return {
                    **base, "state": "ARMED", "setup_type": "0DTE_OPENING_CONDOR",
                    "entry": round(spot, 2), "stop_low": ps_o, "stop_high": cs_o,
                    "stop": f"<{ps_o:g} / >{cs_o:g} (5m close)",
                    "target_1": opt_o["take_profit_debit"], "rr": opt_o["r_at_t1"],
                    "contracts": cts_o, "risk_usd": risk_o, "budget_usd": bgt_o, "tranche_usd": tr_o,
                    "why": (f"09:30-09:45 OR forming: provisional {base['horizon']} condor {opt_o['legs_label']} "
                            f"@ ${opt_o['mid_credit']:.2f} credit (finalizes OR wings at 09:45 ET)"),
                }
            return {**base, "state": "WAIT", "why": "15m Opening Range forming (09:30-09:45 ET); awaiting 0DTE wing quotes"}
        st_code = "WAIT" if gate.get("code") == "OR_FORMING" else "BLOCKED"
        return {**base, "state": st_code, "why": gate.get("why") or "Outside permitted RTH window"}
    if hm >= 840:
        return {**base, "state": "BLOCKED",
                "why": "0DTE Iron Condor cutoff (>= 14:00 ET): late-day gamma pin risk outweighs remaining theta"}
    orl, orh = st.get("or_low"), st.get("or_high")
    if not st.get("or_defined") or not orl or not orh or float(orl) >= float(orh):
        return {**base, "state": "WAIT", "why": "Waiting for 15m Opening Range to anchor condor wings"}
    orl_f, orh_f = float(orl), float(orh)
    if not (orl_f <= spot <= orh_f):
        return {**base, "state": "STAND_ASIDE",
                "why": f"Spot ${spot:.2f} broke outside OR ${orl_f:.2f}-${orh_f:.2f}; directional move active — skip 0DTE condor"}
    if em_used_pct is not None and em_used_pct >= 85:
        moved = abs(spot - float(day_open))
        return {**base, "state": "STAND_ASIDE",
                "why": f"moved ${moved:.2f} from the open vs ${em_dollar:.2f} priced for the rest of the day — range expanded, skip 0DTE condor"}

    pw, cw = gx.get("put_wall"), gx.get("call_wall")
    min_buf = spot * 0.002
    floor_cands = [orl_f, spot - min_buf] + ([float(pw)] if pw is not None and float(pw) <= spot else [])
    ceil_cands = [orh_f, spot + min_buf] + ([float(cw)] if cw is not None and float(cw) >= spot else [])
    floor_px, ceiling_px = round(min(floor_cands), 2), round(max(ceil_cands), 2)
    base.update({"floor_anchor": floor_px, "ceiling_anchor": ceiling_px})

    _, _, pre_budget, _, _ = _size_option_contracts(1.0, equity, dry_powder, vix)
    if not exp:
        try:
            from src.clients.options_client import get_option_expiries

            exps = get_option_expiries(sym, 0, 1)
            exp = exps[0] if exps else None
        except Exception:
            exp = None
    option = (_pick_condor(sym, exp, spot, floor_px, ceiling_px, min_credit_pct=0.20, max_loss_cap=pre_budget)
              if exp else {"structure": "IRON_CONDOR", "priced": False, "why": "no 0DTE/1DTE expiry"})
    if option.get("dte") is not None:
        base["horizon"] = "1DTE" if int(option["dte"]) == 1 else f"{int(option['dte'])}DTE"
    base["option"] = option

    rvol = st.get("rvol")
    if gx["regime"] == "SHORT_GAMMA" and (
        (rvol is not None and rvol >= 1.3)
        or (rvol is None and ((em_used_pct or 0) >= 50 or st.get("range_expanding")))
    ):
        if rvol is not None:
            exp_why = f"RVOL {float(rvol):.1f}x"
        elif em_dollar > 0 and day_open:
            moved = abs(spot - float(day_open))
            exp_why = f"price-range expansion (moved ${moved:.2f} from the open vs ${em_dollar:.2f} priced for the rest of the day, no volume tape)"
        else:
            exp_why = "price-range expansion (no volume tape)"
        return {**base, "state": "STAND_ASIDE",
                "why": f"0DTE SHORT_GAMMA with {exp_why} — volatility expansion headwind for 0DTE condor"}

    in_0dte_walls = (pw is None or float(pw) <= spot) and (cw is None or spot <= float(cw))
    if (gx["regime"] == "LONG_GAMMA" or gx["bias"] == "PINNED") and in_0dte_walls:
        if not option.get("priced"):
            return {**base, "state": "ARMED", "setup_type": "0DTE_CONDOR_BOX",
                    "why": f"0DTE +GEX box (${floor_px:.2f}-${ceiling_px:.2f}) intact inside OR, but condor {option.get('why', 'unpriced')}"}
        cts, risk_usd, budget, tranche, _ = _size_option_contracts(float(option["max_loss"]), equity, dry_powder, vix)
        if budget is not None and not cts:
            return {**base, "state": "STAND_ASIDE", "contracts": 0, "risk_usd": 0.0, "budget_usd": budget,
                    "why": f"Priced condor max loss ${float(option['max_loss']):.0f} exceeds per-name risk budget ${budget:.0f}"}
        ps, cs = option["put_short_strike"], option["call_short_strike"]
        return {
            **base, "state": "TRIGGERED", "setup_type": "0DTE_IRON_CONDOR",
            "entry": round(spot, 2), "stop_low": ps, "stop_high": cs,
            "stop": f"<{ps:g} / >{cs:g} (5m close)",
            "target_1": option["take_profit_debit"], "rr": option["r_at_t1"],
            "contracts": cts, "risk_usd": risk_usd, "budget_usd": budget, "tranche_usd": tranche,
            "why": (f"0DTE +GEX ({gx['bias']}) inside OR ${orl_f:.2f}-${orh_f:.2f}: sell {option['legs_label']} "
                    f"for ${option['mid_credit']:.2f} credit ({option['credit_pct_width']:.0f}% of ${option['wing_width']:g}w, "
                    f"BE ${option['lower_breakeven']:.2f}-${option['upper_breakeven']:.2f})"),
        }

    if option.get("priced"):
        cts, risk_usd, budget, tranche, _ = _size_option_contracts(float(option["max_loss"]), equity, dry_powder, vix)
        ps, cs = option["put_short_strike"], option["call_short_strike"]
        gex_tag = (
            "spot outside 0DTE wall (reclaim needed)" if not in_0dte_walls
            else ("0DTE -GEX (flip reclaim needed)" if gx["regime"] == "SHORT_GAMMA" else "0DTE GEX unconfirmed")
        )
        return {
            **base, "state": "ARMED", "setup_type": "0DTE_CONDOR_WATCH",
            "entry": round(spot, 2), "stop_low": ps, "stop_high": cs,
            "stop": f"<{ps:g} / >{cs:g} (5m close)",
            "target_1": option["take_profit_debit"], "rr": option["r_at_t1"],
            "contracts": cts, "risk_usd": risk_usd, "budget_usd": budget, "tranche_usd": tranche,
            "why": (f"Inside OR ${orl_f:.2f}-${orh_f:.2f} ({gex_tag}): reference {option['legs_label']} "
                    f"at ${option['mid_credit']:.2f} credit — wait for 0DTE +GEX pin before selling"),
        }
    wall_note = " (spot outside 0DTE wall — reclaim needed)" if not in_0dte_walls else ""
    return {**base, "state": "WAIT",
            "why": f"Inside OR ${orl_f:.2f}-${orh_f:.2f}, {gx['regime']}{wall_note} — {option.get('why', 'no priced condor')}"}


def _swing_condor_plan(
    sym: str, spot: float, now: datetime, swing: Dict[str, Any],
    swing_gex: Optional[Dict[str, Any]] = None, vix: Optional[float] = None,
    equity: Optional[float] = None, dry_powder: Optional[float] = None,
) -> Dict[str, Any]:
    """14-45 DTE Iron Condor when index is range-bound inside 20d bounds with elevated IV (IVR >= 40)."""
    measured = rule_is_measured("INDEX_SWING_CONDOR")
    sgx = _gex_bias(spot, swing_gex)
    ivr = swing.get("iv_rank")
    atr = float(swing.get("atr14") or 0.0)
    low_20, high_20 = swing.get("low_20"), swing.get("high_20")
    stx = (swing.get("structure") or {}).get("state")
    base: Dict[str, Any] = {
        "rule": "INDEX_SWING_CONDOR", "horizon": "14-45 DTE", "measured": measured,
        "verdict": "MEASURED" if measured else "UNMEASURED",
        "conviction": 7 if measured else 4, "state": "FLAT", "side": "CONDOR",
        "structure": "IRON_CONDOR", "time_box": "50% credit take-profit or 21 DTE roll/close",
        "gex_bias": sgx["bias"], "gex_regime": sgx["regime"], "iv_rank": ivr,
    }
    if swing.get("state") == "TRIGGERED":
        return {**base, "why": f"Directional swing signal ({swing.get('rule')}) active; skip neutral swing condor"}
    if atr <= 0 or not low_20 or not high_20:
        return {**base, "state": "WAIT", "why": "Daily 20d range / ATR unavailable for swing condor"}
    if not (float(low_20) < spot < float(high_20)):
        return {**base, "state": "STAND_ASIDE",
                "why": f"Spot ${spot:.2f} outside 20d range (${float(low_20):.2f}-${float(high_20):.2f}); trending — skip swing condor"}
    vol_ok = (ivr is not None and float(ivr) >= 40.0) or (ivr is None and vix is not None and float(vix) >= 20.0)
    if not vol_ok:
        return {**base, "why": f"IVR {f'{float(ivr):.0f}%' if ivr is not None else 'n/a'} < 40% floor for 30-DTE condor premium"}

    pw, cw = sgx.get("put_wall"), sgx.get("call_wall")
    floor_cands = [spot - 1.25 * atr, float(low_20)] + ([float(pw)] if pw is not None and float(pw) < spot else [])
    ceil_cands = [spot + 1.25 * atr, float(high_20)] + ([float(cw)] if cw is not None and float(cw) > spot else [])
    floor_px, ceiling_px = round(min(floor_cands), 2), round(max(ceil_cands), 2)
    _, _, pre_budget, _, _ = _size_option_contracts(1.0, equity, dry_powder, vix)
    exps = _swing_expiries(sym)
    exp = min(exps, key=lambda e: abs((date.fromisoformat(e) - now.date()).days - 30)) if exps else None
    option = (_pick_condor(sym, exp, spot, floor_px, ceiling_px, min_credit_pct=0.20, max_loss_cap=pre_budget)
              if exp else {"structure": "IRON_CONDOR", "priced": False, "why": "no expiry in 14-45 DTE"})
    base.update({"floor_anchor": floor_px, "ceiling_anchor": ceiling_px, "option": option})
    if not option.get("priced"):
        return {**base, "state": "WAIT", "why": f"30-DTE condor outside ${floor_px:.2f}-${ceiling_px:.2f}: {option.get('why', 'unpriced')}"}

    cts, risk_usd, budget, tranche, _ = _size_option_contracts(float(option["max_loss"]), equity, dry_powder, vix)
    if budget is not None and not cts:
        return {**base, "state": "STAND_ASIDE", "contracts": 0, "risk_usd": 0.0, "budget_usd": budget,
                "why": f"30-DTE condor max loss ${float(option['max_loss']):.0f} exceeds per-name risk budget ${budget:.0f}"}
    ps, cs = option["put_short_strike"], option["call_short_strike"]
    is_trig = sgx["regime"] == "LONG_GAMMA" or stx == "INSIDE_PRIOR_RANGE"
    return {
        **base, "state": "TRIGGERED" if is_trig else "ARMED", "setup_type": "SWING_IRON_CONDOR",
        "entry": round(spot, 2), "stop_low": ps, "stop_high": cs,
        "stop": f"<{ps:g} / >{cs:g} (daily close)",
        "target_1": option["take_profit_debit"], "rr": option["r_at_t1"],
        "contracts": cts, "risk_usd": risk_usd, "budget_usd": budget, "tranche_usd": tranche,
        "why": (f"Range-bound inside 20d (${float(low_20):.2f}-${float(high_20):.2f}) with IVR "
                f"{f'{float(ivr):.0f}%' if ivr is not None else 'elevated'}: {option['legs_label']} "
                f"({option.get('expiration')}) @ ${option['mid_credit']:.2f} credit "
                f"(BE ${option['lower_breakeven']:.2f}-${option['upper_breakeven']:.2f})"),
    }


def _fmt_opt_summary(opt: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str], Optional[float], Optional[float]]:
    """Return (legs_text, pricing_text, max_profit_usd, max_loss_usd) for 1-, 2-, or 4-leg options."""
    if not opt or not opt.get("priced"):
        return None, (f"unpriced ({opt.get('why')})" if opt and opt.get("why") else None), None, None
    if opt.get("structure") == "IRON_CONDOR":
        legs = opt.get("legs_label") or (
            f"{opt.get('put_long_strike'):g}/{opt.get('put_short_strike'):g}P · "
            f"{opt.get('call_short_strike'):g}/{opt.get('call_long_strike'):g}C"
        )
        pr = f"credit ${float(opt['mid_credit']):.2f} ({opt.get('credit_pct_width', 0):.0f}%w)"
        return legs, pr, opt.get("max_profit"), opt.get("max_loss")
    legs = (f"{opt.get('long_strike'):g}/{opt.get('short_strike'):g}"
            if opt.get("long_strike") is not None and opt.get("short_strike") is not None
            else f"{opt.get('strike') or opt.get('long_strike'):g}")
    if opt.get("mid_credit") is not None:
        pr = f"credit ${float(opt['mid_credit']):.2f}"
    else:
        deb = opt.get("mid_debit") if opt.get("mid_debit") is not None else opt.get("mid")
        pr = f"debit ${float(deb):.2f}" if deb is not None else None
    max_loss = opt.get("max_loss") if opt.get("max_loss") is not None else opt.get("cost_usd")
    return legs, pr, opt.get("max_profit"), max_loss


def _collect_active_trades(
    sym: str, spot: float, intraday: Dict[str, Any], condor_0dte: Dict[str, Any],
    swing: Dict[str, Any], swing_condor: Dict[str, Any], opp: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Unified trade book across 0DTE Condor, 0DTE Directional, Swing Directional, Swing Condor, and Re-armed Plans."""
    trades: List[Dict[str, Any]] = []

    # 1. 0DTE / 1DTE Iron Condor
    if condor_0dte and condor_0dte.get("state") in ("TRIGGERED", "ARMED"):
        c_opt = condor_0dte.get("option") or {}
        legs, pr, mp, ml = _fmt_opt_summary(c_opt)
        be = (f"${c_opt['lower_breakeven']:.2f}–${c_opt['upper_breakeven']:.2f}"
              if c_opt.get("priced") and c_opt.get("lower_breakeven") else None)
        trades.append({
            "symbol": sym, "lane": "0DTE_CONDOR", "horizon": condor_0dte.get("horizon") or "0DTE",
            "state": condor_0dte["state"], "side": "CONDOR", "structure": "IRON_CONDOR",
            "measured": bool(condor_0dte.get("measured")), "verdict": condor_0dte.get("verdict", "UNMEASURED"),
            "measurement": condor_0dte.get("measurement"),
            "legs_text": legs or f"outside ${condor_0dte.get('floor_anchor', 0):.2f}-${condor_0dte.get('ceiling_anchor', 0):.2f}",
            "expiration": c_opt.get("expiration"), "dte": c_opt.get("dte"),
            "entry_text": f"Spot ${spot:.2f}" + (f" · BE {be}" if be else ""),
            "stop_text": str(condor_0dte.get("stop") or f"<${condor_0dte.get('floor_anchor', 0):.2f} / >${condor_0dte.get('ceiling_anchor', 0):.2f}"),
            "target_text": (f"TP @ ${c_opt['take_profit_debit']:.2f} (50% cr)" if c_opt.get("take_profit_debit") else "50% credit"),
            "pricing_text": pr, "max_profit_usd": mp, "max_loss_usd": ml,
            "rr": condor_0dte.get("rr"), "contracts": condor_0dte.get("contracts"),
            "risk_usd": condor_0dte.get("risk_usd"), "time_box": condor_0dte.get("time_box"),
            "why": condor_0dte.get("why"),
        })

    # 2. Intraday 0-2 DTE Directional (OR_BREAK, GEX_WALL_FADE, VWAP_RETEST, or best NEXT_SESSION branch)
    if intraday:
        ist = intraday.get("state")
        i_opt = intraday.get("option") or {}
        legs, pr, mp, ml = _fmt_opt_summary(i_opt)
        if ist == "TRIGGERED":
            trades.append({
                "symbol": sym, "lane": "INTRADAY_DIRECTIONAL", "horizon": intraday.get("horizon", "0-2 DTE"),
                "state": "TRIGGERED", "side": intraday.get("side"), "structure": i_opt.get("structure") or "INTRADAY_OPTION",
                "measured": bool(intraday.get("measured")), "verdict": intraday.get("verdict", "UNMEASURED"),
                "measurement": intraday.get("measurement"),
                "legs_text": legs, "expiration": i_opt.get("expiration"), "dte": i_opt.get("dte"),
                "entry_text": f"${float(intraday['entry']):.2f} ({intraday.get('setup_type', 'OR_BREAK')})",
                "stop_text": f"${float(intraday['stop']):.2f}", "target_text": f"${float(intraday['target_1']):.2f}",
                "pricing_text": pr, "max_profit_usd": mp, "max_loss_usd": ml,
                "rr": intraday.get("rr"), "contracts": 1 if i_opt.get("priced") else None,
                "risk_usd": ml, "time_box": intraday.get("time_box"), "why": intraday.get("why"),
            })
        elif (ist in ("ARMED", "EXHAUSTED_EM") or (ist == "WAIT" and intraday.get("setup_type") == "OPENING_DRIVE")) and (
            intraday.get("armed_entry") or intraday.get("retest_entry")
        ):
            is_ret = intraday.get("retest_entry") is not None
            is_open_drv = intraday.get("setup_type") == "OPENING_DRIVE"
            epx = intraday["retest_entry"] if is_ret else intraday["armed_entry"]
            side_i = intraday.get("side") or intraday.get("armed_side")
            trades.append({
                "symbol": sym, "lane": "INTRADAY_DIRECTIONAL",
                "horizon": "0DTE OPEN" if is_open_drv else intraday.get("horizon", "0-2 DTE"),
                "state": "ARMED", "side": side_i,
                "structure": i_opt.get("structure") if i_opt.get("priced") else (
                    "OPENING_DRIVE" if is_open_drv else ("RETEST_WAIT" if is_ret else "OR_BREAKOUT_STOP")
                ),
                "measured": bool(intraday.get("measured")), "verdict": intraday.get("verdict", "UNMEASURED"),
                "measurement": intraday.get("measurement"),
                "legs_text": legs, "expiration": i_opt.get("expiration"), "dte": i_opt.get("dte"),
                "entry_text": f"{'Open Drive' if is_open_drv else ('Retest' if is_ret else 'Break')} ${float(epx):.2f}",
                "stop_text": f"${float(intraday['stop']):.2f}" if intraday.get("stop") else "–",
                "target_text": f"${float(intraday['target_1']):.2f}" if intraday.get("target_1") else "–",
                "pricing_text": pr, "max_profit_usd": mp, "max_loss_usd": ml,
                "rr": intraday.get("rr"), "contracts": 1 if i_opt.get("priced") else None, "risk_usd": ml,
                "time_box": intraday.get("time_box"), "why": intraday.get("why"),
            })
        elif ist == "NEXT_SESSION" and intraday.get("branches"):
            # Both conditional triggers are live plans -- rank by proximity to spot
            # (most actionable first), never collapse to a single favored branch.
            for br in sorted(intraday["branches"],
                             key=lambda b: abs(float(b.get("entry") or 0) - spot)):
                trades.append({
                    "symbol": sym, "lane": "NEXT_SESSION_PREP", "horizon": "NEXT RTH",
                    "state": "ARMED", "side": br.get("side"), "structure": br.get("label"),
                    "measured": False, "verdict": "CONTEXT",
                    "measurement": {"status": "CONTEXT", "badge": "NEXT-SESSION LEVEL"},
                    "legs_text": None, "expiration": None, "dte": None,
                    "entry_text": f"${float(br['entry']):.2f}", "stop_text": f"${float(br['stop']):.2f}",
                    "target_text": f"${float(br['target_1']):.2f}", "pricing_text": None,
                    "max_profit_usd": None, "max_loss_usd": None, "rr": br.get("rr"),
                    "contracts": None, "risk_usd": None, "time_box": "Next session RTH", "why": br.get("why"),
                })

    # 3. Swing 14-45 DTE Directional
    if swing and swing.get("state") == "TRIGGERED":
        s_opt = swing.get("option") or {}
        legs, pr, mp, ml = _fmt_opt_summary(s_opt)
        trades.append({
            "symbol": sym, "lane": "SWING_DIRECTIONAL", "horizon": "14-45 DTE",
            "state": "TRIGGERED", "side": swing.get("side"), "structure": s_opt.get("structure") or "OPTION_SPREAD",
            "measured": bool(swing.get("measured")), "verdict": swing.get("verdict", "UNMEASURED"),
            "measurement": swing.get("measurement"),
            "legs_text": legs, "expiration": s_opt.get("expiration"), "dte": s_opt.get("dte"),
            "entry_text": f"${float(swing['entry']):.2f} ({swing.get('entry_method', 'NEXT_OPEN')})",
            "stop_text": f"${float(swing['stop']):.2f}", "target_text": f"${float(swing['target_1']):.2f}",
            "pricing_text": pr, "max_profit_usd": mp, "max_loss_usd": ml,
            "rr": swing.get("rr"), "contracts": 1 if s_opt.get("priced") else None,
            "risk_usd": ml, "time_box": swing.get("exit_rule"), "why": swing.get("why"),
        })

    # 4. Swing 14-45 DTE Iron Condor
    if swing_condor and swing_condor.get("state") in ("TRIGGERED", "ARMED"):
        sc_opt = swing_condor.get("option") or {}
        legs, pr, mp, ml = _fmt_opt_summary(sc_opt)
        be = (f"${sc_opt['lower_breakeven']:.2f}–${sc_opt['upper_breakeven']:.2f}"
              if sc_opt.get("priced") and sc_opt.get("lower_breakeven") else None)
        trades.append({
            "symbol": sym, "lane": "SWING_CONDOR", "horizon": "14-45 DTE",
            "state": swing_condor["state"], "side": "CONDOR", "structure": "IRON_CONDOR",
            "measured": bool(swing_condor.get("measured")), "verdict": swing_condor.get("verdict", "UNMEASURED"),
            "measurement": swing_condor.get("measurement"),
            "legs_text": legs, "expiration": sc_opt.get("expiration"), "dte": sc_opt.get("dte"),
            "entry_text": f"Spot ${spot:.2f}" + (f" · BE {be}" if be else ""),
            "stop_text": str(swing_condor.get("stop") or "–"),
            "target_text": (f"TP @ ${sc_opt['take_profit_debit']:.2f} (50% cr)" if sc_opt.get("take_profit_debit") else "50% credit"),
            "pricing_text": pr, "max_profit_usd": mp, "max_loss_usd": ml,
            "rr": swing_condor.get("rr"), "contracts": swing_condor.get("contracts"),
            "risk_usd": swing_condor.get("risk_usd"), "time_box": swing_condor.get("time_box"),
            "why": swing_condor.get("why"),
        })

    # 5. Re-evaluated Dossier Plan Opportunity (30-DTE Spread / Shares)
    if opp and opp.get("status") == "RE_ARMED":
        o_opt = opp.get("option") or {}
        legs, pr, mp, ml = _fmt_opt_summary(o_opt)
        trades.append({
            "symbol": sym, "lane": "RE_ARMED_PLAN", "horizon": "30 DTE",
            "state": "RE_ARMED", "side": opp.get("side", "LONG"),
            "structure": opp.get("structure") if o_opt.get("priced") else "SHARES",
            "measured": False, "verdict": "UNMEASURED",
            "measurement": opp.get("measurement") or {"status": "FORWARD_LOG", "badge": "FWD LOG · RE-ARMED"},
            "legs_text": legs or (f"{opp.get('shares')} sh" if opp.get("shares") else None),
            "expiration": o_opt.get("expiration"), "dte": o_opt.get("dte"),
            "entry_text": f"${float(opp['entry']):.2f}", "stop_text": f"${float(opp['stop']):.2f}",
            "target_text": f"${float(opp['target_1']):.2f}", "pricing_text": pr,
            "max_profit_usd": mp, "max_loss_usd": ml, "rr": opp.get("rr"),
            "contracts": opp.get("contracts"), "risk_usd": opp.get("risk_usd"),
            "time_box": "Plan horizon", "why": opp.get("why"),
        })

    rank = {"TRIGGERED": 0, "RE_ARMED": 1, "ARMED": 2}
    trades.sort(key=lambda t: (rank.get(t["state"], 9), 0 if t["side"] == "CONDOR" else 1))
    return trades


def build_index_opportunity(sym: str, setup: Dict[str, Any], ivr: Optional[float] = None,
                            vix: Optional[float] = None, equity: Optional[float] = None,
                            dry_powder: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Turn the index structure into ONE concrete, sized trade -- the synthesis a research agent
    should do instead of a human stitching GEX + levels + IVR + sizing together.

    Structure follows skills/options_spread_architect.md: IVR >= 50 sells defined-risk premium at the
    plan's stop; otherwise it buys a debit spread into the first resistance. Sizing obeys the deploy
    plan: risk % per name, name cap, and the VIX tranche of dry powder.
    """
    stx = setup.get("structure") or {}
    px = float(setup.get("spot") or 0.0)
    if px <= 0:
        return None
    side = "LONG"
    try:
        from src.tracking.plan_outcome import reevaluate_plan

        rev = reevaluate_plan(sym, side, live_price=px)
    except Exception as e:
        logger.debug(f"[{sym}] opportunity re-eval failed: {e}")
        return None
    if rev.get("status") not in ("RE_ARMED", "WAIT_FOR_LEVEL"):
        return None

    entry, stop, t1, rr = rev.get("entry"), rev.get("stop"), rev.get("target_1"), rev.get("rr")
    if not (entry and stop and t1):
        return None

    exps = _swing_expiries(sym)
    today_et = datetime.now(ET).date()
    exp = min(exps, key=lambda e: abs((date.fromisoformat(e) - today_et).days - 30)) if exps else None
    structure, option = None, None
    if exp:
        if ivr is not None and ivr >= 50:
            structure = "BULL_PUT_SPREAD"   # sell the panic premium under the plan's own stop
        else:
            structure = "BULL_CALL_SPREAD"
        option = _pick_spread(sym, exp, structure, entry, t1, stop)

    deploy_pct = None
    try:
        from src.ui.services.deploy_planner import vix_pace

        pace = vix_pace(vix)
        deploy_pct = (pace or {}).get("deploy_pct")
    except Exception:
        pace = None
    tranche = round(dry_powder * deploy_pct, 2) if (dry_powder and deploy_pct) else None

    contracts = shares = None
    risk_usd = None
    if option and option.get("priced"):
        per_contract_loss = float(option.get("max_loss") or 0.0)
        if per_contract_loss > 0:
            risk_budget = (equity * 0.005) if equity else None
            cap = (equity * 0.025) if equity else None
            limits = [x for x in (risk_budget, cap, tranche) if x]
            budget = min(limits) if limits else None
            out_budget = budget
            if budget:
                contracts = max(0, int(budget // per_contract_loss))
                risk_usd = round(contracts * per_contract_loss, 2)
    elif equity and sym not in CASH_INDEX_PLANS:
        per_share = max(entry - stop, 0.01)
        limits = [x for x in (equity * 0.005, equity * 0.025, tranche) if x]
        budget = min(limits) if limits else None
        if budget:
            shares = max(0, int(min(budget / per_share, budget / entry)))
            risk_usd = round(shares * per_share, 2)

    return {
        "ticker": sym, "side": side, "status": rev.get("status"), "budget_usd": locals().get("out_budget"),
        "entry": entry, "stop": stop, "target_1": t1, "rr": rr,
        "break_state": stx.get("state"),
        "gex_bias": (setup.get("intraday_plan") or {}).get("gex_bias"),
        "iv_rank": ivr, "vix": vix,
        "structure": structure, "option": option,
        "contracts": contracts, "shares": shares, "risk_usd": risk_usd,
        "tranche_usd": tranche, "deploy_pct": deploy_pct,
        "why": (f"{stx.get('state', 'range')} · {(setup.get('intraday_plan') or {}).get('gex_bias', 'GEX n/a')} · "
                f"{'IVR %.0f -> premium-selling' % ivr if (ivr or 0) >= 50 else 'IVR %.0f -> debit spread' % ivr if ivr is not None else 'IVR n/a'}"
                f" · {rev.get('why', '')}"),
    }


def pre_trade_check(sym: str, side: str = "LONG", vehicle: str = "OPTION_SPREAD",
                    now: Optional[datetime] = None, gex: Optional[Dict[str, Any]] = None,
                    vix: Optional[float] = None, equity: Optional[float] = None,
                    dry_powder: Optional[float] = None) -> Dict[str, Any]:
    """One pre-trade permission check for an index entry. Never returns a trade on hope alone.

    LONG requires EXHAUSTION_CONFIRMED + a re-armed, priced plan. SHORT requires a live
    triggered short plan. Both are blocked outside the timing window or when the quote is stale.
    """
    side = str(side or "LONG").upper()
    is_condor = side in ("CONDOR", "IRON_CONDOR", "NEUTRAL")
    is_long = side in ("LONG", "CALL", "CALLS", "BUY")
    out: Dict[str, Any] = {"ticker": sym.upper(), "requested_side": side,
                           "vehicle": vehicle, "permitted": False, "verdict": "BLOCKED"}
    try:
        from src.clients.quote_router import get_quote_router

        q = get_quote_router().get_watchlist_quote(sym)
        is_stale = str(getattr(q, "source", "") or "").upper().endswith("_STALE")
        spot = float(getattr(q, "last_price", 0.0) or 0.0)
    except Exception:
        is_stale, spot = False, 0.0
    if spot <= 0 or is_stale:
        return {**out, "verdict": "NO_DATA",
                "why": "Quote is stale; wait for live feed." if is_stale else "No reliable live quote; do not enter blind."}
    setup = get_index_setup(sym, spot=spot, now=now, gex=gex, vix=vix,
                            equity=equity, dry_powder=dry_powder)
    if not setup:
        return {**out, "verdict": "UNSUPPORTED",
                "why": f"{sym.upper()} is outside the index engine ({', '.join(INDEX_PLAN_SYMBOLS)})."}
    gate = setup.get("timing_gate") or {}
    cap = setup.get("capitulation") or {}
    ip = setup.get("intraday_plan") or {}
    cp = setup.get("condor_plan") or {}
    scp = setup.get("swing_condor") or {}
    opp = setup.get("opportunity") or {}
    out.update({"spot": spot, "gate": gate.get("code"), "capitulation": cap.get("verdict")})

    if is_condor:
        active_cp = cp if cp.get("state") == "TRIGGERED" else (scp if scp.get("state") == "TRIGGERED" else cp)
        c_meas = (active_cp or {}).get("measurement") or {}
        if c_meas.get("status") == "MEASURED_NEGATIVE" or (active_cp or {}).get("blocked_by_measurement"):
            return {**out, "why": f"{(active_cp or {}).get('rule', 'CONDOR')} is empirically negative OOS ({c_meas.get('badge', 'NEG EV')}); standalone entry blocked.",
                    "next_trigger": "wait for 200+ positive forward-log fills"}
        c_opt = (active_cp or {}).get("option") or {}
        if not active_cp or active_cp.get("state") != "TRIGGERED" or not c_opt.get("priced"):
            return {
                **out,
                "why": (active_cp or {}).get("why") or gate.get("why") or "No triggered Iron Condor at current levels.",
                "next_trigger": "wait for 09:45-14:00 ET RTH + 0DTE LONG_GAMMA pin inside Opening Range & walls",
            }
        if not (active_cp.get("contracts") or 0):
            return {**out, "why": "The priced Iron Condor exceeds the per-name risk budget; no valid size.",
                    "next_trigger": "use a narrower wing width or wait for higher credit/width"}
        return {
            **out, "permitted": True, "verdict": "PERMITTED",
            "why": f"{active_cp.get('horizon', '0DTE')} Iron Condor triggered outside walls & OR; conditional plan (unmeasured).",
            "plan": {
                "entry": active_cp.get("entry"), "stop": active_cp.get("stop"),
                "target_1": active_cp.get("target_1"), "rr": active_cp.get("rr"),
                "structure": "IRON_CONDOR", "option": c_opt,
                "contracts": active_cp.get("contracts"), "shares": None,
                "risk_usd": active_cp.get("risk_usd"), "tranche_usd": active_cp.get("tranche_usd"),
            },
        }

    if not gate.get("allowed"):
        return {**out, "why": gate.get("why") or "Outside the permitted entry window.",
                "next_trigger": "next session 09:45 OR+VWAP reclaim"}

    if is_long:
        if cap.get("direction") != "LONG_BOUNCE":
            return {**out, "why": cap.get("why") or "No buyer rejection yet; do not buy the dip.",
                    "next_trigger": cap.get("next_trigger") or "wait for buyer rejection"}
        if opp.get("status") != "RE_ARMED":
            return {**out, "why": opp.get("why") or "No re-armed long plan at current levels.",
                    "next_trigger": "wait for a re-evaluated level that clears R:R"}
    else:
        i_meas = ip.get("measurement") or {}
        if i_meas.get("status") == "MEASURED_NEGATIVE" or ip.get("blocked_by_measurement"):
            return {**out, "why": f"{ip.get('rule', 'INDEX_INTRADAY_STRUCT')} is empirically negative OOS ({i_meas.get('badge', 'NEG EV')}); standalone short entry blocked.",
                    "next_trigger": "require an independent catalyst or measured setup"}
        if ip.get("state") != "TRIGGERED" or ip.get("side") != "SHORT":
            return {**out, "why": ip.get("why") or "No live short trigger; do not chase the dump.",
                    "next_trigger": "wait for a bearish retest/trigger with volume"}
        s_opt = ip.get("option") or {}
        s_px = float(s_opt.get("mid") or s_opt.get("ask") or 0.0)
        s_loss = round(s_px * 100.0, 2) if s_px > 0 else 0.0
        s_bgt = float((equity or 0.0) * 0.005)
        s_cts = int(s_bgt // s_loss) if (s_loss > 0 and s_bgt > 0) else (1 if s_loss > 0 and not equity else 0)
        opp = {
            "entry": ip.get("entry"), "stop": ip.get("stop"), "target_1": ip.get("target_1"), "rr": ip.get("rr"),
            "structure": "LONG_PUT" if s_loss > 0 else "SHARES",
            "option": {**s_opt, "priced": s_loss > 0} if s_opt else None,
            "contracts": s_cts, "shares": None,
            "risk_usd": round(s_cts * s_loss, 2) if s_cts else None, "tranche_usd": opp.get("tranche_usd"),
        }

    option = opp.get("option") or {}
    structure = opp.get("structure") or "SHARES"
    if structure != "SHARES" and not option.get("priced"):
        structure = "SHARES"
    if structure == "SHARES" and sym.upper() in CASH_INDEX_PLANS:
        return {**out, "why": f"{sym.upper()} is a cash index with no tradeable shares; option legs unavailable.",
                "next_trigger": "wait for live option quotes or express via SPY"}
    if structure != "SHARES" and not (opp.get("contracts") or 0):
        return {**out, "why": "The priced spread exceeds the per-name risk budget; no valid size.",
                "next_trigger": "reduce cost with a narrower spread or wait for a better level"}
    plan = {"entry": opp.get("entry"), "stop": opp.get("stop"), "target_1": opp.get("target_1"),
            "rr": opp.get("rr"), "structure": structure, "option": option if structure != "SHARES" else None,
            "contracts": opp.get("contracts"), "shares": opp.get("shares"),
            "risk_usd": opp.get("risk_usd"), "tranche_usd": opp.get("tranche_usd")}
    return {**out, "permitted": True, "verdict": "PERMITTED",
            "why": (f"{cap.get('verdict') or ip.get('state')}: entry/stop/target and size are defined; "
                    "this is a conditional plan, not a guarantee."), "plan": plan}


def _plain_english_summary(sym: str, ip: Dict[str, Any], swing: Dict[str, Any],
                           st: Dict[str, Any], cap: Optional[Dict[str, Any]] = None,
                           opp: Optional[Dict[str, Any]] = None,
                           condor: Optional[Dict[str, Any]] = None,
                           measurement: Optional[Dict[str, Any]] = None,
                           spot_override: float = 0.0,
                           gate: Optional[Dict[str, Any]] = None,
                           swing_condor: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Non-technical modal read. Uses only payload levels so it cannot invent a price."""
    def num(v: Any) -> Optional[float]:
        try:
            fv = float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
        return fv if fv is not None and math.isfinite(fv) else None

    def money(v: Any) -> str:
        fv = num(v)
        return f"${fv:.2f}" if fv is not None else "n/a"

    def direction(side: Any) -> str:
        return {"LONG": "upside", "SHORT": "downside"}.get(str(side or "").upper(), "sideways")

    spot = num(spot_override or st.get("last_close") or swing.get("pdc") or st.get("day_open")) or 0.0
    branches = [b for b in (ip.get("branches") or []) if isinstance(b, dict) and num(b.get("entry")) is not None]
    cp = condor or {}
    condor_plans = [p for p in (cp, swing_condor or {}) if p]
    out: List[Dict[str, Any]] = []

    def nearest_branch() -> Optional[Dict[str, Any]]:
        if not branches:
            return None
        return min(branches, key=lambda b: abs((num(b.get("entry")) or spot) - spot)) if spot else branches[0]

    def priced_range(plan: Dict[str, Any]) -> bool:
        opt = plan.get("option") or {}
        keys = ("put_short_strike", "call_short_strike", "lower_breakeven", "upper_breakeven")
        return bool(opt.get("priced") and all(num(opt.get(k)) is not None for k in keys))

    triggered_condor = next((p for p in condor_plans if p.get("state") == "TRIGGERED" and priced_range(p)), None)

    if ip.get("state") == "TRIGGERED" and ip.get("entry") is not None:
        side = str(ip.get("side") or "").upper()
        rr = num(ip.get("rr"))
        rr_txt = f" The potential reward is about {rr:.1f} times the risk." if rr and rr > 0 else ""
        bottom = (f"A short-term {direction(side)} setup is active near {money(ip.get('entry'))}. "
                  f"The planned exit if the trade goes wrong is {money(ip.get('stop'))} and the first target is {money(ip.get('target_1'))}.{rr_txt}")
        bottom_tone = "green"
    elif triggered_condor:
        co = triggered_condor.get("option") or {}
        bottom = (f"A sideways-market options setup is active. It makes the most money if {sym} stays between "
                  f"{money(co.get('put_short_strike'))} and {money(co.get('call_short_strike'))}. "
                  f"At expiration, it starts losing money outside {money(co.get('lower_breakeven'))} to {money(co.get('upper_breakeven'))}.")
        bottom_tone = "green"
    elif branches:
        best = nearest_branch() or {}
        if ip.get("state") == "NEXT_SESSION" or ip.get("setup_type") == "NEXT_SESSION":
            bottom = (f"These are preparation levels for the next trading session. The nearest price to watch is "
                      f"{money(best.get('entry'))} for a {direction(best.get('side'))} idea; price has to reach it before the idea counts.")
        else:
            bottom = (f"No short-term entry yet. The nearest price to watch is {money(best.get('entry'))} for a "
                      f"{direction(best.get('side'))} idea; price has to reach it before the idea counts.")
        bottom_tone = "muted"
    elif opp and opp.get("status") == "RE_ARMED" and opp.get("entry") is not None:
        oside = str(opp.get("side") or "LONG").upper()
        bottom = (f"A patient {direction(oside)} entry is being watched near {money(opp.get('entry'))}. "
                  f"The planned exit if the trade goes wrong is {money(opp.get('stop'))} and the first target is {money(opp.get('target_1'))}.")
        bottom_tone = "cyan"
    elif ip.get("retest_entry") is not None:
        bottom = (f"No new entry yet. The better plan is to wait for a pullback near {money(ip.get('retest_entry'))} "
                  f"rather than chasing the current price.")
        bottom_tone = "muted"
    elif ip.get("state") == "ARMED" and ip.get("side"):
        side = str(ip.get("side") or "").upper()
        rvol = num(ip.get("rvol"))
        min_rvol = num((gate or {}).get("min_rvol"))
        move = "upward" if side == "LONG" else "downward"
        if rvol is not None and min_rvol is not None and rvol < min_rvol:
            bottom = (f"Price is trying to move {move}, but trading activity is only {rvol:.1f} times its typical level. "
                      f"The setup requires at least {min_rvol:.1f} times typical activity before acting.")
        else:
            bottom = f"Price is trying to move {move}, but it has not confirmed strongly enough yet."
        bottom_tone = "muted"
    elif ip.get("armed_entry") is not None:
        bottom = (f"No short-term trade yet. The system is waiting for price to reach {money(ip.get('armed_entry'))} "
                  f"before a {direction(ip.get('armed_side'))} idea becomes active.")
        bottom_tone = "muted"
    else:
        bottom = "No valid short-term trade is available right now. Doing nothing today is the plan."
        bottom_tone = "muted"
    out.append({"title": "Bottom line", "tag": "TODAY", "tone": bottom_tone, "text": bottom})

    context: List[str] = []
    close = num(swing.get("signal_close") or swing.get("pdc"))
    sma200 = num(swing.get("sma200"))
    if close is not None and sma200 is not None:
        if close < sma200:
            context.append(f"The bigger trend is still weak because the last daily close is below the long-term trend line at {money(sma200)}.")
        else:
            context.append(f"The bigger trend is supportive because the last daily close is above the long-term trend line at {money(sma200)}.")
    rsi2 = num(swing.get("rsi2"))
    if rsi2 is not None:
        if rsi2 >= 85.0:
            context.append("The recent bounce is stretched, so chasing upside is risky.")
        elif rsi2 <= 10.0:
            context.append("The recent drop is stretched, so panic selling is risky.")
    em_used = num(ip.get("em_used_pct"))
    em = st.get("em") or {}
    em_dollar = num(em.get("dollar")) if em.get("priced") else None
    day_open = num(st.get("day_open"))
    if em_used is not None and em_used >= 50.0 and em_dollar is not None and em_dollar > 0 and day_open is not None and spot:
        horizon_txt = "for the next session" if em.get("dte") == 1 else "for the rest of the day"
        moved = abs(spot - day_open)
        context.append(f"Price has moved {money(moved)} from today's open; options price in about {money(em_dollar)} {horizon_txt}.")
    if ip.get("setup_type") == "FAILED_BREAKDOWN":
        context.append("The first opening-range downside break failed and price reclaimed the breakdown level, so downside continuation is not confirmed.")
    elif ip.get("setup_type") == "FAILED_BREAKOUT":
        context.append("The first opening-range upside break failed and price fell back inside the range, so upside continuation is not confirmed.")
    cap_verdict = str((cap or {}).get("verdict") or "").upper()
    if (cap or {}).get("direction") == "LONG_BOUNCE":
        context.append("Buyers have stepped in strongly enough to allow a defined-risk bounce.")
    elif cap_verdict == "WAIT_BUYER_REJECTION":
        context.append("The market is stretched down, but buyers have not clearly defended the low yet.")
    elif cap_verdict == "NEUTRAL_OR_EARLY" and rsi2 is not None and rsi2 <= 50.0:
        context.append("There is no clear panic-selling-then-rebound pattern yet.")
    elif cap_verdict == "WAIT_OPEX_GAMMA_FLUSH":
        context.append("Monthly options settlement is distorting the close, so do not treat the move as a normal signal.")
    bias = ip.get("gex_bias")
    if bias == "EXPANSION_DOWN":
        context.append("The options market is positioned in a way that can make downward moves accelerate.")
    elif bias == "EXPANSION_UP":
        context.append("The options market is positioned in a way that can make upward moves accelerate.")
    elif bias == "PINNED":
        context.append("The options market is positioned in a way that favors sideways movement.")
    out.append({"title": "What is happening", "tag": "CONTEXT", "tone": "amber",
                "text": " ".join(context[:5]) if context else "There is not enough market context for a confident read yet."})

    vwap = num(st.get("vwap") or ip.get("vwap"))
    if branches:
        best = nearest_branch() or {}
        watch = f"Watch {money(best.get('entry'))}. That is the price that activates the idea, not an instruction to act early."
    elif vwap is not None and spot > 0:
        if spot < vwap:
            watch = (f"Watch {money(vwap)}. If {sym} gets back above it and holds, buyers are regaining control; "
                     "repeated failure there keeps the bounce weak.")
        else:
            watch = (f"Watch {money(vwap)}. Holding above it keeps buyers in control; "
                     "losing it weakens the intraday picture.")
    elif cap and cap.get("next_trigger"):
        watch = "Wait for a clear reclaim or rejection at the marked level before acting."
    else:
        watch = "Wait for price to reach a marked level; until then there is nothing to act on."
    out.append({"title": "What to watch", "tag": "NEXT", "tone": "cyan", "text": watch})

    for plan in condor_plans:
        if plan is triggered_condor or plan.get("state") not in ("TRIGGERED", "ARMED") or not priced_range(plan):
            continue
        co = plan.get("option") or {}
        multi_day = "14-45" in str(plan.get("horizon") or "")
        title = "Multi-day sideways plan" if multi_day else "Sideways plan"
        horizon = "multi-day " if multi_day else ""
        out.append({"title": title, "tag": "OPTIONS", "tone": "cyan",
                    "text": (f"The {horizon}sideways-market plan makes its most money if {sym} stays between "
                             f"{money(co.get('put_short_strike'))} and {money(co.get('call_short_strike'))}. "
                             f"At expiration, it starts losing money outside {money(co.get('lower_breakeven'))} to {money(co.get('upper_breakeven'))}; "
                             "it is not a bet on direction.")})

    if (branches and opp and opp.get("status") == "RE_ARMED"
            and num(opp.get("entry")) is not None and num(opp.get("stop")) is not None
            and num(opp.get("target_1")) is not None):
        oside = str(opp.get("side") or "LONG").upper()
        out.append({"title": "Patient plan", "tag": "30 DAYS", "tone": "purple",
                    "text": (f"A patient {direction(oside)} plan is also being watched near {money(opp.get('entry'))}. "
                             f"The planned exit if the trade goes wrong is {money(opp.get('stop'))}; "
                             f"the first target is {money(opp.get('target_1'))}.")})

    if (swing.get("state") == "TRIGGERED" and num(swing.get("entry")) is not None
            and num(swing.get("stop")) is not None and num(swing.get("target_1")) is not None):
        side = str(swing.get("side") or "").upper()
        txt = (f"The multi-day {direction(side)} plan came from a signal near {money(swing.get('entry'))}. "
               f"The planned exit if the trade goes wrong is {money(swing.get('stop'))}; "
               f"the first target is {money(swing.get('target_1'))}.")
        rr = num(swing.get("rr"))
        if rr and rr > 0:
            txt += f" The potential reward is about {rr:.1f} times the risk."
        if swing.get("entry_method") == "NEXT_OPEN":
            txt += " It is a next-open plan, not a reason to chase the current price."
        out.append({"title": "Multi-day plan", "tag": "14-45 DAYS", "tone": "purple", "text": txt})

    status = str((measurement or {}).get("status") or "").upper()
    if status == "MEASURED_NEGATIVE":
        proof = ("The main setup performed poorly in historical testing, so the system blocks standalone entries. "
                 "Treat the levels as reference only.")
        proof_tone = "rose"
    elif status == "MEASURED":
        proof = ("The main setup has passed the system's historical checks, but the levels are still conditional "
                 "rather than guaranteed.")
        proof_tone = "green"
    else:
        proof = ("The main setup does not yet have enough completed historical examples behind it. "
                 "Treat it as unproven rather than as a high-confidence signal.")
        proof_tone = "amber"
    out.append({"title": "Confidence", "tag": "PROOF", "tone": proof_tone, "text": proof})
    return out


def _plan_summary(sym: str, ip: Dict[str, Any], swing: Dict[str, Any],
                  st: Dict[str, Any], gate: Dict[str, Any],
                  opp: Optional[Dict[str, Any]] = None,
                  condor: Optional[Dict[str, Any]] = None,
                  spot_override: float = 0.0,
                  vol_ctx: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Technical read of the plan for the modal. Deterministic from the payload -- no model,
    so it can never invent a level that is not on the card."""
    out: List[Dict[str, Any]] = []
    bias = ip.get("gex_bias")
    flip_d = ip.get("flip_dist_pct")
    pw, cw = ip.get("put_wall"), ip.get("call_wall")
    spot = float(spot_override or st.get("last_close") or ip.get("pdc") or swing.get("pdc") or st.get("day_open") or 0.0)

    if bias == "EXPANSION_DOWN":
        txt = f"-GEX with spot {abs(float(flip_d or 0)):.1f}% below the flip: dealer hedging leans with downside moves."
    elif bias == "EXPANSION_UP":
        txt = f"-GEX with spot {abs(float(flip_d or 0)):.1f}% above the flip: dealer hedging leans with upside moves."
    elif bias == "PINNED":
        txt = "+GEX inside the walls: moves tend to fade back toward the middle, so breaks need volume."
    elif ip.get("gex_regime") == "LOW_CONFIDENCE":
        txt = "0DTE GEX sign is low-confidence (residual net gamma or spot near flip) — treat walls as levels, not directional dealer lean."
    else:
        txt = "GEX book unavailable or neutral — no dealer-flow lean to lean on today."
    if pw and spot and abs(spot - float(pw)) / spot < 0.005:
        txt += f" Spot is sitting on the {float(pw):g} put wall, so downside targets are already spent."
    if cw and spot and abs(float(cw) - spot) / spot < 0.005:
        txt += f" Spot is sitting on the {float(cw):g} call wall, so upside targets are spent."
    out.append({"title": "Dealer regime", "tag": bias or "UNKNOWN", "tone": "purple", "text": txt})

    branches = ip.get("branches") or []
    rejected = ip.get("rejected") or []
    if ip.get("state") == "TRIGGERED":
        txt = (f"{ip.get('setup_type', 'plan')} is live: {ip.get('side')} from ${float(ip.get('entry') or 0):.2f}, "
               f"stop ${float(ip.get('stop') or 0):.2f}, target ${float(ip.get('target_1') or 0):.2f} "
               f"({ip.get('rr')}R). {ip.get('why') or ''}")
    elif branches:
        parts = " · ".join(
            f"{b.get('label')} ${float(b.get('entry') or 0):.2f} -> ${float(b.get('target_1') or 0):.2f} ({b.get('rr')}R)"
            for b in sorted(branches, key=lambda b: abs(float(b.get("entry") or 0) - spot)))
        txt = (f"{len(branches)} conditional branch{'es' if len(branches) > 1 else ''} armed: {parts}. "
               "Nothing counts until price reaches a trigger.")
    else:
        txt = ip.get("why") or "No branch clears the R:R floor from these levels."
    if rejected:
        txt += f" {len(rejected)} branch{'es' if len(rejected) > 1 else ''} filtered: " + "; ".join(
            f"{r.get('label')} {r.get('rr')}R" for r in rejected[:2]) + "."
    out.append({"title": "Plan read", "tag": ip.get("state") or "WAIT", "tone": "cyan", "text": txt})

    em = st.get("em") or {}
    em_used = ip.get("em_used_pct")
    bits = []
    if em.get("priced") and em.get("dollar"):
        horizon_txt = "for the next session" if em.get("dte") == 1 else "for the rest of the day"
        day_open = st.get("day_open")
        if day_open and spot:
            moved = abs(spot - float(day_open))
            bits.append(f"moved ${moved:.2f} from the open; options price in ±${float(em['dollar']):.2f} {horizon_txt}")
        else:
            bits.append(f"options price in ±${float(em['dollar']):.2f} {horizon_txt}")
    if ip.get("em_priced") is False:
        bits.append("expected move unpriced (0DTE chain unavailable)")
    if swing.get("atr14"):
        bits.append(f"daily ATR ${float(swing['atr14']):.2f}")
    if swing.get("rsi2") is not None and swing.get("sma200"):
        side = "above" if float(swing.get("signal_close") or 0) > float(swing["sma200"]) else "below"
        bits.append(f"RSI(2) {swing['rsi2']:.0f} with price {side} the 200 SMA ${float(swing['sma200']):.2f}")
    vc = vol_ctx or {}
    if vc.get("vix") is not None:
        bits.append(f"VIX {float(vc['vix']):.2f}" + (f" ({vc['vix_band']})" if vc.get("vix_band") else ""))
    if vc.get("iv_rank") is not None or vc.get("hv30") is not None:
        vparts = []
        if vc.get("iv_rank") is not None:
            vparts.append(f"IVR {float(vc['iv_rank']):.0f}%")
        if vc.get("atm_iv_30d") is not None:
            vparts.append(f"IV30 {float(vc['atm_iv_30d']):.1f}%")
        if vc.get("hv30") is not None:
            vparts.append(f"HV30 {float(vc['hv30']):.1f}%")
        if vc.get("iv_hv_spread") is not None:
            vparts.append(f"IV-HV {float(vc['iv_hv_spread']):+.1f}pt ({vc.get('vrp_label') or 'FAIR'})")
        if vparts:
            bits.append(" / ".join(vparts))
    if vc.get("skew_25d_0dte") is not None:
        fdte = f"{int(vc['front_dte'])}DTE" if vc.get("front_dte") is not None else "0DTE"
        bits.append(f"{fdte} 25Δ skew {float(vc['skew_25d_0dte']):+.1f}pt")
    if vc.get("range_expanding"):
        bits.append("5m range expanding")
    out.append({"title": "Volatility & context", "tag": gate.get("code") or "SESSION", "tone": "amber",
                "text": "; ".join(bits) + "." if bits else "Volatility context unavailable."})

    if branches:
        todo = "Conditional triggers armed: " + "; ".join(
            f"{b.get('label')} — stop order ${float(b.get('entry') or 0):.2f}, "
            f"invalidation ${float(b.get('stop') or 0):.2f}, first target ${float(b.get('target_1') or 0):.2f}"
            for b in sorted(branches, key=lambda b: abs(float(b.get("entry") or 0) - spot)))
        todo += ". If price is between triggers, do nothing — that is the trade."
    elif opp and opp.get("status") == "RE_ARMED":
        todo = (f"Re-evaluated long: enter near ${float(opp['entry']):.2f}, stop ${float(opp['stop']):.2f}, "
                f"first target ${float(opp['target_1']):.2f} ({opp.get('rr')}R). The stop is at least one ATR away; "
                "size from the VIX tranche, not from conviction.")
    elif opp and opp.get("status") == "WAIT_FOR_LEVEL":
        todo = f"Wait for the re-evaluated level: {opp.get('why') or 'entry is wrong at this price, not the thesis'}."
    elif ip.get("state") == "BLOCKED":
        todo = f"Stand down: {gate.get('why') or 'outside the permitted entry window'}."
    else:
        todo = "No tradable level today. Leave the order book empty rather than forcing one."
    out.append({"title": "What to do", "tag": "ACTION", "tone": "green" if (branches or opp) else "muted", "text": todo})

    if opp and opp.get("structure"):
        o = opp.get("option") or {}
        legs = f"{o.get('long_strike'):g}/{o.get('short_strike'):g}" if o.get("long_strike") else "n/a"
        sh_n = int(opp.get("shares") or 0)
        sh_lbl = f"{sh_n} share" if sh_n == 1 else f"{sh_n} shares"
        size = (f"{opp.get('contracts')} contract(s), risk ${float(opp.get('risk_usd') or 0):,.0f}"
                if opp.get("contracts")
                else ("options-only cash index (no share fallback)" if sym in CASH_INDEX_PLANS
                      else f"{sh_lbl} (share fallback), risk ${float(opp.get('risk_usd') or 0):,.0f}"))
        tranche = f" inside the ${float(opp['tranche_usd']):,.0f} VIX tranche" if opp.get("tranche_usd") else ""
        priced = bool(o.get("priced"))
        pricing = (f"credit ${float(o['mid_credit']):.2f}" if o.get("mid_credit")
                   else f"debit ${float(o.get('mid_debit') or 0):.2f}") if priced else "legs unpriced, not a ticket"
        max_loss = f", max loss ${float(o.get('max_loss') or 0):,.0f}" if priced else ""
        out.append({"title": "Trade the engine would take", "tag": opp.get("structure") or "SHARES", "tone": "cyan",
                    "text": f"{opp.get('structure')} {legs} {o.get('expiration') or ''} — {pricing}{max_loss}. Size {size}{tranche}."})
    elif opp and opp.get("entry"):
        if sym in CASH_INDEX_PLANS:
            out.append({"title": "Trade the engine would take", "tag": "OPTIONS ONLY (unpriced)", "tone": "cyan",
                        "text": (f"Options-only cash index (no share fallback). Reference near ${float(opp['entry']):.2f}, "
                                 f"stop ${float(opp['stop']):.2f}, T1 ${float(opp['target_1']):.2f} ({opp.get('rr')}R); "
                                 "option legs unavailable, not a fabricated spread quote.")})
        else:
            size = f"{opp.get('shares') or 0} shares" if opp.get("shares") else "0 shares"
            out.append({"title": "Trade the engine would take", "tag": "SHARES (options unpriced)", "tone": "cyan",
                        "text": (f"Buy {size} near ${float(opp['entry']):.2f}, stop ${float(opp['stop']):.2f}, "
                                 f"T1 ${float(opp['target_1']):.2f} ({opp.get('rr')}R), risk ${float(opp.get('risk_usd') or 0):,.0f}. "
                                 "Option legs unavailable; this is the share-expression fallback, not a fabricated spread quote.")})
    if condor and condor.get("state") in ("TRIGGERED", "ARMED"):
        co = condor.get("option") or {}
        if co.get("priced"):
            cts = condor.get("contracts")
            sz = f" · {cts} contract(s), risk ${float(condor.get('risk_usd') or 0):,.0f}" if cts is not None else ""
            out.append({
                "title": f"{condor.get('horizon', '0DTE')} Iron Condor",
                "tag": condor["state"],
                "tone": "green" if condor["state"] == "TRIGGERED" else "amber",
                "text": (f"IRON_CONDOR {co.get('legs_label')} ({co.get('expiration')}) — credit ${float(co['mid_credit']):.2f}, "
                         f"max profit ${float(co['max_profit']):.0f}, max loss ${float(co['max_loss']):.0f}, "
                         f"BE ${float(co['lower_breakeven']):.2f}–${float(co['upper_breakeven']):.2f}{sz}. "
                         f"Exit at 50% credit (${float(co['take_profit_debit']):.2f}) or flat by 15:30 ET."),
            })
    return out


def _capitulation_state(sym: str, st: Dict[str, Any], swing: Dict[str, Any],
                        gate: Dict[str, Any], gx: Dict[str, Any],
                        now: Optional[datetime] = None) -> Dict[str, Any]:
    """Two-stage exhaustion read: climax alone is not a bounce.

    CLIMAX: RSI2 <= 10, RVOL >= 1.5, close in bottom 20% of today's range.
    REJECTION: price must reclaim >= 40% of the range with a rising 15m trend.
    OpEx MOC flush is a separate wait state, never a buy signal.
    """
    rsi2 = swing.get("rsi2")
    rvol = st.get("rvol") or 0.0
    pos = st.get("range_pos_pct")
    trend = st.get("trend_15m")
    vwap = st.get("vwap")
    lod = st.get("lod")
    put_wall = gx.get("put_wall")
    base = {"rsi2": rsi2, "rvol": rvol, "range_pos_pct": pos,
            "vwap": vwap, "lod": lod, "put_wall": put_wall}

    now_et = _as_et(now)
    hm = now_et.hour * 60 + now_et.minute
    rsi2_s = f"{float(rsi2):.0f}" if rsi2 is not None else "n/a"
    rvol_s = f"{float(rvol):.1f}x" if rvol else "n/a"
    pos_s = f"{float(pos):.1f}" if pos is not None else "n/a"
    vwap_s = f"${float(vwap):.2f}" if vwap else None
    lod_s = f"${float(lod):.2f}" if lod else None
    if gate.get("code") == "OPEX_FLUSH" or (gate.get("is_monthly_opex") and 885 <= hm < 950 and pos is not None and pos < 35.0):
        return {**base, "verdict": "WAIT_OPEX_GAMMA_FLUSH", "direction": "WAIT",
                "next_trigger": "after 15:53 ET or next-session 09:45 OR+VWAP reclaim",
                "why": "Monthly OpEx MOC flush in progress; do not buy the close into settlement."}
    if pos is not None and pos < 20.0:
        return {**base, "verdict": "WAIT_BUYER_REJECTION", "direction": "WAIT",
                "next_trigger": (f"5m higher-high holding above {lod_s} then reclaim VWAP {vwap_s}"
                                 if vwap_s and lod_s else "5m higher-high and hold above the day low"),
                "why": (f"RSI2={rsi2_s}, RVOL={rvol_s}, range position {pos_s}% — stretched, but no buyer rejection yet. "
                        "A low print is not capitulation confirmation.")}
    if (rsi2 is not None and rsi2 <= 10.0 and rvol >= 1.5 and pos is not None and pos >= 40.0
            and trend in ("UP", "FLAT")):
        return {**base, "verdict": "EXHAUSTION_CONFIRMED", "direction": "LONG_BOUNCE",
                "next_trigger": (f"hold above {lod_s}; invalidation below {lod_s}"
                                 if lod_s else "hold above the day low; a new low invalidates"),
                "why": (f"RSI2={rsi2_s}, RVOL={rvol_s}, and buyers lifted price to {pos_s}% of range. "
                        "Bounce is allowed only as a defined-risk spread, never a naked 0DTE call.")}
    return {**base, "verdict": "NEUTRAL_OR_EARLY", "direction": "WAIT",
            "next_trigger": f"reclaim VWAP {vwap_s}" if vwap_s else "wait for structure",
            "why": (f"RSI2={rsi2_s}, range position {pos_s}% — no climax-plus-rejection combination yet."
                    if pos is not None else
                    f"RSI2={rsi2_s} — no climax-plus-rejection combination yet.")}


def get_index_setup(sym: str, spot: float = 0.0, now: Optional[datetime] = None,
                    force: bool = False, gex: Optional[Dict[str, Any]] = None,
                    swing_gex: Optional[Dict[str, Any]] = None,
                    vix: Optional[float] = None, equity: Optional[float] = None,
                    dry_powder: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Full index structure + intraday/condor/swing plans for one Big 4 ETF. `gex` is the
    resolved 0-1 DTE profile {regime, gamma_flip, call_wall, put_wall}; `swing_gex` is the <=45 DTE profile."""
    sym = str(sym or "").upper().strip()
    if sym not in INDEX_PLAN_SYMBOLS:
        return None
    now = _as_et(now)
    st = _structure(sym, now, spot, force=force)
    gate = timing_gate(now, st.get("trend_15m"), bool(st.get("vol_expanding")), st.get("range_pos_pct"))
    rth_open = _is_rth(now)
    swing = _swing_plan(sym, spot, now, rth_open, st)
    if gex is None or swing_gex is None:
        try:
            from src.data.gex import fetch_gex
            from src.data.etf_flow_engine import _resolve_gex_profile

            raw_gex = fetch_gex(sym)
            if gex is None:
                reg, flip, cw, pw, _ = _resolve_gex_profile(raw_gex, prefer_intraday=True)
                gex = {"regime": reg, "gamma_flip": flip, "call_wall": cw, "put_wall": pw}
            if swing_gex is None:
                sreg, sflip, scw, spw, _ = _resolve_gex_profile(raw_gex, prefer_intraday=False)
                swing_gex = {"regime": sreg, "gamma_flip": sflip, "call_wall": scw, "put_wall": spw}
        except Exception:
            pass
    ivr = swing.get("iv_rank") if "iv_rank" in swing else _ivr(sym)
    intraday = attach_measurement(_intraday_plan(sym, spot, st, gate, gex, iv_rank=ivr, swing=swing,
                                                 rth_open=rth_open, swing_gex=swing_gex), sym=sym)
    condor_0dte = attach_measurement(_condor_0dte_plan(sym, spot, now, st, gate, gex, iv_rank=ivr,
                                                       vix=vix, equity=equity, dry_powder=dry_powder), sym=sym)
    swing = attach_measurement(swing, sym=sym)
    swing_condor = attach_measurement(_swing_condor_plan(sym, spot, now, swing, swing_gex or gex,
                                                         vix=vix, equity=equity, dry_powder=dry_powder), sym=sym)
    # Headline modal measurement summarizes the primary active/measured lane (never hardcoded UNMEASURED)
    primary_plan = next(
        (p for p in (swing_condor, swing, condor_0dte, intraday)
         if isinstance(p, dict) and p.get("state") in ("TRIGGERED", "ARMED") and p.get("measured")),
        next(
            (p for p in (intraday, condor_0dte, swing_condor, swing)
             if isinstance(p, dict) and p.get("state") in ("TRIGGERED", "ARMED") and p.get("measurement")),
            intraday,
        ),
    )
    top_meas = (primary_plan or {}).get("measurement") or {"status": "FORWARD_LOG", "badge": "FWD LOG · n<200"}
    out: Dict[str, Any] = {
        "symbol": sym,
        "measured": bool((primary_plan or {}).get("measured")),
        "measurement": top_meas,
        "asof_et": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session": st.get("session", "CLOSED"),
        "spot": round(float(spot or 0.0), 2),
        "vwap": st.get("vwap"),
        "or_high": st.get("or_high"), "or_low": st.get("or_low"),
        "or_defined": bool(st.get("or_defined")),
        "or_event": st.get("or_event"),
        "hod": st.get("hod"), "lod": st.get("lod"),
        "day_open": st.get("day_open"),
        "rvol": st.get("rvol"),
        "bar_rvol": st.get("bar_rvol"),
        "breakout_rvol": st.get("breakout_rvol"),
        "long_impulse_rvol": st.get("long_impulse_rvol"),
        "short_impulse_rvol": st.get("short_impulse_rvol"),
        "rvol_baseline_sessions": st.get("rvol_baseline_sessions"),
        "volume_bars": st.get("volume_bars"),
        "trend_15m": st.get("trend_15m"),
        "vol_expanding": bool(st.get("vol_expanding")),
        "range_expanding": bool(st.get("range_expanding")),
        "em": st.get("em"),
        "iv_rank": ivr,
        "timing_gate": gate,
        "intraday_plan": intraday,
        "condor_plan": condor_0dte,
        "swing_plan": swing,
        "swing_condor": swing_condor,
        "structure": swing.get("structure"),
        "pdh": swing.get("pdh"), "pdl": swing.get("pdl"), "pdc": swing.get("pdc"),
    }
    # Priced, validated multi-leg candidates (vertical / broken-wing butterfly) for an armed or triggered
    # directional plan; recorded to the structure ledger and scored forward. Fail-soft, never a gate.
    try:
        ip_c = intraday or {}
        bias = {"LONG": "BULL", "SHORT": "BEAR"}.get(str(ip_c.get("side") or ip_c.get("armed_side") or "").upper())
        em_d = float(((st.get("em") or {}).get("dollar")) or 0.0)
        # A lane the replay proved negative is held at ARMED + blocked_by_measurement: never suggest structures for it.
        if bias and ip_c.get("state") in ("TRIGGERED", "ARMED") and not ip_c.get("blocked_by_measurement") and em_d > 0:
            from src.tracking.structure_ledger import suggest_and_record

            gx_i = _gex_bias(spot, gex)
            out["option_candidates"] = suggest_and_record(
                sym, bias, float(spot or 0.0), em_d,
                ctx={"rule": intraday.get("rule"), "gex_regime": gx_i["regime"],
                     "gex_confidence": "LOW" if gx_i["regime"] == "LOW_CONFIDENCE" else "OK"})
    except Exception as e:
        logger.debug(f"[{sym}] option candidates skipped: {e}")
    # The engine synthesises the trade itself: re-evaluated levels + IVR-appropriate structure + size.
    try:
        out["opportunity"] = build_index_opportunity(
            sym, out, ivr=ivr, vix=vix, equity=equity, dry_powder=dry_powder)
    except Exception as e:
        logger.debug(f"[{sym}] opportunity synthesis failed: {e}")
        out["opportunity"] = None
    sw_exp = ((out.get("opportunity") or {}).get("option") or {}).get("expiration") or (
        (swing.get("option") or {}).get("expiration")
    )
    out["vol_context"] = _vol_context(sym, st, ivr, vix, swing_exp=sw_exp, spot=out["spot"])
    out["active_trades"] = _collect_active_trades(
        sym, out["spot"], intraday, condor_0dte, swing, swing_condor, out.get("opportunity")
    )
    out["capitulation"] = _capitulation_state(sym, st, swing, gate, gex or {}, now=now)
    out["plain_summary"] = _plain_english_summary(sym, intraday, swing, st, out["capitulation"],
                                                  out.get("opportunity"), condor_0dte, top_meas,
                                                  spot_override=out["spot"], gate=gate,
                                                  swing_condor=swing_condor)
    out["ai_summary"] = _plan_summary(sym, intraday, swing, st, gate, out.get("opportunity"), condor_0dte,
                                      spot_override=out["spot"], vol_ctx=out["vol_context"])
    cap = out["capitulation"]
    out["ai_summary"].append({"title": "Capitulation read", "tag": cap["verdict"],
                              "tone": "green" if cap["direction"] == "LONG_BOUNCE" else "amber",
                              "text": f"{cap['why']} Next: {cap['next_trigger']}."})
    return out


def _playbook_text(sym: str, plan: Dict[str, Any]) -> str:
    parts = [
        f"Index Engine {plan.get('rule')} ({'MEASURED' if plan.get('measured') else 'UNMEASURED'})",
        f"Side: {plan.get('side')} | Entry: {plan.get('entry')} | Stop: {plan.get('stop')} | Target: {plan.get('target_1')}",
        f"R:R {plan.get('rr')} | RVOL {plan.get('rvol') or 'n/a'} | {plan.get('horizon')}",
    ]
    opt = plan.get("option") or {}
    if opt.get("priced"):
        if opt.get("structure") == "IRON_CONDOR":
            legs = opt.get("legs_label") or (
                f"{opt.get('put_long_strike'):g}/{opt.get('put_short_strike'):g}P · "
                f"{opt.get('call_short_strike'):g}/{opt.get('call_long_strike'):g}C"
            )
            parts.append(f"IRON_CONDOR {opt.get('expiration')} {legs} credit ${opt.get('mid_credit', 0):.2f} "
                         f"max loss ${opt.get('max_loss') or 0:.0f}")
        else:
            legs = f"{opt.get('long_strike') or opt.get('strike'):g}"
            if opt.get("short_strike"):
                legs += f"/{opt['short_strike']:g}"
            parts.append(f"{opt.get('structure')} {opt.get('expiration')} {legs} "
                         f"max loss ${opt.get('cost_usd') or opt.get('max_loss') or 0:.0f}")
    parts.append(plan.get("why") or "")
    return " | ".join(p for p in parts if p)


def _swing_ticket(sym: str, plan: Dict[str, Any], today: str) -> Optional[Dict[str, Any]]:
    """NEXT_OPEN option-spread ticket for a MEASURED index swing trigger."""
    from src.logic.order_ticket import _add_sessions

    opt = plan.get("option") or {}
    if not opt.get("priced"):
        return None
    side = plan.get("side")
    stop, t1, entry = float(plan["stop"]), float(plan["target_1"]), float(plan["entry"])
    d = date.fromisoformat(today)
    cancel = (f"next open at or above {stop} or at or below {t1}" if side == "SHORT"
              else f"next open at or below {stop} or at or above {t1}")
    return {
        "ticker": sym, "date": today, "plan_date": today,
        "side": "SELL" if side == "SHORT" else "BUY",
        "entry_method": "NEXT_OPEN",
        "order_type": f"NEXT OPEN ({cancel})",
        "limit_price": entry, "max_chase_price": t1 if side == "LONG" else stop,
        "qty": 1, "stop": stop, "target_1": t1, "target_2": None,
        "signal_close": entry,
        "rr_at_market": plan["rr"], "rr_at_limit": plan["rr"],
        "risk_usd": round(float(opt["cost_usd"]), 2),
        "option_alternative": opt, "option_dropped": None,
        "play": "OPTION_SPREAD",
        "exit_by": str(_add_sessions(d, 21)), "horizon_bars": 21,
        "good_til": str(_add_sessions(d, 1)),
        "cancel_if": cancel,
        "lane": plan["rule"], "levels_source": "index_measured",
        "verdict": "MEASURED", "paper": True,
    }


def dispatch_signals(sym: str, setup: Dict[str, Any]) -> None:
    """Side effects on TRIGGERED index plans: cockpit alert row + forward log, and for a
    MEASURED swing trigger a persisted spread ticket + one ENTRY push. Idempotent per
    (symbol, rule, side, day) via in-process _FIRED plus the alert message_id."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    for plan in (setup.get("intraday_plan"), setup.get("condor_plan"),
                 setup.get("swing_plan"), setup.get("swing_condor")):
        if not plan or plan.get("state") != "TRIGGERED" or not plan.get("rule"):
            continue
        side = str(plan.get("side") or "LONG").upper()
        stype = str(plan.get("setup_type") or "")
        key = (sym, plan["rule"], stype, side, today)
        if key in _FIRED:
            continue
        try:
            _dispatch_one(sym, today, setup, plan)
            _FIRED.add(key)
        except Exception as e:
            logger.warning(f"[{sym}] index signal dispatch failed for {plan['rule']}: {e}")


def _dispatch_one(sym: str, today: str, setup: Dict[str, Any], plan: Dict[str, Any]) -> None:
    from src.tracking.alert_db import record_alert, update_alert_llm
    from src.tracking.forward_log import record_forward_observation

    side = str(plan.get("side") or "LONG").upper()
    measured = bool(plan.get("measured"))
    playbook = _playbook_text(sym, plan)
    stype = str(plan.get("setup_type") or "")
    mid = f"idxeng-{sym}-{plan['rule']}{'-' + stype if stype else ''}-{side}-{today}"
    action_lbl = "CONDOR" if side == "CONDOR" else ("LONG" if side == "LONG" else "SHORT")
    if record_alert({
        "symbol": sym,
        "action": action_lbl,
        "strategy": ALERT_STRATEGY,
        "timestamp": datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"),
        "alert_price": plan.get("entry"),
        "market_price": setup.get("spot"),
        "event": f"{plan['rule']} trigger",
        "setup": plan["rule"],
        "verdict": "MEASURED" if measured else "UNMEASURED",
        "score": plan.get("conviction") or 4,
        "message_id": mid,
    }) is not False:
        update_alert_llm(mid, f"{'MEASURED' if measured else 'UNMEASURED'} INDEX ENGINE", playbook)

    # Always record triggered priced index setups into SQLite `suggested_trades_audit` + forward log
    already_audited = False
    try:
        from src.tracking.suggested_trades_auditor import index_trade_already_audited, record_index_trade_to_audit
        already_audited = index_trade_already_audited(sym, today, plan)
        record_index_trade_to_audit(sym, today, setup, plan)
    except Exception as e_aud:
        logger.debug(f"[{sym}] index audit DB write skipped: {e_aud}")

    obs_bucket = (
        plan["rule"] if plan.get("rule") in ("INDEX_0DTE_CONDOR", "INDEX_SWING_CONDOR")
        else ("INDEX_INTRADAY_STRUCT" if plan.get("horizon") == "0-2 DTE" else "INDEX_SWING_UNMEASURED")
    )
    # Condor lanes are scored from the audit row (the first-trigger snapshot). A re-dispatch after a restart or a
    # ledger reset would otherwise log a LATER plan with different strikes for the same ticker-day.
    if already_audited and obs_bucket in ("INDEX_0DTE_CONDOR", "INDEX_SWING_CONDOR"):
        logger.debug(f"[{sym}] {obs_bucket} already audited today; not logging a diverging forward observation")
    else:
        try:
            record_forward_observation(obs_bucket, sym, plan)
        except Exception as e_fwd:
            logger.warning(f"[{sym}] forward observation for {obs_bucket} failed: {e_fwd}")

    if measured and plan.get("horizon") == "14-45 DTE" and side != "CONDOR":
        ticket = _swing_ticket(sym, plan, today)
        if ticket:
            from src.logic.order_ticket import persist_ticket, ticket_text

            persist_ticket(ticket)
            try:
                from src.tracking.notify import notify

                notify("ENTRY", f"{sym} index swing ticket ({plan['rule']})", ticket_text(ticket),
                       dedupe_key=f"idxswing:{sym}:{plan['rule']}:{today}")
            except Exception as e:
                logger.warning(f"[{sym}] index ticket notify failed: {e}")
            return
    if measured and (plan.get("horizon") in ("0-2 DTE", "0DTE", "1DTE", "2DTE") or plan.get("rule") == "INDEX_0DTE_CONDOR"):
        try:
            from src.tracking.notify import notify

            notify("ENTRY", f"{sym} index intraday trigger ({plan['rule']})", playbook,
                   dedupe_key=f"idxintra:{sym}:{plan['rule']}:{today}")
        except Exception as e:
            logger.warning(f"[{sym}] index intraday notify failed: {e}")
