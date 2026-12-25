"""Research contract: the writer names levels and structure; code owns every price.

Every failure in the Nov 2 2026 report audit was an LLM-authored number that a join or an assert would have produced
correctly (21 of 22 reports named a stop that disagreed with the stored stop). So:
- the side is chosen by code before any writing, one side per document;
- every level field is a registry name with a source column; a numeric level is banned. The registry spans the whole
  research packet (Pine, options/GEX, conformal bands, HTF, key S/R, gaps, volume profile, daily OHLC), not Pine alone;
- a number in prose must carry a citation ([S<n>] source section, [DW:<column>], [L:<LEVEL>]) and must appear in what it
  cites; Model A/B research is not citable, since its numbers are LLM-authored;
- the emitted object is asserted as-is; nothing is repaired, widened or clamped;
- the adversarial pass answers PASS or FAIL; a FAIL reason is displayed, never parsed into the plan;
- any failure closes the document: CASH_SKIP, no ticket, no armed scenario.
"""
from __future__ import annotations

import copy
import html
import json
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SIDE_LONG = "LONG"
SIDE_SHORT = "SHORT"
# Bearish structures the contract may publish once a defined-risk put menu is priced: a bear put
# spread or long put caps the loss at its debit, so the trade is expressible without shorting shares.
SHORT_OPTION_STRUCTS = ("BEAR_PUT_SPREAD", "LONG_PUT", "BEAR_CALL_SPREAD")
VERDICTS = ("ENTER", "ARMED", "WATCH", "WATCH (EVENT RISK)", "CASH_SKIP")
MANAGE_VERDICTS = ("HOLD", "TRIM", "EXIT")
TRIM_AMOUNTS = ("NONE", "THIRD", "HALF", "ALL")
VETOES = ("NONE", "EVENT_RISK", "HARD_FUNDAMENTAL")
STANCES = ("NONE", "EXIT_BEFORE", "HOLD_THROUGH", "EARNINGS_PLAY")
ENTRY_KINDS = ("ZONE", "LIMIT", "BREAKOUT", "NEXT_OPEN", "NONE")
SCENARIO_KINDS = ("PULLBACK", "BREAKOUT")
STANCE_WINDOW_DAYS = 21
RSI2_HOLD_DAYS = 10
PRICE_TOL = 0.005

# v2 writer fields
BBB_CASES = ("BULL", "BASE", "BEAR")
HORIZON_KEYS = ("1W", "1M", "3M", "6M", "1Y", "MULTI_YEAR")
HORIZON_BARS = {"1W": 5, "1M": 21, "3M": 63, "6M": 126, "1Y": 252}
HORIZON_STANCES = ("FAVORABLE", "NEUTRAL", "UNFAVORABLE", "NOT_ASSESSED")
STYLE_FITS = ("SWING", "POSITION", "LONG_TERM", "AVOID")

DW_LEVELS = (
    ("PINE_ZONE_LOW", "Long Entry Zone Bot"), ("PINE_ZONE_HIGH", "Long Entry Zone Top"),
    ("PINE_STOP", "Long Stop Loss"), ("PINE_TARGET", "Long Target"), ("PINE_T1_WAYPOINT", "Long Target T1 Waypoint"),
    ("PINE_SHORT_ZONE_LOW", "Short Entry Zone Bot"), ("PINE_SHORT_ZONE_HIGH", "Short Entry Zone Top"),
    ("PINE_SHORT_STOP", "Short Stop Loss"), ("PINE_SHORT_TARGET", "Short Target"),
    ("MA20", "MA 20 Fast"), ("MA50", "MA 50 Mid"), ("MA150", "Weinstein MA 150"), ("MA200", "MA 200 Slow"),
    ("AVWAP_SUPPORT", "AVWAP Support"), ("AVWAP_RESISTANCE", "AVWAP Resistance"),
    ("VP_POC", "VP POC"), ("VP_VAL", "VP VAL"), ("VP_VAH", "VP VAH"),
    ("VP_HVN_ABOVE", "VP HVN Above"), ("VP_HVN_BELOW", "VP HVN Below"),
    ("DARVAS_BOX_TOP", "Darvas Box Top"), ("HIGH_52W", "high_52w"), ("LOW_52W", "low_52w"), ("EMA21", "ema21"),
    ("RSI2_CEILING", "RSI2 Entry Or Opening Ceiling"), ("RSI2_STOP", "RSI2 Fixed Stop"), ("RSI2_TARGET", "RSI2 Fixed Target"),
    ("OPT_CALL_WALL", "options_call_wall"), ("OPT_PUT_WALL", "options_put_wall"), ("OPT_GAMMA_FLIP", "options_zero_gamma_flip"),
    ("CONF_FLOOR_14D", "conformal_90_floor_14d"), ("CONF_FLOOR_21D", "conformal_90_floor_21d"),
    ("CONF_CEILING_21D", "conformal_90_ceiling_21d"), ("CONF_STOP_14D", "conformal_certified_stop_14d"),
    ("PIVOT_PP", "_pivot_pp"), ("PIVOT_S1", "_pivot_s1"), ("PIVOT_S2", "_pivot_s2"),
    ("PIVOT_R1", "_pivot_r1"), ("PIVOT_R2", "_pivot_r2"),
)
DW_LIST_LEVELS = (("KEY_SUPPORT", "_underlying_key_supports"), ("KEY_RESISTANCE", "_overhead_key_resistances"))

_FILING = r"(?:8-K|10-K|10-Q|13F|13D|13G|S-1|S-3|20-F|6-K)"
_MASK = re.compile(rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d{{10}}-\d{{2}}-\d{{6}}\b|(?<![.\d])\d{{10,}}(?![.\d])|\b{_FILING}\b")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NUM = re.compile(r"(?<![\w.])\$?(\d[\d,]*(?:\.\d+)?|\.\d+)")
_CITE = re.compile(r"\[(S\d+|DW:[^\]]+|L:[A-Za-z0-9_]+)\]")
_GAP = re.compile(r"Gap (Up|Down) \[\$?([\d.]+)\s*\S\s*\$?([\d.]+)\]")
_POS_NONE = re.compile(r"POSITION:\s*(?:NONE|UNKNOWN)\b|no current holdings|no active", re.I)


def _has_position(block: Any) -> bool:
    """A broker-position block that actually holds shares — NONE/UNKNOWN/'no current holdings' do not."""
    return bool(block) and not _POS_NONE.search(str(block))


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def _fnum(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def numbers(text: Any) -> List[str]:
    """Numeric tokens in prose, outside ISO dates, filings (8-K) and identifiers (MA200, Q3, SEC accession)."""
    masked = _MASK.sub(lambda m: " " * len(m.group(0)), str(text or ""))
    return [m.group(1).replace(",", "") for m in _NUM.finditer(masked)]


def _matches(tok: str, values: List[float]) -> bool:
    d = len(tok.split(".")[1]) if "." in tok else 0
    v = float(tok)
    return any(abs(round(e, d) - v) < 1e-9 or abs(round(abs(e), d) - v) < 1e-9 for e in values)


def _scalars(v: Any) -> List[float]:
    if isinstance(v, bool) or v is None:
        return []
    if isinstance(v, dict):
        return [x for e in v.values() for x in _scalars(e)]
    if isinstance(v, (list, tuple)):
        return [x for e in v for x in _scalars(e)]
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if s:
            try:
                fv = float(s)
                if fv == fv and abs(fv) != float("inf"):
                    return [fv]
            except ValueError:
                pass
        return [float(t) for t in numbers(v)]
    try:
        fv = float(v)
        return [fv] if (fv == fv and abs(fv) != float("inf")) else []
    except (TypeError, ValueError):
        return []


def _cite_values(cite: str, sections: List[Tuple[str, str]], dw: Dict[str, Any],
                 reg: Dict[str, Dict[str, Any]]) -> Optional[List[float]]:
    if cite.startswith("S"):
        i = int(cite[1:])
        return [float(t) for t in re.findall(r"\d+(?:\.\d+)?|\.\d+", sections[i][1].replace(",", ""))] if i < len(sections) else None
    if cite.startswith("DW:"):
        col = cite[3:].strip()
        return _scalars(dw[col]) if col in dw else None
    lv = reg.get(cite[2:].upper())
    return [lv["price"]] if lv else None


def _ref_date_from_dw(dw: Dict[str, Any], ref_date: Optional[date] = None) -> Optional[date]:
    if ref_date is not None:
        return ref_date
    raw_d = str(dw.get("bar_date") or dw.get("time") or "")[:10] if isinstance(dw, dict) else ""
    try:
        return date.fromisoformat(raw_d) if raw_d else None
    except ValueError:
        return None


def _date_in_text(iso_date: str, body: Any, ref_date: Optional[date] = None) -> bool:
    """Match ISO YYYY-MM-DD against literal ISO or month-name dates ('Dec 10', '10 December'), bounding unqualified years."""
    txt = str(body or "")
    if iso_date in txt:
        return True
    try:
        d = date.fromisoformat(str(iso_date)[:10])
    except ValueError:
        return False
    abbr, full, yr = d.strftime("%b"), d.strftime("%B"), str(d.year)
    pat_md = rf"\b(?:{abbr}\.?|{full})\s+0?{d.day}(?:st|nd|rd|th)?(?:\s*,?\s*(\d{{4}}))?\b"
    pat_dm = rf"\b0?{d.day}(?:st|nd|rd|th)?\s+(?:{abbr}\.?|{full})(?:\s*,?\s*(\d{{4}}))?\b"
    for pat in (pat_md, pat_dm):
        for m in re.finditer(pat, txt, re.I):
            yr_tok = m.group(1)
            if yr_tok == yr:
                return True
            if yr_tok is None and (ref_date is None or abs((d - ref_date).days) <= 370):
                return True
    return False


def _find(t: str, is_date: bool, sections: List[Tuple[str, str]], dw: Dict[str, Any],
          reg: Dict[str, Dict[str, Any]], ref_date: Optional[date] = None) -> Optional[str]:
    """Name of the first source that contains token t, else None."""
    eff_ref = _ref_date_from_dw(dw, ref_date)
    for i, (title, body) in enumerate(sections):
        if _date_in_text(t, body, eff_ref) if is_date else _matches(t, _cite_values(f"S{i}", sections, dw, reg) or []):
            return f"S{i}"
    if is_date:
        return next((f"DW:{k}" for k, v in dw.items() if _date_in_text(t, v, eff_ref)), None)
    hit = next((k for k, v in dw.items() if (not isinstance(v, str) or len(v) < 400) and _matches(t, _scalars(v))), None)
    if hit:
        return f"DW:{hit}"
    return next((f"L:{k}" for k, v in reg.items() if _matches(t, [v["price"]])), None)


def _specific(seg: str, m: "re.Match[str]") -> bool:
    """Decimals, 3+-digit figures and $/%/B-scale amounts must live in the section they cite;
    small structural numbers (21-bar, 200SMA, 200-day) keep the cross-section fallback."""
    tok = m.group(1)
    i, j = m.start(), m.end()
    if "." not in tok and not (i < len(seg) and seg[i] == "$") and not (j < len(seg) and seg[j] in "%BMKT"):
        if re.match(r"[- ]?(?:sma|ema|ma|day|bar)s?\b", seg[j:], re.I):
            return False
    return ("." in tok or len(re.sub(r"\D", "", tok)) >= 3
            or (i < len(seg) and seg[i] == "$")
            or (j < len(seg) and seg[j] in "%BMKT"))


def trace(field: str, text: str, sections: List[Tuple[str, str]], dw: Dict[str, Any],
          reg: Dict[str, Dict[str, Any]], ref_date: Optional[date] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every number and ISO date must appear in a source. The writer's citation is checked first; a specific number
    (decimals, 3+ digits, $/%/B-scale) not in the cited source fails outright — it cannot drift-match a coincidental
    figure elsewhere. Small structural numbers keep the every-source fallback, recorded as fell_back=True."""
    eff_ref = _ref_date_from_dw(dw, ref_date)
    rows: List[Dict[str, Any]] = []
    fails: List[str] = []
    pos = 0
    for m in [*_CITE.finditer(text), None]:
        seg = text[pos:m.start() if m else len(text)]
        dates = _DATE.findall(seg)
        masked = _MASK.sub(lambda x: " " * len(x.group(0)), seg)
        toks = [(x.group(1).replace(",", ""), False, _specific(masked, x)) for x in _NUM.finditer(masked)]
        toks += [(d, True, False) for d in dates]
        pos = m.end() if m else len(text)
        cited = m.group(1) if m else None
        vals = _cite_values(cited, sections, dw, reg) if cited else None
        raw = (sections[int(cited[1:])][1] if cited.startswith("S") and int(cited[1:]) < len(sections) else
               str(dw.get(cited[3:].strip())) if cited.startswith("DW:") else "") if cited else ""
        for t, is_date, specific in toks:
            ok = vals is not None and (_date_in_text(t, raw, eff_ref) if is_date else _matches(t, vals))
            if not ok and specific and cited is not None and vals is not None:
                fails.append(f"{field}: {t} not in cited {cited}")
                continue
            src = cited if ok else _find(t, is_date, sections, dw, reg, eff_ref)
            if src is None:
                fails.append(f"{field}: {t} appears in no source")
                continue
            rows.append({"field": field, "number": t, "cite": src, "fell_back": bool(cited) and not ok,
                         "source": sections[int(src[1:])][0] if src.startswith("S") else src})
    return rows, fails


def _bar_levels(bars: Optional[List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    hl = [(_f(b.get("high")), _f(b.get("low"))) for b in bars or []]
    hl = [x for x in hl if x[0] and x[1]]
    if len(hl) >= 2:
        out["PREV_HIGH"] = {"price": round(hl[-2][0], 2), "source": "csv: prior bar high"}
        out["PREV_LOW"] = {"price": round(hl[-2][1], 2), "source": "csv: prior bar low"}
    for n in (20, 60):
        if len(hl) >= n:
            out[f"SWING_HIGH_{n}"] = {"price": round(max(h for h, _ in hl[-n:]), 2), "source": f"csv: highest high of last {n} bars"}
            out[f"SWING_LOW_{n}"] = {"price": round(min(lo for _, lo in hl[-n:]), 2), "source": f"csv: lowest low of last {n} bars"}
    return out


def atr_from_bars(bars: Optional[List[Dict[str, Any]]], n: int = 14) -> Optional[float]:
    rows = [(_f(b.get("high")), _f(b.get("low")), _f(b.get("close"))) for b in bars or []]
    rows = [r for r in rows if all(r)]
    if len(rows) <= n:
        return None
    tr = [max(h - lo, abs(h - rows[i - 1][2]), abs(lo - rows[i - 1][2])) for i, (h, lo, _) in enumerate(rows) if i]
    a = sum(tr[:n]) / n
    for x in tr[n:]:
        a = (a * (n - 1) + x) / n
    return a


def registry(dw: Dict[str, Any], atr: Optional[float],
             bars: Optional[List[Dict[str, Any]]] = None,
             forming: bool = False) -> Dict[str, Dict[str, Any]]:
    from src.logic.pine_levels import closed_bar_pine_dw, pine_long_plan, pine_short_plan, rsi2_order_live

    pine_dw, _ = closed_bar_pine_dw(dw, bars, forming)
    pine = pine_long_plan(pine_dw) or {}
    pine_s = pine_short_plan(pine_dw) or {}
    live = {"PINE_ZONE_LOW": pine.get("zone_low"), "PINE_ZONE_HIGH": pine.get("zone_high"), "PINE_STOP": pine.get("stop"),
            "PINE_TARGET": pine.get("target"), "PINE_T1_WAYPOINT": pine and _f(pine_dw.get("Long Target T1 Waypoint")),
            "PINE_SHORT_ZONE_LOW": pine_s.get("zone_low"), "PINE_SHORT_ZONE_HIGH": pine_s.get("zone_high"),
            "PINE_SHORT_STOP": pine_s.get("stop"), "PINE_SHORT_TARGET": pine_s.get("target")}
    rsi2 = rsi2_order_live(dw)
    reg: Dict[str, Dict[str, Any]] = {}
    for name, col in DW_LEVELS:
        if name.startswith("RSI2_") and not rsi2:
            continue
        p = live[name] if name in live else _f(dw.get(col))
        if p:
            reg[name] = {"price": round(p, 2), "source": col}
    for prefix, col in DW_LIST_LEVELS:
        vals = dw.get(col)
        for i, v in enumerate(vals if isinstance(vals, list) else []):
            if _f(v):
                reg[f"{prefix}_{i + 1}"] = {"price": round(_f(v), 2), "source": f"{col}[{i}]"}
    htf = dw.get("_htf_levels")
    for k, v in (htf.items() if isinstance(htf, dict) else []):
        if _f(v):
            reg["HTF_" + re.sub(r"\W+", "_", str(k)).strip("_").upper()] = {"price": round(_f(v), 2), "source": f"_htf_levels[{k}]"}
    gaps = dw.get("unfilled_gaps")
    for i, g in enumerate(gaps if isinstance(gaps, list) else []):
        m = _GAP.search(str(g))
        if m:
            lo, hi = sorted((float(m.group(2)), float(m.group(3))))
            tag = f"GAP_{m.group(1).upper()}_{i + 1}"
            reg[f"{tag}_LOW"] = {"price": round(lo, 2), "source": f"unfilled_gaps[{i}]"}
            reg[f"{tag}_HIGH"] = {"price": round(hi, 2), "source": f"unfilled_gaps[{i}]"}
    reg.update(_bar_levels(bars))
    close = _f(dw.get("close") or dw.get("Close"))
    if close:
        reg["CLOSE"] = {"price": round(close, 2), "source": "close"}
    base_name = "PINE_ZONE_LOW" if "PINE_ZONE_LOW" in reg else "CLOSE"
    pine_st = reg.get("PINE_STOP", {}).get("price")
    if base_name in reg and atr:
        from src.tracking.trade_rules import STOP_ATR_MIN

        base_px = reg[base_name]["price"]
        floor_st = round(base_px - STOP_ATR_MIN * atr, 2)
        has_pine_zone = "PINE_ZONE_LOW" in reg or dw.get("Long Entry Zone Bot") is not None
        pine_valid = (
            pine_st is not None
            and pine_st <= floor_st
            and pine_st >= round(base_px - 2.5 * atr, 2)
            and pine_st >= round(base_px * 0.75, 2)
        )
        reg["ATR_FLOOR_STOP"] = ({"price": pine_st, "source": f"PINE_STOP (already {STOP_ATR_MIN:g} ATR below {base_name})"}
                                 if pine_valid else
                                 {"price": floor_st, "source": f"computed: {base_name} - {STOP_ATR_MIN:g} x ATR14"})
        # Capitulation flush fix: when CLOSE already flushed below PINE_ZONE_LOW (e.g. QQQ $608.45 < $615.72),
        # expose CAPITULATION_FLOOR_STOP = CLOSE - STOP_ATR_MIN * ATR so floor reclaims have a valid 1.25-ATR stop.
        if close and close < base_px:
            cap_st = round(close - STOP_ATR_MIN * atr, 2)
            if cap_st > 0:
                reg["CAPITULATION_FLOOR_STOP"] = {"price": cap_st, "source": f"computed: CLOSE - {STOP_ATR_MIN:g} x ATR14"}
        from src.tracking.trade_rules import compute_dynamic_stop

        z_lo_reg = reg.get("PINE_ZONE_LOW", {}).get("price") or 0.0
        z_hi_reg = reg.get("PINE_ZONE_HIGH", {}).get("price") or 0.0
        # Anchor DYNAMIC_STRUCTURAL_STOP from base_px (PINE_ZONE_LOW, the lowest fill) — never zone midpoint —
        # so stop <= fill_low - k_min*ATR holds at every zone/RR_FLOOR_LIMIT fill (fixes CPAY $429.80 vs $427.98).
        fill_dyn = base_px
        sw10 = reg.get("LOW_10D", {}).get("price") or reg.get("PRIOR_LOW_10D", {}).get("price") or 0.0
        dyn_info = compute_dynamic_stop(
            entry=fill_dyn, atr=atr, side="LONG", horizon="SWING", dw=dw,
            zone_low=z_lo_reg, zone_high=z_hi_reg, pine_stop=pine_st or 0.0,
            swing_low_10d=sw10, close_only=True,
        )
        if dyn_info.get("stop") and dyn_info["stop"] > 0:
            reg["DYNAMIC_STRUCTURAL_STOP"] = {
                "price": dyn_info["stop"],
                "source": f"dynamic: {dyn_info['basis']}",
            }
    st = reg.get("ATR_FLOOR_STOP", {}).get("price") or pine_st
    tg = reg.get("PINE_TARGET", {}).get("price")
    if st and tg and tg > st:
        import math as _math
        from src.logic.scenario_plans import _rr_floor
        from src.tracking.trade_rules import STOP_ATR_MIN as _SAM_L

        r = _rr_floor()
        raw_rr_lim = round((tg + r * st) / (1 + r), 2)
        if not atr or st <= round(raw_rr_lim - _SAM_L * atr, 2) + PRICE_TOL:
            if not close or raw_rr_lim <= close + PRICE_TOL:
                reg["RR_FLOOR_LIMIT"] = {"price": raw_rr_lim,
                                         "source": f"computed: (PINE_TARGET + {r:g} x ATR_FLOOR_STOP) / {1 + r:g}"}
        else:
            min_risk_l = _math.ceil(round(_SAM_L * atr * 100, 6)) / 100.0
            sim_lim = _math.floor(round((tg - r * min_risk_l) * 100, 6)) / 100.0
            sim_stp = round(sim_lim - min_risk_l, 2)
            _l_base_px = (reg.get(base_name) or {}).get("price")
            _l_floor_cap = max(st or 0.0, (_l_base_px - atr) if (_l_base_px and atr) else 0.0)
            if (sim_stp > 0 and sim_lim > sim_stp
                    and (not _l_floor_cap or sim_lim >= _l_floor_cap - PRICE_TOL)
                    and (not close or sim_lim <= close + PRICE_TOL)):
                reg["RR_FLOOR_LIMIT"] = {"price": sim_lim,
                                         "source": f"computed: PINE_TARGET - {r:g} x {_SAM_L:g} x ATR14"}
                reg["RR_FLOOR_STOP"] = {"price": sim_stp,
                                        "source": f"computed: RR_FLOOR_LIMIT - {_SAM_L:g} x ATR14"}
    # Short side mirrors the floor stop: the ceiling stop sits at least STOP_ATR_MIN above the
    # highest fill, and RR_CEILING_LIMIT is the lowest entry that still clears the R:R floor.
    s_base_name = "PINE_SHORT_ZONE_HIGH" if "PINE_SHORT_ZONE_HIGH" in reg else "CLOSE"
    s_st = reg.get("PINE_SHORT_STOP", {}).get("price")
    if s_base_name in reg and atr:
        from src.tracking.trade_rules import STOP_ATR_MIN as _SAM

        s_base = reg[s_base_name]["price"]
        ceil_st = round(s_base + _SAM * atr, 2)
        s_valid = (s_st is not None and ceil_st <= s_st <= round(s_base + 2.5 * atr, 2)
                   and s_st <= round(s_base * 1.25, 2))
        reg["ATR_CEILING_STOP"] = ({"price": s_st, "source": f"PINE_SHORT_STOP (already {_SAM:g} ATR above {s_base_name})"}
                                   if s_valid else
                                   {"price": ceil_st, "source": f"computed: {s_base_name} + {_SAM:g} x ATR14"})
        from src.tracking.trade_rules import compute_dynamic_stop as _cds_s

        sz_lo_reg = reg.get("PINE_SHORT_ZONE_LOW", {}).get("price") or 0.0
        sz_hi_reg = reg.get("PINE_SHORT_ZONE_HIGH", {}).get("price") or 0.0
        sfill_dyn = s_base
        dyn_s_info = _cds_s(
            entry=sfill_dyn, atr=atr, side="SHORT", horizon="SWING", dw=dw,
            zone_low=sz_lo_reg, zone_high=sz_hi_reg, pine_stop=s_st or 0.0, close_only=True,
        )
        if dyn_s_info.get("stop") and dyn_s_info["stop"] > 0:
            reg["DYNAMIC_SHORT_STRUCTURAL_STOP"] = {
                "price": dyn_s_info["stop"],
                "source": f"dynamic: {dyn_s_info['basis']}",
            }
    st_s = reg.get("ATR_CEILING_STOP", {}).get("price") or s_st
    tg_s = reg.get("PINE_SHORT_TARGET", {}).get("price")
    if st_s and tg_s and tg_s < st_s:
        import math as _math_s
        from src.logic.scenario_plans import _rr_floor as _floor_s
        from src.tracking.trade_rules import STOP_ATR_MIN as _SAM_S

        r_s = _floor_s()
        raw_rr_ceil = round((tg_s + r_s * st_s) / (1 + r_s), 2)
        if not atr or st_s >= round(raw_rr_ceil + _SAM_S * atr, 2) - PRICE_TOL:
            if not close or raw_rr_ceil >= close - PRICE_TOL:
                reg["RR_CEILING_LIMIT"] = {"price": raw_rr_ceil,
                                           "source": f"computed: (PINE_SHORT_TARGET + {r_s:g} x ATR_CEILING_STOP) / {1 + r_s:g}"}
        else:
            min_risk_s = _math_s.ceil(round(_SAM_S * atr * 100, 6)) / 100.0
            sim_lim_s = _math_s.ceil(round((tg_s + r_s * min_risk_s) * 100, 6)) / 100.0
            sim_stp_s = round(sim_lim_s + min_risk_s, 2)
            _s_base_px = (reg.get(s_base_name) or {}).get("price")
            _s_ceil_caps = [v for v in (st_s, (_s_base_px + atr) if (_s_base_px and atr) else None) if v]
            _s_ceil_cap = min(_s_ceil_caps) if _s_ceil_caps else None
            if (sim_lim_s > tg_s
                    and (_s_ceil_cap is None or sim_lim_s <= _s_ceil_cap + PRICE_TOL)
                    and (not close or sim_lim_s >= close - PRICE_TOL)):
                reg["RR_CEILING_LIMIT"] = {"price": sim_lim_s,
                                           "source": f"computed: PINE_SHORT_TARGET + {r_s:g} x {_SAM_S:g} x ATR14"}
                reg["RR_CEILING_STOP"] = {"price": sim_stp_s,
                                          "source": f"computed: RR_CEILING_LIMIT + {_SAM_S:g} x ATR14"}
    return reg


def _dw_stage(dw: Dict[str, Any]) -> Optional[int]:
    for k in ("stage", "Stage", "Context Stage Age Pack", "context stage age pack"):
        v = _f(dw.get(k))
        if v is not None:
            return int(round(v)) % 8 if "pack" in k.lower() else int(round(v))
    return None


def choose_side(dw: Dict[str, Any], setup_lane: Optional[str], held: bool = False,
                allow_shadow_short: bool = False, force: bool = False,
                *, bars: Optional[List[Dict[str, Any]]] = None,
                forming: bool = False) -> Optional[str]:
    """Document side, set before writing. Held names always run LONG (manage mode). Stage-4 names in
    SPY <= 20 EMA tape (or explicit SHADOW_SHORT / STAGE4_BEAR_PUT lanes) route to SHORT so defined-risk
    BEAR_PUT_SPREADs (80.8% live win rate) are researched instead of forcing doomed Stage-4 longs."""
    from src.logic.pine_levels import closed_bar_pine_dw, pine_long_plan, pine_short_plan, rsi2_order_live

    if held:
        return SIDE_LONG
    pine_dw, _ = closed_bar_pine_dw(dw, bars, forming)
    pl, ps = pine_long_plan(pine_dw), pine_short_plan(pine_dw)
    cur_px = (_f(dw.get("close") or dw.get("Close")) if forming else None)
    st_num = _dw_stage(dw)
    eff_short = bool(
        allow_shadow_short
        or setup_lane in ("SHADOW_SHORT", "STAGE4_BEAR_PUT")
        or (st_num == 4 and dw.get("spy_above_ema20") is False)
    )
    if eff_short:
        # A zoned Pine LONG plan that price is still at/above is real structure: never discard it for a
        # bear-put lane. FCNCA 2026-11-24 was flipped to SHADOW_SHORT while both models published a valid
        # LONG pullback (zone 2059.01-2085.85, stop 2027.81), so 75k chars of LONG research were thrown away.
        _pl_px = cur_px or (pl["close"] if pl else 0.0)
        _ps_px = cur_px or (ps["close"] if ps else 0.0)
        _pl_zoned = bool(pl and pl.get("zone_low") and pl.get("zone_high") and _pl_px >= pl["zone_low"])
        if setup_lane in ("SHADOW_SHORT", "STAGE4_BEAR_PUT") and (ps or not pl) and not _pl_zoned:
            return SIDE_SHORT
        if ps and st_num == 4:
            if not pl or not pl.get("zone_high") or (
                pl.get("zone_low") and _pl_px < pl["zone_low"]
            ) or (
                ps.get("zone_low") and abs(ps["zone_low"] - _ps_px) <= abs(_pl_px - pl["zone_high"])
            ):
                return SIDE_SHORT
    if pl:
        return SIDE_LONG
    if setup_lane == "RSI2" and rsi2_order_live(dw):
        return SIDE_LONG
    if eff_short and (setup_lane in ("SHADOW_SHORT", "STAGE4_BEAR_PUT") or ps):
        return SIDE_SHORT
    if force:
        return SIDE_SHORT if (eff_short and ps) else SIDE_LONG
    return None


def bar_is_forming(bar_date: Any, captured_at: datetime, close_hm: Optional[Tuple[int, int]] = None) -> bool:
    """True if the Daily bar for *bar_date* was not yet final when *captured_at* was taken (exchange close + 1 min ET)."""
    from src.utils.market_calendar import bar_final_time_et, to_et

    raw = str(bar_date or "")[:10]
    try:
        bd = date.fromisoformat(raw)
    except ValueError:
        return False
    cap_et = to_et(captured_at)
    if cap_et.date() < bd:
        return True
    if cap_et.date() > bd:
        return False
    return cap_et < bar_final_time_et(bd)


def ladder(reg: Dict[str, Dict[str, Any]], atr: Optional[float], pine_target: Optional[float] = None) -> str:
    from src.tracking.trade_rules import STOP_ATR_MIN as _LADDER_STOP_MIN

    close = reg.get("CLOSE", {}).get("price")
    atr_floor_px = (reg.get("ATR_FLOOR_STOP") or {}).get("price")
    rows = []
    for name, v in sorted(reg.items(), key=lambda kv: -kv[1]["price"]):
        rel = (f"{(v['price'] - close) / atr:+.2f} ATR, {100 * (v['price'] - close) / close:+.2f}% vs close"
               if close and atr and name != "CLOSE" else "close")
        tags = ""
        # Contract rule 3: a legal long stop is DYNAMIC_STRUCTURAL_STOP or any level at/below ATR_FLOOR_STOP.
        # Tagging it here is what keeps the writer off the 28x/month "stop inside noise" failure mode.
        if name != "CLOSE" and close and v["price"] < close:
            if name == "DYNAMIC_STRUCTURAL_STOP" or (atr_floor_px and v["price"] <= atr_floor_px + 1e-9):
                tags += " [LEGAL LONG STOP]"
                if pine_target and pine_target > close:
                    rr = (pine_target - close) / (close - v["price"])
                    tags += f" (R:R from close {rr:.2f})"
            elif (atr_floor_px and v["price"] > atr_floor_px + 1e-9) or (atr and close - v["price"] < _LADDER_STOP_MIN * atr):
                tags += " [ENTRY/SUPPORT ONLY — inside noise as a stop]"
        rows.append(f"{name} {v['price']:.2f} ({rel}; {v['source']}){tags}")
    return "\n".join(rows)


def _allowed_numbers(reg: Dict[str, Dict[str, Any]], dw: Dict[str, Any], sections: List[Tuple[str, str]]) -> List[float]:
    vals = [v["price"] for v in reg.values()]
    vals += [x for v in dw.values() if not isinstance(v, str) or len(v) < 400 for x in _scalars(v)]
    for _, body in sections:
        vals += [float(t) for t in re.findall(r"\d+(?:\.\d+)?|\.\d+", str(body).replace(",", ""))]
    return vals


_DOLLAR = re.compile(r"(?<![\w.])\$(\d[\d,]*(?:\.\d+)?)(\s?(?:[BMKT]\b|billion|million|thousand|trillion))?", re.I)


def annotate(text: str, allowed: List[float]) -> Tuple[str, int]:
    """Mark per-share dollar figures that match no source, data column or level. Nothing is removed or rewritten."""
    count = 0

    def mark(m: "re.Match[str]") -> str:
        nonlocal count
        tok = m.group(1).replace(",", "")
        if m.group(2) or _matches(tok, allowed):
            return m.group(0)
        count += 1
        return m.group(0) + " ⚠️"

    return _DOLLAR.sub(mark, text), count


def code_facts(dw: Dict[str, Any], reg: Dict[str, Dict[str, Any]], atr: Optional[float], forming: bool,
               e_date: Optional[str], e_days: Optional[int], ts: Dict[str, Any],
               bars: Optional[List[Dict[str, Any]]] = None, setup_lane: Optional[str] = None) -> str:
    """Section S0: numbers code computed or read from the export. Citable like any source."""
    keys = ("Exp Move Pct 21b", "Energy IV Rank Pct", "Ext Z Self Relative", "Ext Pct vs MA200", "Long RR At Market",
            "Action Long Code", "Stage")
    lines = [f"Bar {dw.get('bar_date') or dw.get('time')} ({'forming' if forming else 'closed'})",
             f"ATR14 {atr:.2f}" if atr else "ATR14 unavailable", f"Pine state {ts.get('label')}"]
    lines += [f"{k} {_fmt(dw.get(k))}"
              + (" (HV-derived rank from the Pine export, not market IV)" if k == "Energy IV Rank Pct"
                 else " (computed against Pine stop; invalid if binding stop differs)" if k == "Long RR At Market"
                 else "")
              for k in keys if dw.get(k) is not None]
    if any(dw.get(k) is not None for k in ("DMI DI Plus", "DMI DI Minus", "ADX 14")):
        lines.append(f"DMI: DI+ {_fmt(dw.get('DMI DI Plus'))} / DI- {_fmt(dw.get('DMI DI Minus'))} / ADX {_fmt(dw.get('ADX 14'))}")
    if not forming and dw.get("RVOL Vs Avg") is not None:
        lines.append(f"RVOL Vs Avg {_fmt(dw.get('RVOL Vs Avg'))}")
    if e_date:
        lines.append(f"Next earnings {e_date}" + (f", {e_days} trading days" if e_days is not None else ""))
    rx = [ev for ev in dw.get("_earnings_reaction_events") or [] if isinstance(ev, dict)]
    lines += [f"Earnings {ev.get('date')}: EPS {ev.get('eps_reported')} vs est {ev.get('eps_estimate')}, surprise "
              f"{ev.get('surprise_pct')}%, gap {ev.get('gap_pct')}%, day {ev.get('day_ret_pct')}%" for ev in rx[-4:]]
    lines += chart_truth(dw, reg, atr, bars or [], forming)
    try:
        from src.logic.deep_research.context_builder import format_decoded_pine_telemetry
        _tel = format_decoded_pine_telemetry(
            dw, setup_lane=setup_lane, header="DECODED PINE TELEMETRY (pre-decoded bitpacks)",
        )
        if _tel:
            lines.append(_tel)
    except Exception:
        pass
    return "\n".join(lines) + "\n\nLEVEL LADDER (high to low)\n" + ladder(reg, atr, pine_target=(reg.get("PINE_TARGET") or {}).get("price"))


def chart_truth(dw: Dict[str, Any], reg: Dict[str, Dict[str, Any]], atr: Optional[float],
                bars: List[Dict[str, Any]], forming: bool) -> List[str]:
    """What the bar did against the levels, and what the export's names actually mean."""
    col = lambda b, k: _f(b.get(k))
    closes = [x for x in (col(b, "close") for b in bars) if x]
    out = ["MA 20 Fast / MA 50 Mid / MA 200 Slow are EMAs; sma20 / sma50 / sma200 are simple averages",
           "Weinstein MA 150 is a 150-bar Hull MA (fast), not Weinstein's 30-week SMA"]
    if not bars:
        return out
    b, lo, c = bars[-1], col(bars[-1], "low"), col(bars[-1], "close")
    stop = (reg.get("PINE_STOP") or {}).get("price")
    if lo and stop and atr:
        out.append(f"Bar low {lo:.2f} is {abs(lo - stop) / atr:.2f} ATR {'above' if lo > stop else 'at or BELOW'} PINE_STOP {stop:.2f}"
                   + ("; this bar already traded through the stop" if lo <= stop else ""))
    if len(bars) >= 2 and lo and c:
        pb, pt = col(bars[-2], "Long Entry Zone Bot"), col(bars[-2], "Long Entry Zone Top")
        if pb and pt:
            st = "held" if lo >= pb else ("pierced, closed back inside or above" if c >= pb else "BROKEN, closed below it")
            out.append(f"Prior bar zone {pb:.2f}-{pt:.2f}: {st}")
    if len(closes) >= 161:
        sma = lambda i: sum(closes[len(closes) - 150 - i:len(closes) - i]) / 150
        s0, s10 = sma(0), sma(10)
        out.append(f"30-week SMA (150-day) {s0:.2f}, {'rising' if s0 > s10 else 'falling'} over 10 bars; "
                   f"close {'above' if c > s0 else 'below'} it")
    if len(closes) >= 30 and c:
        up = dn = 0.0
        prev = cur = None
        for i in range(1, len(closes)):
            d = closes[i] - closes[i - 1]
            up, dn = up * 0.5 + max(d, 0) * 0.5, dn * 0.5 + max(-d, 0) * 0.5
            prev, cur = (None if i == 1 else cur), (100.0 if dn == 0 else 100 - 100 / (1 + up / dn))
        ema200 = _f(dw.get("MA 200 Slow"))
        if forming and prev is not None and cur < 10 <= prev and ema200 and c > ema200:
            out.append(f"RSI2 {cur:.2f} crossed below 10 above EMA200 on this forming bar; Pine arms the RSI2 order only "
                       "at the daily close")
    sups = [x for x in (dw.get("_underlying_key_supports") or []) if isinstance(x, (int, float))]
    hit = [f"{x:.2f}" for x in sups if lo and lo < x]
    if hit:
        out.append(f"Key supports traded through this bar: {', '.join(hit)}")
    return out


WRITER_SYS = """You write the research decision for {ticker}, side {side}. Code owns every price. You choose levels by NAME from
the LEVEL LADDER in [S0] (Pine, options walls, conformal bands, HTF averages, key support/resistance, gaps, volume profile,
daily highs/lows) and write the reasoning. Output one JSON object and nothing else:
{{"side": "{side}",
 "verdict": "ENTER|ARMED|WATCH|WATCH (EVENT RISK)|CASH_SKIP — or HOLD|TRIM|EXIT when POSITION MODE is MANAGE (core compounders >=10% book weight or GOOGL/GOOG/AMZN/MSFT/AAPL/META/NVDA: use HOLD with trim NONE unless business fundamentals break)",
 "veto": "NONE|EVENT_RISK|HARD_FUNDAMENTAL",
 "veto_fact": "dated fact behind a veto, else empty",
 "entry": {{"kind": "ZONE|LIMIT|BREAKOUT|NEXT_OPEN|NONE", "low": "<LEVEL or null>", "high": "<LEVEL or null>", "trigger": "<LEVEL or null>"}},
 "stop": "<LEVEL>", "target_1": "<LEVEL>", "target_2": "<LEVEL or null>", "trim": "NONE|THIRD|HALF|ALL",
 "scenarios": [{{"kind": "PULLBACK|BREAKOUT", "trigger": "<LEVEL>", "zone_low": "<LEVEL or null>", "stop": "<LEVEL>",
                "target": "<LEVEL>", "window_end": "YYYY-MM-DD", "confirm": ["check"], "thesis": "one line"}}],
 "earnings_stance": "NONE|EXIT_BEFORE|HOLD_THROUGH|EARNINGS_PLAY",
 "earnings_rationale": "one line",
 "ex_earnings": {{"verdict": "ENTER|ARMED|WATCH|CASH_SKIP",
                "entry": {{"kind": "ZONE|LIMIT|BREAKOUT|NONE", "low": "<LEVEL or null>", "high": "<LEVEL or null>", "trigger": "<LEVEL or null>"}},
                "stop": "<LEVEL>", "target_1": "<LEVEL>", "target_2": "<LEVEL or null>",
                "read": "what this tape does if there were NO earnings event — the counterfactual trade the binary is hiding, 1-2 lines"}} or null,
 "why_now": "why this setup matters now rather than later, 1-2 lines",
 "edge": "what the market may be overlooking — the variant perception, 1-2 lines",
 "technicals": ["the technical read from the Data Window and Quant facts: trend, key levels, volume, momentum, 3-5 lines"],
 "style": {{"best_fit": "SWING|POSITION|LONG_TERM|AVOID", "reason": "one line"}},
 "scenarios_bbb": [{{"case": "BULL|BASE|BEAR", "level": "<LEVEL>", "by": "YYYY-MM-DD",
                    "drivers": ["what gets it there"], "assumptions": ["what must hold"]}}],
 "catalysts": [{{"date": "YYYY-MM-DD", "event": "what happens, with a citation to the source that gives the date",
                 "if_good": "effect if it breaks well", "if_bad": "effect if it breaks badly"}}],
 "horizons": {{"1W": {{"stance": "FAVORABLE|NEUTRAL|UNFAVORABLE|NOT_ASSESSED", "why": "reason specific to this horizon"}},
              "1M": {{"stance": "...", "why": "..."}}, "3M": {{"stance": "...", "why": "..."}},
              "6M": {{"stance": "...", "why": "..."}}, "1Y": {{"stance": "...", "why": "..."}},
              "MULTI_YEAR": {{"stance": "...", "why": "..."}}}},
 "market_context": ["sector, macro and sell-side context for this name, 2-5 lines (analyst targets and rating changes, guidance commentary, insider and institutional flow); every line states the link to THIS ticker, at most one line may be generic macro"],
 "transmission": [{{"event": "dated event with [S<n>]", "status": "VERIFIED|SCENARIO",
                   "channel": "a CHANNEL name from the table below",
                   "chain": [{{"step": "one link of the causal path", "kind": "FACT|INFERENCE"}}],
                   "exposure": "how THIS ticker is exposed, cited", "direction": "HEADWIND|TAILWIND|MIXED",
                   "horizon": "1W|1M|3M|6M|1Y|MULTI_YEAR",
                   "confirm": [{{"symbol": "a proxy from the channel", "move": "UP|DOWN"}}],
                   "invalidate": "one line"}}],
 "risks": ["external, dated events and exposures (macro prints, legal, financing), 3-5 lines"],
 "wrong_if": "the single clearest falsifier of this thesis, 1-2 lines",
 "vs_alternatives": "versus doing nothing or holding SPY, weighing the quant base rates, 1-2 lines",
 "fundamentals": ["reported actuals, 4-6 lines, every figure cited ONLY to sections titled 'SEC ...' or 'Broker fundamentals' (NEVER cite the Finnhub/AV 'Fundamentals' summary section here — put its P/E, ROE, Debt/Equity, and margin ratios in market_context instead, or code will strip the line): revenue and earnings growth, margins, free cash flow (OCF minus capex), balance sheet, EPS; analyst targets, ratings, guidance commentary and insider flow also go in market_context"],
 "thesis": ["the case FOR the trade, 3-5 lines, weighing fundamentals and news together with the technicals"], "case_against": ["the argument that this thesis is wrong: interpretation, positioning and valuation, 3-5 lines; never restate a figure already given in `risks`"],
 "news_synthesis": ["dated company, sector and macro news that moves the stock, 4-8 lines, each with an ISO date"],
 "concurrence": ["what Report A and Report B agree on, 1-2 lines"],
 "conflicts": ["where Report A and Report B disagree and which side the sources support, 0-4 lines"]}}

TOOLS: get_candles gives today's live intraday candles. Call it with the ladder prices you are weighing (zone, stop,
targets, triggers) before you decide. When Report A/B or the SOURCES are thin, stale or contradictory on fundamentals,
news, filings or options, research it yourself with search_web, fetch_finnhub_news, fetch_sec_filings,
fetch_earnings_release, fetch_earnings_calendar, fetch_options_chain, fetch_gex or fetch_schwab_options_flow.
Every tool result becomes a SOURCES section; cite it like any source.

HARD RULES (code asserts every one; a violation in a level or plan field discards the plan; an untraceable narrative line is withheld):
1. Every level is a ladder NAME. Never write a price or any number in a level field.
2. Every number in a text field must be copied from a source and followed by its citation: [S<n>] for a SOURCES section,
   [DW:<exact column>] for a Data Window field, [L:<LEVEL>] for a ladder level. Example: "revenue grew 12% [S3]".
   Code checks each number against what it cites. RESEARCH INPUTS are not citable. Never compute a new number (no
   ratios, sums or distances you derived). Dates are written YYYY-MM-DD and cited the same way; names such as MA200,
   RSI2, Q3, 8-K need no citation.
3. LONG geometry: stop < entry low <= entry high < target_1 < target_2; stop at DYNAMIC_STRUCTURAL_STOP or at/below ATR_FLOOR_STOP
   (NEVER pick PINE_STOP when PINE_STOP sits above ATR_FLOOR_STOP / DYNAMIC_STRUCTURAL_STOP; NEXT_OPEN is exempt: its RSI2_STOP is the
   measured fixed stop); RR_FLOOR_LIMIT is the highest entry reaching the floor ({floor:g}) (use RR_FLOOR_LIMIT as BOTH entry low and high, paired with RR_FLOOR_STOP when present).
   SHORT geometry (when side is SHORT): target_2 < target_1 < entry low <= entry high < stop; stop at DYNAMIC_SHORT_STRUCTURAL_STOP or
   at/above ATR_CEILING_STOP (NEVER pick PINE_SHORT_STOP when tighter than ATR_CEILING_STOP); RR_CEILING_LIMIT is the lowest entry reaching
   the floor ({floor:g}) (use RR_CEILING_LIMIT as BOTH entry low and high, paired with RR_CEILING_STOP when present). Never use a *_STOP or *_TARGET level as an entry. When no zone entry meets the floor: use entry kind NONE with a
   PULLBACK/BREAKOUT scenario, or CASH_SKIP. The stop you name is the only "stop":
   PINE_STOP and ATR_FLOOR_STOP are reference levels — never call them "the stop", and cite ATR_FLOOR_STOP touch
   odds only when the stop field is ATR_FLOOR_STOP. Pivot levels (PIVOT_S1, PIVOT_S2, PIVOT_R1, PIVOT_R2) are also valid ladder anchors.
4. LONG: ZONE/LIMIT entries rest at or below CLOSE; BREAKOUT triggers sit above CLOSE. SHORT: ZONE/LIMIT entries rest at
   or above CLOSE; BREAKOUT triggers sit below CLOSE. NEXT_OPEN is only the RSI2 order with RSI2_CEILING / RSI2_STOP / RSI2_TARGET.
5. ENTER when STATE says ACTIONABLE (or RSI2 order pending, or SHORT geometry clears R:R >= {floor:g} inside the zone),
   the bar is CLOSED (or a forming bar has live quote confirmation inside the zone with R:R >= {floor:g}), earnings are
   outside the block window and veto is NONE. ARMED needs a resting entry beyond CLOSE, a BREAKOUT trigger, or a scenario.
6. Earnings within {block} trading days: veto EVENT_RISK and verdict WATCH (EVENT RISK) or CASH_SKIP.
   Earnings within {stance_days} trading days: earnings_stance must not be NONE.
   When earnings are within {block} trading days ex_earnings is REQUIRED: the plan you would bind if there
   were NO earnings event at all — the trade the binary veto is hiding. The main contract must answer
   "what do I do about the event"; ex_earnings answers "what happens once there is no event", because
   brokers and market makers position for the print and that positioning unwinds after it. Same
   ladder-NAME and geometry rules as the main plan (rules 3-4) against the same close; verdict is never
   WATCH (EVENT RISK). When earnings are outside the block window, write null.
   Narrative lists (fundamentals, thesis, case_against, news_synthesis, concurrence, conflicts) are always required in full, even for
   CASH_SKIP. Describe Report A/B disagreements in words or by [L:NAME] cite; do not copy numbers from the reports.
7. HARD_FUNDAMENTAL (guidance cut, fraud, accounting, pending deal, delisting) forces CASH_SKIP and no scenarios.
   CASH_SKIP carries entry kind NONE.
8. Scenarios: PULLBACK trigger below CLOSE with zone_low below the trigger and within one and a half ATR of it;
   BREAKOUT trigger above CLOSE. Stop at least the ATR floor below the fill, target within the expected-move cap,
   R:R at the trigger at least the floor. When STATE is ARMED and veto is NONE (no HARD_FUNDAMENTAL or earnings block),
   you MUST output ARMED (or WATCH) with the resting entry (e.g. PINE_ZONE_LOW..PINE_ZONE_HIGH or RR_FLOOR_LIMIT, stop
   DYNAMIC_STRUCTURAL_STOP or ATR_FLOOR_STOP, target_1 PINE_TARGET) — NEVER wipe a valid ARMED resting plan to CASH_SKIP. Use CASH_SKIP only when
   veto is HARD_FUNDAMENTAL, EVENT_RISK inside the block window, or STATE is NO_TRADE with no valid resting/breakout scenario.
9. scenarios_bbb: exactly one BULL, one BASE and one BEAR. `level` is a ladder NAME (code fills the price, the %
   move from the reference and the base-rate odds). `by` is a future ISO date. Bear below the reference (live or
   close) below bull, with base in between.
10. horizons: all six keys present; each `why` a different reason, specific to that horizon. The stance is for that
    horizon only. Day trading is never the style — this system trades daily/weekly setups and has no intraday edge.
11. catalysts: every `date` must appear in a cited source (the grounded catalyst calendar, the macro timeline or
    the earnings packet); cite the section in `event`.
12. transmission: 1-4 chains, each an event, then a channel, then the affected group, then this ticker. Every `event`
    carries a [S<n>] cite. VERIFIED needs a cited, dated source in `event`; without one the event is SCENARIO and
    its text must start with "If". FACT steps carry citations; INFERENCE steps contain no numbers. `channel` is a
    CHANNEL name from the table below and every `confirm` symbol is drawn from that channel's proxies. No
    probabilities. The chains are context only: they cannot change verdict, veto or levels.
13. POSITION MODE MANAGE (the user already holds this name): the verdict is HOLD, TRIM or EXIT.
    `stop` is a ladder NAME below the close — the protective exit for the shares, at least the ATR
    floor under the close. `target_1` and `target_2` are trim levels above the close. `trim` is
    NONE|THIRD|HALF|ALL: TRIM needs THIRD or HALF, EXIT needs ALL (or a named fraction), HOLD takes
    NONE. EXIT needs a cited reason in veto_fact or wrong_if. Entry geometry and the R:R floor do
    not apply — this is not an entry. When HAS_ENTRY_PLAN is yes you may instead write a normal
    ENTER/ARMED add plan under rules 3-8.
    HOLD means no sale today: if your why_now or edge argues for selling part now, the verdict is TRIM, and the
    named trim levels are future triggers. HOLD, TRIM and EXIT carry an empty `scenarios` list; adding shares is a
    separate decision."""

ADVERSARY_SYS = (
    "You audit a trade plan for {ticker}. Read the SOURCES and the PLAN. Answer FAIL if any source fact contradicts the "
    "thesis, if a material dated event inside the hold (earnings, offering, guidance cut, investigation, ruling, deal) is "
    "ignored, or if the verdict is not supported by the sources. Otherwise answer PASS. Reply with the single word PASS, or with "
    "FAIL: followed by one plain sentence naming the source fact [S<n>] that breaks the plan. "
    "Tape-regime note: a CHASE-PAUSED or SPY <= 20 EMA swing gate restricts tight-stop market-order chasing only - it never "
    "contradicts an ARMED resting pullback limit, an RSI2 ceiling order, a PEAD continuation, a QUALITY_BOTTOM_FISH tranche "
    "plan with a >= 1.25 ATR daily-close structural stop, or a defined-risk options structure; only a SECULAR_BEAR tape "
    "(falling 200 SMA) contradicts new long swing entries. Never FAIL a plan solely for being ARMED instead of ENTER."
)


def _llm(system: str, user: str, model_env: str, json_mode: bool, max_tokens: int,
         reasoning: Optional[str] = None) -> str:
    from src.clients.llm_client import query_local_llm, should_use_local_judge

    model = os.getenv(model_env) or os.getenv("CHAT_MODEL") or None
    use_openrouter = not should_use_local_judge()
    try:
        return query_local_llm(system_prompt=system, user_prompt=user, json_mode=json_mode, use_openrouter=use_openrouter,
                               model=model, use_tools=False, max_tokens=max_tokens,
                               reasoning_effort=reasoning or os.getenv("JUDGE_REASONING", "high")) or ""
    except Exception as e:
        logger.warning(f"{model_env} call failed: {e}")
        return ""


CANDLES_TOOL = {"type": "function", "function": {
    "name": "get_candles",
    "description": ("Live intraday candles for this ticker from the broker: day open/high/low/close, live quote, session "
                    "volume, and for every price you pass: crossed or not, first-touch time, held on close. Use it to see "
                    "what price is doing today at the ladder levels you are considering (zone, stop, targets, triggers). "
                    "Its output becomes a citable SOURCES section."),
    "parameters": {"type": "object", "properties": {
        "interval": {"type": "string", "enum": ["1m", "5m"]},
        "days": {"type": "integer", "description": "daily bars to include, default 5"},
        "levels": {"type": "array", "items": {"type": "number"}, "description": "ladder prices to evaluate"}}}}}


RESEARCH_TOOLS = ("search_web", "fetch_finnhub_news", "fetch_sec_filings", "fetch_earnings_release",
                  "fetch_earnings_calendar", "fetch_options_chain", "fetch_gex", "fetch_schwab_options_flow")
TOOL_OUTPUT_CAP = 12000


def _research_tool(name: str, a: Dict[str, Any], ticker: str) -> str:
    from types import SimpleNamespace
    from src.clients.llm_client import _HEAVY_SUMMARIZE_TOOLS, execute_tool_call, summarize_heavy_tool_external

    if name != "search_web":
        a = {**a, "ticker": ticker}
    call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(a)))
    res = str(execute_tool_call(call, chat_ticker=ticker))
    focus = str(a.get("focus") or "").strip()
    if name in _HEAVY_SUMMARIZE_TOOLS and (len(res) > TOOL_OUTPUT_CAP or (focus and len(res) > 1200)):
        res = summarize_heavy_tool_external(name, res, focus=focus, max_chars=4000)
    return res[:TOOL_OUTPUT_CAP]


def _writer(system: str, user: str, ticker: str, sections: List[Tuple[str, str]], max_rounds: int = 5,
            reasoning: Optional[str] = None, max_tokens_cap: Optional[int] = None) -> str:
    """Writer with get_candles plus research tools. Each tool result is appended to `sections` so its numbers are citable and traced."""
    from src.clients.llm_client import TOOLS, _build_client_and_model, _probe_local_is_glimmer, should_use_local_judge
    from src.tracking.candle_service import get_candles_tool

    tools = [CANDLES_TOOL] + [t for t in TOOLS if t.get("function", {}).get("name") in RESEARCH_TOOLS]

    try:
        use_local_writer = should_use_local_judge()
        logger.info(f"[{ticker}] writer arbitration routing: {'LOCAL (forced or GPU idle)' if use_local_writer else 'CLOUD'}")
        client, model, provider = _build_client_and_model(not use_local_writer, model=os.getenv("WRITER_MODEL") or os.getenv("CHAT_MODEL"))
        client.max_retries = 0  # SDK's two slow retries become one fast manual retry below
    except Exception as e:
        logger.warning(f"writer client unavailable: {e}")
        return ""
    if provider == "openrouter":
        extra = {"reasoning": {"effort": reasoning or os.getenv("JUDGE_REASONING", "high")}}
    elif provider == "local":
        extra = {"cache_prompt": True}
        if not _probe_local_is_glimmer():
            extra["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        extra = {}
    timeout = float(os.getenv("WRITER_TIMEOUT", "180") or 180)
    from src.logic.anti_hallucination import ensure_anti_hallucination_directive

    max_out = int(max_tokens_cap or os.getenv("WRITER_MAX_TOKENS", "24000"))
    msgs: List[Dict[str, Any]] = [
        {"role": "system", "content": ensure_anti_hallucination_directive(system)},
        {"role": "user", "content": user},
    ]

    def _call(kw: Dict[str, Any]) -> Optional[Any]:
        try:
            return client.chat.completions.create(**kw).choices[0]
        except Exception as e:
            logger.warning(f"[{ticker}] writer call failed ({type(e).__name__}: {e}); one fast retry")
            kw_retry = dict(kw)
            if provider == "openrouter" and "timeout" in f"{type(e).__name__} {e}".lower():
                eb_r = dict(kw_retry.get("extra_body") or {})
                eb_r["reasoning"] = {"effort": "low"}
                kw_retry["extra_body"] = eb_r
            try:
                return client.chat.completions.create(**kw_retry).choices[0]
            except Exception as e2:
                logger.warning(f"[{ticker}] writer retry failed ({type(e2).__name__}: {e2})")
                return None

    from src.utils.research_wrap_up import is_wrap_up_requested
    if is_wrap_up_requested(ticker=ticker):
        max_rounds = 0
        if provider == "openrouter":
            extra = {"reasoning": {"effort": "low"}}
        logger.info(f"[{ticker}] ⚡ Wrap-up requested — external writer finalizing JSON immediately (0 extra tool rounds).")
    force_json_now = False
    for rnd in range(max_rounds + 2):
        if rnd > max_rounds and not force_json_now:
            break
        kw: Dict[str, Any] = {"model": model, "messages": msgs, "temperature": 0.0, "max_tokens": max_out, "seed": 42}
        if extra:
            kw["extra_body"] = extra
        if timeout:
            kw["timeout"] = timeout
        if rnd < max_rounds and not force_json_now:
            kw["tools"] = tools
        elif provider == "local":
            kw["response_format"] = {"type": "json_object"}
        choice = _call(kw)
        if choice is None:
            return ""
        msg = choice.message
        calls = getattr(msg, "tool_calls", None) or []
        if calls:
            msgs.append({"role": "assistant", "content": msg.content or "",
                         "tool_calls": [{"id": c.id, "type": "function", "function": {"name": c.function.name,
                                                                                     "arguments": c.function.arguments}} for c in calls]})
            for c in calls:
                try:
                    a = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    a = {}
                if c.function.name in RESEARCH_TOOLS:
                    try:
                        out = _research_tool(c.function.name, a, ticker)
                    except Exception as e:
                        out = f"Error: {type(e).__name__}"
                    sections.append((f"Judge research ({c.function.name} {json.dumps(a)[:120]})", out))
                    logger.info(f"[{ticker}] writer tool {c.function.name} -> S{len(sections) - 1}")
                    msgs.append({"role": "tool", "tool_call_id": c.id, "content": f"[S{len(sections) - 1}] cite this section as [S{len(sections) - 1}]\n{out}"})
                    continue
                levels = [float(x) for x in a.get("levels") or [] if isinstance(x, (int, float, str)) and re.fullmatch(r"\s*[\d.]+\s*", str(x))]
                interval = a.get("interval") if a.get("interval") in ("1m", "5m") else "5m"
                try:
                    out = get_candles_tool(ticker=ticker, interval=interval, days=max(1, min(int(a.get("days") or 5), 60)), levels=levels)
                except Exception as e:
                    out = f"Error: {type(e).__name__}"
                sections.append((f"Intraday candles (get_candles {interval}, levels {levels})", out))
                logger.info(f"[{ticker}] writer tool get_candles({interval}, {levels}) -> S{len(sections) - 1}")
                msgs.append({"role": "tool", "tool_call_id": c.id, "content": f"[S{len(sections) - 1}] cite this section as [S{len(sections) - 1}]\n{out}"})
            continue
        content = msg.content or ""
        finish = getattr(choice, "finish_reason", None)
        if "<tool_call>" in content and not force_json_now:
            msgs.append({"role": "assistant", "content": content})
            msgs.append({"role": "user", "content": "Do not output raw <tool_call> XML. Output ONLY the final JSON object now."})
            force_json_now = True
            continue
        if finish == "stop" and content.strip():
            return content
        logger.warning(f"[{ticker}] writer finish_reason={finish} content={len(content)} chars; "
                       "retrying once with low reasoning and a larger budget")
        kw2: Dict[str, Any] = {"model": model, "messages": msgs, "temperature": 0.0,
                               "max_tokens": max_out * 2, "seed": 42}
        if provider == "openrouter":
            kw2["extra_body"] = {"reasoning": {"effort": "low"}}
        if timeout:
            kw2["timeout"] = timeout
        choice2 = _call(kw2)
        if choice2 is not None:
            c2 = choice2.message.content or ""
            finish2 = getattr(choice2, "finish_reason", None)
            logger.info(f"[{ticker}] writer salvage retry finish_reason={finish2} content={len(c2)} chars")
            if (finish2 == "stop" and c2.strip()) or len(c2) > len(content):
                return c2
        return content
    return ""


PARSE_REQUIRED_KEYS = ("side", "verdict", "entry", "stop", "target_1")


def _json_scan(s: str) -> Tuple[List[str], bool, List[int], Optional[int]]:
    """(open brackets, in-string flag, structural comma indexes, index where the top-level value closed)."""
    stack: List[str] = []
    in_str = False
    esc = False
    commas: List[int] = []
    end: Optional[int] = None
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack and ((stack[-1] == "{") == (ch == "}")):
                stack.pop()
                if not stack and end is None:
                    end = i + 1
            else:
                break
        elif ch == ",":
            commas.append(i)
    return stack, in_str, commas, end


def _repair_json(s: str) -> Optional[str]:
    """Salvage a truncated top-level object: drop trailing junk or the incomplete tail, then close open strings/arrays/objects."""
    stack, in_str, commas, end = _json_scan(s)
    if end:
        return s[:end]
    closers = {"{": "}", "[": "]"}
    cands: List[str] = []
    cand = s + ('"' if in_str else "")
    st, still_str, _, _ = _json_scan(cand)
    if not still_str:
        cands.append(cand + "".join(closers[c] for c in reversed(st)))
    if commas:
        head = s[:commas[-1]]
        st, istr, _, _ = _json_scan(head)
        if not istr:
            cands.append(head + "".join(closers[c] for c in reversed(st)))
    for c in cands:
        try:
            json.loads(c)
            return c
        except json.JSONDecodeError:
            continue
    return None


def parse_json(text: str) -> Optional[Dict[str, Any]]:
    t = text or ""
    fence = re.search(r"```(?:json|JSON)?\s*(.*?)```", t, re.S)
    body = fence.group(1) if fence else t
    m = re.search(r"\{.*\}", body, re.S)
    d = None
    if m:
        try:
            d = json.loads(m.group(0))
        except json.JSONDecodeError:
            d = None
    if d is None:
        i = body.find("{")
        if i >= 0:
            fixed = _repair_json(body[i:])
            if fixed:
                try:
                    d = json.loads(fixed)
                    if isinstance(d, dict) and not all(k in d for k in PARSE_REQUIRED_KEYS):
                        logger.warning("repaired JSON dropped: missing required keys "
                                       f"{[k for k in PARSE_REQUIRED_KEYS if k not in d]}")
                        return None
                except json.JSONDecodeError:
                    d = None
    return d if isinstance(d, dict) else None


def adversary_verdict(text: str) -> str:
    last = ([ln for ln in str(text or "").splitlines() if ln.strip()] or [""])[-1]
    return "PASS" if last.strip().strip(".*`\"'").upper() == "PASS" else "FAIL"


def adversary_has_verdict(text: str) -> bool:
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    return bool(lines) and (adversary_verdict(text) == "PASS" or bool(re.match(r"^\W*FAIL\b", lines[0], re.I)))


def adversary_reason(text: str) -> str:
    return " ".join(re.sub(r"^\W*FAIL\W*", "", str(text or "").strip(), flags=re.I).split())[:400]


def _level(reg: Dict[str, Dict[str, Any]], v: Any, field: str, fails: List[str], required: bool) -> Optional[Dict[str, Any]]:
    if v in (None, "", "null", "NONE"):
        if required:
            fails.append(f"{field}: missing level")
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\s*\$?[\d.,]+\s*", v)):
        fails.append(f"{field}: numeric level is banned ({v!r})")
        return None
    if not isinstance(v, str) or v.strip().upper() not in reg:
        fails.append(f"{field}: {v!r} is not a ladder level")
        return None
    name = v.strip().upper()
    return {"level": name, **reg[name]}


LIST_KEYS = ("fundamentals", "thesis", "case_against", "news_synthesis", "concurrence", "conflicts")
SOFT_SCALAR_KEYS = ("why_now", "edge", "wrong_if", "vs_alternatives")
SOFT_LIST_KEYS = ("technicals", "market_context", "risks")


def _as_list(v: Any) -> List[Any]:
    """Coerce string or list into a clean list, preventing character-by-character iteration."""
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


def _prose_fields(obj: Dict[str, Any]) -> List[Tuple[str, str]]:
    out = [("veto_fact", obj.get("veto_fact")), ("earnings_rationale", obj.get("earnings_rationale"))]
    out += [(k, obj.get(k)) for k in SOFT_SCALAR_KEYS]
    for key in (*LIST_KEYS, *SOFT_LIST_KEYS):
        val = _as_list(obj.get(key))
        obj[key] = val
        out += [(f"{key}[{i}]", t) for i, t in enumerate(val)]
    st = obj.get("style")
    if isinstance(st, dict):
        out.append(("style.reason", st.get("reason")))
    for i, s in enumerate(obj.get("scenarios_bbb") or []):
        if isinstance(s, dict):
            for field in ("drivers", "assumptions"):
                out += [(f"scenarios_bbb[{i}].{field}[{j}]", t) for j, t in enumerate(s.get(field) or [])]
    for i, c in enumerate(obj.get("catalysts") or []):
        if isinstance(c, dict):
            out += [(f"catalysts[{i}].{f}", c.get(f)) for f in ("event", "if_good", "if_bad")]
    for k, v in (obj.get("horizons") or {}).items():
        if isinstance(v, dict):
            out.append((f"horizons.{k}.why", v.get("why")))
    for i, s in enumerate(obj.get("scenarios") or []):
        if isinstance(s, dict):
            out.append((f"scenarios[{i}].thesis", s.get("thesis")))
            out += [(f"scenarios[{i}].confirm[{j}]", c) for j, c in enumerate(s.get("confirm") or [])]
    xe = obj.get("ex_earnings")
    if isinstance(xe, dict):
        out.append(("ex_earnings.read", xe.get("read")))
    return [(k, str(v)) for k, v in out if v]


def _figures(t: Any) -> set:
    t = _CITE.sub("", str(t or ""))
    return {d for d in _DATE.findall(t)} | {m.group(1).replace(",", "") for m in _NUM.finditer(_DATE.sub("", t))}


def _drop_repeated_case(obj: Dict[str, Any], withheld: List[str]) -> None:
    """A case_against line whose every figure `risks` already states adds nothing new: drop it."""
    seen = set().union(*[_figures(t) for t in obj.get("risks") or []]) if obj.get("risks") else set()
    items = list(obj.get("case_against") or [])
    keep = []
    for i, t in enumerate(items):
        f = _figures(t)
        if f and f <= seen:
            withheld.append(f"case_against[{i}] repeats figures already in risks")
        else:
            keep.append(t)
    obj["case_against"] = keep or items[:1]


def _withholdable(k: str) -> bool:
    if k in ("earnings_rationale", "ex_earnings.read") or k in SOFT_SCALAR_KEYS:
        return True
    if k.startswith(tuple(f"{x}[" for x in (*LIST_KEYS, *SOFT_LIST_KEYS))):
        return True
    if k.startswith(("scenarios_bbb[", "catalysts[", "horizons.", "style.")):
        return True
    return bool(re.fullmatch(r"scenarios\[\d+\]\.confirm\[\d+\]", k))


def _sync_snapped_stop_prose(obj: Dict[str, Any], old_nm: Optional[str], old_px: Optional[float], new_nm: str) -> None:
    """After mechanical stop snap (old_nm -> new_nm), rewrite pure name/cite references in prose so thesis/technicals
    never contradict the binding stop; skip lines that cite old_px or touch odds of old_nm."""
    if not old_nm or old_nm == new_nm or not isinstance(obj, dict):
        return
    px_re = re.compile(rf"\b{re.escape(f'{old_px:.2f}')}\b") if old_px else None
    touch_re = re.compile(rf"\b{re.escape(old_nm)}\b[^\n.;]{{0,30}}\btouch", re.I)
    tag_re = re.compile(rf"\b{re.escape(old_nm)}\s*\[L:{re.escape(old_nm)}\]|\[L:{re.escape(old_nm)}\]|\b{re.escape(old_nm)}\b")

    def _fix(s: str) -> str:
        if old_nm not in s:
            return s
        if (px_re and px_re.search(s)) or touch_re.search(s):
            return s
        return tag_re.sub(lambda m: f"[L:{new_nm}]" if m.group(0).startswith("[L:") else new_nm, s)

    for k in SOFT_SCALAR_KEYS:
        if k != "vs_alternatives" and isinstance(obj.get(k), str):
            obj[k] = _fix(obj[k])
    for key in (*LIST_KEYS, *SOFT_LIST_KEYS):
        if isinstance(obj.get(key), list):
            obj[key] = [_fix(t) if isinstance(t, str) else t for t in obj[key]]


def _scrub_bad(obj: Dict[str, Any], bad: set) -> None:
    """Remove withheld narrative items in place: scalars blanked, list items dropped."""
    for k in ("earnings_rationale", *SOFT_SCALAR_KEYS):
        if k in bad:
            obj[k] = ""
    for key in (*LIST_KEYS, *SOFT_LIST_KEYS):
        val = _as_list(obj.get(key))
        obj[key] = [t for i, t in enumerate(val) if f"{key}[{i}]" not in bad]
    if isinstance(obj.get("style"), dict) and "style.reason" in bad:
        obj["style"]["reason"] = ""
    for i, s in enumerate(obj.get("scenarios_bbb") or []):
        if isinstance(s, dict):
            for field in ("drivers", "assumptions"):
                if isinstance(s.get(field), list):
                    s[field] = [t for j, t in enumerate(s[field]) if f"scenarios_bbb[{i}].{field}[{j}]" not in bad]
    for i, c in enumerate(obj.get("catalysts") or []):
        if isinstance(c, dict):
            for f in ("event", "if_good", "if_bad"):
                if f"catalysts[{i}].{f}" in bad:
                    c[f] = ""
    for k, v in (obj.get("horizons") or {}).items():
        if isinstance(v, dict) and f"horizons.{k}.why" in bad:
            v["why"] = ""
    if isinstance(obj.get("ex_earnings"), dict) and "ex_earnings.read" in bad:
        obj["ex_earnings"]["read"] = ""


_NOT_PRICE = re.compile(r"\s*(?:days?|weeks?|months?|bars?|sessions?|trading|[sd]?ma|ema|sma|hours?|times|x)\b", re.I)
_SEC_FEED = re.compile(r"^(SEC |Broker fundamentals|Judge research \(fetch_sec|Judge research \(fetch_earnings_release)", re.I)
_UNVERIFIED_TITLE = re.compile(r"grounded|search|news|dossier|^macro", re.I)


def check(obj: Optional[Dict[str, Any]], *, side: str, reg: Dict[str, Dict[str, Any]], atr: Optional[float],
          em_pct: float, forming: bool, state: str, rsi2_ready: bool, earnings_days: Optional[int],
          earnings_date: Optional[str], block_days: int, today: date, sections: List[Tuple[str, str]],
          dw: Dict[str, Any], live: Optional[float] = None,
          quant: Optional[Dict[str, Any]] = None,
          tape: Optional[Dict[str, Any]] = None,
          manage: bool = False, has_entry_plan: bool = True,
          setup_lane: Optional[str] = None) -> Tuple[Dict[str, Any], List[str]]:
    """Resolve level names to prices and assert the object. Returns (resolved, failures); nothing is modified."""
    from src.logic.scenario_plans import _rr_floor, normalize
    from src.tracking.trade_rules import MIN_STOP_DIST_EXEMPT_LANES, MIN_STOP_DIST_PCT, STOP_ATR_MIN, T1_MAX_EXPECTED_MOVE_MULT

    fails: List[str] = []
    if not isinstance(obj, dict):
        return {}, ["writer emitted no parseable JSON object"]
    if not atr:
        return {}, ["ATR14 unavailable: stop width cannot be asserted"]
    floor = _rr_floor()
    close = reg.get("CLOSE", {}).get("price")
    if str(obj.get("side") or "").upper() != side:
        fails.append(f"side {obj.get('side')!r} != document side {side}")
    verdict = str(obj.get("verdict") or "").strip().upper()
    veto = str(obj.get("veto") or "").strip().upper()
    stance = str(obj.get("earnings_stance") or "").strip().upper()
    allowed = VERDICTS if not manage else (MANAGE_VERDICTS + ("ENTER", "ARMED") if has_entry_plan else MANAGE_VERDICTS)
    manage_v = manage and verdict in MANAGE_VERDICTS
    if verdict not in allowed:
        fails.append(f"verdict {obj.get('verdict')!r} not in {allowed}")
    if veto not in VETOES:
        fails.append(f"veto {obj.get('veto')!r} not in {VETOES}")
    if stance not in STANCES:
        fails.append(f"earnings_stance {obj.get('earnings_stance')!r} not in {STANCES}")
    traces: List[Dict[str, Any]] = []
    withheld: List[str] = []
    bad: set = set()
    fell_back = 0
    for k, v in _prose_fields(obj):
        rows, why = trace(k, v, sections, dw, reg, ref_date=today)
        fell_back += sum(1 for r in rows if r.get("fell_back"))
        for r in rows:
            src_t = str(r.get("source") or "")
            if k.startswith("fundamentals[") and not _DATE.fullmatch(str(r.get("number") or "")) \
                    and not _SEC_FEED.search(src_t):
                why.append(f"{k}: {r['number']} traces to {src_t or 'no SEC feed'} — "
                           "fundamentals actuals must cite an SEC XBRL/8-K or broker section")
        if why and _withholdable(k):
            withheld += why
            bad.add(k)
            continue
        for r in rows:
            r["_text"] = v
        traces += rows
        fails += why
    if fell_back:
        logger.info(f"[check] {fell_back} non-specific number(s) landed outside their citation (fallback allowed)")
    _scrub_bad(obj, bad)
    _drop_repeated_case(obj, withheld)
    if veto != "NONE" and not str(obj.get("veto_fact") or "").strip():
        fails.append(f"veto {veto} without veto_fact")
    if veto == "HARD_FUNDAMENTAL" and (verdict != "CASH_SKIP" or obj.get("scenarios")) and not manage_v:
        fails.append("HARD_FUNDAMENTAL requires CASH_SKIP and no scenarios")
    if verdict == "WATCH (EVENT RISK)" and veto != "EVENT_RISK":
        fails.append("WATCH (EVENT RISK) requires veto EVENT_RISK")
    if earnings_days is not None and 0 <= earnings_days <= block_days and verdict not in ("WATCH (EVENT RISK)", "CASH_SKIP") and not manage_v:
        fails.append(f"earnings in {earnings_days} trading days (block {block_days}) but verdict {verdict}")
    if earnings_days is not None and 0 <= earnings_days <= STANCE_WINDOW_DAYS and stance in ("", "NONE"):
        fails.append(f"earnings in {earnings_days} trading days but earnings_stance NONE")

    entry = obj.get("entry") if isinstance(obj.get("entry"), dict) else {}
    kind = str(entry.get("kind") or "NONE").upper()
    if kind not in ENTRY_KINDS:
        fails.append(f"entry.kind {entry.get('kind')!r} not in {ENTRY_KINDS}")
    has_plan = kind != "NONE"
    if verdict == "CASH_SKIP" and has_plan:
        fails.append(f"CASH_SKIP with entry kind {kind}")
    res: Dict[str, Any] = {"verdict": verdict, "veto": veto, "stance": stance, "entry_kind": kind, "levels": {},
                           "traces": traces, "withheld": withheld, "unverified_fields": []}
    L = res["levels"]
    if kind in ("ZONE", "LIMIT"):
        L["entry_low"] = _level(reg, entry.get("low") if kind == "ZONE" else (entry.get("low") or entry.get("high")), "entry.low", fails, True)
        L["entry_high"] = _level(reg, entry.get("high") or (entry.get("low") if kind == "LIMIT" else None), "entry.high", fails, True)
    elif kind == "BREAKOUT":
        L["trigger"] = _level(reg, entry.get("trigger"), "entry.trigger", fails, True)
    elif kind == "NEXT_OPEN":
        L["entry_high"] = _level(reg, entry.get("high") or "RSI2_CEILING", "entry.high", fails, True)
    L["stop"] = _level(reg, obj.get("stop"), "stop", fails, has_plan or manage_v)
    L["target_1"] = _level(reg, obj.get("target_1"), "target_1", fails, has_plan or manage_v)
    t2_fails: List[str] = []
    L["target_2"] = _level(reg, obj.get("target_2"), "target_2", t2_fails, False)
    withheld += [f"{f}: target_2 dropped (optional)" for f in t2_fails]
    p = {k: (v or {}).get("price") for k, v in L.items()}
    zlo_px = p.get("entry_low")
    if kind in ("ZONE", "LIMIT") and zlo_px is not None:
        wi_masked = _CITE.sub(lambda x: " " * len(x.group(0)),
                              _MASK.sub(lambda x: " " * len(x.group(0)), str(obj.get("wrong_if") or "")))
        for m in _NUM.finditer(wi_masked):
            if (m.end() < len(wi_masked) and wi_masked[m.end()] in "%BMKT-") \
                    or _NOT_PRICE.match(wi_masked, m.end()) \
                    or re.match(r"w(?:k|eeks?)?\b", wi_masked[m.end():], re.I) \
                    or re.search(r"\b(?:RVOL|R:R|RR|RSI\d*|ATR)\s*(?:above|below|over|under|[<>]=?|=|:|at)?\s*$", wi_masked[:m.start()], re.I) \
                    or re.search(r"\b(?:Stage|Phase|Tier|Wave)[-\s]+$", wi_masked[:m.start()], re.I) \
                    or re.search(r"\bStage[-\s]+\d+[-\s]+to[-\s]+$", wi_masked[:m.start()], re.I):
                continue
            n = float(m.group(1).replace(",", ""))
            if side == SIDE_SHORT:
                if n <= (p.get("entry_high") or 0) + PRICE_TOL:
                    fails.append(f"wrong_if {n} sits inside or below the short zone "
                                 f"{zlo_px}-{p['entry_high']}: the falsifier must sit above the zone")
                    break
            elif n >= zlo_px - PRICE_TOL:
                fails.append(f"wrong_if {n} sits inside or above the buy zone "
                             f"{zlo_px}-{p['entry_high']}: the falsifier must sit below the zone")
                break

    if kind == "NEXT_OPEN":
        if not rsi2_ready:
            fails.append("NEXT_OPEN without a pending RSI2 order")
        for k, want in (("entry_high", "RSI2_CEILING"), ("stop", "RSI2_STOP"), ("target_1", "RSI2_TARGET")):
            if (L.get(k) or {}).get("level") != want:
                fails.append(f"NEXT_OPEN {k} must be {want}")
    fill_low = p.get("entry_low") or p.get("trigger") or p.get("entry_high")
    fill_high = p.get("entry_high") or p.get("trigger")
    _stop_keys = frozenset({
        "PINE_STOP", "PINE_SHORT_STOP", "ATR_FLOOR_STOP", "ATR_CEILING_STOP",
        "RR_FLOOR_STOP", "RR_CEILING_STOP",
        "CAPITULATION_FLOOR_STOP", "DYNAMIC_STRUCTURAL_STOP", "DYNAMIC_PULLBACK_STOP", "DYNAMIC_SHORT_STRUCTURAL_STOP",
        "RSI2_STOP", "CONF_STOP_14D",
    })
    _target_keys = frozenset({"PINE_TARGET", "PINE_SHORT_TARGET", "PINE_T1_WAYPOINT", "RSI2_TARGET"})
    if has_plan:
        for _ek in ("entry_low", "entry_high", "trigger"):
            _en = (L.get(_ek) or {}).get("level")
            if _en in _stop_keys:
                fails.append(f"{_ek} cannot use stop level {_en} as an entry")
            elif _en in _target_keys:
                fails.append(f"{_ek} cannot use target level {_en} as an entry")
        _sn = (L.get("stop") or {}).get("level")
        if _sn in _target_keys or _sn == "CLOSE":
            fails.append(f"stop cannot use {_sn}")
    if has_plan and atr:
        from src.tracking.trade_rules import dynamic_swing_atr_floor as _dyn_atr_flr

        _atr_pct = (atr / close) if (close and close > 0) else None
        _hv_low = bool(_f((dw or {}).get("HV20 Low Causal (Stagnation Flag)")) or _f((dw or {}).get("hv20_low")))
        _dyn_k = _dyn_atr_flr(_atr_pct, hv20_low=_hv_low, close_only=True)
    else:
        _dyn_k = STOP_ATR_MIN
    if side == SIDE_SHORT and has_plan and p.get("stop") and p.get("target_1") and fill_low and fill_high:
        # Short geometry mirrors the long: target below the fill, stop above it, R:R measured to T1.
        if not p["target_1"] < fill_low <= fill_high < p["stop"]:
            fails.append(f"inverted short geometry: target_1 {p['target_1']} / entry {fill_low}-{fill_high} / stop {p['stop']}")
        if p.get("target_2") and not p["target_2"] < p["target_1"]:
            fails.append(f"target_2 {p['target_2']} not below target_1 {p['target_1']}")
        dyn_s_lvl = (reg.get("DYNAMIC_SHORT_STRUCTURAL_STOP") or {}).get("price")
        used_dyn_s = (L.get("stop") or {}).get("level") == "DYNAMIC_SHORT_STRUCTURAL_STOP" and dyn_s_lvl is not None
        dyn_mid_s = 0.5 * (fill_low + fill_high)
        min_s_ok = max(dyn_s_lvl, round(dyn_mid_s + _dyn_k * atr, 2)) if (used_dyn_s and atr) else round(fill_high + STOP_ATR_MIN * (atr or 0), 2)
        if atr and kind != "NEXT_OPEN" and p["stop"] < min_s_ok - PRICE_TOL:
            _snapped_s = False
            if fill_low and p.get("target_1"):
                _atr_ceil_px = (reg.get("ATR_CEILING_STOP") or {}).get("price") or 0.0
                _std_min_s = round(fill_high + STOP_ATR_MIN * atr, 2)
                _dyn_min_s = round(dyn_mid_s + _dyn_k * atr, 2)
                _cands_s = []
                for _nm, _lvl in reg.items():
                    _px = (_lvl or {}).get("price")
                    if not _px or _px <= p["stop"] + PRICE_TOL or _px <= fill_high + PRICE_TOL:
                        continue
                    _is_pair_s = (_nm == "RR_CEILING_STOP" and (L.get("entry_low") or {}).get("level") == "RR_CEILING_LIMIT" and _px >= _std_min_s - PRICE_TOL)
                    _is_dyn_c = (_nm == "DYNAMIC_SHORT_STRUCTURAL_STOP" and _px >= _dyn_min_s - PRICE_TOL)
                    _is_std_c = bool(_atr_ceil_px and _px >= _atr_ceil_px - PRICE_TOL and _px >= _std_min_s - PRICE_TOL)
                    if not (_is_pair_s or _is_dyn_c or _is_std_c):
                        continue
                    _gap_s = min(min_s_ok - p["stop"], _px - p["stop"])
                    if _is_pair_s or _gap_s <= 0.35 * atr + PRICE_TOL:
                        _cands_s.append((_px, _nm, _lvl))
                for _px, _nm, _lvl in sorted(_cands_s):
                    if _px > fill_low and (fill_low - p["target_1"]) / (_px - fill_low) >= floor - 1e-9:
                        _old_sn_s = (L.get("stop") or {}).get("level")
                        withheld.append(f"stop snapped {_old_sn_s} -> {_nm} "
                                        f"({p['stop']:.2f} -> {_px:.2f}): inside the noise floor by {min_s_ok - p['stop']:.2f}; R:R still clears {floor:g}")
                        _sync_snapped_stop_prose(obj, _old_sn_s, p["stop"], _nm)
                        L["stop"] = dict(_lvl, level=_nm)
                        p["stop"] = _px
                        obj["stop"] = _nm
                        _snapped_s = True
                        break
            if not _snapped_s:
                fails.append(
                    f"stop {p['stop']} tighter than {(_dyn_k if used_dyn_s else STOP_ATR_MIN):g} ATR above the "
                    f"{'entry zone midpoint' if used_dyn_s else 'highest fill'} {(round(dyn_mid_s, 2) if used_dyn_s else fill_high)}"
                )
        if fill_low < p["stop"] and kind != "NEXT_OPEN":
            rr = (fill_low - p["target_1"]) / (p["stop"] - fill_low)
            _rrl_s = reg.get("RR_CEILING_LIMIT") or {}
            if (round(rr, 2) < floor and kind in ("ZONE", "LIMIT") and _rrl_s.get("price") and close and fill_low > close + PRICE_TOL
                    and fill_low < _rrl_s["price"] <= fill_high + PRICE_TOL):
                withheld.append(f"entry low trimmed {fill_low:.2f} -> {_rrl_s['price']:.2f} (RR_CEILING_LIMIT): "
                                f"R:R at the short zone low was {rr:.2f} < {floor:g}")
                L["entry_low"] = dict(_rrl_s, level="RR_CEILING_LIMIT")
                p["entry_low"] = fill_low = _rrl_s["price"]
                if isinstance(obj.get("entry"), dict):
                    obj["entry"]["low"] = "RR_CEILING_LIMIT"
                rr = (fill_low - p["target_1"]) / (p["stop"] - fill_low)
            if round(rr, 2) < floor and rr < floor - 1e-9 and atr and (L.get("stop") or {}).get("level") == "DYNAMIC_SHORT_STRUCTURAL_STOP":
                _atr_ceil_px = (reg.get("ATR_CEILING_STOP") or {}).get("price") or 0.0
                _std_min_s = round(fill_high + STOP_ATR_MIN * atr, 2)
                _rr_cs = [(_px, _nm, _lvl) for _nm, _lvl in reg.items()
                          for _px in [(_lvl or {}).get("price")]
                          if _px and _std_min_s - PRICE_TOL <= _px < p["stop"] - PRICE_TOL and _px > fill_low
                          and (_nm == "RR_CEILING_STOP" or (_atr_ceil_px and _px >= _atr_ceil_px - PRICE_TOL))
                          and round((fill_low - p["target_1"]) / (_px - fill_low), 2) >= floor]
                if _rr_cs:
                    _px, _nm, _lvl = max(_rr_cs, key=lambda c: c[0])
                    withheld.append(f"stop snapped DYNAMIC_SHORT_STRUCTURAL_STOP -> {_nm} ({p['stop']:.2f} -> {_px:.2f}): "
                                    f"R:R at the entry low was {rr:.2f} < {floor:g} with the wider stop")
                    _sync_snapped_stop_prose(obj, "DYNAMIC_SHORT_STRUCTURAL_STOP", p["stop"], _nm)
                    L["stop"] = dict(_lvl, level=_nm)
                    p["stop"] = _px
                    obj["stop"] = _nm
                    rr = (fill_low - p["target_1"]) / (p["stop"] - fill_low)
            res["rr_at_entry"] = round(rr, 2)
            if round(rr, 2) < floor and rr < floor - 1e-9:
                fails.append(f"R:R {rr:.2f} at the entry low below the floor {floor:g}")
        if close:
            if kind in ("ZONE", "LIMIT") and fill_high < close - PRICE_TOL:
                fails.append(f"{kind} entry high {fill_high} below close {close}")
            if kind in ("ZONE", "LIMIT") and (
                fill_low > close * 1.15 + PRICE_TOL
                or (atr and fill_low > close * 1.05 + PRICE_TOL and (fill_low - close) > 2.5 * atr + PRICE_TOL)
            ):
                fails.append(f"{kind} short entry {fill_low} is too far above close {close} (+{(fill_low / close - 1) * 100:.1f}%): unfillable fantasy rally")
            if kind == "BREAKOUT" and fill_high >= close:
                fails.append(f"BREAKOUT trigger {fill_high} not below close {close}")
            if p["stop"] <= close:
                fails.append(f"stop {p['stop']} at or below close {close}")
            if (
                p["stop"] > close * 1.35 + PRICE_TOL
                or (atr and p["stop"] > fill_high * 1.08 + PRICE_TOL and (p["stop"] - fill_high) > 2.5 * atr + PRICE_TOL)
            ):
                fails.append(f"stop {p['stop']} too detached from short entry {fill_high} / close {close}")
            _mkt_s = live if (forming and live) else close
            if _mkt_s and _mkt_s > p["target_1"] and p["stop"] > _mkt_s:
                res["rr_at_market"] = round((_mkt_s - p["target_1"]) / (p["stop"] - _mkt_s), 2)
        if live and not p["target_1"] < live < p["stop"]:
            fails.append(f"live quote {live} outside target_1 {p['target_1']} / stop {p['stop']}: the bar's levels are stale")
        elif live and kind in ("ZONE", "LIMIT") and live > fill_high + PRICE_TOL:
            fails.append(f"live quote {live} above the entry {fill_high}: the limit is no longer resting, the bar's levels are stale")
        pine_t = (L.get("target_1") or {}).get("level") in ("PINE_SHORT_TARGET", "RSI2_TARGET")
        if not pine_t and (em_pct or 0) > 0 and close and p["target_1"] < close * (1 - T1_MAX_EXPECTED_MOVE_MULT * em_pct / 100) - PRICE_TOL:
            fails.append(f"target_1 {p['target_1']} beyond {T1_MAX_EXPECTED_MOVE_MULT:g}x the 21-bar expected move")
    elif has_plan and p.get("stop") and p.get("target_1") and fill_low and fill_high:
        if not p["stop"] < fill_low <= fill_high < p["target_1"]:
            fails.append(f"inverted geometry: stop {p['stop']} / entry {fill_low}-{fill_high} / target_1 {p['target_1']}")
        if p.get("target_2") and not p["target_2"] > p["target_1"]:
            fails.append(f"target_2 {p['target_2']} not above target_1 {p['target_1']}")
        dyn_st_lvl = (reg.get("DYNAMIC_STRUCTURAL_STOP") or {}).get("price")
        used_dyn = (L.get("stop") or {}).get("level") == "DYNAMIC_STRUCTURAL_STOP" and dyn_st_lvl is not None
        dyn_mid_l = 0.5 * (fill_low + fill_high)
        max_st_ok = min(dyn_st_lvl, round(dyn_mid_l - _dyn_k * atr, 2)) if (used_dyn and atr) else round(fill_low - STOP_ATR_MIN * (atr or 0), 2)
        if atr and kind != "NEXT_OPEN" and p["stop"] > max_st_ok + PRICE_TOL:
            # Mechanical snap: a stop inside the noise floor by <= 0.35 ATR moves to the best legal
            # ladder stop (DYNAMIC_STRUCTURAL_STOP or <= ATR_FLOOR_STOP) when R:R at the entry high
            # still clears the floor — a $0.21 drift discarded EHC's otherwise-valid dossier on 2026-11-27.
            _snapped = False
            if fill_high and p.get("target_1"):
                _atr_flr_px = (reg.get("ATR_FLOOR_STOP") or {}).get("price") or 0.0
                _std_max_l = round(fill_low - STOP_ATR_MIN * atr, 2)
                _dyn_max_l = round(dyn_mid_l - _dyn_k * atr, 2)
                _no_pine_z = "PINE_ZONE_LOW" not in reg
                if _no_pine_z and used_dyn and "DYNAMIC_PULLBACK_STOP" not in reg:
                    from src.tracking.trade_rules import compute_dynamic_stop as _cds_pb

                    _sw10_pb = (reg.get("LOW_10D") or reg.get("SWING_LOW_20") or {}).get("price") or 0.0
                    _pb_dyn = _cds_pb(
                        entry=fill_low, atr=atr, side="LONG", horizon="SWING", dw=dw,
                        zone_low=fill_low, zone_high=fill_high,
                        pine_stop=(reg.get("PINE_STOP") or {}).get("price") or 0.0,
                        swing_low_10d=_sw10_pb, close_only=True,
                    )
                    if _pb_dyn.get("stop") and _pb_dyn["stop"] > 0:
                        reg["DYNAMIC_PULLBACK_STOP"] = {"price": _pb_dyn["stop"], "source": f"dynamic: {_pb_dyn['basis']}"}
                _cands = []
                for _nm, _lvl in reg.items():
                    _px = (_lvl or {}).get("price")
                    if not _px or _px >= p["stop"] - PRICE_TOL or _px >= fill_low - PRICE_TOL:
                        continue
                    _is_pair_l = (_nm == "RR_FLOOR_STOP" and (L.get("entry_low") or {}).get("level") == "RR_FLOOR_LIMIT" and _px <= _std_max_l + PRICE_TOL)
                    _is_dyn_c = (_nm in ("DYNAMIC_STRUCTURAL_STOP", "DYNAMIC_PULLBACK_STOP") and _px <= _dyn_max_l + PRICE_TOL)
                    _is_std_c = bool((_atr_flr_px and _px <= _atr_flr_px + PRICE_TOL and _px <= _std_max_l + PRICE_TOL)
                                     or (_no_pine_z and _px <= _std_max_l + PRICE_TOL))
                    if not (_is_pair_l or _is_dyn_c or _is_std_c):
                        continue
                    _gap_l = min(p["stop"] - max_st_ok, p["stop"] - _px)
                    if _is_pair_l or (_no_pine_z and _nm == "DYNAMIC_PULLBACK_STOP") or _gap_l <= 0.35 * atr + PRICE_TOL:
                        _cands.append((_px, _nm, _lvl))
                for _px, _nm, _lvl in sorted(_cands, reverse=True):
                    if fill_high > _px and (p["target_1"] - fill_high) / (fill_high - _px) >= floor - 1e-9:
                        _old_sn_l = (L.get("stop") or {}).get("level")
                        withheld.append(f"stop snapped {_old_sn_l} -> {_nm} "
                                        f"({p['stop']:.2f} -> {_px:.2f}): inside the {_dyn_k if used_dyn else STOP_ATR_MIN:g} ATR noise floor by "
                                        f"{p['stop'] - max_st_ok:.2f}; R:R at the entry high still clears {floor:g}")
                        _sync_snapped_stop_prose(obj, _old_sn_l, p["stop"], _nm)
                        L["stop"] = dict(_lvl, level=_nm)
                        p["stop"] = _px
                        obj["stop"] = _nm
                        _snapped = True
                        break
            if not _snapped:
                fails.append(
                    f"stop {p['stop']} tighter than {(_dyn_k if used_dyn else STOP_ATR_MIN):g} ATR below the "
                    f"{'entry zone midpoint' if used_dyn else 'lowest fill'} {(round(dyn_mid_l, 2) if used_dyn else fill_low)}"
                )
        if fill_high > p["stop"] and kind != "NEXT_OPEN":
            rr = (p["target_1"] - fill_high) / (fill_high - p["stop"])
            _rrl = reg.get("RR_FLOOR_LIMIT") or {}
            if (round(rr, 2) < floor and kind in ("ZONE", "LIMIT") and _rrl.get("price") and close and fill_high < close - PRICE_TOL
                    and fill_low - PRICE_TOL <= _rrl["price"] < fill_high - PRICE_TOL):
                # The zone top sits above the highest entry that reaches the floor: trim it to RR_FLOOR_LIMIT.
                withheld.append(f"entry high trimmed {fill_high:.2f} -> {_rrl['price']:.2f} (RR_FLOOR_LIMIT): "
                                f"R:R at the zone top was {rr:.2f} < {floor:g}")
                L["entry_high"] = dict(_rrl, level="RR_FLOOR_LIMIT")
                p["entry_high"] = fill_high = _rrl["price"]
                if isinstance(obj.get("entry"), dict):
                    obj["entry"]["high"] = "RR_FLOOR_LIMIT"
                rr = (p["target_1"] - fill_high) / (fill_high - p["stop"])
            if round(rr, 2) < floor and rr < floor - 1e-9 and atr and (L.get("stop") or {}).get("level") == "DYNAMIC_STRUCTURAL_STOP":
                # The entry was sized for the ATR-floor stop; a wider structural stop only breaks that pairing.
                # Snap to the tightest legal ladder stop that clears the floor (never tighter than the noise floor).
                _atr_flr_px = (reg.get("ATR_FLOOR_STOP") or {}).get("price") or 0.0
                _std_max_l = round(fill_low - STOP_ATR_MIN * atr, 2)
                _rr_c = [(_px, _nm, _lvl) for _nm, _lvl in reg.items()
                         for _px in [(_lvl or {}).get("price")]
                         if _px and p["stop"] + PRICE_TOL < _px <= _std_max_l + PRICE_TOL and fill_high > _px
                         and (_nm == "RR_FLOOR_STOP" or (_atr_flr_px and _px <= _atr_flr_px + PRICE_TOL))
                         and round((p["target_1"] - fill_high) / (fill_high - _px), 2) >= floor]
                if _rr_c:
                    _px, _nm, _lvl = min(_rr_c, key=lambda c: c[0])
                    withheld.append(f"stop snapped DYNAMIC_STRUCTURAL_STOP -> {_nm} ({p['stop']:.2f} -> {_px:.2f}): "
                                    f"R:R at the entry high was {rr:.2f} < {floor:g} with the wider stop")
                    _sync_snapped_stop_prose(obj, "DYNAMIC_STRUCTURAL_STOP", p["stop"], _nm)
                    L["stop"] = dict(_lvl, level=_nm)
                    p["stop"] = _px
                    obj["stop"] = _nm
                    rr = (p["target_1"] - fill_high) / (fill_high - p["stop"])
            res["rr_at_entry"] = round(rr, 2)
            if round(rr, 2) < floor and rr < floor - 1e-9:
                fails.append(f"R:R {rr:.2f} at the entry high below the floor {floor:g}")
        if close:
            if kind in ("ZONE", "LIMIT") and fill_low > close + PRICE_TOL:
                fails.append(f"{kind} entry low {fill_low} above close {close}")
            if kind in ("ZONE", "LIMIT") and fill_high < close * 0.80 - PRICE_TOL and (not atr or (close - fill_high) > 2.5 * atr + PRICE_TOL):
                fails.append(f"{kind} entry high {fill_high} is too far below close {close} (-{(1 - fill_high / close) * 100:.1f}%): unfillable fantasy pullback")
            if kind == "BREAKOUT" and fill_low <= close:
                fails.append(f"BREAKOUT trigger {fill_low} not above close {close}")
            if p["stop"] >= close:
                fails.append(f"stop {p['stop']} at or above close {close}")
            if p["stop"] < close * 0.65 - PRICE_TOL and (not atr or (fill_low - p["stop"]) > 3.5 * atr + PRICE_TOL):
                fails.append(f"stop {p['stop']} too detached below entry {fill_low} / close {close}")
            _mkt_l = live if (forming and live) else close
            if _mkt_l and _mkt_l > p["stop"]:
                res["rr_at_market"] = round((p["target_1"] - _mkt_l) / (_mkt_l - p["stop"]), 2)
        if live and not p["stop"] < live < p["target_1"]:
            fails.append(f"live quote {live} outside stop {p['stop']} / target_1 {p['target_1']}: the bar's levels are stale")
        elif live and kind in ("ZONE", "LIMIT") and live < fill_low - PRICE_TOL:
            fails.append(f"live quote {live} below the entry {fill_low}: the limit is no longer resting, the bar's levels are stale")
        elif kind in ("ZONE", "LIMIT") and verdict == "ARMED":
            ref_spot = min(close, live) if (close and live) else (live or close)
            if ref_spot and fill_high >= ref_spot - PRICE_TOL:
                fails.append(
                    f"ARMED {kind} entry_high {fill_high} is at or above live/close {ref_spot}: "
                    f"a buy limit at/above spot executes immediately — use ENTER (if R:R >= {floor:g}) or a resting level strictly below {ref_spot}"
                )
        pine_t = (L.get("target_1") or {}).get("level") in ("PINE_TARGET", "RSI2_TARGET")
        if not pine_t and (em_pct or 0) > 0 and close and p["target_1"] > close * (1 + T1_MAX_EXPECTED_MOVE_MULT * em_pct / 100) + PRICE_TOL:
            fails.append(f"target_1 {p['target_1']} beyond {T1_MAX_EXPECTED_MOVE_MULT:g}x the 21-bar expected move")

    # Run after mechanical stop snap so vs_alternatives is checked against the final stop level.
    plan_stop_name = (L.get("stop") or {}).get("level")
    bad_stop = _stop_ref_bad(str(obj.get("vs_alternatives") or ""), plan_stop_name, reg)
    if bad_stop:
        obj["vs_alternatives"] = ""
        withheld.append(f"vs_alternatives withheld (cites {level_label(bad_stop)} but the plan stop is "
                        f"{level_label(plan_stop_name) if plan_stop_name else 'none'})")

    if manage_v:
        if kind != "NONE":
            fails.append(f"{verdict} with entry kind {kind}: a manage verdict carries no new entry")
        trim = str(obj.get("trim") or "NONE").strip().upper()
        res["trim"] = trim
        if trim not in TRIM_AMOUNTS:
            fails.append(f"trim {obj.get('trim')!r} not in {TRIM_AMOUNTS}")
        elif verdict == "HOLD" and trim != "NONE":
            fails.append(f"HOLD with trim {trim}")
        elif verdict == "TRIM" and trim not in ("THIRD", "HALF"):
            fails.append("TRIM needs a partial amount (THIRD or HALF); ALL is an EXIT" if trim == "ALL"
                         else "TRIM without a trim amount")
        elif verdict == "EXIT" and trim == "NONE":
            fails.append("EXIT without a trim amount")
        if verdict == "EXIT" and not (_CITE.search(str(obj.get("veto_fact") or "")) or _CITE.search(str(obj.get("wrong_if") or ""))):
            fails.append("EXIT without a cited reason (veto_fact or wrong_if)")
        if close and p.get("stop"):
            dyn_m_st = (reg.get("DYNAMIC_STRUCTURAL_STOP") or {}).get("price")
            used_dyn_m = (L.get("stop") or {}).get("level") == "DYNAMIC_STRUCTURAL_STOP" and dyn_m_st is not None
            max_m_ok = dyn_m_st if used_dyn_m else round(close - STOP_ATR_MIN * atr, 2)
            if p["stop"] >= close:
                fails.append(f"stop {p['stop']} at or above close {close}")
            elif p["stop"] > max_m_ok + PRICE_TOL:
                fails.append(f"stop {p['stop']} tighter than {STOP_ATR_MIN:g} ATR below the close {close}")
        if close and p.get("target_1") and p["target_1"] <= close:
            fails.append(f"target_1 {p['target_1']} not above close {close}")
        if close and p.get("stop") and p.get("target_1"):
            if side == SIDE_SHORT and p["target_1"] < close < p["stop"]:
                res["rr_at_market"] = round((close - p["target_1"]) / (p["stop"] - close), 2)
            elif side != SIDE_SHORT and p["stop"] < close < p["target_1"]:
                res["rr_at_market"] = round((p["target_1"] - close) / (close - p["stop"]), 2)
        if p.get("target_2") and p.get("target_1") and p["target_2"] <= p["target_1"]:
            fails.append(f"target_2 {p['target_2']} not above target_1 {p['target_1']}")
        if (em_pct or 0) > 0 and close and p.get("target_1") and p["target_1"] > close * (1 + T1_MAX_EXPECTED_MOVE_MULT * em_pct / 100) + PRICE_TOL:
            fails.append(f"target_1 {p['target_1']} beyond {T1_MAX_EXPECTED_MOVE_MULT:g}x the 21-bar expected move")
        if live and p.get("stop") and p.get("target_1") and not p["stop"] < live < p["target_1"]:
            fails.append(f"live quote {live} outside stop {p['stop']} / target_1 {p['target_1']}: the bar's levels are stale")

    # Cross-field R:R quarantine (post-snap & post-manage): when the binding stop differs from the
    # engine Pine stop, DW's Long/Short RR At Market reflects the wrong risk denominator and cannot be cited.
    pine_stop_key = "PINE_SHORT_STOP" if side == SIDE_SHORT else "PINE_STOP"
    pine_stop_px = (reg.get(pine_stop_key) or {}).get("price") or (
        None if forming else _f(dw.get("Short Stop Loss" if side == SIDE_SHORT else "Long Stop Loss"))
    )
    if plan_stop_name and p.get("stop") and pine_stop_px and abs(p["stop"] - pine_stop_px) > PRICE_TOL:
        eng_rr_val = _fnum(
            dw.get("Short RR At Market") or dw.get("short_rr_at_market")
            if side == SIDE_SHORT
            else dw.get("Long RR At Market") or dw.get("long_rr_at_market")
        )
        contract_rr = res.get("rr_at_market")
        rr_diverges = eng_rr_val is not None and (contract_rr is None or abs(eng_rr_val - contract_rr) > 0.05)
        if rr_diverges:
            _eng_cite_re = re.compile(r"\[DW:\s*(?:long|short)[_ ]rr[_ ]at[_ ]market\s*\]", re.I)
            _s01_rr_re = re.compile(r"(?:r:r|rr)\s+at\s+market[^\n.;]{0,40}\[S[01]\]", re.I)
            bad_rr: set = set()
            for fk, fv in _prose_fields(obj):
                s01_hit = bool(_s01_rr_re.search(fv) and any(_matches(n, [eng_rr_val]) for n in numbers(fv)))
                if _eng_cite_re.search(fv) or s01_hit:
                    msg = (f"{fk}: cites engine R:R at market ({eng_rr_val:.2f} against {level_label(pine_stop_key)} ${pine_stop_px:.2f}) "
                           f"while binding stop is {level_label(plan_stop_name)} ${p['stop']:.2f}"
                           + (f" (contract R:R at market {contract_rr:.2f})" if contract_rr is not None else ""))
                    if _withholdable(fk):
                        withheld.append(msg)
                        bad_rr.add(fk)
                    else:
                        fails.append(msg)
            if bad_rr:
                _scrub_bad(obj, bad_rr)

    # Re-align surviving traces and unverified_fields against final post-scrub field keys so list shifts
    # (_scrub_bad, _drop_repeated_case, bad_rr) never leave out-of-bounds indices or deleted fields.
    _surviving_by_root_txt: Dict[Tuple[str, str], str] = {}
    for _fk, _fv in _prose_fields(obj):
        _root = _fk.split("[", 1)[0]
        _surviving_by_root_txt.setdefault((_root, _fv), _fk)
    _clean_traces: List[Dict[str, Any]] = []
    _clean_unver: set = set()
    for _tr in traces:
        _orig_f = str(_tr.get("field") or "")
        _root = _orig_f.split("[", 1)[0]
        _new_f = _surviving_by_root_txt.get((_root, str(_tr.get("_text") or "")))
        if _new_f is None:
            continue
        _tr_copy = {kk: vv for kk, vv in _tr.items() if kk != "_text"}
        _tr_copy["field"] = _new_f
        _clean_traces.append(_tr_copy)
        if _UNVERIFIED_TITLE.search(str(_tr_copy.get("source") or "")):
            _clean_unver.add(_new_f)
    res["traces"] = _clean_traces
    res["unverified_fields"] = sorted(_clean_unver)

    if (not fails and verdict == "ENTER" and veto == "NONE" and kind in ("ZONE", "LIMIT") and side == SIDE_LONG and not manage_v):
        # ENTER -> ARMED drift rescue: spot drifting above the zone during a 20-minute research pass
        # demotes the plan to a resting limit instead of discarding the dossier (5x in Nov, several +2R shadows).
        # Runs only when no hard non-drift failure (earnings block, bad citation, stale quote) already fired,
        # and stays strictly resting below both close and live.
        _zlo, _zhi = p.get("entry_low"), p.get("entry_high")
        if (_zlo and _zhi and p.get("stop") and p.get("target_1")
                and p["stop"] < _zlo <= _zhi < p["target_1"]
                and close and close > _zhi + PRICE_TOL
                and (not live or live > _zhi + PRICE_TOL)
                and fill_high and fill_high > p["stop"]
                and (p["target_1"] - fill_high) / (fill_high - p["stop"]) >= floor - 1e-9):
            obj["verdict"] = verdict = res["verdict"] = "ARMED"
            withheld.append(f"ENTER downgraded to ARMED resting limit: close {close} is above the entry zone "
                            f"{_zlo}-{_zhi}; the thesis and levels stand, the fill waits for the pullback")
    if verdict == "ENTER":
        if kind not in ("ZONE", "LIMIT", "NEXT_OPEN"):
            fails.append(f"ENTER with entry kind {kind}")
        if forming:
            # A forming daily bar used to veto every market-hours ENTER. A live quote that still
            # clears the R:R floor (and minimum stop distance on R:R longs) at the armed levels
            # is the intraday confirmation that ban stood in for.
            live_ok = False
            if live and p.get("stop") and p.get("target_1"):
                if side == SIDE_SHORT:
                    live_ok = (p["target_1"] < live < p["stop"]
                               and (live - p["target_1"]) / (p["stop"] - live) >= floor - 1e-9)
                else:
                    _exempt_min_stop = kind == "NEXT_OPEN" or str(setup_lane or "").upper().strip() in MIN_STOP_DIST_EXEMPT_LANES
                    live_ok = (p["stop"] < live < p["target_1"]
                               and (_exempt_min_stop or (live - p["stop"]) / live >= MIN_STOP_DIST_PCT)
                               and (p["target_1"] - live) / (live - p["stop"]) >= floor - 1e-9)
            if not live_ok:
                fails.append("ENTER on a forming (not closed) daily bar with no live confirmation")
        if veto != "NONE":
            fails.append(f"ENTER with veto {veto}")
        if kind == "NEXT_OPEN":
            if earnings_days is not None and 0 <= earnings_days <= RSI2_HOLD_DAYS:
                fails.append(f"RSI2 ENTER with earnings in {earnings_days} trading days (hold {RSI2_HOLD_DAYS})")
        elif side == SIDE_LONG and state != "ACTIONABLE":
            # trade_state() is long-only; the short side is gated on its own geometry and R:R.
            fails.append(f"ENTER while Pine state is {state}")
        elif res.get("rr_at_market") is None or res["rr_at_market"] < floor - 1e-9:
            fails.append(f"ENTER with R:R at market {res.get('rr_at_market')} below the floor {floor:g}")
        else:
            _px_chk = live if (forming and live) else close
            if _px_chk and not (p.get("entry_low") or 0) - PRICE_TOL <= _px_chk <= (p.get("entry_high") or 0) + PRICE_TOL:
                fails.append(f"ENTER with close {_px_chk} outside the entry {p.get('entry_low')}-{p.get('entry_high')}")
    res["scenarios"] = []
    main_fails, fails = fails, []
    for i, s in enumerate(obj.get("scenarios") or []):
        if not isinstance(s, dict):
            fails.append(f"scenarios[{i}]: not an object")
            continue
        sk = str(s.get("kind") or "").upper()
        if sk not in SCENARIO_KINDS:
            fails.append(f"scenarios[{i}].kind {s.get('kind')!r} not in {SCENARIO_KINDS}")
            continue
        sl = {k: _level(reg, s.get(k), f"scenarios[{i}].{k}", fails, k != "zone_low") for k in ("trigger", "zone_low", "stop", "target")}
        trig, zlo, sc_stop, tgt = sl["trigger"], sl["zone_low"], sl["stop"], sl["target"]
        if trig is None or sc_stop is None or tgt is None:
            continue
        if sk == "PULLBACK":
            if zlo is None:
                fails.append(f"scenarios[{i}]: PULLBACK needs zone_low")
                continue
            if atr and not trig["price"] - 1.5 * atr < zlo["price"] < trig["price"]:
                fails.append(f"scenarios[{i}]: zone_low not within one and a half ATR below the trigger")
            if p.get("entry_low") and p.get("stop") and abs(zlo["price"] - p["entry_low"]) <= PRICE_TOL \
                    and abs(sc_stop["price"] - p["stop"]) > PRICE_TOL:
                fails.append(f"scenarios[{i}]: a PULLBACK in the plan's zone uses the plan's stop "
                             f"{(L.get('stop') or {}).get('level') or 'n/a'}, not {sc_stop['level']}")
        try:
            end = date.fromisoformat(str(s.get("window_end"))[:10])
            if end <= today:
                fails.append(f"scenarios[{i}]: window_end {end} not after {today}")
        except ValueError:
            fails.append(f"scenarios[{i}]: window_end {s.get('window_end')!r} not an ISO date")
        flat = {"kind": sk, "trigger": trig["price"], "stop": sc_stop["price"], "target": tgt["price"],
                "zone_low": (zlo or {}).get("price"), "window_end": s.get("window_end"),
                "confirm": s.get("confirm") or [], "thesis": s.get("thesis") or "", "origin": "contract",
                "provenance": {k: v["level"] for k, v in sl.items() if v}}
        if side == SIDE_SHORT:
            _pine_st_cand = (reg.get("PINE_SHORT_STOP") or {}).get("price") or 0.0
            _pine_st_ref = _pine_st_cand if str(reg.get("ATR_CEILING_STOP", {}).get("source", "")).startswith("PINE_SHORT_STOP") else 0.0
        else:
            _pine_st_cand = (reg.get("PINE_STOP") or {}).get("price") or 0.0
            _pine_st_ref = _pine_st_cand if str(reg.get("ATR_FLOOR_STOP", {}).get("source", "")).startswith("PINE_STOP") else 0.0
        sc, why = normalize(flat, close or 0, atr or 0, em_pct, today, earnings_date, _pine_st_ref, side=side)
        if not sc:
            fails.append(f"scenarios[{i}]: {why}")
            continue
        drift = [k for k in ("trigger", "stop", "target", "zone_low")
                 if flat.get(k) and abs(float(sc[k]) - float(flat[k])) > PRICE_TOL]
        if sc.get("notes") or drift:
            # normalize() only returns scenarios that still clear the R:R floor and geometry rules,
            # so a repaired scenario is adopted with the adjustment recorded rather than dropped.
            withheld.append(f"scenarios[{i}]: normalized ({'; '.join(sc.get('notes') or []) or ', '.join(drift)})")
        sc["provenance"] = flat["provenance"]
        res["scenarios"].append(sc)
    withheld += [f"scenario dropped ({f})" for f in fails]
    fails = main_fails
    if verdict == "ARMED" and not res["scenarios"]:
        resting = (kind in ("ZONE", "LIMIT") and ((p.get("entry_low") or 0) > (close or 0)
                                                  if side == SIDE_SHORT else (p.get("entry_high") or 0) < (close or 0)))
        if not (resting or kind == "BREAKOUT"):
            fails.append("ARMED with nothing armed (no resting entry below close, no breakout, no valid scenario)" if side == SIDE_LONG
                         else "ARMED with nothing armed (no resting entry above close, no breakout)")
    ref = live or close
    res["scenarios_bbb"] = _check_bbb(obj, reg, fails, withheld, ref, today, quant,
                                    (L.get("stop") or {}).get("level"))
    res["catalysts"] = _check_catalysts(obj, withheld, sections, ref_date=today)
    tx_drops: List[str] = []
    res["transmission"] = _check_transmission(obj, tx_drops, sections, dw, reg, tape, ref_date=today)
    res["transmission_withheld"] = tx_drops
    res["horizons"] = _check_horizons(obj, withheld)
    res["style"] = _check_style(obj, fails)

    # Counterfactual no-earnings lane: the plan the writer would bind if there were no binary.
    # Only meaningful inside the block window, and never over a HARD_FUNDAMENTAL veto (that veto
    # stands with or without the print). A missing lane is a retry-worthy failure the runner strips
    # post-retry; content failures quarantine into `withheld` like scenarios (no retry cost).
    # Same price-sanity rules as the main plan: stop and entry vs close, ATR noise floor, R:R floor.
    xe = obj.get("ex_earnings")
    xe_window = earnings_days is not None and 0 <= earnings_days <= block_days and not manage and veto != "HARD_FUNDAMENTAL"
    if isinstance(xe, dict) and not xe_window:
        withheld.append("ex_earnings: dropped (the lane applies only inside the earnings block window and never over a HARD_FUNDAMENTAL veto)")
    elif isinstance(xe, dict):
        xe_f: List[str] = []
        xe_notes: List[str] = []
        XE_VERDICTS = ("ENTER", "ARMED", "WATCH", "CASH_SKIP")
        xshort = side == SIDE_SHORT
        xv = str(xe.get("verdict") or "").strip().upper()
        if xv not in XE_VERDICTS:
            xe_f.append(f"ex_earnings: verdict {xe.get('verdict')!r} not in {XE_VERDICTS}")
        xentry = xe.get("entry") if isinstance(xe.get("entry"), dict) else {}
        xkind = str(xentry.get("kind") or "NONE").upper()
        if xkind not in ("ZONE", "LIMIT", "BREAKOUT", "NONE"):
            xe_f.append(f"ex_earnings: entry.kind {xentry.get('kind')!r} not in (ZONE, LIMIT, BREAKOUT, NONE)")
        if xv == "CASH_SKIP" and xkind != "NONE":
            xe_f.append(f"ex_earnings: CASH_SKIP with entry kind {xkind}")
        if xv in ("ENTER", "ARMED") and xkind == "NONE":
            xe_f.append(f"ex_earnings: {xv} without an entry")
        XL: Dict[str, Any] = {}
        xhas = xkind != "NONE" and xv != "CASH_SKIP" and not xe_f
        if xkind in ("ZONE", "LIMIT"):
            XL["entry_low"] = _level(reg, xentry.get("low") if xkind == "ZONE" else (xentry.get("low") or xentry.get("high")),
                                     "ex_earnings entry.low", xe_f, xhas)
            XL["entry_high"] = _level(reg, xentry.get("high") or (xentry.get("low") if xkind == "LIMIT" else None),
                                      "ex_earnings entry.high", xe_f, xhas)
        elif xkind == "BREAKOUT":
            XL["trigger"] = _level(reg, xentry.get("trigger"), "ex_earnings entry.trigger", xe_f, xhas)
        XL["stop"] = _level(reg, xe.get("stop"), "ex_earnings stop", xe_f, xhas)
        XL["target_1"] = _level(reg, xe.get("target_1"), "ex_earnings target_1", xe_f, xhas)
        XL["target_2"] = _level(reg, xe.get("target_2"), "ex_earnings target_2", xe_f, False)
        xp = {k: (v or {}).get("price") for k, v in XL.items()}
        xfl = xp.get("entry_low") or xp.get("trigger") or xp.get("entry_high")
        xfh = xp.get("entry_high") or xp.get("trigger")
        xres: Dict[str, Any] = {"verdict": xv, "read": str(xe.get("read") or ""), "levels": XL}
        if xhas and not xe_f and xp.get("stop") and xp.get("target_1") and xfl and xfh:
            xs, xt1 = xp["stop"], xp["target_1"]
            if xshort:
                if not xt1 < xfl <= xfh < xs:
                    xe_f.append(f"ex_earnings: inverted short geometry: target_1 {xt1} / entry {xfl}-{xfh} / stop {xs}")
                if xp.get("target_2") and not xp["target_2"] < xt1:
                    xe_f.append(f"ex_earnings: target_2 {xp['target_2']} not below target_1 {xt1}")
            else:
                if not xs < xfl <= xfh < xt1:
                    xe_f.append(f"ex_earnings: inverted geometry: stop {xs} / entry {xfl}-{xfh} / target_1 {xt1}")
                if xp.get("target_2") and not xp["target_2"] > xt1:
                    xe_f.append(f"ex_earnings: target_2 {xp['target_2']} not above target_1 {xt1}")
            if not xe_f:
                # Same floors as the main plan: dynamic structural stops are close-confirmed (regime floor off the zone
                # midpoint); every other stop keeps the legacy STOP_ATR_MIN wick floor off the fill.
                from src.tracking.trade_rules import dynamic_swing_atr_floor
                _hv = bool(_f(dw.get("HV20 Low Causal (Stagnation Flag)")) or _f(dw.get("hv20_low")))
                k_dyn = dynamic_swing_atr_floor((atr / close) if (atr and close) else None, hv20_low=_hv, close_only=True)
                xmid = 0.5 * (xfl + xfh)

                def _lim(nm: Optional[str]) -> Tuple[float, float]:
                    dyn = str(nm or "").startswith("DYNAMIC_")
                    k = k_dyn if dyn else STOP_ATR_MIN
                    return (((xmid if dyn else xfh) + k * atr), k) if xshort else (((xmid if dyn else xfl) - k * atr), k)

                def _ok(px: float, nm: Optional[str]) -> bool:
                    return not atr or ((px >= _lim(nm)[0] - PRICE_TOL) if xshort else (px <= _lim(nm)[0] + PRICE_TOL))

                if xshort:
                    rr = (xfl - xt1) / (xs - xfl)
                else:
                    rr = (xt1 - xfh) / (xfh - xs)
                atr_ok = _ok(xs, (XL["stop"] or {}).get("level"))
                if not atr_ok:
                    # Mechanical snap, like the main plan: a stop inside the noise floor by <= 0.35 ATR moves to
                    # the nearest legal ladder stop when R:R still clears the floor.
                    stop_names = (("DYNAMIC_SHORT_STRUCTURAL_STOP", "ATR_CEILING_STOP", "RR_CEILING_STOP") if xshort else
                                  ("DYNAMIC_STRUCTURAL_STOP", "DYNAMIC_PULLBACK_STOP", "ATR_FLOOR_STOP", "RR_FLOOR_STOP"))
                    cands = []
                    for nm in stop_names:
                        px = (reg.get(nm) or {}).get("price")
                        if not px or abs(px - xs) > 0.35 * atr + PRICE_TOL:
                            continue
                        if _ok(px, nm) and ((px > xs) if xshort else (px < xs)):
                            r2 = ((xfl - xt1) / (px - xfl)) if xshort else ((xt1 - xfh) / (xfh - px))
                            if r2 >= floor - 1e-9:
                                cands.append((px, nm))
                    if cands:
                        px, nm = (min if xshort else max)(cands)
                        xe_notes.append(f"ex_earnings: stop snapped {(XL['stop'] or {}).get('level')} -> {nm} ({xs:.2f} -> {px:.2f}): "
                                        f"inside the {_lim(nm)[1]:g} ATR noise floor; R:R still clears {floor:g}")
                        XL["stop"] = dict(reg[nm], level=nm)
                        xs = xp["stop"] = px
                        rr = ((xfl - xt1) / (xs - xfl)) if xshort else ((xt1 - xfh) / (xfh - xs))
                        atr_ok = True
                xres["rr_at_entry"] = round(rr, 2)
                if not atr_ok:
                    xe_f.append(f"ex_earnings: stop {xs} tighter than the {_lim((XL['stop'] or {}).get('level'))[1]:g} ATR noise floor and no legal ladder stop keeps R:R above {floor:g}")
                if round(rr, 2) < floor and rr < floor - 1e-9:
                    xe_f.append(f"ex_earnings: R:R {rr:.2f} at the entry below the floor {floor:g}")
                if close:
                    if (xs <= close) if xshort else (xs >= close):
                        xe_f.append(f"ex_earnings: stop {xs} on the wrong side of close {close}")
                    if xkind == "BREAKOUT":
                        if (xfh >= close) if xshort else (xfl <= close):
                            xe_f.append(f"ex_earnings: BREAKOUT trigger {xfl if not xshort else xfh} on the wrong side of close {close}")
                    elif xv == "ENTER":
                        if not xfl - PRICE_TOL <= close <= xfh + PRICE_TOL:
                            xe_f.append(f"ex_earnings: ENTER with close {close} outside the entry {xfl}-{xfh}")
                    elif (xfl <= close + PRICE_TOL) if xshort else (xfh >= close - PRICE_TOL):
                        xe_f.append(f"ex_earnings: resting entry {xfl}-{xfh} is not {'above' if xshort else 'below'} close {close}")
                    if (em_pct or 0) > 0:
                        cap = T1_MAX_EXPECTED_MOVE_MULT * em_pct / 100
                        if (xt1 < close * (1 - cap) - PRICE_TOL) if xshort else (xt1 > close * (1 + cap) + PRICE_TOL):
                            xe_f.append(f"ex_earnings: target_1 {xt1} beyond {T1_MAX_EXPECTED_MOVE_MULT:g}x the 21-bar expected move")
        if not str(xe.get("read") or "").strip():
            # The read is the lane's point: what the tape does once the binary is gone.
            withheld.append("ex_earnings: empty read — the lane states no ex-earnings narrative")
        if xe_f:
            withheld += xe_f
            res["ex_earnings_unavailable"] = re.sub(r"^ex_earnings:? ", "", xe_f[0])
        else:
            withheld += xe_notes
            res["ex_earnings"] = xres
    elif xe_window:
        res["ex_earnings_unavailable"] = "the writer did not produce the lane"
        fails.append("ex_earnings: missing the counterfactual no-earnings lane required when earnings are inside the block window")
    return res, main_fails


def _check_bbb(obj: Dict[str, Any], reg: Dict[str, Dict[str, Any]], fails: List[str],
               withheld: List[str], ref: Optional[float], today: date,
               quant: Optional[Dict[str, Any]], stop_level: Optional[str] = None) -> List[Dict[str, Any]]:
    """Bull/base/bear scenarios: level names resolved by code, pct + base-rate odds filled by code."""
    from src.logic.scenario_plans import _sessions_between
    from src.logic.deep_research import quant_facts as _qf

    out: List[Dict[str, Any]] = []
    seen = set()
    for i, s in enumerate(obj.get("scenarios_bbb") or []):
        if not isinstance(s, dict):
            withheld.append(f"scenarios_bbb[{i}] dropped (not an object)")
            continue
        case = str(s.get("case") or "").strip().upper()
        if case not in BBB_CASES or case in seen:
            withheld.append(f"scenarios_bbb[{i}] dropped (case {s.get('case')!r} missing or duplicated)")
            continue
        lv = _level(reg, s.get("level"), f"scenarios_bbb[{i}].level", fails, True)
        if lv is None:
            continue
        by = str(s.get("by") or "")[:10]
        try:
            if date.fromisoformat(by) <= today:
                withheld.append(f"scenarios_bbb[{i}] dropped (by {by} not in the future)")
                continue
        except ValueError:
            withheld.append(f"scenarios_bbb[{i}] dropped (by {s.get('by')!r} not an ISO date)")
            continue
        seen.add(case)
        out.append({"case": case, "level": lv["level"], "price": lv["price"], "by": by,
                    "drivers": s.get("drivers") or [], "assumptions": s.get("assumptions") or []})
    if ref:
        for s in list(out):
            if (s["case"] == "BULL" and s["price"] <= ref) or (s["case"] == "BEAR" and s["price"] >= ref):
                withheld.append(f"scenarios_bbb {s['case']} {s['price']} on the wrong side of {ref}: dropped")
                out.remove(s)
    d = {s["case"]: s for s in out}
    base, bear, bull = d.get("BASE"), d.get("BEAR"), d.get("BULL")
    if base and ((bear and base["price"] <= bear["price"]) or (bull and base["price"] >= bull["price"])):
        withheld.append(f"scenarios_bbb BASE {base['price']} not between bear and bull: dropped")
        out.remove(base)
    for s in out:
        if ref:
            s["pct_from_ref"] = round(100 * (s["price"] / ref - 1), 1)
        try:
            days = _sessions_between(today, date.fromisoformat(s["by"]))
            odds = _qf.touch_odds_for(quant, s["level"], days) if quant else None
            s["odds"] = ({**odds, "kind": "base_rate"} if isinstance(odds, dict) else "not estimated")
        except Exception:
            s["odds"] = "not estimated"
    for s in out:
        if s["case"] == "BEAR" and s["level"] != stop_level:
            s["role"] = "reference"
    return out


def _check_catalysts(obj: Dict[str, Any], withheld: List[str],
                     sections: List[Tuple[str, str]], ref_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """Every catalyst date must be ISO and appear in a cited source (or any source when uncited)."""
    out: List[Dict[str, Any]] = []
    for i, c in enumerate(obj.get("catalysts") or []):
        if not isinstance(c, dict):
            withheld.append(f"catalysts[{i}] dropped (not an object)")
            continue
        d = str(c.get("date") or "")[:10]
        try:
            date.fromisoformat(d)
        except ValueError:
            withheld.append(f"catalysts[{i}] dropped (date {c.get('date')!r} not an ISO date)")
            continue
        found = None
        for cite in _CITE.findall(str(c.get("event") or "")):
            if cite.startswith("S") and cite[1:].isdigit() and int(cite[1:]) < len(sections) \
                    and _date_in_text(d, sections[int(cite[1:])][1], ref_date):
                found = cite
                break
        if found is None and not any(_date_in_text(d, body, ref_date) for _, body in sections):
            withheld.append(f"catalysts[{i}] dropped (date {d} appears in no source)")
            continue
        out.append({"date": d, "event": str(c.get("event") or ""),
                    "if_good": str(c.get("if_good") or ""), "if_bad": str(c.get("if_bad") or "")})
    return out


_DIRECTIONS = ("HEADWIND", "TAILWIND", "MIXED")


def _check_transmission(obj: Dict[str, Any], drops: List[str], sections: List[Tuple[str, str]],
                        dw: Dict[str, Any], reg: Dict[str, Dict[str, Any]],
                        tape: Optional[Dict[str, Any]], ref_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """Writer-authored event -> channel -> group -> ticker chains. Soft check: a bad chain is
    recorded in ``drops`` (res["transmission_withheld"]) — never in ``withheld``, so a chain
    can neither fail the document nor trigger/score a writer retry. Context only."""
    from src.logic.deep_research.market_events import TAPE, tape_status
    from src.logic.deep_research.transmission_rules import CHANNELS

    out: List[Dict[str, Any]] = []
    for i, ch in enumerate(obj.get("transmission") or []):
        if len(out) >= 4:
            drops.append("transmission capped at 4 chains")
            break

        def drop(why: str) -> None:
            drops.append(f"transmission[{i}] dropped ({why})")

        if not isinstance(ch, dict):
            drop("not an object")
            continue
        event = str(ch.get("event") or "").strip()
        status = str(ch.get("status") or "").strip().upper()
        channel = str(ch.get("channel") or "").strip().upper()
        if not event:
            drop("no event")
            continue
        cites = [c for c in _CITE.findall(event)
                 if c.startswith("S") and c[1:].isdigit() and int(c[1:]) < len(sections)]
        if not cites:
            drop("event has no [S<n>] citation")
            continue
        if status not in ("VERIFIED", "SCENARIO"):
            drop(f"status {ch.get('status')!r} not VERIFIED|SCENARIO")
            continue
        if status == "SCENARIO" and not re.match(r"if\b", event, re.I):
            drop('SCENARIO event must be phrased "If ..."')
            continue
        event_date = next(iter(_DATE.findall(event)), None)
        if status == "VERIFIED":
            eff_ref = _ref_date_from_dw(dw, ref_date)
            if not event_date or not any(_date_in_text(event_date, sections[int(c[1:])][1], eff_ref) for c in cites):
                drop("VERIFIED event needs a cited ISO date")
                continue
        if channel not in CHANNELS:
            drop(f"channel {ch.get('channel')!r} not a known channel")
            continue
        steps, bad = [], None
        for j, s in enumerate(ch.get("chain") or []):
            txt = str((s or {}).get("step") or "").strip() if isinstance(s, dict) else ""
            kind = str((s or {}).get("kind") or "").strip().upper() if isinstance(s, dict) else ""
            if not txt or kind not in ("FACT", "INFERENCE"):
                bad = f"chain[{j}] needs step text and kind FACT|INFERENCE"
                break
            if kind == "FACT" and not _CITE.findall(txt):
                bad = f"chain[{j}] FACT without a citation"
                break
            if kind == "INFERENCE" and numbers(txt):
                bad = f"chain[{j}] INFERENCE contains numbers"
                break
            steps.append({"step": txt, "kind": kind})
        if bad:
            drop(bad)
            continue
        direction = str(ch.get("direction") or "").strip().upper()
        horizon = str(ch.get("horizon") or "").strip().upper()
        if direction not in _DIRECTIONS:
            drop(f"direction {ch.get('direction')!r} not {'|'.join(_DIRECTIONS)}")
            continue
        if horizon not in HORIZON_KEYS:
            drop(f"horizon {ch.get('horizon')!r} not in HORIZON_KEYS")
            continue
        exposure = str(ch.get("exposure") or "").strip()
        if not exposure or not _CITE.findall(exposure):
            drop("exposure missing or uncited")
            continue
        # Confirm symbols: the channel's proxies, plus the ticker and its sector ETF —
        # they are already in the tape and are often the only meaningful confirmation.
        proxies = set(CHANNELS[channel]["proxies"])
        allowed = proxies | {str(s).upper() for s in (tape or {}).get("extras") or []}
        allowed |= {str(r.get("symbol") or "").upper() for r in (tape or {}).get("rows") or []} - set(TAPE)
        confirm, bad = [], None
        for c in ch.get("confirm") or []:
            sym = str((c or {}).get("symbol") or "").strip().upper() if isinstance(c, dict) else ""
            mv = str((c or {}).get("move") or "").strip().upper() if isinstance(c, dict) else ""
            if sym not in allowed:
                bad = f"confirm {sym or c!r} not a {channel} proxy"
                break
            if mv not in ("UP", "DOWN"):
                bad = f"confirm move {c.get('move')!r} not UP|DOWN"
                break
            confirm.append({"symbol": sym, "move": mv})
        if bad:
            drop(bad)
            continue
        fails = []
        invalidate = str(ch.get("invalidate") or "").strip()
        for field, txt in ([("event", event)] + [(f"chain[{j}]", s["step"]) for j, s in enumerate(steps)]
                           + [("exposure", exposure), ("invalidate", invalidate)]):
            _, why = trace(f"transmission.{field}", txt, sections, dw, reg)
            fails += why
        if fails:
            drop("; ".join(fails))
            continue
        tape_rows = {str(r.get("symbol") or "").upper(): r for r in (tape or {}).get("rows") or []}
        for c in confirm:
            c["actual"] = (tape_rows.get(c["symbol"]) or {}).get("d1")
        ts = tape_status(confirm, tape or {})
        as_of = str((tape or {}).get("as_of") or "")
        if status == "VERIFIED" and event_date and as_of and event_date > as_of:
            ts = "UNTESTED"   # the tape's last session predates the event — it cannot confirm it
        out.append({"event": event, "status": status, "channel": channel, "chain": steps,
                    "exposure": exposure, "direction": direction, "horizon": horizon,
                    "confirm": confirm, "invalidate": invalidate,
                    "tape_status": ts})
    return out


def _stop_ref_bad(text: str, plan_stop: Optional[str], reg: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """Name of a stop-flavored level other than the plan's stop named in prose, else None.
    The plan's stop is the only 'stop'; the Pine and ATR-floor levels are reference levels."""
    for n in reg:
        if "STOP" not in n or n == plan_stop:
            continue
        if f"[L:{n}]" in text or re.search(rf"\b{re.escape(n)}\b", text) \
                or re.search(rf"\b{re.escape(level_label(n))}\b", text, re.I):
            return n
    return None


def _check_horizons(obj: Dict[str, Any], withheld: List[str]) -> Dict[str, Dict[str, str]]:
    """All six horizon keys present with per-horizon stances and distinct reasons."""
    hz = obj.get("horizons")
    if not isinstance(hz, dict):
        if hz is not None:
            withheld.append("horizons dropped (not an object)")
        hz = {}
    _alias = {"12M": "1Y", "12_MONTH": "1Y", "1_YEAR": "1Y"}
    hz = {_alias.get(str(k).strip().upper().replace("-", "_").replace(" ", "_"),
                     str(k).strip().upper().replace("-", "_").replace(" ", "_")): v
          for k, v in hz.items()}
    missing = [k for k in HORIZON_KEYS if not isinstance(hz.get(k), dict)]
    if missing:
        withheld.append(f"horizons missing {', '.join(missing)}")
    seen_why: set = set()
    out: Dict[str, Dict[str, str]] = {}
    for k in HORIZON_KEYS:
        v = hz.get(k)
        if not isinstance(v, dict):
            out[k] = {"stance": "NOT_ASSESSED", "why": ""}
            continue
        st = str(v.get("stance") or "").strip().upper()
        if st not in HORIZON_STANCES:
            withheld.append(f"horizons.{k}: stance {v.get('stance')!r} not in {HORIZON_STANCES}: NOT_ASSESSED")
            st = "NOT_ASSESSED"
        why = str(v.get("why") or "").strip()
        norm = re.sub(r"\W+", " ", why.lower()).strip()
        if why and norm in seen_why:
            withheld.append(f"horizons.{k}: duplicate reason removed")
            why = ""
        if norm:
            seen_why.add(norm)
        out[k] = {"stance": st, "why": why}
    return out


def _check_style(obj: Dict[str, Any], fails: List[str]) -> Dict[str, str]:
    st = obj.get("style")
    if not isinstance(st, dict):
        return {}
    best = str(st.get("best_fit") or "").strip().upper()
    if best and best not in STYLE_FITS:
        fails.append(f"style.best_fit {st.get('best_fit')!r} not in {STYLE_FITS} (no day-trade style)")
    return {"best_fit": best if best in STYLE_FITS else "",
            "reason": str(st.get("reason") or "")}


def _manage_why(px: Optional[float], stop: Optional[float], t1: Optional[float]) -> List[str]:
    """Where price sits between the protective exit and the first trim level: the only fact the levels list below does not state."""
    if not (px and stop and t1):
        return []
    return [f"Price ${px:.2f} sits {100 * (px - stop) / px:.1f}% above the protective exit ${stop:.2f} "
            f"and {100 * (t1 - px) / px:.1f}% below the first trim level ${t1:.2f}."]


def decision_label(watch: Dict[str, Any], res: Dict[str, Any], facts: Dict[str, Any]) -> Dict[str, Any]:
    """Code picks the trader-facing label; the writer never does, so it cannot contradict the evidence.
    The short side is shown as levels only — no measured edge — and is never the verdict."""
    lv = res.get("levels") or {}
    p = lambda k: (lv.get(k) or {}).get("price")
    lo, hi, stop, t1 = p("entry_low"), p("entry_high"), p("stop"), p("target_1")
    sp_watch = watch.get("shares_plan") or {}
    lo = lo or _f(sp_watch.get("entry_zone_low"))
    hi = hi or _f(sp_watch.get("entry_zone_high"))
    stop = stop or _f(sp_watch.get("tactical_stop"))
    t1 = t1 or _f(sp_watch.get("target_1"))
    live, close = _f(facts.get("live")), _f(facts.get("close"))
    px = live or close
    verdict = str(watch.get("verdict") or res.get("verdict") or "CASH_SKIP").upper()
    veto = str(res.get("veto") or watch.get("veto") or "NONE").upper()
    kind = str(res.get("entry_kind") or "").upper()
    fails = list(watch.get("contract_failures") or [])
    held = (str(watch.get("kind") or "").upper() == "MANAGE" or _has_position(facts.get("position"))
            or bool((facts.get("position_obj") or {}).get("has_position")))

    def d(code: str, label: str, why: List[str]) -> Dict[str, Any]:
        return {"code": code, "label": label, "why": why}

    if not held and not fails and bool(watch.get("options_actionable")) and watch.get("verdict_upgraded_from"):
        is_put = str(watch.get("side") or "").upper() == SIDE_SHORT
        opt_lbl = "BUY PUT SPREAD (DEFINED RISK)" if is_put else "BUY CALL SPREAD (DEFINED RISK)"
        why_opt = [str(watch.get("option_gate") or watch.get("options_summary") or "Defined-risk spread clears R:R and 1R budget.")]
        return d("BUY_OPTIONS_NOW", opt_lbl, why_opt)

    has_armed_entry = bool(lo or hi or p("trigger") or _f(sp_watch.get("breakout_level"))
                           or watch.get("scenarios") or res.get("scenarios"))
    if str(watch.get("side") or "").upper() == SIDE_SHORT:
        if live and stop and live >= stop:
            return d("AVOID", "AVOID", [f"Live ${live:.2f} is at or above the stop ${stop:.2f}; the short plan is broken."])
        if live and t1 and live <= t1:
            return d("AVOID", "AVOID", [f"Live ${live:.2f} already reached the downside target ${t1:.2f}."])
        if verdict == "CASH_SKIP" or fails:
            return d("AVOID", "AVOID", ["Cash skip: " + (fails[0] if fails else "reward:risk at current price clears below the desk floor — wait for rally into short zone.")])
        if (verdict.startswith("ENTER") or verdict == "ARMED") and veto == "NONE" and px and stop and t1 and px < stop:
            rr = (px - t1) / (stop - px) if stop > px else None
            if lo and hi and lo <= px <= hi and rr is not None and rr >= 2 and (verdict.startswith("ENTER") or kind in ("ZONE", "LIMIT")):
                return d("SELL_NOW", "SELL NOW",
                         [f"Price ${px:.2f} is inside the short zone ${lo:.2f}-${hi:.2f} with reward:risk {rr:.2f}."])
            if verdict.startswith("ENTER") and lo and px < lo:
                return d("SELL_ON_RALLY", "SELL ON RALLY",
                         [f"Live ${px:.2f} is below the short zone bottom ${lo:.2f}; the edge exists only on the rally."])
            if verdict.startswith("ENTER") and rr is not None and rr < 2:
                return d("SELL_ON_RALLY", "SELL ON RALLY",
                         [f"Reward:risk {rr:.2f} at ${px:.2f} is below the floor; only the zone price carries the edge."])
            if verdict.startswith("ENTER"):
                return d("SELL_NOW", "SELL NOW", [])
        if kind in ("ZONE", "LIMIT") and lo and px and px < lo:
            return d("SELL_ON_RALLY", "SELL ON RALLY", [f"Live ${px:.2f} is below the armed short zone ${lo:.2f}."])
        if kind == "BREAKOUT" or verdict.startswith("WATCH") or veto == "EVENT_RISK" or verdict == "ARMED":
            if not has_armed_entry:
                return d("WAIT", "WAIT FOR CONFIRMATION",
                         [f"Watch only ({verdict}): no short entry trigger is armed at current levels — wait for a rally into resistance for a defined-risk put spread."])
            return d("WAIT", "WAIT FOR CONFIRMATION", [f"Nothing is triggered yet ({verdict}); wait for confirmation at the short trigger."])
        return d("AVOID", "AVOID", [])

    if held:
        if live and stop and live <= stop:
            return d("SELL", "SELL", [f"Invalidation hit: live ${live:.2f} traded at or below the stop ${stop:.2f}."])
        if live and t1 and live >= t1:
            return d("SELL", "SELL", [f"Live ${live:.2f} reached target 1 (${t1:.2f}); the measured move is spent."])
        if fails:
            return d("HOLD", "HOLD (plan rejected)",
                     [f"The manage review failed its checks ({fails[0]}); the position stays held and no new levels are armed."])
        if veto == "HARD_FUNDAMENTAL":
            return d("EXIT", "EXIT", ["Hard fundamental veto on a held name."])
        if verdict == "EXIT":
            return d("EXIT", "EXIT", ["Exit the position; price has not hit the protective exit or a trim level yet.",
                                      *_manage_why(px, stop, t1)])
        if verdict == "TRIM":
            amt = str(res.get("trim") or "").upper()
            amt = f" {amt.lower()}" if amt in TRIM_AMOUNTS and amt != "NONE" else ""
            return d("TRIM", "TRIM", [f"Trim{amt} now; the protective exit ${stop:.2f} covers the rest." if stop else f"Trim{amt} now.",
                                      *_manage_why(px, stop, t1)])
        # ENTER/ARMED/WATCH on a held name are add plans: fall through to the normal label logic.
        if verdict in MANAGE_VERDICTS or verdict == "CASH_SKIP":
            return d("HOLD", "HOLD", ["No sale today.", *_manage_why(px, stop, t1)])
    if live and stop and live <= stop:
        return d("AVOID", "AVOID", [f"Live ${live:.2f} is at or below the stop ${stop:.2f}; the plan is broken."])
    if live and t1 and live >= t1:
        return d("AVOID", "AVOID", [f"Live ${live:.2f} already reached target 1 (${t1:.2f}); the move this plan waited for has happened."])
    if veto == "HARD_FUNDAMENTAL":
        return d("AVOID", "AVOID", ["Hard fundamental veto."])
    if facts.get("fade"):
        return d("AVOID", "AVOID", ["The fade gate is active on this bar."])
    if verdict == "CASH_SKIP" or fails:
        return d("AVOID", "AVOID", ["Cash skip: " + (fails[0] if fails else "reward:risk at current price clears below the desk floor — wait for pullback zone or base reclaim.")])
    if verdict in ("ENTER", "ARMED") and veto == "NONE" and px:
        top = hi or lo
        rr = _rr(t1, px, stop)
        if top and px <= top + PRICE_TOL and rr is not None and rr >= 2 and (verdict == "ENTER" or kind in ("ZONE", "LIMIT")):
            return d("BUY_NOW", "EXECUTE NOW",
                     [f"Live ${px:.2f} is already at/under ${top:.2f} with reward:risk {rr:.2f} — execute now (marketable limit <= ${px:.2f})."])
        if verdict == "ENTER" and top and px > top:
            return d("BUY_ON_PULLBACK", "BUY ON PULLBACK",
                     [f"Live ${px:.2f} ran ahead of the zone top ${top:.2f}; the edge exists only on the pullback."])
        if verdict == "ENTER" and rr is not None and rr < 2:
            return d("BUY_ON_PULLBACK", "BUY ON PULLBACK",
                     [f"Reward:risk {rr:.2f} at ${px:.2f} is below the floor; only the zone price carries the edge."])
        if verdict == "ENTER":
            return d("BUY_NOW", "EXECUTE NOW", [])
    if kind in ("ZONE", "LIMIT") and hi and px and px > hi:
        return d("BUY_ON_PULLBACK", "BUY ON PULLBACK",
                 [f"Live ${px:.2f} is above the armed zone top ${hi:.2f}."])
    if kind == "BREAKOUT" or verdict.startswith("WATCH") or veto == "EVENT_RISK" or verdict == "ARMED":
        if not has_armed_entry and veto != "EVENT_RISK":
            return d("WAIT", "WAIT FOR CONFIRMATION",
                     [f"Watch only ({verdict}): no entry trigger is armed yet — wait for a valid pullback zone or breakout setup."])
        return d("WAIT", "WAIT FOR CONFIRMATION",
                 [f"Nothing is triggered yet ({verdict}); the armed levels fire the alert."])
    return d("AVOID", "AVOID", [])


LEVEL_LABELS = {
    "PINE_ZONE_LOW": "Pine zone low", "PINE_ZONE_HIGH": "Pine zone high", "PINE_STOP": "Pine stop", "PINE_TARGET": "Pine target",
    "PINE_SHORT_ZONE_LOW": "Pine short zone low", "PINE_SHORT_ZONE_HIGH": "Pine short zone high",
    "PINE_SHORT_STOP": "Pine short stop", "PINE_SHORT_TARGET": "Pine short target",
    "ATR_CEILING_STOP": "ATR-ceiling stop", "RR_CEILING_LIMIT": "R:R-ceiling entry limit", "RR_CEILING_STOP": "R:R-ceiling stop",
    "CAPITULATION_FLOOR_STOP": "capitulation ATR-floor stop",
    "DYNAMIC_STRUCTURAL_STOP": "dynamic structural stop", "DYNAMIC_PULLBACK_STOP": "dynamic pullback stop",
    "DYNAMIC_SHORT_STRUCTURAL_STOP": "dynamic short structural stop",
    "PIVOT_PP": "weekly pivot PP", "PIVOT_S1": "weekly pivot S1", "PIVOT_S2": "weekly pivot S2",
    "PIVOT_R1": "weekly pivot R1", "PIVOT_R2": "weekly pivot R2",
    "ATR_FLOOR_STOP": "ATR-floor stop", "RR_FLOOR_LIMIT": "R:R-floor entry limit", "RR_FLOOR_STOP": "R:R-floor stop", "VP_VAL": "value-area low",
    "VP_VAH": "value-area high", "VP_POC": "volume point of control", "DARVAS_BOX_TOP": "Darvas box top",
    "OPT_GAMMA_FLIP": "gamma flip", "CLOSE": "close",
    "VP_HVN_ABOVE": "volume node above", "VP_HVN_BELOW": "volume node below",
    "OPT_CALL_WALL": "call wall", "OPT_PUT_WALL": "put wall",
    "CONF_FLOOR_14D": "conformal floor", "CONF_FLOOR_21D": "conformal floor",
    "CONF_CEILING_21D": "conformal ceiling", "CONF_STOP_14D": "conformal stop",
}
_CITE_GROUP = re.compile(r"(?:\s*\[(?:S\d+|DW:[^\]]+|L:[A-Z0-9_]+)\])+")
_NAME_TAG = re.compile(r"\b([A-Z][A-Z0-9_]{2,})\s*\[L:\1\]")
_BARE_NAME = re.compile(r"\b[A-Z][A-Z0-9_]+\b")
_LEVEL_FAMILY = re.compile(
    r"(?:DYNAMIC|PIVOT|GAP|KEY|SWING|HTF|VP|OPT|CONF|RSI2|PINE|ATR|RR|AVWAP|DARVAS|PREV|HIGH_52W|LOW_52W|CLOSE|MA\d|EMA\d)[A-Z0-9_]*")


def level_label(name: str) -> str:
    if name in LEVEL_LABELS:
        return LEVEL_LABELS[name]
    m = re.fullmatch(r"KEY_(SUPPORT|RESISTANCE)_(\d+)", name)
    if m:
        return f"key {m.group(1).lower()} {m.group(2)}"
    m = re.fullmatch(r"HTF_(WEEKLY|MONTHLY)_(\d+)_(EMA|SMA)", name)
    if m:
        return f"{m.group(1).lower()} {m.group(2)}-{m.group(3)}"
    m = re.fullmatch(r"GAP_(UP|DOWN)_\d+_(LOW|HIGH)", name)
    if m:
        return f"gap {m.group(2).lower()}"
    m = re.fullmatch(r"SWING_(HIGH|LOW)_(\d+)", name)
    if m:
        return f"{m.group(2)}-bar {m.group(1).lower()}"
    return name.lower().replace("_", " ")


def _section_label(title: str) -> str:
    """Short human name for a SOURCES section; the deterministic earnings calendar is the
    'Earnings packet' even when the writer reached it through a fetch_earnings_calendar tool call."""
    if title.startswith("Judge research (fetch_earnings_calendar"):
        return "Earnings packet"
    return re.split(r"\s*\(", title)[0].strip() or title


def humanize(text: str, reg: Dict[str, Dict[str, Any]], sections: List[Tuple[str, str]]) -> str:
    """Display only: level names become 'label $price' and [S<n>]/[DW:..]/[L:..] tags become '(Source name)'.
    Validation runs on the raw text before this."""
    def level(m: "re.Match[str]") -> str:
        n = m.group(1) if m.lastindex else m.group(0)
        return f"{level_label(n)} ${reg[n]['price']:.2f}" if n in reg else m.group(0)

    def cite(m: "re.Match[str]") -> str:
        names: List[str] = []
        for tok in re.findall(r"\[([^\]]+)\]", m.group(0)):
            if tok.startswith("S") and tok[1:].isdigit() and int(tok[1:]) < len(sections):
                n = _section_label(sections[int(tok[1:])][0])
            elif tok.startswith("DW:"):
                n = "Data Window"
            else:
                continue
            if n not in names:
                names.append(n)
        return f" ({', '.join(names)})" if names else ""

    def bare(m: "re.Match[str]") -> str:
        n = m.group(0)
        if n in reg:
            return f"{level_label(n)} ${reg[n]['price']:.2f}"
        if _LEVEL_FAMILY.fullmatch(n) and ("_" in n or re.fullmatch(r"(?:MA|EMA)\d+|CLOSE", n)):
            return level_label(n)
        return n

    text = _NAME_TAG.sub(lambda m: level(m) if m.group(1) in reg else m.group(0), text)
    text = _CITE_GROUP.sub(cite, text)
    out_txt = _BARE_NAME.sub(bare, text)
    return re.sub(r"(\$\d+\.\d{2})\s+\$?(?=\d+\.\d{2}\b)(?:(\d+\.\d{2}))",
                  lambda m: m.group(1) if m.group(1) == f"${m.group(2)}" else m.group(0), out_txt)


def _fmt(v: Any, nd: int = 2) -> str:
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return "n/a"


VERDICT_WORDS = {"ENTER (Next Open)": "BUY at the next open", "ENTER (Limit @ Floor)": "BUY with a limit order",
                 "ENTER": "BUY", "STALK": "STALK: wait for price to reach the levels", "ARMED": "STALK: wait for price to reach the levels",
                 "WATCH": "WATCH: no order yet", "WATCH (EVENT RISK)": "WATCH: event risk inside the hold", "CASH_SKIP": "NO TRADE",
                 "HOLD": "HOLD: keep the position", "TRIM": "TRIM: sell part at the targets", "EXIT": "EXIT: close the position"}


def _rr(target: Optional[float], entry: Optional[float], stop: Optional[float], side: str = SIDE_LONG) -> Optional[float]:
    if not (target and entry and stop):
        return None
    if str(side or SIDE_LONG).upper() == SIDE_SHORT:
        return (entry - target) / (stop - entry) if target < entry < stop else None
    return (target - entry) / (entry - stop) if stop < entry < target else None


def _decision(watch: Dict[str, Any], res: Dict[str, Any], facts: Dict[str, Any], fails: List[str], h,
              dec: Dict[str, Any], pine_reg: Optional[Dict[str, Dict[str, Any]]] = None) -> List[str]:
    from src.logic.scenario_plans import _rr_floor

    lv = res.get("levels") or {}
    p = lambda k: (lv.get(k) or {}).get("price")
    lo, hi, trig, stop, t1, t2 = p("entry_low"), p("entry_high"), p("trigger"), p("stop"), p("target_1"), p("target_2")
    close, live, atr, kind = _f(facts.get("close")), _f(facts.get("live")), _f(facts.get("atr")), res.get("entry_kind")
    side = str(watch.get("side") or (watch.get("_obj") or {}).get("side") or SIDE_LONG).upper()
    is_short = side == SIDE_SHORT
    why: List[str] = list(dec.get("why") or [])
    if watch.get("veto") not in (None, "NONE"):
        why.append(f"{str(watch['veto']).replace('_', ' ').capitalize()}: {h(watch.get('veto_fact'))}")
    for f in fails:
        if f == "adversarial pass: reviewer returned no verdict":
            why.append("The independent review did not complete (no PASS/FAIL verdict); the plan is unreviewed.")
        elif f.startswith("adversarial pass"):
            r = watch.get("adversary_reason")
            why.append("An independent reviewer rejected the plan" + (f": {h(r)}" if r else "."))
        elif not f.startswith("live quote") and not any(f in str(w) or h(f) in str(w) for w in why):
            why.append(f"Check failed: {h(f)}")
    out = [f"## 🧭 DECISION: {dec.get('label') or 'AVOID'}", ""]
    if why:
        out += ["**Why:**", *[f"- {w}" for w in why], ""]
    px = f"close ${_fmt(close)} on {facts.get('bar_date')}" + (" (bar still forming)" if facts.get("forming") else "")
    out.append(f"- **Price:** {px}" + (f" · live ${live:.2f}" if live else ""))
    top = hi or trig
    manage = str(watch.get("kind") or "").upper() == "MANAGE" and str(res.get("verdict") or "").upper() in MANAGE_VERDICTS
    if stop and t1:
        if fails:
            out.append("> **⚠️ LEVELS REJECTED — the levels below are context, not an order.**")
        if manage:
            out.append(f"- **Protective exit:** ${stop:.2f} — a daily close below exits the position")
            out.append(f"- **Trim levels:** ${t1:.2f}" + (f" then ${t2:.2f}" if t2 else ""))
            out.append(f"- **Invalidation:** a daily close below ${stop:.2f}")
        elif kind in ("ZONE", "LIMIT") and lo and hi:
            ref_px = live or close
            rr_now = _rr(t1, ref_px, stop, side=side) if ref_px else None
            if is_short:
                in_zone = bool(ref_px and lo <= ref_px <= hi)
                if in_zone and not fails and rr_now is not None and rr_now >= _rr_floor():
                    out.append(f"- **Execute now:** @ ${ref_px:.2f} (live is already inside the short zone ${lo:.2f}–${hi:.2f})")
                else:
                    zone_note = ("price is already above the zone; do not place a marketable sell limit"
                                 if ref_px and ref_px > hi else "resting sell limit; fills only if price rallies into the zone")
                    out.append(f"- **Short zone:** ${lo:.2f} – ${hi:.2f} ({zone_note})")
            elif ref_px and ref_px <= hi + PRICE_TOL and not fails and rr_now is not None and rr_now >= _rr_floor():
                out.append(f"- **Execute now:** @ ${ref_px:.2f} (marketable limit <= ${ref_px:.2f}; live is already inside ${lo:.2f}–${hi:.2f})")
            else:
                eff_hi_disp = min(hi, round(ref_px - 0.01, 2)) if (ref_px and hi >= ref_px and lo < ref_px - 0.01) else hi
                out.append(f"- **Buy zone:** ${lo:.2f} – ${eff_hi_disp:.2f} (limit order below spot; do not place a limit above live)")
            z_names = ("PINE_SHORT_ZONE_LOW", "PINE_SHORT_ZONE_HIGH", "PINE_SHORT_STOP") if is_short else ("PINE_ZONE_LOW", "PINE_ZONE_HIGH", "PINE_STOP")
            pz = [((pine_reg or {}).get(k) or {}).get("price") for k in z_names]
            if all(pz) and (abs(pz[0] - lo) > 0.01 or abs(pz[1] - hi) > 0.01):
                side_txt = "sells higher" if is_short else "buys lower"
                out.append(f"- **Pine's own zone differs:** ${pz[0]:.2f} – ${pz[1]:.2f}, stop ${pz[2]:.2f}. This plan {side_txt}, at a structural level the judge chose.")
        elif kind == "BREAKOUT" and trig:
            out.append(f"- **Sell short:** on a break below ${trig:.2f}" if is_short else f"- **Buy:** on a break above ${trig:.2f}")
        elif kind == "NEXT_OPEN" and hi:
            out.append(f"- **Sell short:** at the next open, no lower than ${hi:.2f}" if is_short else f"- **Buy:** at the next open, no higher than ${hi:.2f}")
        if not manage:
            fill = (hi if is_short else lo) if kind in ("ZONE", "LIMIT") and lo else top
            if fill and atr:
                stop_txt = (f" ({(stop - fill) / atr:.2f} ATR above the highest fill ${fill:.2f})" if is_short
                            else f" ({(fill - stop) / atr:.2f} ATR under the lowest fill ${fill:.2f})")
            else:
                stop_txt = ""
            out.append(f"- **Stop:** ${stop:.2f}" + stop_txt)
            out.append(f"- **Targets:** ${t1:.2f}" + (f" then ${t2:.2f}" if t2 else ""))
            entry_ref = (lo or top) if is_short else top
            rr = [(f"{x:.2f} {where}") for x, where in ((_rr(t1, entry_ref, stop, side=side), "filled at the entry"), (_rr(t1, close, stop, side=side), "at the close"),
                                                        (_rr(t1, live, stop, side=side), "at the live price")) if x is not None]
            if rr:
                out.append(f"- **Reward:risk to target 1:** {' · '.join(rr)}")
            rr_live = _rr(t1, live or close, stop, side=side)
            if kind in ("ZONE", "LIMIT") and rr_live is not None and rr_live < _rr_floor():
                limit_px = round((t1 + _rr_floor() * stop) / (1.0 + _rr_floor()), 2)
                if is_short:
                    out.append(f"- **Selling now is a chase** (reward:risk {rr_live:.2f}). The edge exists only if price rallies into the short zone; R:R {_rr_floor():g} requires >= ${limit_px:.2f}.")
                elif (live or close) and hi and (live or close) <= hi + PRICE_TOL:
                    out.append(
                        f"- **Do not execute at ${live or close:.2f}** (reward:risk {rr_live:.2f} < {_rr_floor():g} floor; "
                        f"a limit at ${hi:.2f} above spot would fill immediately — requires pullback <= ${limit_px:.2f})."
                    )
                else:
                    out.append(f"- **Buying now is a chase** (reward:risk {rr_live:.2f}). The edge exists only if price pulls back to the buy zone.")
            out.append(f"- **Invalidation:** a daily close {'above' if is_short else 'below'} ${stop:.2f}")
            ref_names = ("PINE_SHORT_STOP", "ATR_CEILING_STOP") if is_short else ("PINE_STOP", "ATR_FLOOR_STOP")
            refs = [f"{level_label(n)} ${(pine_reg or {})[n]['price']:.2f}" for n in ref_names
                    if (pine_reg or {}).get(n) and abs((pine_reg or {})[n]["price"] - stop) > 0.005]
            if refs:
                out.append("- **Reference levels (not the plan's stop):** " + " · ".join(refs))
    stance = res.get("stance")
    ecal = (f"next print {facts['earnings_date']}"
            + (f", {facts['earnings_days']} trading days" if facts.get("earnings_days") is not None else "")
            + " (Earnings packet)") if facts.get("earnings_date") else ""
    if stance or ecal:
        rat = h((watch.get("_obj") or {}).get("earnings_rationale") or "")
        out.append("- **Earnings:** " + " — ".join(x for x in
                   (str(stance).replace("_", " ").lower() if stance else "", ecal, rat) if x))
    xe = res.get("ex_earnings") or {}
    if xe:
        xl = xe.get("levels") or {}
        xp = lambda k: (xl.get(k) or {}).get("price")
        xe_bits = [f"**{xe.get('verdict') or '—'}**"]
        if xp("entry_low") and xp("entry_high"):
            xe_bits.append(f"zone ${xp('entry_low'):.2f}–${xp('entry_high'):.2f}")
        elif xp("trigger"):
            xe_bits.append(f"breakout trigger ${xp('trigger'):.2f}")
        if xp("stop"):
            xe_bits.append(f"stop ${xp('stop'):.2f}")
        if xp("target_1"):
            xe_bits.append(f"T1 ${xp('target_1'):.2f}" + (f" · T2 ${xp('target_2'):.2f}" if xp("target_2") else ""))
        if xe.get("rr_at_entry"):
            xe_bits.append(f"R:R {xe['rr_at_entry']:.2f} at the entry")
        out.append("- **Ex-earnings lane (what happens once there is no print):** " + " · ".join(xe_bits)
                   + (f" — {h(xe['read'])}" if xe.get("read") else ""))
    st = res.get("style") or {}
    if st.get("best_fit"):
        out.append(f"- **Style:** {str(st['best_fit']).replace('_', ' ').title()}"
                   + (f" — {h(st.get('reason'))}" if st.get("reason") else ""))
    tk_sym = str((watch or {}).get("ticker") or "").upper()
    if tk_sym in ("SPY", "QQQ", "IWM", "SMH"):
        out.append("- **Timeframe:** daily/weekly swing dossier — live 0DTE/intraday OR, VWAP & Iron Condor plans run on the Big-4 Index Engine")
    else:
        out.append("- **Timeframe:** daily/weekly setups only — intraday trading is out of scope")
    return out + [""]


def _position_md(facts: Dict[str, Any]) -> List[str]:
    """'Your position' section: rendered from the structured broker position dict; the raw prompt
    block (with its directive text and broker-reported day P/L mislabelled as unrealized) never
    reaches the report."""
    pos = facts.get("position_obj")
    out: List[str] = []
    if isinstance(pos, dict) and pos.get("has_position"):
        qty = _f(pos.get("quantity"))
        basis = _f(pos.get("average_price"))
        accts = [(a, _f(a.get("quantity"))) for a in pos.get("accounts") or [] if _f(a.get("quantity"))]
        px = _f(facts.get("live")) or _f(pos.get("last_price")) or _f(pos.get("current_price")) or _f(facts.get("close"))
        if qty:
            out.append(f"- **Shares:** {qty:g} {str(pos.get('side') or 'LONG')}"
                       + (f" — " + "; ".join(f"{a.get('account')}: {q:g} @ ${(_f(a.get('average_price')) or 0):,.2f}"
                                             for a, q in accts)
                          if len(accts) > 1 else ""))
        if basis:
            out.append(f"- **Cost basis:** ${basis:,.2f}" + (f" · current ${px:,.2f}" if px else ""))
        if basis and px and qty:
            out.append(f"- **Unrealized P/L:** ${(px - basis) * qty:+,.2f} ({100 * (px - basis) / basis:+.1f}%)")
        # Schwab reports the real day move; the local PORTFOLIO fallback's day_pnl is P/L since
        # entry — identical to the unrealized line above, so it is only shown for broker data.
        day = _fnum(pos.get("day_pnl"))
        if day is not None and str(pos.get("source") or "").upper() != "PORTFOLIO":
            out.append(f"- **Day P/L:** ${day:+,.2f} (day move only — not unrealized)")
        legs = [f"{_f(o.get('quantity')):+g} {str(o.get('symbol') or '').strip()}" for o in pos.get("options") or []
                if _f(o.get("quantity"))]
        if legs:
            out.append(f"- **Option legs:** {'; '.join(legs)}")
    elif _has_position(facts.get("position")):
        out.append(str(facts["position"]).split("• MANDATORY")[0].strip())
    return ["", "## Your position", *out] if out else []


def render(ticker: str, date_str: str, side: Optional[str], watch: Dict[str, Any], res: Dict[str, Any],
           fails: List[str], adversary: str, facts: Dict[str, Any], obj: Optional[Dict[str, Any]],
           extra_md: str = "", display: Optional[Tuple[Dict[str, Dict[str, Any]], List[Tuple[str, str]]]] = None,
           quant: Optional[Dict[str, Any]] = None, source_links: Optional[List[Dict[str, Any]]] = None,
           include_transmission: bool = True) -> str:
    def h(t: Any) -> str:
        s = humanize(str(t), *display) if display else str(t)
        return html.escape(s, quote=False)

    uv = set(res.get("unverified_fields") or [])

    def hk(k: str, t: Any) -> str:
        """Narrative items whose numbers trace only to a search/news summary get the unverified tag."""
        return h(t) + " *(search summary, unverified)*" if k in uv else h(t)

    earn = (f"Earnings reported {facts['earnings_reported']} (next date unknown)" if facts.get("earnings_reported")
            else f"Earnings {facts.get('earnings_date') or 'unknown'}"
            + (f" ({facts['earnings_days']} trading days away)" if facts.get("earnings_days") is not None else ""))
    bar = (f"- Bar {facts.get('bar_date')} ({'still forming' if facts.get('forming') else 'closed'}) · close {_fmt(facts.get('close'))}"
           + (f" · Pine state {facts.get('state_label')}" if facts.get("state_label") else ""))
    stats = (f"- ATR14 {_fmt(facts.get('atr'))} · expected 21-day move {_fmt(facts.get('em_pct'))}% · "
             + (f"IV rank {_fmt(facts.get('iv_rank'), 0)} (broker) · " if facts.get("iv_rank") is not None else "")
             + f"HV rank {_fmt(facts.get('hv_rank'), 0)} · "
             f"extension Z {_fmt(facts.get('ext_z'))} · action code {facts.get('action')}"
             + ("" if facts.get("forming") else f" · relative volume {_fmt(facts.get('rvol'))}"))
    if side is None:
        return "\n".join([f"# {ticker} | ⚖️ SENIOR PM ARBITRATION ({date_str})", "", "## 🧭 DECISION: NO TRADE", "",
                          "No long plan exists on this bar (Pine's stop and target do not bracket the close, and there is no RSI2 order). "
                          "Everything below is context, not an order.", "", "## Facts", bar, stats, f"- {earn}",
                          *_position_md(facts), *(["", humanize(extra_md, *display) if display else extra_md] if extra_md else [])])
    watch = {**watch, "side": watch.get("side") or side}
    o = obj or {}
    lv = res.get("levels") or {}
    q = quant if quant is not None else (facts.get("quant") or {})
    links = _dedupe_sources(source_links if source_links is not None else (facts.get("source_links") or []))
    dec = decision_label(watch, res, facts)

    # Build clean watch dictionary for embedded json:watch_levels block
    sp = copy.deepcopy(watch.get("shares_plan") or {})
    if not sp and lv:
        p_val = lambda k: (lv.get(k) or {}).get("price")
        sp = {
            "side": side or "LONG",
            "entry_type": res.get("entry_kind", "ZONE"),
            "entry_zone_low": p_val("entry_low") or 0.0,
            "entry_zone_high": p_val("entry_high") or 0.0,
            "breakout_level": p_val("trigger") or 0.0,
            "breakout_stop": 0.0,
            "tactical_stop": p_val("stop") or 0.0,
            "target_1": p_val("target_1") or 0.0,
            "target_2": p_val("target_2") or 0.0,
        }
    e_stance = watch.get("earnings_stance") or res.get("stance")
    e_rationale = watch.get("earnings_rationale") or (obj.get("earnings_rationale") if obj else "")
    k_val = watch.get("kind") or facts.get("kind") or "NEW"
    if e_stance and "earnings_stance" not in sp:
        sp["earnings_stance"] = e_stance

    clean_watch = {
        "ticker": ticker,
        "date": date_str,
        "side": side or watch.get("side", "LONG"),
        "verdict": watch.get("verdict") or res.get("verdict") or "NO_TRADE",
        "conviction": watch.get("conviction", 5),
        "engine": "contract",
        "kind": k_val,
        "earnings_stance": e_stance,
        "earnings_rationale": e_rationale,
        "levels_source": watch.get("levels_source", "contract"),
        "levels_bar_date": watch.get("levels_bar_date"),
        "setup_lane": watch.get("setup_lane", "WATCH_SHADOW"),
        "actionable": watch.get("actionable", 0),
        "shares_plan": sp,
        "options_plan": copy.deepcopy(watch.get("options_plan") or {}),
        "options_menu": copy.deepcopy(watch.get("options_menu") or {}),
        "invalidation": copy.deepcopy(watch.get("invalidation") or {}),
        "scenarios": watch.get("scenarios") or [],
        "level_gate_rejected": bool(watch.get("level_gate_rejected") or fails),
        "gate_reasons": watch.get("gate_reasons") or fails or [],
    }
    json_block = f"```json:watch_levels\n{json.dumps(clean_watch, indent=2, default=str)}\n```"

    lines = [f"# {ticker} | ⚖️ SENIOR PM ARBITRATION ({date_str}) · {side.lower()} side", "",
             json_block, "",
             *_decision({**watch, "_obj": o, "side": watch.get("side") or side}, res, facts, fails, h, dec, display[0] if display else None)]

    if o.get("thesis") or o.get("why_now") or o.get("edge"):
        lines += ["## 💡 INVESTMENT THESIS",
                  *[f"- {hk(f'thesis[{i}]', t)}" for i, t in enumerate(o.get("thesis") or [])]]
        if o.get("why_now"):
            lines.append(f"- **Why now:** {hk('why_now', o['why_now'])}")
        if o.get("edge"):
            lines.append(f"- **The edge:** {hk('edge', o['edge'])}")
        lines.append("")

    bbb = res.get("scenarios_bbb") or []
    if bbb:
        lines += ["## 🎲 SCENARIOS", "", "| case | level | move | by | touch odds | drivers | assumptions |",
                  "|---|---|---|---|---|---|---|"]
        for s in bbb:
            odds = s.get("odds")
            odds_s = f"{odds['pct']}% (n={odds['n']})" if isinstance(odds, dict) else str(odds or "not estimated")
            pct = f"{s['pct_from_ref']:+.1f}%" if s.get("pct_from_ref") is not None else "—"
            dr = "; ".join(h(t) for t in s.get("drivers") or [])
            asm = "; ".join(h(t) for t in s.get("assumptions") or [])
            lbl = level_label(s["level"])
            if s.get("role") == "reference":
                lbl = f"reference · {lbl.replace(' stop', '')}"
            lines.append(f"| {s['case']} | ${s['price']:.2f} ({lbl}) | {pct} | {s['by']} | {odds_s} | {dr} | {asm} |")
        lines += ["", "_Touch odds: historical chance price trades at that level by that date. Each case is measured on its own, so they overlap and do not sum to 100%._",
                  "_Prices, moves and odds are code-computed; drivers and assumptions are the writer's narrative._",
                  "_Legend: verified feed = cited source · code-computed = deterministic check · base rate = empirical history (n shown) · scenario = writer assumption._", ""]

    hz = res.get("horizons") or {}
    qb = (q or {}).get("horizon_base") or {}
    if hz or qb:
        lines += ["## 🕐 HORIZONS", "", "| horizon | stance | base rate p10 / p50 / p90 | why |", "|---|---|---|---|"]
        for k in HORIZON_KEYS:
            v = hz.get(k) or {}
            b = qb.get(str(HORIZON_BARS[k])) if k in HORIZON_BARS else None
            rate = (f"{b['p10']:+.1f}% / {b['p50']:+.1f}% / {b['p90']:+.1f}% (n={b['n']})" if b and b.get("p50") is not None
                    else "—")
            lines.append(f"| {k.replace('_', ' ')} | {v.get('stance') or '—'} | {rate} | {h(v.get('why'))} |")
        lines.append("")

    cats = res.get("catalysts") or []
    if cats:
        lines += ["## 🗓️ CATALYSTS", "", "| date | event | if it breaks well | if it breaks badly |", "|---|---|---|---|"]
        for c in cats:
            lines.append(f"| {c.get('date')} | {h(c.get('event'))} | {h(c.get('if_good'))} | {h(c.get('if_bad'))} |")
        lines.append("")

    for key, title in (("fundamentals", "## 📊 FUNDAMENTALS"), ("technicals", "## 📈 TECHNICALS"),
                       ("market_context", "## 🌐 MARKET CONTEXT")):
        items = [hk(f"{key}[{i}]", t) for i, t in enumerate(_as_list(o.get(key)))]
        if items:
            lines += [title, *[f"- {t}" for t in items], ""]
    if include_transmission:
        lines += _transmission_lines(res, facts, h)
    items = [hk(f"news_synthesis[{i}]", t) for i, t in enumerate(_as_list(o.get("news_synthesis")))]
    if items:
        lines += ["## 📰 NEWS", *[f"- {t}" for t in items], ""]
    if q:
        rs21 = (q.get("rs_spy") or {}).get("1M")
        qbits = [x for x in (
            f"HV20 {q['hv20']}%" if q.get("hv20") else None,
            f"beta {q['beta']}" if q.get("beta") is not None else None,
            f"max drawdown 1y {q['max_dd_1y']}%" if q.get("max_dd_1y") is not None else None,
            f"avg $ vol 20d ${q['dollar_vol_20d']:,.0f}" if q.get("dollar_vol_20d") else None,
            f"vs SPY 1M {rs21:+.1f}pp" if rs21 is not None else None) if x]
        if qbits:
            lines += ["- **Code quant:** " + " · ".join(qbits), ""]

    if o.get("risks") or o.get("wrong_if") or o.get("case_against"):
        lines += ["## ⚠️ RISKS & THE CASE AGAINST",
                  *[f"- {hk(f'risks[{i}]', t)}" for i, t in enumerate(_as_list(o.get("risks")))]]
        if o.get("wrong_if"):
            lines.append(f"- **This thesis is wrong if:** {hk('wrong_if', o['wrong_if'])}")
        lines += [f"- {hk(f'case_against[{i}]', t)}" for i, t in enumerate(_as_list(o.get("case_against")))]
        lines.append("")

    if not fails and any(lv.values()):
        lines += _directives(watch, res, facts, lv)
    if o.get("vs_alternatives"):
        lines += [f"- **Versus doing nothing or holding SPY:** {hk('vs_alternatives', o['vs_alternatives'])}", ""]
    if extra_md:
        lines += [humanize(extra_md, *display) if display else extra_md, ""]

    ruling = [(t, [hk(f"{key}[{i}]", x) for i, x in enumerate(_as_list(v))])
              for t, v, key in (("Where both reports agree", o.get("concurrence"), "concurrence"),
                                ("Where they disagree", o.get("conflicts"), "conflicts")) if v]
    lines += ["## ⚖️ THE JUDGE'S FINAL RULING"]
    for title, items in ruling:
        lines += [f"* **{title}:**", *[f"    * {t}" for t in items]]
    dec_why = "; ".join(dec.get("why") or [])
    lines += [f"* **Final ruling:** **{dec.get('label') or 'AVOID'}**" + (f" — {h(dec_why)}" if dec_why else "")]
    proposed = str(res.get("verdict") or "—")
    if fails or proposed != str(dec.get("label") or "") or watch.get("veto") not in (None, "NONE"):
        lines += [f"* writer proposed **{proposed}**"
                  + (f"; code rejected: {h(fails[0])}" if fails else "")
                  + (f" · veto {watch.get('veto')}: {h(watch.get('veto_fact'))}" if watch.get("veto") not in (None, "NONE") else "")]
    lines += [""]
    if links:
        lines += ["## 📚 SOURCES", ""]
        for i, c in enumerate(links, 1):
            t = str(c.get("title") or _domain(c.get("url")) or c.get("url") or "").replace("[", "(").replace("]", ")")
            u = str(c.get("url") or "")
            topic = f" — {h(c.get('topic'))}".rstrip() if c.get("topic") else ""
            lines.append(f"{i}. [{h(t)}]({html.escape(u)}){topic}")
        lines.append("")
    lines += ["---", "", "## 🔒 Audit trail (how every number was checked)", "",
              f"Code checks {'passed' if not fails else 'failed'} · independent review {adversary.lower()}", "", bar, stats, f"- {earn}"]
    if any(lv.values()):
        lines += ["", "| plan field | level | price | source |", "|---|---|---|---|"]
        lines += [f"| {k.replace('_', ' ')} | {level_label(v['level'])} | {v['price']:.2f} | {v['source']} |" for k, v in lv.items() if v]
    lines += _position_md(facts)
    if res.get("traces") or res.get("withheld") or res.get("transmission_withheld"):
        lines += ["", "<details><summary>Number provenance and removed lines</summary>", ""]
        if res.get("traces"):
            lines += ["#### Where each number came from", "", "| field | number | source |", "|---|---|---|"]
            lines += [f"| {t['field']} | {t['number']} | {h(t['cite']).strip(' ()') or t['source']} |" for t in res["traces"]]
        if res.get("withheld"):
            lines += ["", "#### Lines removed (a number in them appears in no source)",
                      *[f"- {h(w)}" for w in res["withheld"]]]
        if res.get("transmission_withheld"):
            lines += ["", "#### Transmission chains dropped (context only — never affects the verdict)",
                      *[f"- {h(w)}" for w in res["transmission_withheld"]]]
        lines += ["", "</details>"]
    if fails:
        lines += ["", "### Failed checks (raw)", *[f"- {h(f)}" for f in fails]]
    return "\n".join(lines)


def _rescue_lazy_cash_skip(res: Dict[str, Any], reg: Dict[str, Dict[str, Any]], ts: Dict[str, Any],
                           facts: Dict[str, Any], e_days: Optional[int], block: int, *,
                           dw: Optional[Dict[str, Any]] = None, quant: Optional[Dict[str, Any]] = None,
                           ticker: str = "", date_str: str = "", setup_lane: Optional[str] = None,
                           kind: str = "SWING") -> None:
    """When STATE is ARMED and the LLM lazily returned CASH_SKIP with veto=NONE, restore the resting Pine/RR_FLOOR_LIMIT plan.

    Stage-4 names carry high reversal potential when market context supports a bounce (BULL_UPTREND or
    REBOUND_RECOVERY, swing_gate_open=True), so Stage-4 rescues are gated on market context rather than banned;
    in ACTIVE_WATERFALL / SECULAR_BEAR (swing_gate_open=False), deliberate Stage-4 CASH_SKIPs stand.
    Candidate plans must clear the half-move chase cut and validate_levels() so a rescue never self-rejects.
    """
    from src.logic.scenario_plans import _rr_floor

    if res.get("verdict") != "CASH_SKIP" or res.get("veto") != "NONE":
        return
    if ts.get("state") != "ARMED" or (e_days is not None and e_days <= block):
        return
    if dw is not None and _dw_stage(dw) == 4:
        spy_reg = (quant or {}).get("spy_regime") or {}
        if spy_reg.get("swing_gate_open") is False:
            return
    c_px = _f(facts.get("close")) or 0.0
    l_px = _f(facts.get("live")) or c_px
    ref_lo = min(c_px, l_px) if c_px and l_px else (c_px or l_px)
    ref_hi = max(c_px, l_px) if c_px and l_px else (c_px or l_px)
    st_rec = reg.get("ATR_FLOOR_STOP") or reg.get("PINE_STOP")
    t1_rec = reg.get("PINE_TARGET")
    rr_lim = reg.get("RR_FLOOR_LIMIT")
    rr_stp = reg.get("RR_FLOOR_STOP")
    pz_lo, pz_hi = reg.get("PINE_ZONE_LOW"), reg.get("PINE_ZONE_HIGH")
    if not (st_rec and t1_rec and ref_lo > 0 and ref_hi < t1_rec["price"]):
        return
    fl_r = _rr_floor()
    st_key = "ATR_FLOOR_STOP" if "ATR_FLOOR_STOP" in reg else "PINE_STOP"

    cand: Optional[Dict[str, Any]] = None
    if (
        pz_lo and pz_hi
        and st_rec["price"] < pz_lo["price"] <= pz_hi["price"] < ref_lo - PRICE_TOL
        and (t1_rec["price"] - pz_hi["price"]) / (pz_hi["price"] - st_rec["price"]) >= fl_r - 1e-9
        and (c_px - pz_hi["price"]) <= 0.5 * (t1_rec["price"] - pz_hi["price"]) + PRICE_TOL
    ):
        cand = dict(verdict="ARMED", entry_kind="ZONE", levels={
            "entry_low": {"level": "PINE_ZONE_LOW", **pz_lo},
            "entry_high": {"level": "PINE_ZONE_HIGH", **pz_hi},
            "stop": {"level": st_key, **st_rec},
            "target_1": {"level": "PINE_TARGET", **t1_rec},
            "target_2": None,
        })
    else:
        lim_st_key = "RR_FLOOR_STOP" if rr_stp else st_key
        lim_st_rec = rr_stp if rr_stp else st_rec
        if (
            rr_lim and lim_st_rec
            and lim_st_rec["price"] < rr_lim["price"] < ref_lo - PRICE_TOL
            and (c_px - rr_lim["price"]) <= 0.5 * (t1_rec["price"] - rr_lim["price"]) + PRICE_TOL
        ):
            cand = dict(verdict="ARMED", entry_kind="LIMIT", levels={
                "entry_low": {"level": "RR_FLOOR_LIMIT", **rr_lim},
                "entry_high": {"level": "RR_FLOOR_LIMIT", **rr_lim},
                "stop": {"level": lim_st_key, **lim_st_rec},
                "target_1": {"level": "PINE_TARGET", **t1_rec},
                "target_2": None,
            })
    if not cand:
        return
    if dw is not None:
        from src.logic.level_validation import validate_levels

        clv = cand["levels"]
        cand_plan = {
            "ticker": ticker, "date": date_str, "side": SIDE_LONG, "kind": kind,
            "setup_lane": setup_lane, "earnings_stance": res.get("stance") or "NONE",
            "source": "contract", "is_judge": True, "spot": c_px,
            "entry_type": "LIMIT",
            "entry_zone_low": clv["entry_low"]["price"],
            "entry_zone_high": clv["entry_high"]["price"],
            "breakout_level": 0.0, "breakout_stop": 0.0,
            "tactical_stop": clv["stop"]["price"],
            "target_1": clv["target_1"]["price"], "target_2": 0.0,
        }
        before = {k: cand_plan[k] for k in ("entry_zone_low", "entry_zone_high", "tactical_stop", "target_1")}
        ok, _ = validate_levels(cand_plan, dw, SIDE_LONG, ticker=ticker, date_str=date_str)
        if not ok or any(cand_plan[k] != before[k] for k in before):
            return
    clv_fin = cand["levels"]
    eh_fin, st_fin, t1_fin = clv_fin["entry_high"]["price"], clv_fin["stop"]["price"], clv_fin["target_1"]["price"]
    if eh_fin > st_fin and t1_fin > eh_fin:
        cand["rr_at_entry"] = round((t1_fin - eh_fin) / (eh_fin - st_fin), 2)
    if c_px > st_fin and t1_fin > c_px:
        cand["rr_at_market"] = round((t1_fin - c_px) / (c_px - st_fin), 2)
    if isinstance(res.get("style"), dict) and str(res["style"].get("best_fit") or "").upper() == "AVOID":
        cand["style"] = {"best_fit": "SWING",
                         "reason": "Resting pullback limit armed at R:R floor with ATR-validated stop."}
    res.update(**cand)


def _domain(url: str) -> str:
    from urllib.parse import urlparse

    try:
        return (urlparse(str(url)).netloc or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _dedupe_sources(links: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep the first source per (title-or-url, topic). Keying on domain would collapse every
    grounded citation — they all redirect through vertexaisearch.cloud.google.com."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for c in links or []:
        key = (str(c.get("title") or c.get("url") or ""), str(c.get("topic") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def _transmission_lines(res: Dict[str, Any], facts: Dict[str, Any], h: Any) -> List[str]:
    """EVENTS & TRANSMISSION: writer-authored chains plus the code-computed tape.
    Context only — the verdict, gates and adversary never see or use this section."""
    chains = res.get("transmission") or []
    tape = facts.get("market_tape") or {}
    rows = [r for r in tape.get("rows") or [] if r.get("d1") is not None]
    if not chains and not rows:
        return []
    lines = ["## 🔀 EVENTS & TRANSMISSION", "",
             "_Context only: these chains inform the read; they cannot change the verdict or the levels._", ""]
    for ch in chains:
        lines.append(f"**{h(ch['event'])}** — _{ch['status'].lower()} · {ch['channel'].lower().replace('_', ' ')}"
                     f" · {ch['direction'].lower()} · {ch['horizon'].replace('_', ' ')}_")
        for j, s in enumerate(ch.get("chain") or [], 1):
            lines.append(f"{j}. _{s['kind'].lower()}_ — {h(s['step'])}")
        lines.append(f"- **Exposure:** {h(ch['exposure'])}")
        if ch.get("confirm"):
            lines += ["", "| confirm | expected | actual (1d) |", "|---|---|---|"]
            for c in ch["confirm"]:
                act = f"{c['actual']:+.2f}%" if isinstance(c.get("actual"), (int, float)) else "—"
                lines.append(f"| {c['symbol']} | {c['move'].lower()} | {act} |")
            lines.append("")
        lines.append(f"- **Tape check:** {ch.get('tape_status', 'UNTESTED').title()}"
                     + (f" · **invalidates if:** {h(ch['invalidate'])}" if ch.get("invalidate") else ""))
        lines.append("")
    if rows:
        tape_s = " · ".join(f"{r['symbol']} {r['d1']:+.1f}%" for r in rows)
        ext = tape.get("extended")
        ext_s = (f" · {ext['symbol']} ext {ext['price']:,.2f} ({ext['pct']:+.1f}%)" if ext and ext.get("pct") is not None
                 else f" · {ext['symbol']} ext {ext['price']:,.2f}" if ext else "")
        lines.append(f"- **Market tape (1d, as of {tape.get('as_of') or 'unknown'}"
                     f"{' (partial — bar still forming)' if tape.get('partial') else ''}):** {tape_s}{ext_s}")
        lines.append("")
    return lines


def _directives(watch: Dict[str, Any], res: Dict[str, Any], facts: Dict[str, Any], lv: Dict[str, Any]) -> List[str]:
    sp = watch.get("shares_plan") or {}
    out = []
    if sp.get("recommended_shares"):
        out.append(f"* **Shares:** {sp['recommended_shares']} at the risk budget")
    menu = watch.get("options_menu") or {}
    tiers = [(t, menu.get(k)) for t, k in (("Tactical spread (30-50 DTE)", "tactical_spread"), ("LEAPS (6-12 months)", "leaps"),
                                           ("Income / CSP (20-50 DTE)", "income_or_csp"),
                                           ("Covered call (monthly income)", "covered_call"),
                                           ("Weekly covered call (5-13 DTE scalp)", "weekly_covered_call"))
             if (menu.get(k) or {}).get("structure") not in (None, "NONE")]
    out += [f"* **{t}:** {m.get('structure')} - {m.get('summary')}" for t, m in tiers]
    legs = menu.get("existing_legs") or []
    if legs:
        out.append(f"* **Your option legs (untouched):** {'; '.join(str(x) for x in legs)}")
    return ["## 🎯 FINAL ACTIONABLE DIRECTIVES", *out, ""] if out else []


def _facts(dw: Dict[str, Any], forming: bool, atr: Optional[float], state_label: str,
           earnings_days: Optional[int], earnings_date: Optional[str], position: str) -> Dict[str, Any]:
    return {"bar_date": dw.get("bar_date") or dw.get("time"), "forming": forming, "close": dw.get("close") or dw.get("Close"),
            "atr": atr, "em_pct": _f(dw.get("Exp Move Pct 21b")) or 0.0, "iv_rank": dw.get("tastytrade_iv_rank"), "hv_rank": dw.get("Energy IV Rank Pct"),
            "ext_z": dw.get("Ext Z Self Relative"), "action": dw.get("Action Long Code"), "rvol": dw.get("RVOL Vs Avg"),
            "state_label": state_label, "earnings_days": earnings_days, "earnings_date": earnings_date,
            "position": position if _has_position(position) else ""}


def strip_contract_wrap(text: str) -> str:
    s = (text or "").split("\n\n---\n\n> **", 1)[0]
    s = re.sub(r"(?m)^> \*\*⚖️ BINDING CONTRACT RULING:[^\n]*\n+", "", s)
    s = re.sub(r"\n?\n?\*\*⚠️ Post-hoc audit\*\*[^\n]*(?:\n> - [^\n]*)+", "\n\n", s)
    return re.sub(r"(\$\d[\d,]*(?:\.\d+)?) ⚠️", r"\1", s).strip()


def _parse_chain_quotes(chains: List[Tuple[str, str]]) -> Tuple[set, Dict[Tuple[str, float, str], Dict[str, float]]]:
    """Extract (fetched_expiries, {(expiry, strike, 'C'|'P'): {'bid','ask','mid','delta','dte'}}) from cached option chain JSONs."""
    expiries: set = set()
    quotes: Dict[Tuple[str, float, str], Dict[str, float]] = {}
    for fname, raw in chains or []:
        txt = str(raw or "")
        try:
            parsed = json.loads(txt)
            if isinstance(parsed, dict) and "data" in parsed:
                txt = str(parsed["data"] or "")
        except Exception:
            pass
        fn_up = str(fname or "").upper()
        single_right = "P" if "_PUT_" in fn_up else ("C" if "_CALL_" in fn_up else None)
        for ln in txt.splitlines():
            if not ln.strip().startswith("|"):
                continue
            cols = [c.strip() for c in ln.strip().strip("|").split("|")]
            if len(cols) < 6 or not _DATE.fullmatch(cols[0]):
                continue
            exp = cols[0]
            try:
                dte = float(cols[1])
                strike = round(float(cols[2]), 2)
            except ValueError:
                continue
            expiries.add(exp)

            def _ba(cell: str) -> Tuple[Optional[float], Optional[float]]:
                if "/" not in cell:
                    return None, None
                p0, p1 = cell.split("/", 1)
                return _fnum(p0), _fnum(p1)

            if len(cols) >= 9 and "/" in cols[6]:
                cb, ca = _ba(cols[3])
                cm, cd = _fnum(cols[4]), _fnum(cols[5])
                pb, pa = _ba(cols[6])
                pm, pd = _fnum(cols[7]), _fnum(cols[8])
                if cm is not None:
                    quotes[(exp, strike, "C")] = {"bid": cb or 0.0, "ask": ca or 0.0, "mid": cm, "delta": cd or 0.0, "dte": dte}
                if pm is not None:
                    quotes[(exp, strike, "P")] = {"bid": pb or 0.0, "ask": pa or 0.0, "mid": pm, "delta": pd or 0.0, "dte": dte}
            else:
                b, a = _ba(cols[3])
                m_val, d_val = _fnum(cols[4]), _fnum(cols[5])
                if m_val is not None:
                    r_key = single_right or ("P" if (d_val is not None and d_val < 0) else "C")
                    quotes[(exp, strike, r_key)] = {"bid": b or 0.0, "ask": a or 0.0, "mid": m_val, "delta": d_val or 0.0, "dte": dte}
    return expiries, quotes


def audit_independent_narrative(
    clean_md: str,
    *,
    date_str: str,
    dw: Dict[str, Any],
    chains: Optional[List[Tuple[str, str]]] = None,
) -> List[str]:
    """Deterministic, non-destructive post-hoc audit on Model B output (vol regime, structured watch_levels, LEAPS DTE, chain quotes)."""
    findings: List[str] = []
    if not clean_md:
        return findings
    tt_reg = str(dw.get("tastytrade_volatility_regime") or "")
    tt_iv = _fnum(dw.get("tastytrade_iv_30d"))
    if "CHEAP_VOLATILITY" in clean_md and tt_reg and not tt_reg.upper().startswith("CHEAP"):
        findings.append(
            f"Volatility regime contradiction: narrative cites CHEAP_VOLATILITY, whereas broker Tastytrade IV30 is "
            f"{f'{tt_iv:.1f}% ' if tt_iv else ''}({tt_reg})."
        )

    m_wl = re.search(r"```(?:json)?(?::watch_levels|\s+watch_levels)\s*(\{[\s\S]*?\})\s*```", clean_md)
    if not m_wl:
        return findings
    try:
        wl = json.loads(m_wl.group(1))
    except Exception:
        findings.append("Embedded json:watch_levels block is not valid JSON.")
        return findings
    if not isinstance(wl, dict):
        return findings

    from src.logic.anti_hallucination import verify_geometry
    from src.logic.strike_validator import validate_strike_geometry

    spot = _fnum(dw.get("close") or dw.get("Close") or dw.get("spot_price")) or 0.0
    em_pct = _fnum(dw.get("Exp Move Pct 21b"))
    try:
        ref_date = date.fromisoformat(str(date_str)[:10])
    except ValueError:
        ref_date = None

    sp = wl.get("shares_plan") if isinstance(wl.get("shares_plan"), dict) else {}
    if sp:
        side_s = str(sp.get("side") or wl.get("side") or "LONG").upper()
        el, eh = _fnum(sp.get("entry_zone_low")) or 0.0, _fnum(sp.get("entry_zone_high")) or 0.0
        st, t1, t2 = _fnum(sp.get("tactical_stop")) or 0.0, _fnum(sp.get("target_1")) or 0.0, _fnum(sp.get("target_2")) or 0.0
        brk = _fnum(sp.get("breakout_level")) or 0.0
        etype = str(sp.get("entry_type") or "LIMIT").upper()
        if el > 0 or eh > 0 or st > 0:
            ok_g, g_reasons = verify_geometry(side_s, el or eh, eh or el, st, t1, t2, brk, etype)
            if not ok_g:
                findings.extend(f"shares_plan geometry: {r}" for r in g_reasons)

    # Prose R:R claims vs the report's own structured shares_plan geometry
    el0, eh0 = _fnum(sp.get("entry_zone_low")), _fnum(sp.get("entry_zone_high"))
    st0, t1_0, t2_0 = _fnum(sp.get("tactical_stop")), _fnum(sp.get("target_1")), _fnum(sp.get("target_2"))
    brk0 = _fnum(sp.get("breakout_level"))
    rr_bench = []
    if st0 and t1_0:
        side0 = str(sp.get("side") or wl.get("side") or "LONG").upper()
        bst0 = _fnum(sp.get("breakout_stop")) or st0
        for lbl, entry, stp in (("zone mid", (el0 + eh0) / 2 if el0 and eh0 else el0 or eh0, st0),
                                ("breakout", brk0, bst0), ("at market", spot or None, st0)):
            if entry and entry > 0 and stp:
                for tgt in (t1_0, t2_0):
                    if not tgt:
                        continue
                    if side0 == "SHORT" and entry > stp and tgt < entry:
                        rr_bench.append((lbl, (entry - tgt) / (stp - entry)))
                    elif side0 != "SHORT" and entry > stp and tgt > entry:
                        rr_bench.append((lbl, (tgt - entry) / (entry - stp)))
    if rr_bench:
        vals = [v for _, v in rr_bench if v]
        _rr_claim = re.compile(r"r\s*:?\s*r\D{0,25}?(\d+\.\d+)\s*:\s*1", re.I)
        for mm in _rr_claim.finditer(clean_md):
            ln_start = clean_md.rfind("\n", 0, mm.start())
            ln_end = clean_md.find("\n", mm.end())
            line = clean_md[ln_start:ln_end if ln_end > 0 else len(clean_md)]
            if re.search(r"spread|debit|credit|width|max profit|options", line, re.I):
                continue
            claimed = float(mm.group(1))
            if vals and min(abs(claimed - v) for v in vals) > max(0.35, 0.3 * claimed):
                btxt = " / ".join(f"{l} {v:.2f}:1" for l, v in dict.fromkeys((l, round(v, 2)) for l, v in rr_bench if v) if False) or " / ".join(sorted({f"{l} {v:.2f}:1" for l, v in rr_bench if v}))
                findings.append(
                    f"prose R:R claim {claimed:.2f}:1 matches no shares_plan benchmark ({btxt}) — recompute or cite the spread R:R explicitly."
                )
                break  # one representative finding is enough

    expiries, quotes = _parse_chain_quotes(chains or [])
    tiers: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(wl.get("options_plan"), dict) and wl["options_plan"].get("structure"):
        tiers.append(("options_plan", wl["options_plan"]))
    om = wl.get("options_menu") if isinstance(wl.get("options_menu"), dict) else {}
    for tk_name in ("tactical_spread", "leaps", "income_or_csp", "covered_call", "weekly_covered_call"):
        if isinstance(om.get(tk_name), dict) and om[tk_name].get("structure"):
            tiers.append((f"options_menu.{tk_name}", om[tk_name]))

    seen_sigs: set = set()
    for label, tier in tiers:
        struct = str(tier.get("structure") or "").upper().strip()
        if not struct or struct == "NONE":
            continue
        exp = str(tier.get("expiration") or "").strip()[:10]
        if exp.lower() in ("0", "0.0", "1970-01-01", "none", "null", "n/a"):
            exp = ""
        _ls_raw, _ss_raw = _fnum(tier.get("long_strike")), _fnum(tier.get("short_strike"))
        ls = _ls_raw if (_ls_raw is not None and _ls_raw > 0) else None
        ss = _ss_raw if (_ss_raw is not None and _ss_raw > 0) else None
        deb = _fnum(tier.get("target_debit"))
        cred = _fnum(tier.get("target_credit"))
        summary_txt = str(tier.get("summary") or "")
        is_deferred = bool(
            (not deb or deb <= 0)
            and (not cred or cred <= 0)
            and re.search(r"\b(deferred|skip|wait|not actionable)\b", summary_txt, re.I)
        )
        sig = (struct, exp, ls, ss, deb or 0.0, cred or 0.0, label.endswith("leaps"))
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        is_leaps = label.endswith("leaps") or "LEAP" in struct or "LEAP" in summary_txt.upper()
        if struct in ("CASH_SECURED_PUT", "CSP", "LONG_CALL", "LONG_PUT", "COVERED_CALL") and ls is not None and ss is not None:
            findings.append(
                f"{label}: single-leg structure {struct} carries two strikes (long ${ls:g}, short ${ss:g}) — mislabelled two-leg vertical spread."
            )
        if exp and ref_date and not is_deferred:
            try:
                dte_cal = (date.fromisoformat(exp) - ref_date).days
                if is_leaps and dte_cal < 180:
                    findings.append(f"{label}: labeled LEAPS but expiration {exp} is {dte_cal} calendar days (< 180 DTE minimum).")
            except ValueError:
                findings.append(f"{label}: invalid expiration date {exp!r}.")

        mp_t, ml_t = _fnum(tier.get("max_profit")), _fnum(tier.get("max_loss"))
        if ls is not None and ss is not None and mp_t and ml_t:
            width_ps = abs(ls - ss)
            tot = (mp_t + abs(ml_t)) / 100.0 if (mp_t + abs(ml_t)) > width_ps * 5 else (mp_t + abs(ml_t))
            if abs(tot - width_ps) > max(0.50, width_ps * 0.10):
                findings.append(
                    f"{label}: spread arithmetic inconsistent — max_loss ${abs(ml_t):g} + max_profit ${mp_t:g} = "
                    f"${mp_t + abs(ml_t):g} does not reconcile with width ${width_ps:g} x 100 = ${width_ps * 100:g}."
                )

        if spot > 0 and em_pct and em_pct > 0 and (ls is not None or ss is not None):
            ok_s, s_defects = validate_strike_geometry(
                struct, spot, em_pct, long_strike=ls, short_strike=ss,
                max_profit=_fnum(tier.get("max_profit")), max_loss=_fnum(tier.get("max_loss")),
            )
            if not ok_s:
                findings.extend(f"{label}: {d}" for d in s_defects)

        if expiries and exp and _DATE.fullmatch(exp) and not is_deferred:
            if exp not in expiries:
                findings.append(
                    f"{label} ({struct} {exp}): expiration {exp} was not present in any fetched option chain "
                    f"({', '.join(sorted(expiries))}) — strikes/quotes may mix expirations or be unverified."
                )
            elif not any(m in struct for m in ("CONDOR", "STRANGLE", "STRADDLE", "COLLAR", "JADE", "BUTTERFLY")):
                right = "P" if "PUT" in struct or "CSP" in struct else "C"
                ql = quotes.get((exp, round(ls, 2), right)) if ls is not None else None
                qs = quotes.get((exp, round(ss, 2), right)) if ss is not None else None
                if ls is not None and ql is None:
                    findings.append(f"{label}: long strike ${ls:g}{right} not found in fetched {exp} chain.")
                if ss is not None and qs is None:
                    findings.append(f"{label}: short strike ${ss:g}{right} not found in fetched {exp} chain.")
                if ql and qs and deb and deb > 0:
                    mid_net = round(ql["mid"] - qs["mid"], 2)
                    nat_net = round(ql["ask"] - qs["bid"], 2) if ql["ask"] > 0 else mid_net
                    bid_net = round(ql["bid"] - qs["bid"], 2)
                    lo_ok, hi_ok = min(mid_net, nat_net) - 0.35, max(mid_net, nat_net) + 0.35
                    if not (lo_ok <= deb <= hi_ok):
                        bid_note = " (matches bid-minus-bid — long leg priced at bid instead of ask/mid)" if abs(deb - bid_net) <= 0.30 else ""
                        findings.append(
                            f"{label}: claimed debit ${deb:.2f} is outside executable range [mid ${mid_net:.2f}, natural ask-bid ${nat_net:.2f}]{bid_note}."
                        )
                elif ql and qs and cred and cred > 0:
                    mid_cr = round(qs["mid"] - ql["mid"], 2)
                    nat_cr = round(qs["bid"] - ql["ask"], 2) if ql["ask"] > 0 else mid_cr
                    ask_cr = round(qs["ask"] - ql["ask"], 2)
                    lo_cr, hi_cr = min(mid_cr, nat_cr) - 0.35, max(mid_cr, nat_cr) + 0.35
                    if not (lo_cr <= cred <= hi_cr):
                        ask_note = " (matches ask-minus-ask — short leg priced at ask instead of bid/mid)" if abs(cred - ask_cr) <= 0.30 else ""
                        findings.append(
                            f"{label}: claimed credit ${cred:.2f} is outside executable range [natural bid-ask ${nat_cr:.2f}, mid ${mid_cr:.2f}]{ask_note}."
                        )
    return findings


def compose_narrative_md(base: str, title: str, report: str, allowed: List[float], *,
                         dec_label: str, verdict: str, side: Optional[str], fails: List[str],
                         audit_warnings: Optional[List[str]] = None) -> str:
    clean = strip_contract_wrap(base)
    marked, n = annotate(clean, allowed)
    side_lbl = f"{str(side).upper()} side" if side else "NO PLAN"
    ruling = (f"> **⚖️ BINDING CONTRACT RULING: {dec_label or 'AVOID'} ({verdict or 'CASH_SKIP'} · {side_lbl})**"
              + (f" — {fails[0]}" if fails else "")
              + f". *Pre-arbitration {title} follows; where it disagrees with the code-verified contract below, the contract governs.*")
    audit_sec = ""
    if audit_warnings:
        audit_sec = "\n\n**⚠️ Post-hoc audit** (deterministic check of this narrative — the prose above is NOT corrected; the contract below governs):\n" + "\n".join(f"> - {w}" for w in audit_warnings)
    if marked.startswith("#"):
        h1, _, rest = marked.partition("\n")
        top_md = f"{h1}\n\n{ruling}{audit_sec}\n\n{rest.lstrip()}" if rest.strip() else f"{h1}\n\n{ruling}"
    else:
        top_md = f"{ruling}{audit_sec}\n\n{marked}"
    cut = report.find("## 🔒 RESEARCH CONTRACT")
    contract = report[cut:] if cut >= 0 else report
    banner = (f"> **{title} (LLM narrative).** Code-verified decision and levels follow. "
              f"{n} dollar figure(s) in this text match no source, data column or level and are marked ⚠️; "
              f"where the narrative disagrees with the verified levels, the levels govern.")
    return f"{top_md.rstrip()}\n\n---\n\n{banner}\n\n{contract}\n"


def _write(paths: List[Path], text: str) -> None:
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def live_last(sources: List[Tuple[str, str]]) -> Optional[float]:
    for title, body in sources:
        m = re.search(r"Last:\s*\$?([\d.,]+)", str(body or "")) if "quote" in title.lower() else None
        if m:
            return _f(m.group(1).replace(",", ""))
    return None


def load_bars(csv_path: Optional[Path], n: int = 300) -> List[Dict[str, Any]]:
    import csv

    if not csv_path or not Path(csv_path).exists():
        return []
    with open(csv_path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))[-n:]


CONTEXT_LEVELS = ("AVWAP_SUPPORT", "AVWAP_RESISTANCE", "VP_POC", "VP_VAL", "VP_VAH",
                  "DARVAS_BOX_TOP", "MA20", "MA50", "MA200", "EMA21")


def build_report_obj(ticker: str, date_str: str, side: Optional[str], watch: Dict[str, Any],
                     res: Dict[str, Any], fails: List[str], adversary: str, facts: Dict[str, Any],
                     obj: Optional[Dict[str, Any]], quant: Optional[Dict[str, Any]],
                     source_links: Optional[List[Dict[str, Any]]],
                     reg: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """One structured object feeding both the markdown render and the UI Decision tab.
    Code-computed fields carry kind="computed"; writer text is HTML-escaped."""
    o = obj or {}
    q = quant or {}
    esc = lambda t: html.escape(str(t or ""), quote=False)
    lv = res.get("levels") or {}
    xe_res = res.get("ex_earnings") or {}
    dec = decision_label(watch, res, facts)
    qb = q.get("horizon_base") or {}
    live = _f(facts.get("live"))
    stop = (lv.get("stop") or {}).get("price")
    t1 = (lv.get("target_1") or {}).get("price")
    hz = res.get("horizons") or {}
    plan_names = {v.get("level") for v in lv.values() if isinstance(v, dict)}
    ctx_lv = {k: {"name": k, "label": level_label(k), "price": v["price"], "source": v.get("source"),
                  "kind": "computed"}
              for k, v in (reg or {}).items()
              if isinstance(v, dict) and isinstance(v.get("price"), (int, float))
              and (k in CONTEXT_LEVELS or k.startswith("KEY_SUPPORT_") or k.startswith("KEY_RESISTANCE_"))
              and k not in plan_names}
    return {
        "ticker": ticker, "date": date_str, "side": side, "engine": "contract", "kind": "computed",
        "decision": {"code": dec["code"], "label": dec["label"], "why": [esc(w) for w in dec.get("why") or []]},
        "style": res.get("style") or {},
        "verdict": watch.get("verdict") or res.get("verdict"), "judge_verdict": res.get("verdict"),
        "level_gate_rejected": bool(watch.get("level_gate_rejected")),
        "horizon_1m_conflict": bool(watch.get("horizon_1m_conflict")),
        "veto": res.get("veto"), "veto_fact": esc(o.get("veto_fact")),
        "as_of": {"close": _f(facts.get("close")), "close_date": facts.get("bar_date"),
                  "bar_forming": bool(facts.get("forming")), "live": live,
                  "generated_at": datetime.now().isoformat(timespec="seconds")},
        "levels": {k: {"name": v["level"], "price": v["price"], "source": v["source"], "kind": "computed"}
                   for k, v in lv.items() if v},
        "context_levels": ctx_lv,
        "plan": watch.get("shares_plan") or {},
        "options_menu": watch.get("options_menu") or {},
        "thesis": [esc(t) for t in o.get("thesis") or []],
        "why_now": esc(o.get("why_now")), "edge": esc(o.get("edge")),
        "scenarios_bbb": [{"kind": "scenario",
                           **{kk: s.get(kk) for kk in ("case", "level", "price", "by", "pct_from_ref", "odds")},
                           "drivers": [esc(t) for t in s.get("drivers") or []],
                           "assumptions": [esc(t) for t in s.get("assumptions") or []]}
                          for s in res.get("scenarios_bbb") or []],
        "scenarios": res.get("scenarios") or [],
        "horizons": {k: {**(hz.get(k) or {"stance": "NOT_ASSESSED"}),
                         "why": esc((hz.get(k) or {}).get("why")),
                         "base": ({**qb[str(HORIZON_BARS[k])], "kind": "base_rate"}
                                  if k in HORIZON_BARS and isinstance(qb.get(str(HORIZON_BARS[k])), dict)
                                  and qb[str(HORIZON_BARS[k])].get("p50") is not None else None)}
                     for k in HORIZON_KEYS},
        "catalysts": [{"date": c.get("date"), "event": esc(c.get("event")),
                       "if_good": esc(c.get("if_good")), "if_bad": esc(c.get("if_bad"))}
                      for c in res.get("catalysts") or []],
        "fundamentals": [esc(t) for t in _as_list(o.get("fundamentals"))],
        "technicals": [esc(t) for t in _as_list(o.get("technicals"))],
        "market_context": [esc(t) for t in _as_list(o.get("market_context"))],
        "news": [esc(t) for t in _as_list(o.get("news_synthesis"))],
        "risks": [esc(t) for t in _as_list(o.get("risks"))],
        "case_against": [esc(t) for t in _as_list(o.get("case_against"))],
        "wrong_if": esc(o.get("wrong_if")), "vs_alternatives": esc(o.get("vs_alternatives")),
        "concurrence": [esc(t) for t in _as_list(o.get("concurrence"))],
        "conflicts": [esc(t) for t in _as_list(o.get("conflicts"))],
        "earnings": {"date": facts.get("earnings_date"), "days": facts.get("earnings_days"),
                     "stance": res.get("stance"), "rationale": esc(o.get("earnings_rationale")),
                     "median_move": q.get("earnings_move_median")},
        "ex_earnings": ({"verdict": xe_res.get("verdict"), "read": esc(xe_res.get("read")),
                         "levels": {k: {"name": v["level"], "price": v["price"], "source": v["source"], "kind": "computed"}
                                    for k, v in (xe_res.get("levels") or {}).items() if v},
                         "rr_at_entry": xe_res.get("rr_at_entry")}
                        if xe_res else None),
        "ex_earnings_unavailable": (esc(res.get("ex_earnings_unavailable")) if not xe_res and res.get("ex_earnings_unavailable") else None),
        "transmission": [{"event": esc(ch.get("event")), "status": ch.get("status"),
                          "channel": ch.get("channel"), "direction": ch.get("direction"),
                          "horizon": ch.get("horizon"), "exposure": esc(ch.get("exposure")),
                          "invalidate": esc(ch.get("invalidate")), "tape_status": ch.get("tape_status"),
                          "chain": [{"step": esc(s.get("step")), "kind": s.get("kind")}
                                    for s in ch.get("chain") or []],
                          "confirm": [{"symbol": c.get("symbol"), "move": c.get("move"),
                                       "actual": c.get("actual")} for c in ch.get("confirm") or []]}
                         for ch in res.get("transmission") or []],
        "market_tape": facts.get("market_tape") or {},
        "quant": q, "quant_kind": "computed",
        "rr": {"at_entry": res.get("rr_at_entry"), "at_market": res.get("rr_at_market"), "at_live": _rr(t1, live, stop, side=side)},
        "position": (facts.get("position_obj") if isinstance(facts.get("position_obj"), dict)
                     and facts["position_obj"].get("has_position") else None),
        "dual_lens": watch.get("dual_lens"),
        "sources": [{"n": i, "title": esc(c.get("title") or _domain(c.get("url")) or c.get("url")),
                     "url": html.escape(str(c.get("url") or ""), quote=True), "topic": esc(c.get("topic"))}
                    for i, c in enumerate(_dedupe_sources([c for c in source_links or []
                                          if str(c.get("url") or "").lower().startswith(("https://", "http://"))]), 1)],
        "audit": {"checks_passed": not fails, "fails": [esc(f) for f in fails], "adversary": adversary,
                  "adversary_reason": esc(watch.get("adversary_reason") or ""),
                  "adversary_revised": bool(watch.get("adversary_revised")),
                  "adversary_first_fail": esc(watch.get("adversary_first_fail") or ""),
                  "withheld": [esc(w) for w in (res.get("withheld") or [])],
                  "transmission_withheld": [esc(w) for w in (res.get("transmission_withheld") or [])],
                  "unverified_fields": res.get("unverified_fields") or [],
                  "traces": res.get("traces") or []},
    }


def run_contract(ticker: str, date_str: str, dw: Dict[str, Any], *, reports_dir: Path, **kw: Any) -> Dict[str, Any]:
    """Fail closed on any crash too: the published report never falls back to an LLM-authored document."""
    try:
        return _run_contract(ticker, date_str, dw, reports_dir=reports_dir, **kw)
    except Exception as e:
        logger.exception(f"[{ticker}] research contract crashed")
        from src.logic.order_ticket import void_ticket
        from src.logic.scenario_plans import cancel_unfilled

        safe = ticker.replace(":", "_")
        for fn in (lambda: cancel_unfilled(ticker, date_str), lambda: void_ticket(ticker, date_str, "research contract crashed")):
            try:
                fn()
            except Exception:
                logger.exception(f"[{ticker}] fail-closed cleanup step failed")
        _write([reports_dir / f"{safe}_arbitration.md", reports_dir / f"{safe}_summary.md"],
               f"# {ticker} | RESEARCH CONTRACT ({date_str}) · FAIL (document closed)\n\n"
               f"> **Verdict**: **CASH_SKIP**\n\n- contract crashed: {type(e).__name__}: {e}\n")
        return {"ticker": ticker, "date": date_str, "verdict": "CASH_SKIP", "contract_failures": [f"crash: {e}"]}


def _embedded_model_verdict(md_txt: Optional[str]) -> str:
    if not md_txt:
        return ""
    blocks = re.findall(r"```json:watch_levels\s*(\{.*?\})\s*```", str(md_txt), re.S)
    for raw in reversed(blocks):
        try:
            return str((json.loads(raw) or {}).get("verdict") or "").upper().strip()
        except Exception:
            continue
    return ""


def _run_contract(ticker: str, date_str: str, dw: Dict[str, Any], *, side: Optional[str], setup_lane: Optional[str],
                  kind: str, captured_at: datetime, inputs_md: str, sources: List[Tuple[str, str]], position_block: str,
                  tdir: Path, raw_dir: Path, reports_dir: Path, csv_path: Optional[Path] = None,
                  lane_prior_win: Optional[float] = None, lane_prior_ev: Optional[float] = None,
                  report_a: str = "", report_b: str = "", debate_md: str = "",
                  source_links: Optional[List[Dict[str, Any]]] = None,
                  market_tape: Optional[Dict[str, Any]] = None,
                  position: Optional[Dict[str, Any]] = None,
                  tier: str = "FULL",
                  precomputed_quant: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Write the document for one side, assert it, adjudicate PASS/FAIL, persist. Returns watch_data."""
    from src import config
    from src.logic.deep_research.arbitration import _record_research_completed
    from src.logic.order_ticket import EARNINGS_BLOCK_DAYS, void_ticket
    from src.logic.pine_levels import closed_bar_pine_dw, pine_long_plan, pine_short_plan
    from src.logic.scenario_plans import _rr_floor, cancel_unfilled
    from src.logic.trade_state import trade_state
    from src.tracking.suggestions_ledger import append_suggestion, log_rejected_plan

    safe = ticker.replace(":", "_")
    today = date.fromisoformat(date_str[:10])
    bars = load_bars(csv_path)
    atr = _f(dw.get("RSI2 ATR14")) or _f(dw.get("atr14")) or atr_from_bars(bars)
    em_pct = _f(dw.get("Exp Move Pct 21b")) or 0.0
    forming = bar_is_forming(dw.get("bar_date") or dw.get("time"), captured_at)
    try:
        from src.logic.level_validation import earnings_days_for

        e_days = earnings_days_for(ticker, date_str, dw)
    except Exception:
        e_days = None
    try:
        from src.clients.earnings_client import resolve_next_earnings_date

        e_date = str(resolve_next_earnings_date(ticker)[0] or "") or None
    except Exception:
        e_date = None
    from src.logic.level_validation import earnings_reported_on

    reported = earnings_reported_on(dw, date_str) if e_days in (0, None) and (e_date or date_str)[:10] == date_str[:10] else None
    if not reported and e_days is not None and e_days <= 10:
        recent = [str(ev["date"])[:10] for ev in dw.get("_earnings_reaction_events") or []
                  if isinstance(ev, dict) and ev.get("eps_reported") is not None
                  and 0 <= (today - date.fromisoformat(str(ev["date"])[:10])).days <= 7]
        reported = recent[-1] if recent else None
    if reported:
        e_days, e_date = None, None
    from src.logic.actionable_gate import gate_inputs_from_datawindow, is_actionable

    gate_in = gate_inputs_from_datawindow(dw)
    short_doc = str(side or SIDE_LONG).upper() == SIDE_SHORT
    pine_dw, levels_bar_date = closed_bar_pine_dw(dw, bars, forming)
    live_px = live_last(sources)
    pine = pine_short_plan(pine_dw) if short_doc else pine_long_plan(pine_dw)
    _ts_px = (live_px or _f(dw.get("close") or dw.get("Close")) or pine["close"]) if (forming and pine) else (pine["close"] if pine else 0.0)
    ts = ({"state": "NO_TRADE", "label": "NO TRADE · short levels only",
           "detail": "short side is gated on its own geometry and R:R, not the long trade_state"}
          if short_doc else
          trade_state(_ts_px, pine["zone_low"], pine["zone_high"], pine["stop"], pine["target"], atr,
                      fade=gate_in.get("fade_long")) if pine
          else {"state": "NO_TRADE", "label": "NO TRADE · no plan", "detail": ""})
    from src.logic.pine_levels import rsi2_order_live

    rsi2_ready = setup_lane == "RSI2" and rsi2_order_live(dw)
    manage = str(kind or "").upper() == "MANAGE"
    has_entry_plan = bool(pine) or bool(rsi2_ready)
    block = RSI2_HOLD_DAYS if rsi2_ready else EARNINGS_BLOCK_DAYS
    reg = registry(dw, atr, bars, forming=forming)
    try:
        from src.logic.deep_research import quant_facts as _quant_facts

        quant = precomputed_quant or _quant_facts.build_quant_facts(
            ticker, dw, bars, raw_dir=raw_dir, reg=reg, atr=atr, date_str=date_str
        )
        quant_text = _quant_facts.format_quant_facts(quant)
    except Exception as e:
        logger.warning(f"[{ticker}] quant facts skipped: {e}")
        quant, quant_text = {}, ""
    facts = _facts(dw, forming, atr, " — ".join(x for x in (ts.get("label"), ts.get("detail")) if x),
                   e_days, e_date, position_block)
    facts["earnings_reported"] = reported
    facts["live"] = live_px
    facts["quant"] = quant
    facts["fade"] = gate_in.get("fade_long")
    facts["source_links"] = source_links or []
    facts["market_tape"] = market_tape or {}
    facts["position_obj"] = position if isinstance(position, dict) and position.get("has_position") else None
    dw_dump = "\n".join(f"{k}: {v}" for k, v in dw.items()
                         if not str(k).startswith("_") and v not in (None, "") and len(str(v)) < 400)
    _pm_block = ""
    try:
        from src.logic.postmortem import recent_card_block as _rcb

        _pm_block = _rcb(ticker, today=today)
    except Exception as _e_pm:
        logger.debug(f"[{ticker}] recent post-mortem block skipped: {_e_pm}")
    _cal_block = ""
    try:
        from src.tracking import calibration_feedback as _cal

        _cal_block = _cal.build_calibration_section(
            dw, setup_lane=setup_lane,
            spy_phase=str(((quant or {}).get("spy_regime") or {}).get("phase") or ""),
            stage=_dw_stage(dw),
        )
    except Exception as _e_cal:
        logger.debug(f"[{ticker}] empirical calibration block skipped: {_e_cal}")
    sections = [("Code facts and level ladder", code_facts(dw, reg, atr, forming, e_date, e_days, ts, bars, setup_lane=setup_lane)),
                ("Data Window export (every field)", dw_dump),
                *(([("Quant facts (code)", quant_text)] if quant_text else [])),
                *(([("Recent post-mortem (measured)", _pm_block)] if _pm_block else [])),
                *(([("Empirical calibration & self-audit (code)", _cal_block)] if _cal_block else [])),
                *[(t, b) for t, b in sources if str(b or "").strip()]]
    def _fmt_sources_md() -> str:
        return "\n\n".join(f"[S{i}] {t}\n{b.strip()}" for i, (t, b) in enumerate(sections))

    sources_md = _fmt_sources_md()
    eff_setup_lane = ("SHADOW_SHORT" if (short_doc and str(setup_lane or "").upper() not in ("SHADOW_SHORT", "STAGE4_BEAR_PUT")) else setup_lane)
    watch: Dict[str, Any] = {"ticker": ticker, "date": date_str, "side": side, "engine": "contract",
                             "spot_price": _f(facts.get("close")),
                             "setup_lane": eff_setup_lane, "kind": kind, "bar_forming": forming,
                             "levels_bar_date": levels_bar_date, "atr14": atr,
                             "next_earnings_date": e_date, "lane_prior_win": lane_prior_win, "lane_prior_ev": lane_prior_ev}
    obj, res, fails, adversary = None, {"levels": {}}, [], "NOT_RUN"
    if side is None:
        fails = ["no document: code pre-filter found no long plan (Pine stop < close < target fails, no RSI2 order)"]
    else:
        from src.logic.deep_research.transmission_rules import rules_prompt_block

        sys_p = (WRITER_SYS.format(ticker=ticker, side=side, floor=_rr_floor(), block=block, stance_days=STANCE_WINDOW_DAYS)
                 + rules_prompt_block())
        pos = facts.get("position_obj") or {}
        legs = "; ".join(f"{_f(o.get('quantity')):+g} {str(o.get('symbol') or '').strip()}"
                         for o in pos.get("options") or [] if _f(o.get("quantity")))
        pos_line = (f"POSITION HELD: {_f(pos.get('quantity')) or 0:g} {pos.get('side', 'LONG')} @ ${(_f(pos.get('average_price')) or 0):,.2f} basis"
                    + (f"; option legs: {legs}" if legs else "")
                    + "\n") if pos.get("has_position") else ""
        if manage:
            _spy_reg_m = ((quant or {}).get("spy_regime") or {})
            _rs21_m = _f(((quant or {}).get("rs_vs_spy") or {}).get("21") or ((quant or {}).get("rs_vs_spy") or {}).get(21))
            _wf_note = (
                f"MARKET REGIME MANAGE NOTE: SPY swing gate is CLOSED ({_spy_reg_m.get('phase')}) and this holding "
                f"lags SPY over 21d ({_rs21_m:+.1f}pp); prefer TRIM or EXIT unless structural support clearly holds.\n"
                if (_spy_reg_m.get("swing_gate_open") is False and _rs21_m is not None and _rs21_m <= -5.0) else ""
            )
            verdict_rule = (
                (f"ALLOWED VERDICTS FOR THIS HELD POSITION (MANAGE MODE): HOLD, TRIM, or EXIT (with entry.kind NONE to manage held shares) "
                 f"— OR output ENTER/ARMED ONLY if the standalone entry zone clears R:R >= {_rr_floor():g} against the valid stop "
                 f"(WATCH and CASH_SKIP are FORBIDDEN in MANAGE mode; if standalone R:R is below {_rr_floor():g}, output HOLD with entry.kind NONE).\n")
                if has_entry_plan else
                "ALLOWED VERDICTS FOR THIS HELD POSITION (MANAGE MODE): HOLD, TRIM, or EXIT ONLY "
                "(entry.kind must be NONE; WATCH, ARMED, ENTER, and CASH_SKIP are FORBIDDEN).\n"
            ) + _wf_note
        elif side == SIDE_LONG and ts["state"] != "ACTIONABLE" and not rsi2_ready:
            _c_now = _f(facts.get("close")) or 0.0
            _t1_now = _f((reg.get("PINE_TARGET") or {}).get("price")) or 0.0
            _best_e = _f((reg.get("PINE_ZONE_HIGH") or {}).get("price")) or _f((reg.get("RR_FLOOR_LIMIT") or {}).get("price")) or 0.0
            _st_now = _f((reg.get("ATR_FLOOR_STOP") or reg.get("PINE_STOP") or {}).get("price")) or 0.0
            if _best_e and _st_now and _t1_now and (_t1_now - _best_e) / max(_best_e - _st_now, 1e-6) < _rr_floor() - 1e-9:
                _best_e = _f((reg.get("RR_FLOOR_LIMIT") or {}).get("price")) or _best_e
            _exhausted_half = bool(_c_now > 0 and _best_e > 0 and _t1_now > _best_e and (_c_now - _best_e) > 0.5 * (_t1_now - _best_e))
            verdict_rule = (
                "ALLOWED VERDICTS FOR THIS STATE: ARMED or WATCH (ENTER is FORBIDDEN while Pine state is ARMED; "
                "CASH_SKIP is ONLY allowed if veto is HARD_FUNDAMENTAL or EVENT_RISK — otherwise arm the resting limit!).\n"
                if (ts["state"] == "ARMED" and not _exhausted_half) else
                f"ALLOWED VERDICTS FOR THIS STATE: ARMED, WATCH, or CASH_SKIP (ENTER is FORBIDDEN while Pine state is {ts['state']}).\n"
            )
        else:
            verdict_rule = ""
        def _make_user_p() -> str:
            return (f"STATE: {ts['state']} ({ts['label']})\nBAR: {'FORMING (not closed)' if forming else 'CLOSED'}\n"
                    + verdict_rule
                    + f"RSI2 ORDER PENDING: {'yes' if rsi2_ready else 'no'}\n"
                    + (f"HAS_ENTRY_PLAN: {'yes' if has_entry_plan else 'no'}\n" if manage else "")
                    + pos_line
                    + (f"EARNINGS: reported {reported}, already printed; the event has passed, next date unknown\n"
                       if reported else
                       f"EARNINGS: {e_date or 'unknown'} ({'unknown' if e_days is None else str(e_days) + ' trading days'})\n")
                    + f"POSITION MODE: {kind}\n\nSOURCES (citable)\n{_fmt_sources_md()}\n\n"
                    f"RESEARCH INPUTS (LLM-authored, not citable; never copy their numbers)\n{inputs_md}")

        user_p = _make_user_p()
        is_mid_t = str(tier or "FULL").upper() in ("MID", "LITE", "CLOUD")
        w_rounds = 1 if is_mid_t else int(os.getenv("FULL_WRITER_ROUNDS", "4"))
        w_toks = int(os.getenv("MID_WRITER_MAX_TOKENS", "10000")) if is_mid_t else int(os.getenv("WRITER_MAX_TOKENS", "24000"))
        w_reas = "medium" if is_mid_t else None
        raw = _writer(sys_p, user_p, ticker, sections, max_rounds=w_rounds, reasoning=w_reas, max_tokens_cap=w_toks)
        obj = parse_json(raw)
        if not obj:
            _write([raw_dir / safe / f"{safe}_writer_raw.txt"], raw or "(empty)")
            logger.warning(f"[{ticker}] writer gave no parseable JSON ({len(raw or '')} chars); retrying JSON-only")
            raw2 = _writer(sys_p, _make_user_p() + "\n\nYOUR PREVIOUS ANSWER HAD NO PARSEABLE JSON OBJECT. Output ONLY the "
                                                   "JSON object, no prose before or after it. Keep it compact: one short line "
                                                   "per field, no long sentences.", ticker, sections, max_rounds=0, reasoning="low")
            _write([raw_dir / safe / f"{safe}_writer_raw.txt"],
                   (raw or "(empty)") + "\n\n=== JSON-ONLY RETRY ===\n\n" + (raw2 or "(empty)"))
            obj = parse_json(raw2)
        def _check(o):
            return check(o, side=side, reg=reg, atr=atr, em_pct=em_pct, forming=forming, state=ts["state"],
                         rsi2_ready=rsi2_ready, earnings_days=e_days, earnings_date=e_date, block_days=block, today=today,
                         sections=sections, dw=dw, live=live_px, quant=quant, tape=market_tape,
                         manage=manage, has_entry_plan=has_entry_plan, setup_lane=setup_lane)

        def _retry_withheld(r: Dict[str, Any]) -> List[str]:
            # Mechanical rescues (stop snap, ENTER->ARMED, scenario normalize) are deliberate
            # code-owned repairs, not writer mistakes — never trigger a retry or let a lazy
            # CASH_SKIP outscore a cleanly rescued plan over them.
            ws = r.get("withheld") or []
            had_snap = any(w.startswith("stop snapped ") for w in ws)
            return [
                w for w in ws
                if not (
                    w.startswith("stop snapped ")
                    or w.startswith("ENTER downgraded to ARMED")
                    or w.startswith("entry high trimmed ")
                    or w.startswith("entry low trimmed ")
                    or w.startswith("ex_earnings")
                    or (w.startswith("scenarios[") and ": normalized (" in w)
                    or (had_snap and "cites engine R:R at market" in w)
                )
            ]

        first = copy.deepcopy(obj)
        res, fails = _check(obj)
        rw1 = _retry_withheld(res)
        if first and (rw1 or fails):
            xe_rej = [w for w in res.get("withheld") or [] if w.startswith("ex_earnings") and "snapped" not in w]
            note = "\n".join(f"- {x}" for x in [*fails, *rw1, *xe_rej])
            # The writer cannot compute the ATR noise floor from prose, so hand it the exact numbers: the
            # stop width is a code-owned number and a retry that only restates the violation never lands.
            if atr and any("tighter than" in f for f in fails):
                from src.logic.scenario_plans import _rr_floor as _floor_of
                from src.tracking.trade_rules import STOP_ATR_MIN as _SAM

                stop_lv = str((obj or {}).get("stop") or "")
                ent_lv = str(((obj or {}).get("entry") or {}).get("low") or "")
                dyn_key = "DYNAMIC_SHORT_STRUCTURAL_STOP" if side == SIDE_SHORT else "DYNAMIC_STRUCTURAL_STOP"
                flr_key = (
                    ("RR_CEILING_STOP" if ent_lv == "RR_CEILING_LIMIT" and "RR_CEILING_STOP" in reg else "ATR_CEILING_STOP")
                    if side == SIDE_SHORT else
                    ("RR_FLOOR_STOP" if ent_lv == "RR_FLOOR_LIMIT" and "RR_FLOOR_STOP" in reg else "ATR_FLOOR_STOP")
                )
                rec_key = flr_key if (stop_lv == dyn_key or flr_key.startswith("RR_")) else (dyn_key if dyn_key in reg else flr_key)
                rec_px = (reg.get(rec_key) or {}).get("price")
                if rec_px:
                    fallback_instr = (
                        f"return HOLD with trim NONE, veto NONE, entry.kind NONE, \"stop\": \"{rec_key}\", and keep target_1."
                        if manage else
                        "return CASH_SKIP with veto NONE, entry.kind NONE and no levels."
                    )
                    note += (
                        f"\n\nSTOP WIDTH FIX (code-computed): '{stop_lv}' is inside daily noise. "
                        f"Keep your entry levels UNCHANGED (NEVER put a *_STOP level in entry.low/entry.high!) and set "
                        f"\"stop\": \"{rec_key}\" (${rec_px:.2f}) — or if R:R at '{rec_key}' is below {_floor_of():g}, "
                        + fallback_instr
                    )
            if not manage and any("below the floor" in f for f in fails):
                from src.logic.scenario_plans import _rr_floor as _rr_floor_of

                _short = side == SIDE_SHORT
                _lim_k, _stp_k = ("RR_CEILING_LIMIT", "RR_CEILING_STOP" if "RR_CEILING_STOP" in reg else "ATR_CEILING_STOP") if _short \
                    else ("RR_FLOOR_LIMIT", "RR_FLOOR_STOP" if "RR_FLOOR_STOP" in reg else "ATR_FLOOR_STOP")
                _lim, _stp = (reg.get(_lim_k) or {}).get("price"), (reg.get(_stp_k) or {}).get("price")
                _t1 = (reg.get(str((obj or {}).get("target_1") or "")) or {}).get("price")
                if _lim and _stp and _t1:
                    _rr_fix = (_lim - _t1) / (_stp - _lim) if _short else (_t1 - _lim) / (_lim - _stp)
                    if round(_rr_fix, 2) >= _rr_floor_of():
                        _ent = f"entry.low AND entry.high = \"{_lim_k}\"" if _short else f"entry.high = \"{_lim_k}\" (entry.low may stay)"
                        note += (
                            f"\n\nR:R FIX (code-computed): your entry/stop pair does not clear the {_rr_floor_of():g} floor. Set {_ent} (${_lim:.2f}) "
                            f"and \"stop\": \"{_stp_k}\" (${_stp:.2f}); with your target_1 that gives R:R {_rr_fix:.2f}. "
                            f"Do NOT pair a DYNAMIC_* stop with this entry — it is wider than the stop {_lim_k} was computed for."
                        )
            if manage and any("below the floor" in f for f in fails):
                note += (
                    "\n\nMANAGE MODE R:R FIX: the standalone entry zone does not clear the R:R floor, so switch "
                    "\"verdict\" to \"HOLD\", \"trim\" to \"NONE\", and \"entry\": {\"kind\": \"NONE\"} while keeping your protective stop and target_1."
                )
            obj2 = parse_json(_writer(sys_p, _make_user_p() + f"\n\nYOUR PREVIOUS ANSWER FAILED THESE CHECKS:\n{note}\n"
                                      "Output the full JSON again. Fix each by citing the section that really contains the number "
                                      "(check the [S<n>] index), or drop the number.", ticker, sections, max_rounds=1))
            res2, fails2 = _check(obj2) if obj2 else (res, fails)
            lazy_downgrade = (
                not fails
                and res.get("verdict") in ("ARMED", "ENTER")
                and res2.get("verdict") == "CASH_SKIP"
                and res2.get("veto") == "NONE"
            )
            if obj2 and not lazy_downgrade and (len(fails2) * 10 + len(_retry_withheld(res2))) < (len(fails) * 10 + len(rw1)):
                obj, res, fails = obj2, res2, fails2
    # A missing ex-earnings lane is retry-worthy but never report-fatal: strip the residual
    # failure post-retry so the document passes without the lane rather than dying for it.
    xe_res_fails = [f for f in fails if f.startswith("ex_earnings")]
    if xe_res_fails:
        fails = [f for f in fails if not f.startswith("ex_earnings")]
        res.setdefault("withheld", []).extend(xe_res_fails)
    if ((position or {}).get("has_position") or _has_position(position_block)) and not manage:
        logger.error(f"[{ticker}] position block shows shares but kind={kind}: failing the document — "
                     "held names must run in MANAGE, not publish an entry plan")
        fails.append(f"position held but kind {kind} (expected MANAGE): document closed rather than publish a new-entry plan")
    if not fails and not manage and not short_doc:
        _rescue_lazy_cash_skip(res, reg, ts, facts, e_days, block,
                               dw=pine_dw, quant=quant, ticker=ticker, date_str=date_str,
                               setup_lane=setup_lane, kind=kind)
    doc_side = SIDE_SHORT if short_doc else SIDE_LONG
    if manage:
        watch["status"] = "IN_TRADE"

    def _build_and_gate(cur_obj: Optional[Dict[str, Any]], cur_res: Dict[str, Any], cur_fails: List[str]):
        _lv = cur_res.get("levels") or {}
        _px = lambda k: (_lv.get(k) or {}).get("price") or 0.0
        _nxt_el = 0.0
        if cur_res.get("entry_kind") == "NEXT_OPEN" and _px("stop") > 0:
            _eh_no = _px("entry_high") or float(facts.get("close") or 0.0)
            _st_no = _px("stop")
            _buf_no = max(float(atr or 0.0) * 1.0, (_eh_no or _st_no) * 0.02)
            _nxt_el = round(min(_eh_no, max(_st_no + _buf_no, _eh_no * 0.985)), 2) if _eh_no > _st_no else round(_st_no + _buf_no, 2)
        _used_dyn = ((_lv.get("stop") or {}).get("level") in ("DYNAMIC_STRUCTURAL_STOP", "DYNAMIC_PULLBACK_STOP", "DYNAMIC_SHORT_STRUCTURAL_STOP"))
        _sp = {"side": doc_side, "entry_type": {"ZONE": "LIMIT", "LIMIT": "LIMIT", "BREAKOUT": "BREAKOUT", "NEXT_OPEN": "NEXT_OPEN"}.get(cur_res.get("entry_kind"), "NO_ENTRY"),
               "entry_zone_low": _px("entry_low") or _nxt_el,
               "entry_zone_high": _px("entry_high"), "breakout_level": _px("trigger"),
               "breakout_stop": _px("stop") if _px("trigger") else 0.0, "tactical_stop": _px("stop"),
               "target_1": _px("target_1"), "target_2": _px("target_2"),
               **({"close_only_stop": True, "stop_widened_for_floor": True, "catastrophic_r": 1.5} if _used_dyn else {})}
        if cur_res.get("entry_kind") == "NEXT_OPEN":
            _sp.update(entry_max=_px("entry_high"), exit_rule="sell next open after a close above EMA5, or after 10 bars")
        _prov = {k: v["level"] for k, v in _lv.items() if v}
        _src = set(_prov.get(k) for k in ("entry_low", "entry_high", "stop", "target_1") if _prov.get(k))
        _lsrc = "rsi2" if cur_res.get("entry_kind") == "NEXT_OPEN" else ("pine" if _src and all(s.startswith("PINE_") for s in _src) else "contract")
        _upd = {
            "levels_provenance": {k: {"level": v["level"], "source": v["source"], "price": v["price"]} for k, v in _lv.items() if v},
            "levels_source": _lsrc,
            "shares_plan": _sp,
            "invalidation": {"condition": "DAILY_CLOSE_ABOVE" if short_doc else "DAILY_CLOSE_BELOW",
                             "price_level": _sp["tactical_stop"], "rationale": f"stop level {_prov.get('stop', 'none')}"},
        }
        if cur_obj:
            _upd.update(judge_verdict=cur_res.get("verdict"), veto=cur_res.get("veto"), veto_fact=str(cur_obj.get("veto_fact") or ""),
                        earnings_stance=cur_res.get("stance"), earnings_rationale=str(cur_obj.get("earnings_rationale") or ""),
                        thesis=cur_obj.get("thesis") or [], case_against=cur_obj.get("case_against") or [])
        _gf = list(cur_fails)
        _mkt_spot = (live_px or facts["close"]) if forming else facts["close"]
        if not _gf and not short_doc and cur_res.get("verdict") == "ENTER" and cur_res.get("entry_kind") != "NEXT_OPEN":
            ok, why = is_actionable(gate_in, {**_sp, "ticker": ticker, "side": SIDE_LONG, "kind": kind, "setup_lane": setup_lane,
                                              "earnings_stance": cur_res.get("stance"), "source": _lsrc, "spot": _mkt_spot})
            _gf += [f"actionable gate: {r}" for r in why] if not ok else []
        if not _gf and not short_doc and cur_res.get("entry_kind") != "NONE":
            from src.logic.level_validation import validate_levels

            _plan = {**copy.deepcopy(_sp), "ticker": ticker, "date": date_str, "side": SIDE_LONG, "kind": kind,
                     "setup_lane": setup_lane, "earnings_stance": cur_res.get("stance"), "source": _lsrc,
                     "is_judge": _lsrc != "rsi2", "spot": _mkt_spot}
            _before = {k: _plan.get(k) for k in _sp}
            ok, why = validate_levels(_plan, pine_dw, SIDE_LONG, ticker=ticker, date_str=date_str)
            _gf += [f"level gate: {r}" for r in why] if not ok else []
            _changed = [k for k in _sp if _plan.get(k) != _before.get(k)]
            if _changed:
                _gf.append(f"level gate would repair {', '.join(_changed)}")
        return _lv, _sp, _upd, _gf

    lv, sp, _w_upd, fails = _build_and_gate(obj, res, fails)
    watch.update(_w_upd)
    if side is not None and not fails:
        sources_md = "\n\n".join(f"[S{i}] {t}\n{b.strip()}" for i, (t, b) in enumerate(sections))
        adv_reasoning = os.getenv("ADVERSARY_REASONING")
        adv_revised = False
        while True:
            sources_md = _fmt_sources_md()
            plan_md = render(ticker, date_str, side, {**watch, "verdict": res.get("verdict")}, res, [], "pending", facts, obj,
                             quant=quant, source_links=source_links, include_transmission=False)
            adv_user = f"SOURCES\n{sources_md}\n\nPLAN\n{plan_md}"
            adv_text = _llm(ADVERSARY_SYS.format(ticker=ticker), adv_user, "ADVERSARY_MODEL", False, 8000,
                            reasoning=adv_reasoning if adv_reasoning is not None else "low")
            if not adversary_has_verdict(adv_text):
                # A reasoning model can spend the whole budget thinking and return its thoughts as content.
                logger.warning(f"[{ticker}] adversary gave no verdict ({len(adv_text)} chars); retrying")
                adv_text = _llm(ADVERSARY_SYS.format(ticker=ticker), adv_user + "\n\nYour reply must be exactly PASS, or FAIL: plus one sentence. No other text.",
                                "ADVERSARY_MODEL", False, 16000, reasoning=adv_reasoning if adv_reasoning is not None else "low")
            adversary = adversary_verdict(adv_text)
            if adversary == "PASS":
                break
            adv_why = adversary_reason(adv_text) if adversary_has_verdict(adv_text) else ""
            # 1-round writer revision: a contract-valid plan rejected on a ticker-specific fact gets
            # one targeted rewrite (veto, wider stop, ENTER->ARMED) before the dossier is discarded.
            # 50/339 Nov runs died here with zero retry - several later printed +2R as shadow trades.
            if adv_why and not adv_revised:
                adv_revised = True
                rev_user = (_make_user_p()
                            + "\n\nYOUR PREVIOUS PLAN PASSED the deterministic contract but the senior reviewer rejected it:\n"
                            + adv_why
                            + "\n\nAddress the critique directly - adjust verdict, veto, entry or stop within the same HARD RULES "
                              "(e.g. veto EVENT_RISK, widen the stop to a legal ladder level, or downgrade ENTER to an ARMED resting "
                              "limit). If the critique is factually wrong per the SOURCES, keep the plan and rebut it in wrong_if. "
                              "Keep the ex_earnings lane when earnings are inside the block window. "
                              "Output ONLY the revised JSON object.")
                raw_rev = _writer(sys_p, rev_user, ticker, sections, max_rounds=1, reasoning=w_reas, max_tokens_cap=w_toks)
                obj_rev = parse_json(raw_rev)
                if obj_rev:
                    res_rev, fails_rev = _check(obj_rev)
                    # The lane is never report-fatal: a revision that drops it keeps the prior lane.
                    fails_rev = [f for f in fails_rev if not f.startswith("ex_earnings")]
                    if not res_rev.get("ex_earnings") and res.get("ex_earnings"):
                        res_rev["ex_earnings"] = res["ex_earnings"]
                    if not fails_rev:
                        lv_rev, sp_rev, upd_rev, gf_rev = _build_and_gate(obj_rev, res_rev, [])
                        if not gf_rev:
                            obj, res, lv, sp = obj_rev, res_rev, lv_rev, sp_rev
                            watch.update(upd_rev)
                            watch["adversary_first_fail"] = adv_why
                            watch["adversary_revised"] = True
                            continue
                logger.info(f"[{ticker}] adversary revision unusable; original rejection stands")
            if adversary_has_verdict(adv_text):
                watch["adversary_reason"] = adv_why
                fails.append(f"adversarial pass: FAIL — {adv_why}" if adv_why else "adversarial pass: FAIL")
            else:
                fails.append("adversarial pass: reviewer returned no verdict")
                watch["adversary_reason"] = "the reviewer model returned no PASS/FAIL verdict; the plan is unreviewed"
            break
    watch.update(contract_failures=fails, adversary=adversary)

    # Non-blocking measurement flag: the writer's own 1M horizon reads UNFAVORABLE on a surviving
    # long swing entry. VICR/ORCL/SWKS/ALNY all stopped out in this state — keep it measurable,
    # never stamp it on a failed/CASH_SKIP/LONG_TERM_WATCH fallback.
    try:
        _hz1m = ((res.get("horizons") or {}).get("1M") or {}).get("stance")
        if (not fails and not short_doc and str(res.get("verdict") or "").upper() in ("ENTER", "ARMED")
                and str(_hz1m or "").upper() == "UNFAVORABLE"):
            watch["horizon_1m_conflict"] = True
    except Exception:
        pass

    extra = ""
    if fails:
        watch.update(verdict="HOLD" if manage else "CASH_SKIP", level_gate_rejected=True, gate_reasons=fails, actionable=0, scenarios=[])
        cancel_unfilled(ticker, date_str)
        void_ticket(ticker, date_str, "research contract failed")
        log_rejected_plan(ticker, date_str, watch, fails)
        # A failed swing contract is not a failed long-term thesis: a FAVORABLE 1Y/MULTI_YEAR dossier with
        # real levels is still a compounder to track (and its LEAPS tier priced) instead of being dropped.
        _hz = res.get("horizons") or {}
        _long_fav = any((_hz.get(k) or {}).get("stance") == "FAVORABLE" for k in ("1Y", "MULTI_YEAR"))
        if manage and not short_doc:
            try:
                from src.logic.options_menu import attach_options_menu

                attach_options_menu(watch, ticker, float(facts.get("close") or 0), em_pct, e_date,
                                    kind=kind, position=position)
            except Exception as e_opt:
                logger.debug(f"[{ticker}] manage options menu on failed contract skipped: {e_opt}")
        elif not manage and not short_doc and sp.get("tactical_stop") and _long_fav:
            try:
                from src.logic.options_menu import attach_options_menu, promote_primary_option

                attach_options_menu(watch, ticker, float(facts.get("close") or 0), em_pct, e_date,
                                    kind=kind, position=position)
                _opt = promote_primary_option(watch.get("options_menu") or {}, side=doc_side)
                if _opt:
                    watch["options_plan"] = _opt
                    watch["options_structure"] = _opt.get("structure")
                    watch["options_summary"] = _opt.get("summary")
                    watch["options_actionable"] = 0
            except Exception as e_opt:
                logger.debug(f"[{ticker}] long-term options menu skipped: {e_opt}")
            watch.update(setup_lane="LONG_TERM_COMPOUNDER", status="LONG_TERM_WATCH", actionable=0)
    else:
        from src.logic.scenario_plans import attach_scenarios, scenario_markdown
        from src.tracking.trade_rules import compute_position_shares, entry_max_for_rr

        manage_v = res.get("verdict") in MANAGE_VERDICTS
        watch["verdict"] = {"ENTER": "ENTER (Next Open)" if res["entry_kind"] == "NEXT_OPEN" else "ENTER (Limit @ Floor)",
                            "ARMED": "STALK"}.get(res["verdict"], res["verdict"])
        _spy_phase_now = str(((quant or {}).get("spy_regime") or {}).get("phase") or "")
        # Market-regime-conditioned model-dissent guard: in BULL_UPTREND only Model A (Pine) dissent
        # demotes ENTER -> STALK; in REBOUND_RECOVERY / ACTIVE_WATERFALL / SECULAR_BEAR either model's
        # SKIP/AVOID dissent demotes market chases to resting STALK limits (70% 10d drop rate on dissents).
        if str(watch["verdict"]).startswith("ENTER") and not manage_v and not short_doc:
            _va = _embedded_model_verdict(facts.get("report_a"))
            _vb = _embedded_model_verdict(facts.get("report_b"))
            _a_skip = ("SKIP" in _va) or (_va in ("AVOID", "REJECTED"))
            _b_skip = ("SKIP" in _vb) or (_vb in ("AVOID", "REJECTED"))
            if _a_skip or (_b_skip and _spy_phase_now != "BULL_UPTREND"):
                _who = "Model A" if _a_skip else f"Model B (in {_spy_phase_now or 'non-bull'} tape)"
                watch["verdict_upgraded_from"] = watch["verdict"]
                watch["verdict"] = "STALK"
                watch["actionable"] = 0
                res["verdict"] = "ARMED"
                watch["model_dissent_demoted"] = True
                watch["model_dissent_reason"] = f"{_who} dissented ({_va or 'n/a'} vs {_vb or 'n/a'}) — demoted ENTER to resting STALK limit"
                logger.info(f"[{ticker}] {watch['model_dissent_reason']}")
        # One-way empirical safety ratchet: a statistically negative (n >= 30, 95% CI hi < 0R AND vs-SPY alpha <= 0)
        # non-exogenous cell demotes ENTER -> STALK. Never relaxes a stop, ATR or earnings gate.
        if str(watch["verdict"]).startswith("ENTER") and not manage_v:
            try:
                from src.tracking.calibration_feedback import check_empirical_cell_guard as _cell_guard

                _demote, _why = _cell_guard(
                    setup_lane,
                    spy_phase=_spy_phase_now,
                    horizon_1m=str((((res.get("horizons") or {}).get("1M") or {}).get("stance")) or ""),
                )
                if _demote:
                    watch["verdict_upgraded_from"] = watch["verdict"]
                    watch["verdict"] = "STALK"
                    watch["actionable"] = 0
                    res["verdict"] = "ARMED"
                    watch["empirical_cell_demoted"] = True
                    watch["empirical_cell_reason"] = _why
                    logger.info(f"[{ticker}] {_why}")
            except Exception as _e_guard:
                logger.debug(f"[{ticker}] empirical cell guard skipped: {_e_guard}")
        # Add-on triggers would arm a buy order against a held name: a manage verdict never carries them.
        watch["scenarios"] = [] if manage_v else res["scenarios"]
        spot = float(facts["close"] or 0)
        if sp["tactical_stop"] and sp["target_1"] and not manage_v and not short_doc:
            fill = sp["entry_zone_high"] or sp["breakout_level"] or spot
            sp["recommended_shares"] = compute_position_shares(fill, sp["tactical_stop"])
            sp.setdefault("entry_max", round(entry_max_for_rr(sp["target_1"], sp["tactical_stop"], _rr_floor()), 2))
        if watch["scenarios"]:
            if short_doc:
                _pine_st_cand = (reg.get("PINE_SHORT_STOP") or {}).get("price") or 0.0
                _pine_st_ref = _pine_st_cand if str(reg.get("ATR_CEILING_STOP", {}).get("source", "")).startswith("PINE_SHORT_STOP") else 0.0
            else:
                _pine_st_cand = (reg.get("PINE_STOP") or {}).get("price") or 0.0
                _pine_st_ref = _pine_st_cand if str(reg.get("ATR_FLOOR_STOP", {}).get("source", "")).startswith("PINE_STOP") else 0.0
            kept = attach_scenarios(watch, ticker, spot, atr or 0, em_pct, e_date, today=today, allow_unskip=False,
                                    pine_stop=_pine_st_ref)
        else:
            kept = []
            cancel_unfilled(ticker, date_str)
        if kept:
            extra += scenario_markdown(kept, spot)
        try:
            from src.logic.options_menu import attach_options_menu, evaluate_option_actionability, promote_primary_option
            from src.tracking import trade_rules as _tr

            # HARD_FUNDAMENTAL bear catalyst on a non-held LONG run: pivot to a defined-risk Put Menu
            # against ladder downside support instead of discarding the research as empty CASH_SKIP.
            if not manage_v and not short_doc and watch.get("veto") == "HARD_FUNDAMENTAL" and spot > 0:
                down_cands = [reg[k]["price"] for k in ("PINE_SHORT_TARGET", "PINE_STOP", "KEY_SUPPORT_1",
                                                        "CONF_FLOOR_21D", "SWING_LOW_20", "LOW_52W")
                              if k in reg and 0 < reg[k]["price"] < spot * 0.96]
                bear_t1 = max(down_cands) if down_cands else round(spot * (1 - max(em_pct or 8.0, 6.0) / 100), 2)
                min_bear_stop = round(spot + max(1.0 * (atr or 0.0), spot * 0.03), 2)
                bear_stop = max(float((reg.get("ATR_CEILING_STOP") or {}).get("price") or 0.0), min_bear_stop)
                if bear_t1 < spot < bear_stop:
                    doc_side, short_doc = SIDE_SHORT, True
                    watch["side"] = SIDE_SHORT
                    bear_el = round(spot, 2)
                    bear_eh = round(min(bear_stop - 0.01, spot * 1.01), 2)
                    sp.update(side=SIDE_SHORT, entry_type="LIMIT", tactical_stop=bear_stop, target_1=bear_t1,
                              entry_zone_low=bear_el, entry_zone_high=bear_eh)
                    res["entry_kind"] = "LIMIT"
                    res["levels"] = {
                        "entry_low": {"level": "CLOSE", "price": bear_el, "source": "HARD_FUNDAMENTAL short pivot"},
                        "entry_high": {"level": "CLOSE", "price": bear_eh, "source": "HARD_FUNDAMENTAL short pivot"},
                        "stop": {"level": "ATR_CEILING_STOP", "price": bear_stop, "source": "HARD_FUNDAMENTAL ceiling stop"},
                        "target_1": {"level": "KEY_SUPPORT_1", "price": bear_t1, "source": "downside support"},
                        "target_2": None,
                    }
                    res["rr_at_entry"] = round((bear_el - bear_t1) / (bear_stop - bear_el), 2) if bear_stop > bear_el else None
                    res["rr_at_market"] = round((spot - bear_t1) / (bear_stop - spot), 2) if bear_stop > spot else None
                    watch["invalidation"] = {"condition": "DAILY_CLOSE_ABOVE", "price_level": bear_stop,
                                             "rationale": "HARD_FUNDAMENTAL bear-put ceiling stop"}

            attach_options_menu(watch, ticker, spot, em_pct, e_date, kind=kind, position=position)
            menu = watch.get("options_menu") or {}
            # Market-regime CSP guard: in ACTIVE_WATERFALL / SECULAR_BEAR (swing_gate_open == False),
            # short puts suffered a 39.7% stop-breach rate (-$11.3k) vs profitable in BULL_UPTREND.
            _spy_gate_open = ((quant or {}).get("spy_regime") or {}).get("swing_gate_open")
            if not short_doc and _spy_gate_open is False and isinstance(menu, dict):
                _csp_cur = menu.get("income_or_csp") or {}
                if str(_csp_cur.get("structure") or "").upper() in ("CASH_SECURED_PUT", "CSP", "BULL_PUT_SPREAD"):
                    menu["income_or_csp"] = {
                        "structure": "NONE",
                        "summary": f"CSP / short put paused in {_spy_phase_now or 'ACTIVE_WATERFALL'} (SPY swing gate closed — waterfall put-assignment risk)",
                    }
                    watch["options_menu"] = menu
            _spy_bull_opt = None
            try:
                from src.ui.services.opportunity_service import _spy_above_ema20
                _spy_bull_opt = _spy_above_ema20()
            except Exception:
                _spy_bull_opt = None
            act = evaluate_option_actionability(menu, side=doc_side, verdict=watch.get("verdict", ""),
                                                veto=watch.get("veto"), horizons=res.get("horizons"),
                                                risk_budget_usd=_tr.DEFAULT_RISK_BUDGET_USD,
                                                model_touch=(quant or {}).get("model_touch"),
                                                spy_above_ema20=_spy_bull_opt)
            if act.get("mc_stop_shield"):
                watch["mc_share_stop_hazard_pct"] = act.get("mc_stop_pct")
            opt_plan = promote_primary_option(menu, tier=act.get("tier") if act.get("actionable") else None,
                                              side=doc_side, contracts=act.get("contracts") or 0,
                                              spy_above_ema20=_spy_bull_opt)
            if opt_plan:
                opt_plan["actionable"] = bool(act.get("actionable"))
                opt_plan["contracts"] = act.get("contracts") or opt_plan.get("recommended_contracts") or 0
                opt_plan["mc_ev_r"] = act.get("mc_ev_r")
                opt_plan["gate_reason"] = act.get("reason") or ""
                # Never publish a priced-but-rejected structure as THE plan. FCNCA 2026-11-24 persisted a
                # 2300 put (+7.6% ITM) for $26,700 at 0.19R while gate_reason said it could not be upgraded.
                _opt_r = _f(opt_plan.get("r_at_t1"))
                _opt_risk = _f(opt_plan.get("max_risk_usd") or opt_plan.get("max_loss")) or 0.0
                _opt_publishable = bool(
                    act.get("actionable")
                    and (_opt_r is None or _opt_r >= 1.0)
                    and (_opt_risk <= 0 or _opt_risk <= _tr.DEFAULT_RISK_BUDGET_USD)
                )
                if _opt_publishable:
                    watch["options_plan"] = opt_plan
                    watch["options_structure"] = opt_plan.get("structure")
                    watch["options_summary"] = opt_plan.get("summary")
                    watch["options_actionable"] = 1
                else:
                    watch["options_plan"] = {}
                    watch["options_structure"] = None
                    watch["options_summary"] = None
                    watch["options_actionable"] = 0
                    if not opt_plan["gate_reason"]:
                        opt_plan["gate_reason"] = (
                            f"priced structure rejected: R {_opt_r:.2f} < 1.0"
                            if _opt_r is not None and _opt_r < 1.0 else
                            f"priced structure rejected: risk ${_opt_risk:,.0f} over budget"
                        )
                watch["option_gate"] = opt_plan["gate_reason"] or "no defined-risk tier cleared the gate"
            # A defined-risk spread can take a trade uncapped shares cannot (no room to the wide
            # equity stop, an earnings gap, a fundamental bear catalyst, OR high-vol >=4%/day ATR
            # / >=60% 21b stop-hazard whipsaw names like NVDA/CRWV): promote the verdict.
            high_vol_whipsaw = bool((atr and spot > 0 and (float(atr) / spot) >= 0.04) or act.get("mc_stop_shield"))
            if act.get("actionable") and not manage_v:
                v_up = str(watch.get("verdict") or "").upper()
                if short_doc:
                    # Defined-risk BEAR_PUT_SPREAD only — never short equity shares
                    sp["recommended_shares"] = 0
                    watch["verdict_upgraded_from"] = v_up
                    watch["verdict"] = "ENTER (Put Spread — Defined Risk)"
                elif not v_up.startswith("ENTER") or setup_lane in ("RR_NO_PB", "COIL") or high_vol_whipsaw:
                    kind_word = "Call"
                    event = "Event " if watch.get("veto") == "EVENT_RISK" else ("Vol-Shield " if high_vol_whipsaw else "")
                    watch["verdict_upgraded_from"] = v_up
                    watch["vol_shield_spread"] = high_vol_whipsaw
                    watch["verdict"] = f"ENTER ({event}{kind_word} Spread — Defined Risk)"
        except Exception as e:
            logger.warning(f"[{ticker}] options menu skipped: {e}")
        from src.logic.layered_entry import build_layers, layers_markdown

        if not short_doc and (res["entry_kind"] in ("ZONE", "LIMIT") or setup_lane == "QUALITY_BOTTOM_FISH") and watch["verdict"] != "CASH_SKIP":
            from src.logic import earnings_move
            from src.tracking import trade_rules as _tr

            m = re.search(r"Options implied move: ([\d.]+)%", sources_md or "")
            im = float(m.group(1)) if m else None
            gap = earnings_move.gap_pct(ticker, im) or (round(2 * em_pct, 2) if em_pct else None)
            lay = build_layers(spot, sp["entry_zone_low"], sp["entry_zone_high"], sp["tactical_stop"], sp["target_1"], atr,
                               _tr.DEFAULT_RISK_BUDGET_USD, earnings_days=e_days, earnings_block_days=EARNINGS_BLOCK_DAYS,
                               implied_move_pct=im, gap_pct=gap, equity_usd=_tr.ACCOUNT_EQUITY_USD,
                               event_risk=watch.get("veto") == "EVENT_RISK", stage=_dw_stage(dw), pyramid=True)
            if lay:
                try:
                    from src.logic.layered_entry import cap_layers_to_position
                    from src.tracking.position_targets import get_target, held_shares

                    lay = cap_layers_to_position(lay, held_shares(ticker), get_target(ticker))
                except Exception as e:
                    logger.debug(f"[{ticker}] position-target sizing skipped: {e}")
                sp["layers"] = lay
        watch["actionable"] = 1 if watch["verdict"].startswith("ENTER") else 0
        if sp.get("layers"):
            sp["layers"]["status"] = "ACTIVE" if watch["actionable"] else "WATCH (not ENTER)"
            extra = (extra + "\n\n" if extra else "") + layers_markdown(sp["layers"], ticker)
        from src.tracking.watch_manager import upsert_watch_target

        if manage_v:
            watch["suggestion_id"] = None
        else:
            _v = str(watch["verdict"] or "").upper()
            if short_doc:
                _gs = "SHADOW_SHORT"
            elif setup_lane == "WATCH_SHADOW":
                _gs = "WATCH_SHADOW"
            elif watch.get("verdict_upgraded_from") and watch.get("veto") == "EVENT_RISK":
                # Earnings-blocked share plan upgraded via defined-risk spread: keep separate from share PASS.
                _gs = "OPTIONS_DEFINED_RISK"
            elif _v.startswith("ENTER") or _v == "STALK":
                _gs = "PASS"
            elif _v in ("CASH_SKIP", "WATCH (EVENT RISK)"):
                _gs = _v
            else:
                _gs = "WATCH_SHADOW"
            watch["suggestion_id"] = append_suggestion({
                "ticker": ticker, "date": date_str, "source": "contract", "side": doc_side,
                "entry_type": sp["entry_type"],
                "entry_low": sp["entry_zone_low"], "entry_high": sp["entry_zone_high"],
                "breakout_level": sp["breakout_level"],
                "stop": sp["tactical_stop"], "target_1": sp["target_1"], "target_2": sp["target_2"],
                "planned_rr": res.get("rr_at_entry"), "verdict": watch["verdict"], "judge_verdict": res.get("verdict"),
                "shares_plan": sp, "gate_status": _gs, "setup_lane": setup_lane, "kind": kind, "atr_at_signal": atr,
                "spot_at_signal": spot or None, "rr_at_market_at_signal": res.get("rr_at_market"),
                "lane_prior_win": lane_prior_win, "lane_prior_ev": lane_prior_ev, "_datawindow": dw,
                "notes": f"contract: {watch['verdict']} ({watch['levels_source']})",
            })
        if short_doc or watch.get("verdict_upgraded_from"):
            # Shadow shorts and options-only upgrades express via defined-risk options, never a live share ticket.
            void_ticket(ticker, date_str, "defined-risk options entry: no live equity share ticket")
        else:
            try:
                from src.logic.order_ticket import MEASURED_SOURCES, build_ticket, persist_and_notify

                tk = build_ticket(watch, spot, date_str, skip_superseded=watch["levels_source"] in MEASURED_SOURCES)
                if tk:
                    watch["ticket"] = tk
                    persist_and_notify(tk)
                else:
                    void_ticket(ticker, date_str, "contract plan is not ENTER")
            except Exception as e:
                logger.warning(f"[{ticker}] ticket build skipped: {e}")
    _opp = pine_long_plan(pine_dw) if (watch.get("side") or side) == SIDE_SHORT else pine_short_plan(pine_dw)
    if _opp and (_opp.get("zone_low") or _opp.get("stop")):
        watch["secondary_trap"] = {"side": SIDE_LONG if (watch.get("side") or side) == SIDE_SHORT else SIDE_SHORT, **_opp}
    if manage and pine and not short_doc:
        from src.tracking.trade_rules import STOP_ATR_MIN as _SAM_SA

        _used_rr_sa = not _f(pine.get("zone_low")) and bool(reg.get("RR_FLOOR_LIMIT"))
        _zl_sa = _f(pine.get("zone_low")) or _f((reg.get("RR_FLOOR_LIMIT") or {}).get("price")) or 0.0
        _zh_sa = _f(pine.get("zone_high")) or _f((reg.get("RR_FLOOR_LIMIT") or {}).get("price")) or 0.0
        _st_sa = (
            _f((reg.get("RR_FLOOR_STOP") or reg.get("ATR_FLOOR_STOP") or {}).get("price"))
            if _used_rr_sa else
            (_f((reg.get("ATR_FLOOR_STOP") or reg.get("DYNAMIC_STRUCTURAL_STOP") or {}).get("price")) or _f(pine.get("stop")) or 0.0)
        )
        _t1_sa = _f(pine.get("target")) or sp.get("target_1") or 0.0
        _dyn_sa = _f((reg.get("DYNAMIC_STRUCTURAL_STOP") or {}).get("price"))
        _max_st_sa = _dyn_sa if (_dyn_sa and abs(_st_sa - _dyn_sa) <= PRICE_TOL) else (round(_zl_sa - _SAM_SA * atr, 2) if atr and _zl_sa else _st_sa)
        _sa_ok = bool(
            0 < _st_sa < _zl_sa <= _zh_sa < _t1_sa
            and (not atr or _st_sa <= _max_st_sa + PRICE_TOL)
            and (_t1_sa - _zh_sa) / (_zh_sa - _st_sa) >= _rr_floor() - 1e-9
            and not (e_days is not None and 0 <= e_days <= block)
            and watch.get("veto") != "HARD_FUNDAMENTAL"
        )
        watch["standalone_plan"] = {
            "side": doc_side,
            "entry_zone_low": _zl_sa,
            "entry_zone_high": _zh_sa,
            "tactical_stop": _st_sa,
            "target_1": _t1_sa,
            "target_2": sp.get("target_2") or 0.0,
            "standalone_gate_passed": _sa_ok,
        }
    try:
        from src.ui.routes.research import _build_dual_lens_decision

        watch["dual_lens"] = _build_dual_lens_decision(
            ticker, _f(facts.get("live")) or _f(facts.get("close")), watch,
            report={"veto": res.get("veto"), "ex_earnings": res.get("ex_earnings")})
    except Exception as e_dl:
        logger.debug(f"[{ticker}] dual_lens build skipped: {e_dl}")
    if not fails:
        upsert_watch_target(watch)
        try:
            from src.tracking.suggested_trades_auditor import _AUDIT_CACHE, sync_suggested_trades_from_watch_targets

            # Scope the sync to this ticker: a single research run must not re-upsert the whole watch list.
            sync_suggested_trades_from_watch_targets(ticker=ticker)
            _AUDIT_CACHE.clear()
            try:
                from src.ui.routes.watchlist import _WATCH_TARGETS_CACHE
                from src.ui.routes.trades import _SUGGESTED_CACHE
                _WATCH_TARGETS_CACHE.clear()
                _SUGGESTED_CACHE.clear()
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[{ticker}] suggested-trades sync failed: {e}")
    elif watch.get("status") == "LONG_TERM_WATCH":
        try:
            from src.tracking.suggested_trades_auditor import sync_suggested_trades_from_watch_targets
            from src.tracking.watch_manager import upsert_watch_target as _uwt_lt

            _uwt_lt(watch)
            sync_suggested_trades_from_watch_targets(ticker=ticker)
        except Exception as e_lt:
            logger.debug(f"[{ticker}] long-term watch persist skipped: {e_lt}")
    _wl_targets = [reports_dir / f"{safe}_watch_levels.json", raw_dir / safe / f"{safe}_watch_levels.json"]
    if tdir.exists():
        _wl_targets.append(tdir / f"{safe}_watch_levels.json")
    _write(_wl_targets, json.dumps(watch, indent=2))
    report = render(ticker, date_str, watch.get("side") or side, watch, res, fails, adversary, facts, obj, extra,
                    display=(reg, sections), quant=quant, source_links=source_links)
    _write([reports_dir / f"{safe}_arbitration.md"], report)
    chains = [(p.name, p.read_text(encoding="utf-8", errors="ignore"))
              for d in {Path(tdir), Path(raw_dir), Path(raw_dir) / safe}
              for p in sorted(d.glob("*options_chain*.json"))
              if p.name.upper().startswith(f"{safe.upper()}_") or d.name.upper() == safe.upper()]
    allowed = _allowed_numbers(reg, dw, list(sections) + chains) + _scalars(facts.get("position_obj") or {})
    dec_top = decision_label({**watch, "side": watch.get("side") or side}, res, facts)
    bases: Dict[str, Tuple[str, str]] = {}
    for name, title, body in (
        ("summary", "Model A thesis", report_a),
        ("independent", "Model B independent thesis", report_b),
        ("debate", "Bull vs Bear debate", debate_md),
    ):
        prior = reports_dir / f"{safe}_{name}.md"
        old = prior.read_text(encoding="utf-8") if prior.exists() else ""
        old_clean = strip_contract_wrap(old) if old else ""
        body_clean = strip_contract_wrap(body or "")
        base = (
            body_clean
            if body_clean.strip()
            else (old_clean if old_clean and "RESEARCH CONTRACT" not in old_clean[:200] and "not published" not in old_clean[:300] else "")
        )
        if base.strip():
            bases[name] = (base, title)
    narrative_audit: Dict[str, List[str]] = {}
    for name in ("summary", "independent"):
        if name in bases:
            w = audit_independent_narrative(bases[name][0], date_str=date_str, dw=dw, chains=chains)
            if w:
                narrative_audit[name] = w
    try:
        rep = build_report_obj(ticker, date_str, watch.get("side") or side, watch, res, fails, adversary, facts, obj,
                               quant, source_links, reg=reg)
        if watch.get("secondary_trap"):
            rep["secondary_trap"] = watch["secondary_trap"]
        if narrative_audit:
            rep.setdefault("audit", {})["narrative_audit"] = narrative_audit
        _write([reports_dir / f"{safe}_report.json"], json.dumps(rep, indent=2))
    except Exception as e:
        logger.warning(f"[{ticker}] report json skipped: {e}")
    for name, (base, title) in bases.items():
        _write([reports_dir / f"{safe}_{name}.md"], compose_narrative_md(
            base, title, report, allowed,
            dec_label=str(dec_top.get("label") or "AVOID"),
            verdict=str(watch.get("verdict") or "CASH_SKIP"),
            side=watch.get("side") or side,
            fails=fails,
            audit_warnings=narrative_audit.get(name),
        ))
    _record_research_completed(ticker, date_str, dw, sp)
    try:
        from src.tracking.forward_log import record_forward_observation as _rfo

        if sp.get("layers") and str((sp["layers"] or {}).get("mode") or "") == "STARTER_PLUS_LIMITS" and watch.get("actionable"):
            _rfo("LAYERED_ENTRY", ticker, {
                "date": date_str, "spot": _f(facts.get("close")),
                "rr_at_market": (sp["layers"] or {}).get("rr_at_market"),
                "tranches": (sp["layers"] or {}).get("tranches"),
                "stop": sp.get("tactical_stop"), "target_1": sp.get("target_1"),
            })
        elif setup_lane in ("COIL", "MOMENTUM_BREAKOUT", "MA_RECLAIM") and not fails:
            _rfo(setup_lane, ticker, {
                "date": date_str, "spot": _f(facts.get("close")),
                "rr_at_market": res.get("rr_at_market"), "stop": sp.get("tactical_stop"),
                "target_1": sp.get("target_1"), "verdict": watch.get("verdict"),
            })
    except Exception as _e_fl:
        logger.debug(f"[{ticker}] forward log skipped: {_e_fl}")
    logger.info(f"[{ticker}] contract: {watch['verdict']} · asserts {'FAIL' if fails else 'PASS'} · adversary {adversary}")
    return watch
