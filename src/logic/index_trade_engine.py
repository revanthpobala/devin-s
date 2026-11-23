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
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src import config

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

INDEX_ETFS = ("SPY", "QQQ", "IWM", "SMH")

STRUCT_TTL_SEC = 30.0
DAILY_TTL_SEC = 600.0
IVR_TTL_SEC = 600.0
EXPIRY_TTL_SEC = 600.0
LABELS_TTL_SEC = 60.0

MIN_RVOL = 1.2
MIDDAY_MIN_RVOL = 1.5   # 11:00-14:45 ET quality floor (skills/execution_timing_gates.md rule 4.1 proxy for score>=85)
MIDDAY_MIN_RR = 2.0
MIN_RR = 1.5
MIN_STOP_PCT = 0.0015   # stop must be at least ~0.15% away from entry to be a real level

RULE_LABELS_PATH = config.BASE_DIR / "data" / "research" / "index_rule_labels.json"
ALERT_STRATEGY = "Index Engine"

_STRUCT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_DAILY_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_IVR_CACHE: Dict[str, Tuple[float, Optional[float]]] = {}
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
    """(today's RTH 5m bars, previous session's RTH 5m bars), oldest first."""
    from src.clients.schwab_client import get_intraday_candles
    from src.tracking.candle_service import _normalize_intraday

    raw = _normalize_intraday(get_intraday_candles(sym, frequency=5, lookback_bars=200))
    today_bars = [b for b in raw if b["date"] == today_str and b["session"] == "RTH"]
    prev_day = max((d for d in {b["date"] for b in raw} if d and d < today_str), default=None)
    prev_bars = [b for b in raw if b["date"] == prev_day and b["session"] == "RTH"] if prev_day else []
    return today_bars, prev_bars


def _yf_daily_bars(sym: str) -> List[Dict[str, Any]]:
    """Last-resort daily bars (same source the research studies use) when Schwab/CSV are down."""
    try:
        import yfinance as yf

        df = yf.download(sym, period="2y", interval="1d", progress=False, auto_adjust=False)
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
    """Drop unfinalized/placeholder candles (providers return today's bar with a 0/NaN close)."""
    out: List[Dict[str, Any]] = []
    for b in bars or []:
        try:
            c, h, lo = float(b.get("close")), float(b.get("high")), float(b.get("low"))
        except (TypeError, ValueError):
            continue
        if c > 0 and h > 0 and lo > 0 and c == c and h == h and lo == lo:
            out.append(b)
    return out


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
            val = (metrics.get(s) or {}).get("iv_rank")
            if val is not None:
                _IVR_CACHE[s] = (stamp, float(val))
            elif s in _IVR_CACHE and _IVR_CACHE[s][1] is not None:
                # Retain last known IVR on transient provider failure; back off 45s before retrying.
                _IVR_CACHE[s] = (stamp - IVR_TTL_SEC + 45.0, _IVR_CACHE[s][1])
            else:
                _IVR_CACHE[s] = (stamp, None)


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


def _session_em(sym: str, spot: float, anchor: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Live 0DTE/1DTE ATM straddle expected move; session [low, high] anchored to day_open."""
    if spot <= 0:
        return None
    base_px = anchor if (anchor and anchor > 0) else spot
    try:
        from src.clients.options_client import get_option_expiries, get_option_legs

        exps = get_option_expiries(sym, 0, 1)
        if not exps:
            return None
        exp = exps[0]
        legs = get_option_legs(sym, exp)
        if not legs or not legs.get("legs"):
            return {"expiration": exp, "dte": None, "priced": False}
        strikes = sorted({k for (cp, k) in legs["legs"]})
        if not strikes:
            return {"expiration": exp, "dte": legs.get("dte"), "priced": False}
        atm = min(strikes, key=lambda k: abs(k - spot))
        cm = (legs["legs"].get(("C", atm)) or {}).get("mid") or 0.0
        pm = (legs["legs"].get(("P", atm)) or {}).get("mid") or 0.0
        if cm <= 0 or pm <= 0:
            return {"expiration": exp, "dte": legs.get("dte"), "strike": atm, "priced": False}
        em = round(cm + pm, 2)
        return {
            "expiration": exp, "dte": legs.get("dte"), "strike": atm, "priced": True,
            "dollar": em, "anchor": round(base_px, 2),
            "low": round(base_px - em, 2), "high": round(base_px + em, 2),
            "call_mid": cm, "put_mid": pm,
        }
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


# ---------------------------------------------------------------- structure

def _structure(sym: str, now: datetime, spot: float, force: bool = False) -> Dict[str, Any]:
    """5m session structure (30s cache): VWAP, 15m OR, HOD/LOD, RVOL, 15m trend, session EM."""
    hit = _STRUCT_CACHE.get(sym)
    if hit and not force and (time.time() - hit[0]) < STRUCT_TTL_SEC:
        return hit[1]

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
        st["session_volume"] = int(sum(b["volume"] for b in today_bars))
        or_bars = today_bars[:3]  # 09:30, 09:35, 09:40 -> OR defined at 09:45 ET
        st["or_defined"] = len(or_bars) >= 3
        st["or_high"] = round(max(b["high"] for b in or_bars), 4) if or_bars else None
        st["or_low"] = round(min(b["low"] for b in or_bars), 4) if or_bars else None

        n = len(today_bars)
        prev_same = prev_bars[:n]
        prev_vol = sum(b["volume"] for b in prev_same)
        if prev_same and prev_vol > 0:
            st["rvol"] = round(st["session_volume"] / prev_vol, 2)

        closes = [b["close"] for b in today_bars]
        if len(closes) >= 4 and st.get("vwap"):
            drift = closes[-1] - closes[-4]
            if drift > 0 and closes[-1] > st["vwap"]:
                st["trend_15m"] = "UP"
            elif drift < 0 and closes[-1] < st["vwap"]:
                st["trend_15m"] = "DOWN"
            else:
                st["trend_15m"] = "FLAT"
        if len(today_bars) >= 6:
            recent = sum(b["volume"] for b in today_bars[-6:-1]) / 5.0
            st["vol_expanding"] = bool(recent > 0 and today_bars[-1]["volume"] > 1.2 * recent)
        st["session"] = "RTH"
        st["session_date"] = today_str
    elif hit and hit[1].get("session_date") == today_str and hit[1].get("or_high"):
        # Preserve same-day RTH structure across transient 5m bar timeouts instead of wiping OR/VWAP
        for k in ("vwap", "day_open", "hod", "lod", "last_close", "session_volume", "or_defined",
                  "or_high", "or_low", "rvol", "trend_15m", "vol_expanding", "session", "session_date"):
            if k in hit[1]:
                st[k] = hit[1][k]

    try:
        st["em"] = _session_em(sym, spot, anchor=st.get("day_open"))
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
    is_opex = _is_monthly_opex(now_et.date())
    base = {"min_rvol": MIN_RVOL, "min_rr": MIN_RR, "is_monthly_opex": is_opex}
    if now_et.weekday() >= 5:
        return {**base, "code": "CLOSED", "label": "Weekend", "allowed": False,
                "why": "Market closed (weekend)"}
    hm = now_et.hour * 60 + now_et.minute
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
    hm = now_et.hour * 60 + now_et.minute
    return now_et.weekday() < 5 and 570 <= hm < 960


def _next_session_plan(sym: str, spot: float, st: Dict[str, Any], gx: Dict[str, Any],
                       swing: Dict[str, Any], gate: Dict[str, Any], rth_open: bool) -> Dict[str, Any]:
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
    bias = gx.get("bias")

    def _target(side: str, entry: float, wall: Optional[float]) -> Tuple[Optional[float], str]:
        """Wall when it has room to be a real target, else an honest 1.5 ATR volatility projection."""
        if wall is not None:
            w = float(wall)
            if abs(w - entry) >= float(atr) * 0.5 and (w - entry) * (1 if side == "LONG" else -1) > 0:
                return w, "wall"
        proj = entry + 1.5 * float(atr) if side == "LONG" else entry - 1.5 * float(atr)
        return proj, "1.5ATR"

    def _add(label: str, side: str, entry: float, stop: float, wall: Optional[float], note: str) -> None:
        if entry is None or stop is None:
            return
        t1, kind = _target(side, entry, wall)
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
            out["rejected"].append({**row, "reason": f"R:R {rr} < {min_rr} floor"})
            return
        out["branches"].append({**row, "why": f"{note}; target {kind}" if kind == "1.5ATR" else note})

    # 1. Fade the retest of last session's VWAP (target: put wall when it has room, else 1.5 ATR)
    if vwap and float(vwap) > float(pdc):
        _add("SHORT RETEST", "SHORT", float(vwap), float(pdh) + buf, pw,
             f"fade retest of VWAP ${float(vwap):.2f}; invalidation above PDH ${float(pdh):.2f}"
             + (f"; target put wall ${float(pw):g}" if pw else ""))
    # 2. Breakdown continuation through last session's low
    _add("SHORT BREAKDOWN", "SHORT", float(pdl) - buf, float(pdl) + buf, pw,
         f"break below PDL ${float(pdl):.2f}; fail-back stop above it"
         + (f"; target put wall ${float(pw):g}" if pw else ""))
    # 3. Reclaim of last session's high (counter-regime note when dealers are in -GEX downside)
    note = f"reclaim above PDH ${float(pdh):.2f}" + (f"; target call wall ${float(cw):g}" if cw else "")
    if bias == "EXPANSION_DOWN":
        note += "; counter-regime (-GEX downside tailwind)"
    _add("LONG RECLAIM", "LONG", float(pdh) + buf, float(pdh) - buf, cw, note)
    if not out["branches"]:
        out["why"] = (f"No next-session branch clears {min_rr}R from PDC ${float(pdc):.2f} "
                      f"(PDH ${float(pdh):.2f} / PDL ${float(pdl):.2f}, walls {pw}/{cw})")
    return out

def _intraday_plan(sym: str, spot: float, st: Dict[str, Any], gate: Dict[str, Any],
                   gex: Optional[Dict[str, Any]] = None, iv_rank: Optional[float] = None,
                   swing: Optional[Dict[str, Any]] = None, rth_open: bool = False) -> Dict[str, Any]:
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
        "rvol": st.get("rvol"), "time_box": "Flat by 15:45 ET",
        "gex_bias": gx["bias"], "gamma_flip": gx["gamma_flip"],
        "call_wall": gx["call_wall"], "put_wall": gx["put_wall"],
        "kalshi_odds": kalshi_odds,
        "flip_dist_pct": gx["flip_dist_pct"], "em_used_pct": em_used_pct,
    }
    if not gate["allowed"]:
        if gate["code"] in ("CUTOFF", "PRE_MARKET", "CLOSED") and swing:
            return {**base, **_next_session_plan(sym, spot, st, gx, swing, gate, rth_open)}
        if gate["code"] == "OR_FORMING" and not st.get("or_defined"):
            return {**base, "why": "15m Opening Range still forming"}
        return {**base, "state": "BLOCKED", "gate_code": gate["code"], "why": gate["why"]}
    if not st.get("or_defined"):
        return {**base, "why": "5m session bars unavailable"}

    vwap, orh, orl = st.get("vwap"), st.get("or_high"), st.get("or_low")
    if vwap is None or not orh or not orl or orl >= orh:
        return {**base, "why": "OR / VWAP structure unavailable"}

    or_mid = (orh + orl) / 2.0
    or_width = orh - orl
    rvol = st.get("rvol")
    exp = em.get("expiration")
    base.update({"trigger_long": orh, "trigger_short": orl})

    # 1. Inside Opening Range: check +GEX Pinned Wall Fade, else pre-arm conditional OR break
    if orl < spot <= orh:
        pw, cw = gx.get("put_wall"), gx.get("call_wall")
        if gx["bias"] == "PINNED" and rvol is not None and rvol >= gate["min_rvol"]:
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
        fav = gx["tailwind"] if gx["tailwind"] in ("LONG", "SHORT") else ("LONG" if spot >= or_mid else "SHORT")
        trig = round(orh if fav == "LONG" else orl, 2)
        p_stop = round(min(vwap, or_mid) if fav == "LONG" else max(vwap, or_mid), 2)
        p_risk = (trig - p_stop) if fav == "LONG" else (p_stop - trig)
        preview: Dict[str, Any] = {"setup_type": "OR_BREAK_ARMED", "armed_side": fav, "armed_entry": trig}
        if p_risk >= MIN_STOP_PCT * trig:
            p_raw = trig + 2.0 * p_risk if fav == "LONG" else trig - 2.0 * p_risk
            p_t1, _ = _cap_t1(fav, trig, p_raw, em, gx)
            p_rr = round(((p_t1 - trig) if fav == "LONG" else (trig - p_t1)) / p_risk, 2)
            if p_rr >= gate["min_rr"]:
                preview.update({"stop": p_stop, "target_1": p_t1, "rr": p_rr})
        return {**base, **preview, "state": "ARMED",
                "why": f"Inside OR ${orl:.2f}-${orh:.2f}; armed {fav} break {'above' if fav == 'LONG' else 'below'} ${trig:.2f} on RVOL >= {gate['min_rvol']}x"}

    # 2. Outside Opening Range: require RVOL + VWAP alignment
    side = "LONG" if spot > orh else "SHORT"
    base["side"] = side
    if rvol is None:
        return {**base, "state": "ARMED", "why": f"OR {side} cross but prior-day RVOL baseline unavailable"}
    if rvol < gate["min_rvol"]:
        return {**base, "state": "ARMED",
                "why": f"OR {side} cross on weak tape: RVOL {rvol:.1f}x < {gate['min_rvol']}x required"}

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
            "why": f"{why_prefix}; wait for retest near ${retest:.2f} (stop ${r_stop:.2f}, T1 ${r_t1:.2f})",
        }

    # 4. Actionable OR Breakout inside chase band & session EM
    entry = round(spot, 2)
    stop = round(min(vwap, or_mid), 2) if side == "LONG" else round(max(vwap, or_mid), 2)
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
        "stop": stop, "target_1": t1, "rr": rr,
        "wall_capped": wall_capped,
        "em_low": em.get("low"), "em_high": em.get("high"),
        "em_dollar": em.get("dollar"), "em_priced": bool(em.get("priced")),
        "option": option,
        "why": (f"OR {side} break on RVOL {rvol:.1f}x + VWAP "
                f"{'above' if side == 'LONG' else 'below'} confirmation"
                + (f"; T1 capped at {'call' if side == 'LONG' else 'put'} wall {float(wall):g}" if wall_capped and wall is not None else "")
                + (f"; {bias_note}" if bias_note else "")),
    }


# ---------------------------------------------------------------- swing plan

def _pick_spread(sym: str, exp: str, structure: str, spot: float, t1: float, stop: float) -> Dict[str, Any]:
    """Choose strikes for a 14-45 DTE defined-risk structure and price both legs live."""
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
    return {"structure": structure, "expiration": exp, "dte": legs.get("dte"),
            "long_strike": lk, "short_strike": sk, **nums,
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
    stop = t1 = 0.0
    if sma200 and c > sma200 and rsi2 < 10:
        rule, side = "INDEX_RSI2_PULLBACK_LONG", "LONG"
        stop, t1 = c - 1.5 * atr, c + 1.5 * (1.5 * atr)
    elif sma50 and sma200 and c > sma50 > sma200 and lo <= ema20 and ema20 > ema20_prev and rsi2 < 25:
        rule, side = "INDEX_20EMA_TREND_LONG", "LONG"
        stop, t1 = c - 1.25 * atr, c + 2.0 * atr
    elif sma200 and c < sma200 and (rsi2 > 85 or (h >= ema20 and ema20 < ema20_prev and c < ema20)):
        rule, side = "INDEX_BEAR_RALLY_SHORT", "SHORT"
        stop, t1 = c + 1.5 * atr, c - 2.25 * atr
    if not rule:
        ctx = f"RSI2 {rsi2:.0f}, close ${c:.2f} vs SMA200 ${sma200:.2f}" if sma200 else "no SMA200"
        watch = ""
        if sma200 and c < sma200:
            watch = (f"; watch: rally into EMA20 ${ema20:.2f} with rejection (RSI2 > 85 or high >= EMA20 while falling)"
                     f" -> bear-rally short; reclaim of SMA200 ${sma200:.2f} flips bias")
        elif sma200:
            watch = f"; watch: RSI2 < 10 pullback holding SMA200 ${sma200:.2f} -> pullback long"
        return {**base, "why": f"No index swing signal on last closed bar ({ctx}){watch}"}

    entry = round(c, 2)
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
    credit = bool(ivr is not None and ivr >= 50)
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
        "entry": entry, "entry_method": "NEXT_OPEN",
        "stop": stop, "target_1": t1, "rr": rr,
        "structure": structure, "iv_rank": ivr,
        "option": option,
        "exit_rule": "next-open entry; stop/T1 or 21 bars",
        "why": f"{rule.replace('INDEX_', '').replace('_', ' ')} on {sig['date']} close "
               f"(RSI2 {rsi2:.0f}, {'credit' if credit else 'debit'} structure, IVR {ivr if ivr is not None else 'n/a'})",
    }


# ---------------------------------------------------------------- orchestration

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
    exp = min(exps, key=lambda e: abs((date.fromisoformat(e) - date.today()).days - 30)) if exps else None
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
    elif equity:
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
                f"{'IVR %.0f -> premium-selling' % ivr if (ivr or 0) >= 50 else 'IVR n/a -> debit spread' if ivr is not None else 'IVR n/a'}"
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
                "why": f"{sym.upper()} is outside the Big-4 index engine ({', '.join(INDEX_ETFS)})."}
    gate = setup.get("timing_gate") or {}
    cap = setup.get("capitulation") or {}
    ip = setup.get("intraday_plan") or {}
    opp = setup.get("opportunity") or {}
    out.update({"spot": spot, "gate": gate.get("code"), "capitulation": cap.get("verdict")})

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


def _plan_summary(sym: str, ip: Dict[str, Any], swing: Dict[str, Any],
                  st: Dict[str, Any], gate: Dict[str, Any],
                  opp: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Plain-English read of the plan for the modal. Deterministic from the payload -- no model,
    so it can never invent a level that is not on the card."""
    out: List[Dict[str, Any]] = []
    bias = ip.get("gex_bias")
    flip_d = ip.get("flip_dist_pct")
    pw, cw = ip.get("put_wall"), ip.get("call_wall")
    spot = float(st.get("last_close") or st.get("day_open") or 0.0)

    if bias == "EXPANSION_DOWN":
        txt = f"-GEX with spot {abs(float(flip_d or 0)):.1f}% below the flip: dealer hedging leans with downside moves."
    elif bias == "EXPANSION_UP":
        txt = f"-GEX with spot {abs(float(flip_d or 0)):.1f}% above the flip: dealer hedging leans with upside moves."
    elif bias == "PINNED":
        txt = "+GEX inside the walls: moves tend to fade back toward the middle, so breaks need volume."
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
        best = max(branches, key=lambda b: float(b.get("rr") or 0))
        txt = (f"{len(branches)} conditional branch{'es' if len(branches) > 1 else ''} armed. Best is "
               f"{best.get('label')} at ${float(best.get('entry') or 0):.2f} -> ${float(best.get('target_1') or 0):.2f} "
               f"({best.get('rr')}R). Nothing counts until price reaches a trigger.")
    else:
        txt = ip.get("why") or "No branch clears the R:R floor from these levels."
    if rejected:
        txt += f" {len(rejected)} branch{'es' if len(rejected) > 1 else ''} filtered: " + "; ".join(
            f"{r.get('label')} {r.get('rr')}R" for r in rejected[:2]) + "."
    out.append({"title": "Plan read", "tag": ip.get("state") or "WAIT", "tone": "cyan", "text": txt})

    em = st.get("em") or {}
    em_used = ip.get("em_used_pct")
    bits = []
    if em.get("priced") and em_used is not None:
        bits.append(f"{float(em_used):.0f}% of the session expected move (${float(em['dollar']):.2f}) already used")
    if ip.get("em_priced") is False:
        bits.append("expected move unpriced (0DTE chain unavailable)")
    if swing.get("atr14"):
        bits.append(f"daily ATR ${float(swing['atr14']):.2f}")
    if swing.get("rsi2") is not None and swing.get("sma200"):
        side = "above" if float(swing.get("signal_close") or 0) > float(swing["sma200"]) else "below"
        bits.append(f"RSI(2) {swing['rsi2']:.0f} with price {side} the 200 SMA ${float(swing['sma200']):.2f}")
    out.append({"title": "Volatility & context", "tag": gate.get("code") or "SESSION", "tone": "amber",
                "text": "; ".join(bits) + "." if bits else "Volatility context unavailable."})

    if branches:
        best = max(branches, key=lambda b: float(b.get("rr") or 0))
        todo = (f"Work the {best.get('label')} only: buy/sell stop at ${float(best.get('entry') or 0):.2f}, "
                f"invalidation ${float(best.get('stop') or 0):.2f}, first target ${float(best.get('target_1') or 0):.2f}. ")
        todo += "If price is between triggers, do nothing — that is the trade."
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
                if opp.get("contracts") else f"{sh_lbl} (share fallback), risk ${float(opp.get('risk_usd') or 0):,.0f}")
        tranche = f" inside the ${float(opp['tranche_usd']):,.0f} VIX tranche" if opp.get("tranche_usd") else ""
        priced = bool(o.get("priced"))
        pricing = (f"credit ${float(o['mid_credit']):.2f}" if o.get("mid_credit")
                   else f"debit ${float(o.get('mid_debit') or 0):.2f}") if priced else "legs unpriced, not a ticket"
        max_loss = f", max loss ${float(o.get('max_loss') or 0):,.0f}" if priced else ""
        out.append({"title": "Trade the engine would take", "tag": opp.get("structure") or "SHARES", "tone": "cyan",
                    "text": f"{opp.get('structure')} {legs} {o.get('expiration') or ''} — {pricing}{max_loss}. Size {size}{tranche}."})
    elif opp and opp.get("entry"):
        size = f"{opp.get('shares') or 0} shares" if opp.get("shares") else "0 shares"
        out.append({"title": "Trade the engine would take", "tag": "SHARES (options unpriced)", "tone": "cyan",
                    "text": (f"Buy {size} near ${float(opp['entry']):.2f}, stop ${float(opp['stop']):.2f}, "
                             f"T1 ${float(opp['target_1']):.2f} ({opp.get('rr')}R), risk ${float(opp.get('risk_usd') or 0):,.0f}. "
                             "Option legs unavailable; this is the share-expression fallback, not a fabricated spread quote.")})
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

    now_et = (now or datetime.now(ET)).astimezone(ET)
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
            "why": f"RSI2={rsi2_s}, range position {pos_s}% — no climax-plus-rejection combination yet."}


def get_index_setup(sym: str, spot: float = 0.0, now: Optional[datetime] = None,
                    force: bool = False, gex: Optional[Dict[str, Any]] = None,
                    vix: Optional[float] = None, equity: Optional[float] = None,
                    dry_powder: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Full index structure + intraday/swing plans for one Big 4 ETF. `gex` is the
    resolved descriptive profile {regime, gamma_flip, call_wall, put_wall} when the
    caller already computed it (etf_flow_engine poll); fetched lazily otherwise."""
    sym = str(sym or "").upper().strip()
    if sym not in INDEX_ETFS:
        return None
    now = now or datetime.now(ET)
    st = _structure(sym, now, spot, force=force)
    gate = timing_gate(now, st.get("trend_15m"), bool(st.get("vol_expanding")), st.get("range_pos_pct"))
    rth_open = _is_rth(now)
    swing = _swing_plan(sym, spot, now, rth_open, st)
    if gex is None:
        try:
            from src.data.gex import fetch_gex
            from src.data.etf_flow_engine import _resolve_gex_profile

            reg, flip, cw, pw, _ = _resolve_gex_profile(fetch_gex(sym), prefer_intraday=True)
            gex = {"regime": reg, "gamma_flip": flip, "call_wall": cw, "put_wall": pw}
        except Exception:
            gex = None
    ivr = swing.get("iv_rank") if "iv_rank" in swing else _ivr(sym)
    intraday = _intraday_plan(sym, spot, st, gate, gex, iv_rank=ivr, swing=swing, rth_open=rth_open)
    out: Dict[str, Any] = {
        "symbol": sym,
        "asof_et": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session": st.get("session", "CLOSED"),
        "spot": round(float(spot or 0.0), 2),
        "vwap": st.get("vwap"),
        "or_high": st.get("or_high"), "or_low": st.get("or_low"),
        "or_defined": bool(st.get("or_defined")),
        "hod": st.get("hod"), "lod": st.get("lod"),
        "day_open": st.get("day_open"),
        "rvol": st.get("rvol"),
        "trend_15m": st.get("trend_15m"),
        "vol_expanding": bool(st.get("vol_expanding")),
        "em": st.get("em"),
        "iv_rank": ivr,
        "timing_gate": gate,
        "intraday_plan": intraday,
        "swing_plan": swing,
        "structure": swing.get("structure"),
        "pdh": swing.get("pdh"), "pdl": swing.get("pdl"), "pdc": swing.get("pdc"),
    }
    # The engine synthesises the trade itself: re-evaluated levels + IVR-appropriate structure + size.
    try:
        out["opportunity"] = build_index_opportunity(
            sym, out, ivr=ivr, vix=vix, equity=equity, dry_powder=dry_powder)
    except Exception as e:
        logger.debug(f"[{sym}] opportunity synthesis failed: {e}")
        out["opportunity"] = None
    out["capitulation"] = _capitulation_state(sym, st, swing, gate, gex or {}, now=now)
    out["ai_summary"] = _plan_summary(sym, intraday, swing, st, gate, out.get("opportunity"))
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
    for plan in (setup.get("intraday_plan"), setup.get("swing_plan")):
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
    record_alert({
        "symbol": sym,
        "action": "LONG" if side == "LONG" else "SHORT",
        "strategy": ALERT_STRATEGY,
        "timestamp": datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"),
        "alert_price": plan.get("entry"),
        "market_price": setup.get("spot"),
        "event": f"{plan['rule']} trigger",
        "setup": plan["rule"],
        "verdict": "MEASURED" if measured else "UNMEASURED",
        "score": plan.get("conviction") or 4,
        "message_id": mid,
    })
    update_alert_llm(mid, f"{'MEASURED' if measured else 'UNMEASURED'} INDEX ENGINE", playbook)

    if measured and plan.get("horizon") == "14-45 DTE":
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
    if measured and plan.get("horizon") == "0-2 DTE":
        try:
            from src.tracking.notify import notify

            notify("ENTRY", f"{sym} index intraday trigger ({plan['rule']})", playbook,
                   dedupe_key=f"idxintra:{sym}:{plan['rule']}:{today}")
        except Exception as e:
            logger.warning(f"[{sym}] index intraday notify failed: {e}")
        return
    record_forward_observation(
        "INDEX_INTRADAY_STRUCT" if plan.get("horizon") == "0-2 DTE" else "INDEX_SWING_UNMEASURED",
        sym, plan,
    )
