"""Python version of the 0DTE call entries in revanth-weekly-direction.pine. Paper log only.

Input: regular-session bars with an America/New_York DatetimeIndex (bar open time) and
columns open, high, low, close, volume. About 15 sessions of 5m bars are needed to warm up.
Daily bars need about 300 sessions and must be on the same price scale as the 5m bars.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

Z = 104
CALL, PUT = 58.0, 42.0
ENTRY_MINUTES = 30  # last entry bar opens before 10:00 ET
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


# Each helper takes completed bars `f` and the same bars as seen at some minute `p` (p is f at the close).
def _ema(f, p, n=None, a=None):
    a = a or 2 / (n + 1)
    return a * p + (1 - a) * f.ewm(alpha=a, adjust=False).mean().shift()


def _mean(f, p, n):
    return (f.rolling(n - 1).sum().shift() + p) / n


def _std(f, p, n):
    return np.sqrt((((f**2).rolling(n - 1).sum().shift() + p**2) / n - _mean(f, p, n) ** 2).clip(lower=0))


def _z(f, p, n=Z):
    s = _std(f, p, n)
    return ((p - _mean(f, p, n)) / s).where(s > 0, 0.0)


def _hi(f, p, n):
    return np.maximum(f.rolling(n - 1).max().shift(), p)


def _lo(f, p, n):
    return np.minimum(f.rolling(n - 1).min().shift(), p)


def _weighted(f, p, w):
    out = np.full(len(f), np.nan)
    if len(f) >= len(w):
        out[len(w) - 1:] = np.convolve(f.values, w[:-1][::-1], "valid")[: len(f) - len(w) + 1]
    return pd.Series(out, f.index) + w[-1] * p


def _wma(n):
    return np.arange(1, n + 1) / (n * (n + 1) / 2)


def _linreg(n):
    x = np.arange(n) - (n - 1) / 2
    return 1 / n + x * x[-1] / (x**2).sum()


def daily_context(daily: pd.DataFrame, session=None) -> pd.DataFrame:
    """Values known before each session opens, indexed by session date."""
    c = daily.close
    e50, s200 = c.ewm(span=50, adjust=False).mean(), c.rolling(200).mean()
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + up / dn)
    w = c.resample("W-FRI").last()
    w30 = w.rolling(30).mean()
    week = ((w > w30) & (w30 > w30.shift(3))).astype(float).shift()
    nxt = daily.index[-1] + pd.offsets.BDay()
    if session is not None:
        nxt = max(nxt, pd.Timestamp(session).tz_localize(None).normalize())
    nxt = daily.index.append(pd.DatetimeIndex([nxt]))
    out = pd.DataFrame({
        "bull": ((c > e50) & (e50 > s200)).astype(float),
        "bear": ((c < e50) & (e50 < s200)).astype(float),
        "block": ((c >= 0.99 * daily.high.rolling(20).max()) & (rsi > 70)).astype(float),
        "pdh": daily.high, "pdl": daily.low,
        "hv": np.log(c / c.shift()).rolling(20).std(ddof=0) * np.sqrt(252),
    }).reindex(nxt).shift()
    out["wbull"] = week.reindex(nxt, method="bfill").fillna(float(w.iloc[-1] > w30.iloc[-1] > w30.iloc[-4]))
    for k in ("bull", "bear", "block", "wbull"):
        out[k] = out[k].fillna(0) > 0
    return out


def features(F: pd.DataFrame, P: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
    f, p, pc = F.close, P.close, F.close.shift()
    day = F.index.normalize().tz_localize(None)
    mins = F.index.hour * 60 + F.index.minute - 570
    Q = ctx.reindex(day, method="ffill").set_axis(F.index)

    tp = lambda X: (X.high + X.low + X.close) / 3 * X.volume
    cpv = tp(F).groupby(day).cumsum() - tp(F)
    cv = F.volume.groupby(day).cumsum() - F.volume
    vF, vP = (cpv + tp(F)) / (cv + F.volume), (cpv + tp(P)) / (cv + P.volume)
    eF, eP = _ema(f, f, 20), _ema(f, p, 20)
    tr = lambda X: np.maximum(X.high - X.low, np.maximum((X.high - pc).abs(), (X.low - pc).abs())).fillna(X.high - X.low)
    tF, tP = tr(F), tr(P)
    rma = lambda a, b: _ema(a, b, a=1 / 14)
    atr = rma(tF, tP)

    def dm(X):
        u, d = X.high - F.high.shift(), F.low.shift() - X.low
        return u.where((u > d) & (u > 0), 0.0), d.where((d > u) & (d > 0), 0.0)
    (uF, dF), (uP, dP) = dm(F), dm(P)
    dx = lambda a, b: (100 * (a - b).abs() / (a + b)).fillna(0)
    xF, xP = dx(rma(uF, uF), rma(dF, dF)), dx(rma(uF, uP), rma(dF, dP))
    adF, adP = rma(xF, xF), rma(xF, xP)

    bF, bP = _mean(f, f, 20), _mean(f, p, 20)
    sF, sP = 2 * _std(f, f, 20), 2 * _std(f, p, 20)
    kF, kP = 1.5 * _ema(tF, tF, 20), 1.5 * _ema(tF, tP, 20)
    onF = (bF - sF > eF - kF) & (bF + sF < eF + kF)
    on = (bP - sP > eP - kP) & (bP + sP < eP + kP)
    rel = ~on & onF.shift(fill_value=False)
    mid = lambda X, b: ((_hi(F.high, X.high, 20) + _lo(F.low, X.low, 20)) / 2 + b) / 2
    qF, qP = f - mid(F, bF), p - mid(P, bP)
    mF, mP = _weighted(qF, qF, _linreg(20)), _weighted(qF, qP, _linreg(20))
    raw = lambda q: 2 * _weighted(f, q, _wma(10)) - _weighted(f, q, _wma(20))
    hF, hP = _weighted(raw(f), raw(f), _wma(4)), _weighted(raw(f), raw(p), _wma(4))

    def zs(v, x, e, m, h):
        return (_z(f - vF, x - v), _z(f - pc, x - pc), _z(f - eF, x - e),
                _z(hF - hF.shift(), h - hF.shift()), _z(mF, m))
    net = lambda z: z[0] + 0.8 * z[1] + z[2] + 0.6 * z[3] + 0.8 * z[4]
    netF = net(zs(vF, f, eF, mF, hF)).fillna(0)
    zv, zd, ze, zh, zm = zP = zs(vP, p, eP, mP, hP)
    netP = net(zP)
    dp = 100 / (1 + np.exp(-_ema(netF, netP, 3) / 2))

    ev = sum(F.volume.shift(78 * i) for i in range(1, 6)) / 5
    rv = lambda v: (v / ev).fillna(1.0)
    zvol = _z(rv(F.volume), rv(P.volume))
    za, zb = _z(adF, adP), _z(2 * sF / bF, 2 * sP / bP)
    side = np.sign(f - vF).shift()
    crossF = (np.sign(f - vF) != side).astype(float)
    whip = crossF.rolling(7).sum().shift() + (np.sign(p - vP) != side) >= 3
    trending = (za > 0) | (adP >= 23)
    choppy = ((adP < 18) | (za < -0.5)) & (zb < -0.5)
    reg = np.select([on, whip, rel | (zd.abs() > 2), trending & (netP > 0), trending & (netP < 0), choppy],
                    [4, 3, 5, 1, 2, 3], 0)
    b = netP >= 0
    hit = lambda z: (z.abs() >= 0.75) & ((z > 0) == b)
    conf = (hit(ze) | hit(zh)).astype(int) + (hit(zd) | hit(zm)) + ((zvol >= 0.5) & ((p > pc) == b)) + hit(zv)

    hour = pd.Series(np.where(mins < 60, 1.0, 0.0), F.index)
    orH = np.maximum((F.high * hour).groupby(day).cummax().groupby(day).shift().fillna(0), P.high.where(hour > 0, 0))
    lows = F.low.where(hour > 0, np.inf)
    orL = np.minimum(lows.groupby(day).cummin().groupby(day).shift().fillna(np.inf), P.low.where(hour > 0, np.inf))
    trap = (np.maximum(F.high.shift(), F.high.shift(2)) > orH) & (p < orH) & (zvol >= 0.5)
    absorb = (zvol >= 1.5) & ((p - P.open).abs() < 0.3 * atr)

    b15 = F.groupby(F.index.floor("15min")).agg(AGG)
    d15 = b15.index.normalize()
    v15 = tp(b15).groupby(d15).cumsum() / b15.volume.groupby(d15).cumsum()
    down15 = (b15.close < v15) & (b15.close.ewm(span=20, adjust=False).mean() < b15.close.ewm(span=50, adjust=False).mean())
    down15 = down15.shift(fill_value=False).reindex(F.index.floor("15min")).values
    hr = F.index.normalize() + pd.to_timedelta(mins // 60, unit="h")
    vol1h = F.volume.groupby(hr).sum()
    dry = (_z(vol1h, vol1h).shift().fillna(0) <= -0.5).reindex(hr).values

    return pd.DataFrame({
        "c": p, "vwap": vP, "ema": eP, "atr": atr, "net": netP, "dp": dp, "conf": conf, "reg": reg, "rel": rel,
        "on": on, "zd": zd, "ext": (ze.abs() > 2) & (zd.abs() > 2), "whip": whip, "trap": trap, "absorb": absorb,
        "orH": orH, "orL": orL, "swH": _hi(F.high, P.high, 10), "swL": _lo(F.low, P.low, 10), "down15": down15, "dry": dry,
        "burst": (reg == 5) | rel | (zd.abs() > 2), "min": mins, **{k: Q[k] for k in ctx.columns},
    }, index=F.index)


def step(state, r):
    """One bar of the Pine phase machine. state = (phase, bias, invalid level, burst bars left)."""
    phase, bias, inv, burst = state
    if r.dp >= CALL:
        bias = 1
    elif r.dp <= PUT:
        bias = -1
    elif phase == "NONE":
        bias = 0
    burst = 3 if r.burst else max(burst - 1, 0)
    early = r.min < 60 and r.bull and r.c >= r.vwap and r.dp >= CALL
    forming, late = r.min < 15, r.min >= 360
    chop, conflict = r.reg == 3, (bias == 1 and r.bear) or (bias == -1 and r.bull)
    far = abs(r.c - r.vwap) > 1.5 * r.atr
    ready = bias != 0 and r.conf >= 2
    act = (ready and abs(r.net) >= 0.75 and not (r.ext or conflict or chop or late or r.absorb or r.dry)
           and (not forming or early) and (bias == -1 or not (r.block or r.trap)))
    near = min(abs(r.c - r.pdh), abs(r.c - r.pdl)) <= 0.75 * r.atr or min(abs(r.c - r.orH), abs(r.c - r.orL)) <= 0.5 * r.atr
    watch = bias != 0 or r.on or near or abs(r.zd) > 0.5
    broke = inv is not None and bias * (r.c - inv) < 0
    if phase == "INVALID":
        new = "WATCH" if watch else "NONE"
    elif broke and phase == "ACTION":
        new = "INVALID"
    elif phase in ("ACTION", "CAUTION") and (r.ext or chop or far):
        new = "CAUTION"
    elif act:
        new = "ACTION"
    elif ready and abs(r.net) >= 0.5 and (not forming or early):
        new = "SETUP"
    else:
        new = "WATCH" if watch else "NONE"
    if new in ("SETUP", "ACTION") and phase not in ("SETUP", "ACTION") and bias:
        base = max(r.vwap, r.orL) if bias == 1 else min(r.vwap, r.orH)
        inv = base - bias * 0.25 * r.atr
    if new in ("NONE", "INVALID", "WATCH"):
        inv = None

    out = {"go": False}
    if bias == 1 and r.atr > 0:
        ahead = [x for x in (r.swH, r.orH, r.pdh) if x > r.c]
        wall = bool(ahead) and min(ahead) - r.c < 0.3 * r.atr
        loc = not (r.ext or far or wall or r.block)
        trig = r.rel or r.c > r.orH or r.c > r.pdh or (r.c > r.vwap and r.c > r.ema and r.reg == 1) or early
        fuel = not (r.dry or r.absorb or r.trap)
        move = burst > 0 or r.reg == 1 or (r.bull and r.c > r.vwap and r.c > r.ema)
        plan = min(abs(r.c - (inv if inv is not None else r.c - 2 * r.atr)), 1.2 * r.atr)
        cap = r.c * (1 + r.hv / np.sqrt(252))
        far_ahead = [x for x in (r.swH, r.orH, r.pdh) if x - r.c >= 0.75 * r.atr]
        t1 = min(far_ahead) if far_ahead and min(far_ahead) <= cap else r.c + 1.5 * plan
        t1 = min(t1, cap)
        edge = plan > 0 and (t1 - r.c) / plan >= 1.5 - 1e-9
        score = round(100 * (1.5 * (r.wbull and r.bull) + loc + 1.5 * trig + fuel + 1.5 * move + 1.5 * edge) / 8 + 1e-9)
        go = (score >= 80 and trig and edge and move and r.bull and not r.block and not r.whip and not r.down15
              and not (r.reg == 2 and r.c < r.vwap))
        out = {"go": bool(go), "entry": r.c, "stop": r.c - plan, "t1": t1, "t2": cap, "risk": max(plan, 0.3 * r.atr),
               "score": score, "dir_prob": r.dp, "net": r.net}
    return (new, bias, inv, burst), out


def signals(bars5: pd.DataFrame, daily: pd.DataFrame, bars1: pd.DataFrame | None = None, cutoff: int = ENTRY_MINUTES) -> list[dict]:
    """First ENTRY per day (5m close) and, with 1m bars, the first EARLY per day (checked after each full minute)."""
    ctx = daily_context(daily, bars5.index[-1])
    full = features(bars5, bars5, ctx)
    part = {}
    if bars1 is not None:
        m = bars1.index.minute % 5
        for q in range(1, 5):
            x = bars1[m < q]
            part[q] = features(bars5, x.groupby(x.index.floor("5min")).agg(AGG).reindex(bars5.index).fillna(bars5), ctx)
        have = set(bars1.index.floor("5min"))
        part = {q: list(v.itertuples()) for q, v in part.items()}
    out, state, prev, seen = [], ("NONE", 0, None, 0), False, set()
    for i, r in enumerate(full.itertuples()):
        d = r.Index.date()
        window = r.min < cutoff and i > 2 * Z
        if window and part and r.Index in have and (d, "ENTRY") not in seen and not prev:
            for q in range(1, 5):
                kinds = [k for k in ("EARLY", "PRE") if (d, k) not in seen and (k == "EARLY" or q == 4)]
                o = step(state, part[q][i])[1] if kinds else {"go": False}
                if o["go"]:
                    seen.update((d, k) for k in kinds)
                    out.extend({"kind": k, "time": r.Index + pd.Timedelta(minutes=q), **o} for k in kinds)
        state, o = step(state, r)
        if window and o["go"] and not prev and (d, "ENTRY") not in seen:
            seen.add((d, "ENTRY"))
            out.append({"kind": "ENTRY", "time": r.Index + pd.Timedelta(minutes=5), **o})
        prev = o["go"]
    return out


def replay(sig: dict, bars: pd.DataFrame) -> float:
    """Result in R with the Pine exits. `bars` are 5m bars of that day starting at the entry."""
    e, risk, stop, booked, w, best = sig["entry"], sig["risk"], sig["stop"], 0.0, 1.0, 0.0
    for b in bars.itertuples():
        if b.low <= e - 1.75 * risk:
            return booked - w * 1.75
        best = max(best, (b.high - e) / risk)
        if w == 1.0 and b.high >= sig["t1"]:
            booked, w, stop = 0.5 * (sig["t1"] - e) / risk, 0.5, max(stop, e)
        if best >= 1:
            stop = max(stop, e + (best - 1) * risk)
        if b.close <= stop or (w < 1 and b.close >= sig["t2"]) or b.Index.hour * 60 + b.Index.minute >= 945:
            return booked + w * (b.close - e) / risk
    return booked + w * (bars.close.iloc[-1] - e) / risk
