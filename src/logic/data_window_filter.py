"""
src/logic/data_window_filter.py

Revanth Data Window Pre-Filter — an ERA-ROBUST, EXCLUSION-FIRST triage engine.

Input : one TradingView Data Window scrape per ticker (dict keyed by indicator label).
Output: a triage verdict (PASS / WATCH / CUT) plus both long & short trade plans.

HONESTY & VALIDATION CONSTRAINTS:
1. Mean edge is tail-driven: medians barely move across all rules (baseline -0.14%,
   best rule -0.07%, REVERSAL BUY +0.08% 21d excess returns).
2. Population limitation: validation numbers were measured over all 1.89M bars,
   NOT the screener-conditioned population the filter actually receives. On the
   Long Ignition proxy population, no rule is significantly positive.
3. Sole PASS Lane: only action code 20 (REVERSAL BUY) showed era-robust positive
   edge in both 2006-2015 (+0.61%) and 2016-2026 (+0.72%) eras. All other non-excluded
   setups clear to WATCH, ordered deterministically by an unvalidated tiebreak score.
"""

import json
import logging
import os
import re
import unicodedata
from datetime import datetime
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

_ALNUM_RE = re.compile(r"[^a-z0-9+-]")

logger = logging.getLogger(__name__)

# Every Unicode dash / minus variant TradingView (or a copy-paste) may emit.
_DASH_CODEPOINTS = {
    0x2212,
    0x2010,
    0x2011,
    0x2012,
    0x2013,
    0x2014,
    0x2015,
    0x2043,
    0xFE58,
    0xFE63,
    0xFF0D,
}


def normalize_number_str(val) -> str:
    """NFKC folds exotic spaces/compatibility forms; any Unicode dash/minus -> '-'."""
    s = unicodedata.normalize("NFKC", str(val))
    return "".join("-" if ord(ch) in _DASH_CODEPOINTS else ch for ch in s)


# ---------------------------------------------------------------------------
# 0. Measured Era-Robust Constants
# ---------------------------------------------------------------------------
# Provenance: 2016-2026 bar universe cut points (close >= $20).
EXT_MAX = 25.0       # Ext Pct vs MA200 >= 25% (era-robust hard exclusion: -1.78% / -1.00% 21d excess)
# Ext Z Self Relative (stock's own historical extension distribution, already exported
# by the indicator) >= 2.5 -> -0.62% vs +0.69% SIG for the rest, on the mega-cap subset.
# Not yet statistically significant at n=15 names, but correct sign where the absolute
# EXT_MAX threshold above was wrong-signed for this population -- self-relative context
# generalizes better than a cross-sectional price/extension cutoff for large-cap-only use.
EXT_Z_SELF_MAX = 2.5
P_RICH = 125.4       # Price 2/3 quantile (2016-2026 bars, close >= $20; measured threshold)
HV_HIGH = 35.9       # HV20 80th percentile (ann %; measured threshold)

# AT-MARKET R:R LANE -- the only rule in this system that passed a sector AND ticker breadth test.
# Measured with the indicator's own stop/target, path-accurate (stop checked before target, 21 bars),
# R relative to the same-day universe. Gate = in long zone AND at-market R:R >= X AND fade off:
#   - >= 2  n=39,740  +0.116R  4/4 eras  12/12 sectors  69.9% of 519 names  <- PASS lane
#   - >= 5  n= 3,884  +0.252R  4/4 eras  both ticker halves  68.3% of 156 names
# 6.0 is stronger still (+0.369R) but only 33 names reach n>=10, so its breadth is unverifiable and
# it is deliberately NOT used -- the same standard that rejected PRIME and code 20 for breadth.
# Win rate FALLS as the ratio rises (34% at >=2, 23% at >=5): the edge is payoff, not hit rate.
# User specification: R:R >= 1.5 is accepted for the PASS lane.
# Both thresholds now come from src/tracking/rr_config, so the desk, the ENTRY push gate, the
# screener and this triage step read ONE number. They were separate literals here (2.0 / 3.0),
# which meant a persisted setup_lane was tiered at 3.0 while every other surface showed 5.0 -- so
# a row at R:R 4 read as a non-strong lane everywhere except its own persisted column.
# The legacy env overrides still win when explicitly set.
_RR_PASS_ENV = os.getenv("RR_MKT_PASS")
_RR_STRONG_ENV = os.getenv("RR_MKT_STRONG")

# Module mirrors for existing importers. Read min_rr()/hi_rr() at the decision site below for the
# live value; these are the values as of import.
from src.tracking.rr_config import (  # noqa: E402
    STOP_ATR_MIN,   # noqa: F401  re-exported: the measured stop-width floor lives there now
    GREEN_RR,
    hi_rr,
    min_rr,
)

RR_MKT_PASS = float(_RR_PASS_ENV) if _RR_PASS_ENV else min_rr()
RR_MKT_STRONG = float(_RR_STRONG_ENV) if _RR_STRONG_ENV else hi_rr()

# The R:R band a triage row must clear to PASS, and the band that makes it the STRONG tier.
def rr_pass_floor() -> float:
    return float(_RR_PASS_ENV) if _RR_PASS_ENV else min_rr()


def rr_strong_floor() -> float:
    return float(_RR_STRONG_ENV) if _RR_STRONG_ENV else hi_rr()
# Set RR_LANE_ENABLED=0 to restore code-20-only PASS behaviour for an A/B comparison.
RR_LANE_ENABLED = os.getenv("RR_LANE_ENABLED", "1") not in ("0", "false", "False")

# Measured lanes, post-COVID (Mar-2020 to Jul-2026, 529 tickers, path-accurate 21 bars)
LANE_PRIORS = {
    "rr_at_market_lane_strong": (25.0, 0.13),
    "rr_at_market_lane": (30.0, 0.08),
    # R:R 1.5-2.0, in zone, fade off, 1.7M bars (full_v4_av2): +0.021R, 40.7% win, era 1 negative, 54% of tickers positive
    "rr_at_market_lane_marginal": (40.7, 0.02),
    "reversal_buy_lane": (45.0, 0.08),
    "oversold_lane": (51.0, 0.06),
    "quality_bottom_fish_lane": (54.0, 0.25),
    "rsi2_setup_lane": (61.0, 0.06),
}

# Same lanes split by the Signal Pack PB-funnel bit (32), measured on post-COVID onsets
# (Mar-2020 to Jul-2026, path-accurate 21 bars, R relative to the same-day universe):
# PB is positive and era-stable in BOTH R:R tiers (+0.089R / +0.193R all-era); no-PB is not
# (+0.030R / -0.005R era-unstable). PB is a reliable exclusion, R:R tier is not a substitute
# for it -- R:R 2-3 with PB (+0.072R) beats R:R >= 3 without PB (+0.030R). PB is NOT measured on
# code 20 / RSI2 / OVERSOLD, so those lanes deliberately fall back to LANE_PRIORS.
LANE_PRIORS_PB = {
    ("rr_at_market_lane", True): (34.4, 0.072),
    ("rr_at_market_lane", False): (31.7, -0.005),
    ("rr_at_market_lane_strong", True): (25.8, 0.151),
    ("rr_at_market_lane_strong", False): (22.8, 0.030),
}


def lane_prior(reason: Optional[str], pb: Optional[bool]) -> Optional[Tuple[float, float]]:
    """(win %, R) prior for a lane, split by the PB funnel bit when that split was measured.

    `pb` is the decoded pb_funnel (1.0/0.0/None). None means the scrape predates Signal Pack,
    so the PB split was never measured for that bar -> legacy LANE_PRIORS.
    """
    if pb is not None:
        hit = LANE_PRIORS_PB.get((reason, bool(pb)))
        if hit is not None:
            return hit
    return LANE_PRIORS.get(reason)


def _live_lane_label(lane: Optional[str]) -> str:
    """Lane measurement label from the live registry, so an alert never prints a hardcoded UNMEASURED."""
    try:
        from src.tracking.forward_log import lane_label
        return lane_label(str(lane or ""))
    except Exception:
        return "UNMEASURED"

LANE_TO_SETUP_LANE = {
    "rr_at_market_lane_strong": "RR_SETUP_STRONG",
    "rr_at_market_lane": "RR_SETUP",
    "rr_at_market_lane_marginal": "RR_SETUP",
    "reversal_buy_lane": "CODE20",
    "oversold_lane": "OVERSOLD",
    "quality_bottom_fish_lane": "QUALITY_BOTTOM_FISH",
    "oversold_knife_watch": "OVERSOLD",
    "rsi2_setup_lane": "RSI2",
    "rr_lane_no_pb": "RR_NO_PB",
    "rr_lane_tight_stop": "RR_TIGHT_STOP",
    "momentum_breakout_lane": "MOMENTUM_BREAKOUT",
    "coil_compression_lane": "COIL",
    "ma_reclaim_lane": "MA_RECLAIM",
    "stage4_bear_put_lane": "STAGE4_BEAR_PUT",
}


# ---------------------------------------------------------------------------
# 1. Data Window label mapping
# ---------------------------------------------------------------------------
# Keyed by TradingView indicator label strings. Substring match tolerates minor label drift.
_FIELD_LABELS = {
    "price": ("close",),
    "ma20": ("ma 20 fast", "ma 20",),
    "ma50": ("ma 50 mid", "ma 50",),
    "ma200": ("ma 200 slow", "ma 200",),
    "weinstein": ("weinstein ma 150", "weinstein",),
    # The Pine renamed these exports from "Buy Score"/"Sell Score" to
    # "Long Setup Score"/"Short Pressure Score" (lines 5971-5972). The old
    # labels are kept for pre-rename scrapes. CRITICAL: buy/sell are in
    # _CORE_FIELDS, so without the new label EVERY current scrape parses
    # buy/sell as None and the whole pipeline CUTs as bad_data.
    "buy": ("long setup score", "buy score",),
    "sell": ("short pressure score", "sell score",),
    "stage": ("context stage age pack", "stage age pack", "stage 1 base 2 up 3 top 4 down", "stage (1=", "stage 1 base", "stage 1"),
    "stage_age_bars": ("context stage age pack", "stage age bars", "stage age",),
    "long_zbot": ("long entry zone bot",),
    "long_ztop": ("long entry zone top",),
    "long_stop_loss": ("long stop loss", "conformal certified stop 14d",),
    "long_target": ("long target", "long target t1 waypoint",),
    "long_target_t1": ("long target t1 waypoint", "long target t1",),
    "long_entry": ("long entry",),
    "long_in_zone": ("long in zone",),
    "long_rr_valid": ("long rr valid", "long r:r valid",),
    "short_zbot": ("short entry zone bot",),
    "short_ztop": ("short entry zone top",),
    "short_stop_loss": ("short stop loss",),
    "short_target": ("short target", "short target t1 waypoint",),
    "short_target_t1": ("short target t1 waypoint", "short target t1",),
    "short_entry": ("short entry",),
    "short_in_zone": ("short in zone",),
    "short_rr_valid": ("short rr valid", "short r:r valid",),
    "entry_at_market": ("entry at market 0no 1l 2s 3both", "entry at market",),
    "rev_l": ("long rev zone",),
    "rev_s": ("short rev zone",),
    "ext_pct": ("ext pct vs ma200", "ext%", "ext pct"),
    "ext_z_self": ("ext z self relative", "ext z self",),
    "exhaustion": ("exhaustion gradient",),
    "regime": ("regime 0 hlt 1 ext 2 clmx 3 dist 4 dn 5 ign 6 sqz", "regime (", "regime 0 hlt"),
    # The Pine renamed this export from "Dir Prob Pct Above 50 Bull" to
    # "Evidence Bias Pct Above 50 Bull" (stateEvidenceBias shrunk toward 50 by rrHaircut).
    # The old label is kept for pre-rename scrapes. WITHOUT the new label, current
    # scrapes parse dir_prob as None -> win_prob/ev_r abstain, dir_ok can never be
    # True (TREND mode dies), and the RR-lane PASS can be mis-gated. The Pine's own
    # comments (line ~5961) say Evidence Bias has NO discriminating power in
    # path-accurate R:R — treat it as a single-name context input, never a ranker.
    "dir_prob": (
        "evidence bias pct above 50 bull",
        "evidence bias",
        "dir prob pct above 50 bull",
        "dir prob",
    ),
    "ignition_long": ("long ignition fresh breakout", "long ignition",),
    "bear_mask": ("bear warning mask",),
    "rev_mask": ("reversal pattern mask",),
    "weak_mask": ("weak level mask",),
    "bear_age": ("bear warning age",),
    "rev_age": ("reversal pattern age",),
    "weak_age": ("weak level age",),
    "action_long": ("action long code",),
    "action_short": ("action short code",),
    "mtf_long": ("mtf long aligned 0 to 3", "mtf long aligned",),
    "energy_state": ("energy state 3 exp 2 warm 1 sqz 0 dorm", "energy state",),
    "energy_ivrank": ("energy iv rank pct", "energy iv rank",),
    "energy_iv30": ("energy iv30 ann pct", "energy iv30 (ann %)", "energy iv30 ann %",),
    "iv_hv_spread": ("energy iv hv spread", "energy iv-hv spread", "energy iv-hv spread (ivs)"),
    "hv20": ("hv20 ann pct", "hv20 (ann %)", "hv20 ann %",),
    "adx": ("adx 14", "adx (14",),
    "di_plus": ("dmi di plus", "dmi +di"),
    "di_minus": ("dmi di minus", "dmi -di"),
    "rr_to_target": ("rr to target", "r:r to target"),
    "vp_poc": ("vp poc", "poc",),
    "vp_vah": ("vp vah", "vah",),
    "vp_val": ("vp val", "val",),
    "vp_hvn_above": ("vp hvn above",),
    "vp_hvn_below": ("vp hvn below",),
    "rvol": ("rvol vs avg", "rvol (vs avg)",),
    "sprint_ema": ("sprint line ema",),
    "hull_baseline": ("hull baseline hma", "hull baseline (hma 20)", "hull baseline hma 20", "hull baseline hwa 20",),
    "rsi2_protocol": ("rsi2 protocol version", "protocol version",),
    "rsi2_events_pack": ("rsi2 events pack", "events pack",),
    "rsi2_exit_fill": ("rsi2 exit fill",),
    "rsi2_net_r": ("rsi2 exit net r",),
    "rsi2_val": ("rsi2 rsi2", "rsi2",),
    "rsi2_atr14": ("rsi2 atr14",),
    "atr": ("rsi2 atr14", "atr 14", "atr14", "atr",),
    "avwap_support": ("avwap support",),
    "avwap_resistance": ("avwap resistance",),
    "pead_low": ("pead reaction low",),
    "hv20_low": ("hv20 low causal", "hv20 low",),
    "prev_ext_z": ("prev ext z", "prev_ext_z",),
    "golden_cross": ("golden cross",),
    "death_cross": ("death cross",),
    "zone0_long": ("zone 0 long",),
    "zone0_short": ("zone 0 short",),
    "avwap_resistance": ("avwap resistance",),
    "avwap_support": ("avwap support",),
    "exp_move_pct": ("exp move pct 21b", "exp move pct",),
    "z_volume": ("z volume",),
    "z_rsi": ("z rsi",),
    "z_velocity": ("z velocity",),
    "z_elasticity": ("z elasticity",),
    "trend_bars_up": ("trend bars up",),
    "buy_sigma_evidence": ("buy sigma evidence", "buy_sigma_evidence",),
    "sell_sigma_evidence": ("sell sigma evidence", "sell_sigma_evidence",),
    "zone_rr_flags": ("zone rr flags pack",),
    "signal_pack": ("signal pack",),
    "premove_pack": ("premove pack",),
    "darvas_box_top": ("darvas box top",),
    "buy_category_pack": ("buy category pack",),
    "sell_category_pack": ("sell category pack",),
    "long_rr_at_market": ("long rr at market",),
}

_BEAR_MASK_BITS = {
    1: "TOP",
    2: "RSI_CASCADE",
    4: "INTERNAL_WEAKNESS",
    8: "EXTREME_EXTENSION",
    16: "BEAR_WEAKNESS",
}

_REV_MASK_BITS = {
    1: "KEY_REV_BULL",
    2: "KEY_REV_BEAR",
    4: "SWEEP_BULL",
    8: "SWEEP_BEAR",
    16: "FAILSWEEP_BULL",
    32: "FAILSWEEP_BEAR",
    64: "TRAP_BULL",
    128: "TRAP_BEAR",
    256: "HIKKAKE_BULL",
    512: "HIKKAKE_BEAR",
    1024: "OOPS_BULL",
    2048: "OOPS_BEAR",
}

_WEAK_MASK_BITS = {1: "RESISTANCE_WEAKENED", 2: "SUPPORT_WEAKENED"}

# ACTION-state code enum (Row 8 Supreme cell)
_ACTION_CODES = {
    0: "NONE",
    1: "PRIME",
    2: "ACTION",
    3: "POWER MOVE",
    4: "POWER (EXT)",
    5: "LOW R:R",
    6: "ACCELERATION/BREAKDOWN",
    7: "EARLY",
    8: "WATCH",
    9: "FORMING",
    10: "WAIT",
    11: "EXTENDED",
    12: "STRETCHED",
    13: "VOLATILE",
    14: "COUNTER-TREND",
    15: "TOP/BOT WARNING",
    16: "BLOW-OFF/CAPITULATION",
    17: "PARABOLIC",
    18: "TOXIC RISK",
    19: "SCREEN BLOCK",
    20: "REVERSAL BUY",
    21: "CHASE",
}

_ACTION_ACTIONABLE_CODES = {1, 2, 3, 4}  # Codes 1-4 = CONFIRMED actionable entries (dropped 5)
_ACTION_HARD_CUT_CODES = {17, 18}         # Parabolic / Toxic risk hard cuts
_ACTION_SOFT_CAUTION_CODES = {11, 12, 13, 16, 19}  # Caution/demotion states


def decode_action(val: Optional[float]) -> Optional[str]:
    """Map an ACTION-state code number to its named state (None if absent)."""
    if val is None:
        return None
    return _ACTION_CODES.get(int(round(val)), "NONE")


def action_is_actionable(val: Optional[float]) -> bool:
    """True only for a CONFIRMED, triggered entry (codes 1-4)."""
    return val is not None and int(round(val)) in _ACTION_ACTIONABLE_CODES


_CORE_FIELDS = [
    "price",
    "ma20",
    "ma50",
    "ma200",
    "weinstein",
    "buy",
    "sell",
    "stage",
    "dir_prob",
    "regime",
    "ext_pct",
    "exhaustion",
    "rev_l",
    "rev_s",
]

_EMPTY_TOKENS = {"", "∅", "⌀", "none", "n/a", "na", "-", "—", "null", "nan"}


@lru_cache(maxsize=4096)
def _alnum_cached(s: str) -> str:
    return _ALNUM_RE.sub("", s.lower())


def _alnum(s: str) -> str:
    """Normalize a label for matching. Memoized: '_match_label' calls this for every raw key x every
    needle across two passes, so a single parse_data_window did ~20k regex substitutions and any
    historical replay was ~4ms/row. The label vocabulary is tiny and fixed, so caching is free.
    Behaviour is identical -- same regex, same casefold."""
    return _alnum_cached(str(s))


def _match_label(raw: dict, *needles) -> Optional[str]:
    # Pass 1: Exact match on normalized alphanumeric string (prevents key collisions)
    for key in raw:
        cleaned = _alnum(key)
        if any(_alnum(n) == cleaned for n in needles):
            return key
    # Pass 2: Substring match fallback for partial/extended labels
    for key in raw:
        cleaned = _alnum(key)
        if any(_alnum(n) in cleaned for n in needles):
            return key
    return None


def _num(val) -> Optional[float]:
    """Parse a Data Window cell to float, or None for empty/missing tokens."""
    if val is None:
        return None
    s = normalize_number_str(val).strip()
    if s.lower() in _EMPTY_TOKENS:
        return None
    s = s.replace("%", "").replace(",", "").replace(" ", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


_MASK_CLASS_FIELDS = frozenset({"bear_mask", "rev_mask", "weak_mask", "bear_age", "rev_age", "weak_age"})

_MAX_MASK = {
    "bear_mask": 31,
    "rev_mask": 4095,
    "weak_mask": 3,
    "bear_age": 9999,
    "rev_age": 9999,
    "weak_age": 9999,
}


def _num_mask(val, max_val: Optional[int] = None) -> Optional[float]:
    if val is None:
        return None
    s = normalize_number_str(val).strip()
    if s.lower() in _EMPTY_TOKENS:
        return None
    s = s.replace("%", "").replace(",", "").replace(" ", "")
    if not s:
        return None

    if "." in s:
        head, _, tail = s.rpartition(".")
        if all(ch == "0" for ch in tail):
            s = head
        else:
            return None

    s = s.replace(".", ",")
    candidates = [s.replace(",", "")]

    if max_val is not None:
        try:
            f = float(candidates[0])
        except ValueError:
            pass
        else:
            iv = int(f)
            if iv > max_val and iv > 0:
                stripped = candidates[0].rstrip("0")
                if stripped and stripped != candidates[0]:
                    candidates.append(stripped)

    for candidate in candidates:
        try:
            f = float(candidate)
        except ValueError:
            continue
        if f < 0 or not f.is_integer():
            continue
        if max_val is not None and int(f) > max_val:
            continue
        return f
    return None


def parse_data_window(raw: dict) -> Dict[str, Optional[float]]:
    """Key the Data Window by label and return a normalized field dict.

    Missing / empty cells become None (never 0). Unknown labels are ignored.
    """
    f = {}
    for field, needles in _FIELD_LABELS.items():
        val = None
        if field in raw:
            val = _num_mask(raw[field], _MAX_MASK.get(field)) if field in _MASK_CLASS_FIELDS else _num(raw[field])
        if val is None:
            for needle in needles:
                key = _match_label(raw, needle)
                if key is not None:
                    candidate = _num_mask(raw[key], _MAX_MASK.get(field)) if field in _MASK_CLASS_FIELDS else _num(raw[key])
                    if candidate is not None:
                        val = candidate
                        break
        f[field] = val

    # Ensure RSI2 parameters are saved when protocol-2 is active (only swapped into long_stop_loss/target if lane is RSI2)
    if f.get("rsi2_protocol") == 2.0 or f.get("rsi2_events_pack") is not None:
        rsi2_stop_key = _match_label(raw, "rsi2 fixed stop", "rsi2 stop")
        if rsi2_stop_key and raw.get(rsi2_stop_key) is not None:
            stop_v = _num(raw[rsi2_stop_key])
            if stop_v is not None:
                f["rsi2_fixed_stop"] = stop_v

        rsi2_target_key = _match_label(raw, "rsi2 fixed target", "rsi2 target")
        if rsi2_target_key and raw.get(rsi2_target_key) is not None:
            tgt_v = _num(raw[rsi2_target_key])
            if tgt_v is not None:
                f["rsi2_fixed_target"] = tgt_v

        rsi2_entry_key = _match_label(raw, "rsi2 entry or opening ceiling", "rsi2 entry")
        if rsi2_entry_key and raw.get(rsi2_entry_key) is not None:
            ent_v = _num(raw[rsi2_entry_key])
            if ent_v is not None:
                f["rsi2_entry"] = ent_v

    f["_rr_mkt_deliberately_absent"] = bool(raw.get("_rr_mkt_deliberately_absent"))

    # Unpack zone_rr_flags if present and individual flag fields are missing
    flags_pack = f.get("zone_rr_flags")
    if flags_pack is not None:
        m = int(round(flags_pack))
        if f.get("long_in_zone") is None:
            f["long_in_zone"] = 1.0 if (m & 1) else 0.0
        if f.get("short_in_zone") is None:
            f["short_in_zone"] = 1.0 if (m & 2) else 0.0
        if f.get("long_rr_valid") is None:
            f["long_rr_valid"] = 1.0 if (m & 4) else 0.0
        if f.get("short_rr_valid") is None:
            f["short_rr_valid"] = 1.0 if (m & 8) else 0.0

    # Unpack Context Stage Age Pack if present
    stage_pack_key = _match_label(raw, "context stage age pack", "stage age pack")
    if stage_pack_key and raw.get(stage_pack_key) is not None:
        try:
            sp = int(round(float(raw[stage_pack_key])))
            f["stage"] = float(sp % 8)
            f["stage_age_bars"] = float(sp // 8)
        except Exception:
            pass

    # Guard against 1-3 bar false Stage-4 blips on V-shaped recoveries (e.g. AMZN $255.39 > MA200 $247.81 near MA50 $256.62):
    # require genuine MA200, age <= 3, holding >= 0.99 * Weinstein MA150, and non-parabolic ext_z_self < EXT_Z_SELF_MAX.
    f["_has_real_ma200"] = 1.0 if f.get("ma200") is not None else 0.0
    _px_s, _m50_s, _m200_s, _w150_s = f.get("price"), f.get("ma50"), f.get("ma200"), f.get("weinstein")
    if (
        f.get("stage") == 4.0
        and (f.get("stage_age_bars") or 0.0) <= 3.0
        and _px_s and _m50_s and _m200_s
        and _px_s > _m200_s * 1.005
        and _m50_s > _m200_s * 1.005
        and _px_s >= _m50_s * 0.985
        and (_w150_s is None or _px_s >= _w150_s * 0.985)
        and (f.get("ext_z_self") or 0.0) < EXT_Z_SELF_MAX
    ):
        f["raw_pine_stage"] = 4.0
        f["stage"] = 2.0
        f["stage_reclaimed_above_ma200"] = 1.0

    # Decode RSI2 events pack if present
    events_pack = f.get("rsi2_events_pack")
    if events_pack is not None:
        ep = int(round(events_pack))
        f["rsi2_setup_event"] = bool(ep & 1)
        f["rsi2_armed_event"] = bool(ep & 2)
        f["rsi2_entry_event"] = bool(ep & 4)
        f["rsi2_has_exit_fill"] = bool(ep & 8)
        f["rsi2_recovery_event"] = bool(ep & 16)
        f["rsi2_exit_code"] = (ep >> 5) & 7
        f["rsi2_skip_code"] = (ep >> 8) & 3
        f["rsi2_state_code"] = (ep >> 10) & 7

    # Signal Pack bits: 1 strongBuy  2 strongSell  4 NOT-fade  8 isTopping  16 isBottoming
    # 32 PB funnel (the measured long-side gate; see LANE_PRIORS_PB).
    # BIT 2 IS INVERTED in the Pine ('not fadeZoneLong ? 4 : 0'), so bit2 == 0 means the fade /
    # DO NOT CHASE gate is ACTIVE. That state measures -0.038R era-stable, so it is an exclusion.
    # fade_long and pb_funnel both stay None when the column is absent (pre-2026-08-13 scrapes have
    # no Signal Pack): treating missing as "no fade" / "no PB" would silently promote the bars these
    # are meant to exclude, and would silently apply the no-PB priors to an unmeasured bar.
    sig_pack = f.get("signal_pack")
    if sig_pack is not None:
        m = int(round(sig_pack))
        f["strong_buy"] = 1.0 if (m & 1) else 0.0
        f["strong_sell"] = 1.0 if (m & 2) else 0.0
        f["fade_long"] = 0.0 if (m & 4) else 1.0
        f["is_topping"] = 1.0 if (m & 8) else 0.0
        f["is_bottoming"] = 1.0 if (m & 16) else 0.0
        f["pb_funnel"] = 1.0 if (m & 32) else 0.0
    else:
        f["fade_long"] = None
        f["pb_funnel"] = None

    return f


def _decode_mask(val: Optional[float], bits: Dict[int, str]) -> List[str]:
    if val is None:
        return []
    m = int(round(val))
    return [name for bit, name in sorted(bits.items()) if m & bit]


def decode_recency(f: Dict[str, Optional[float]]) -> Dict[str, Any]:
    return {
        "warnings_fresh": _decode_mask(f.get("bear_mask"), _BEAR_MASK_BITS),
        "warnings_age": f.get("bear_age"),
        "reversals_fresh": _decode_mask(f.get("rev_mask"), _REV_MASK_BITS),
        "reversals_age": f.get("rev_age"),
        "weak_levels": _decode_mask(f.get("weak_mask"), _WEAK_MASK_BITS),
        "weak_levels_age": f.get("weak_age"),
    }


# ---------------------------------------------------------------------------
# 2. Assess one side
# ---------------------------------------------------------------------------
def _assess_side(side: str, f: Dict[str, Optional[float]]) -> Dict[str, Any]:
    price = f["price"]
    act_code_val = f.get("action_long") if side == "long" else f.get("action_short")
    act_code = int(round(act_code_val)) if act_code_val is not None else 0

    if side == "long":
        score = f["buy"]
        rev = f["rev_l"]
        ign = f["ignition_long"] or 0.0
        zbot, ztop = f["long_zbot"], f["long_ztop"]
        tgt = f["long_target"]
        stop = f["long_stop_loss"]
        in_zone_exported = f.get("long_in_zone")
        ma_ok = f["ma50"] is not None and f["ma200"] is not None
        stack_ok = bool(ma_ok and price > f["ma50"] > f["ma200"] and price > f["weinstein"])
        dir_ok = (f["dir_prob"] or 0.0) > 55
        rev_ok = (rev or 0.0) >= 10 and int(round(f["stage"] or 0)) in (3, 4)
        ext_hostile = (f["ext_pct"] or 0.0) > 60
        in_zone = bool(in_zone_exported == 1) if in_zone_exported is not None else bool(zbot is not None and ztop is not None and zbot <= price <= ztop)
        missed = bool(zbot is not None and price > ztop)
        chased = bool(act_code == 21 or (missed and f["ma20"] is not None and price > f["ma20"]))
    else:  # short
        score = f["sell"]
        rev = f["rev_s"]
        ign = 0.0
        zbot, ztop = f["short_zbot"], f["short_ztop"]
        tgt = f["short_target"]
        stop = f["short_stop_loss"]
        in_zone_exported = f.get("short_in_zone")
        ma_ok = f["ma50"] is not None and f["ma200"] is not None
        stack_ok = bool(ma_ok and price < f["ma50"] < f["ma200"] and price < f["weinstein"])
        dir_ok = (f["dir_prob"] or 0.0) < 45
        rev_ok = (rev or 0.0) >= 10 and int(round(f["stage"] or 0)) in (1, 2)
        ext_hostile = (f["ext_pct"] or 0.0) < -60
        in_zone = bool(in_zone_exported == 1) if in_zone_exported is not None else bool(zbot is not None and ztop is not None and zbot <= price <= ztop)
        missed = bool(ztop is not None and price < zbot)
        chased = bool(act_code == 21 or (missed and f["ma20"] is not None and price < f["ma20"]))

    # Risk / reward, AT MARKET (reading the actual exported stop) -- never the zone-entry ratio.
    risk = reward = None
    if stop is not None and tgt is not None and price is not None:
        if side == "long":
            risk = price - stop
            reward = tgt - price
        else:
            risk = stop - price
            reward = price - tgt

    # Prefer the indicator's own at-market ratio on the long side so this can never drift from the
    # .pine's longRRatMkt; the recomputation is the fallback for pre-2026-08-13 scrapes.
    # Do not recompute rr when the injected RR@mkt was deliberately absent.
    if side == "long":
        exported_rr_mkt = f.get("long_rr_at_market")
        if exported_rr_mkt is not None:
            rr = exported_rr_mkt if exported_rr_mkt > 0 else None
        elif stop is not None and tgt is not None and price is not None and price > stop and tgt > price:
            rr = (reward / risk) if (risk is not None and risk > 0) else None
        else:
            rr = None
    else:
        rr = (reward / risk) if (risk is not None and risk > 0) else None

    # For strong momentum / stage-2 names above the entry zone, calculate momentum R:R with a tight structural stop
    tight_stop = None
    momentum_rr = None
    if side == "long" and tgt is not None and price is not None and tgt > price:
        zbot_val = zbot if (zbot is not None and zbot > 0) else None
        ztop_val = ztop if (ztop is not None and ztop > 0) else None
        ma20_val = f.get("ma20") if (f.get("ma20") is not None and f["ma20"] > 0) else None
        ma50_val = f.get("ma50") if (f.get("ma50") is not None and f["ma50"] > 0) else None
        atr_val = f.get("atr") or (price * 0.02)
        min_buf = max(0.75 * atr_val, price * 0.015)
        max_allowed_stop = round(price - min_buf, 2)

        # Breakout dynamic support (e.g. PWR above zone with rising 20 EMA)
        if ma20_val is not None and ma20_val < price and (ztop_val is None or ma20_val > ztop_val):
            tight_stop = round(min(ma20_val, max_allowed_stop), 2)
        elif zbot_val is not None and zbot_val < price:
            # Safely below support zone floor (never inside [zbot, ztop], e.g. META, QCOM)
            tight_stop = round(min(zbot_val - (0.25 * atr_val), price * 0.95, max_allowed_stop), 2)
        else:
            sups_below = [s for s in (zbot_val, ma20_val, ma50_val) if s is not None and s < price]
            if sups_below:
                tight_stop = round(min(max(sups_below) - (0.25 * atr_val), price * 0.95, max_allowed_stop), 2)
            else:
                tight_stop = round(price * 0.94, 2)
        if 0 < tight_stop < price:
            m_risk = price - tight_stop
            m_reward = tgt - price
            if m_risk > 0:
                momentum_rr = round(m_reward / m_risk, 3)

    # Dominant side attribution.
    # THE `side == ev_side` GUARD IS LOAD-BEARING -- do not flatten it. ev_r may only be computed for
    # the side the scores actually favour. Without it, a bar with Sell 90 > Buy 70 still produces
    # ev_r = 1.4 for the LONG side, which clears TIER_A_MIN_EV_R (0.5) and buys paid research on a
    # sell-dominant setup. The non-dominant side must return None so the EV gate ABSTAINS.
    # NO 'rr_to_target' FALLBACK. That field is exported as
    # `buyScore >= sellScore ? longRR : shortRR` -- the DOMINANT side's ratio, measured from the
    # ZONE entry, not at market. It overstates the at-market ratio on 93.7% of bars (median
    # +2.11 R; AMZN 2026-08-13 zone 4.12 vs at-market 0.59) and on a sell-dominant bar it is the
    # SHORT ratio entirely. Since it feeds ev_r -> TIER_A_MIN_EV_R, leaving rr as None is
    # correct: the EV gate then abstains instead of acting on the wrong side of the book.
    ev_side = "long" if ((f["buy"] or 0.0) >= (f["sell"] or 0.0)) else "short"

    # Mode selection
    if side == "long" and (f.get("rsi2_setup_event") or f.get("rsi2_armed_event")):
        mode = "RSI2_LONG"
    elif rev_ok or act_code == 20:
        mode = "REVERSION_" + side.upper()
    elif ign == 1:
        mode = "BREAKOUT_LONG"
    elif dir_ok and stack_ok and (score or 0.0) >= 65:
        mode = "TREND_" + side.upper()
    else:
        mode = "NONE"

    # Post-COVID: stop using Dir Prob and per-stock RSI2 stats for win_prob / ev_r (both measured no edge).
    # Replaced by empirical LANE_PRIORS assigned after triage decides.
    win_prob = None
    ev_r = None

    return {
        "side": side,
        "mode": mode,
        "triage": None,
        "reason": "no_setup" if mode == "NONE" else "setup",
        "score": score,
        "rev": rev,
        "rr": rr,
        "momentum_rr": momentum_rr,
        "tight_stop": tight_stop,
        "ev_r": ev_r,
        "win_prob": win_prob,
        "in_zone": in_zone,
        "missed": missed,
        "chased": chased,
        "flags": [],
        "stack_ok": stack_ok,
        "dir_ok": dir_ok,
        "act_code": act_code,
        "stop": stop,
        "target": tgt,
    }


# ---------------------------------------------------------------------------
# 3. Winner selection + soft flags
# ---------------------------------------------------------------------------
def _choose_winner(L: dict, S: dict, f: Dict[str, Optional[float]]) -> dict:
    # SHORT IS LEVELS-ONLY. Measured on 534 names with the engine's own short geometry: shorting
    # anything -0.084R in short zone -0.095R short R:R >= 2 -0.101R short-RR-valid -0.108R
    # (era-stable NEGATIVE, 24.7% win) Sell Score >= 96 -0.113R. Every tightening makes it WORSE,
    # which is the signature of a real negative edge rather than noise -- and the states the engine
    # rates highest are the worst ones. The short zone/stop/target stay in 'short_plan' because they
    # are honest resistance/support structure (useful for a long's target and for strike selection),
    # but a long candidate must win whenever one exists.
    if L["mode"] == "NONE" and S["mode"] == "NONE":
        buy = f["buy"] or 0.0
        sell = f["sell"] or 0.0
        stage = int(round(f.get("stage") or 0))
        # Structurally bullish setups (Weinstein Stage 1 Base, Stage 2 Advancing, Stage 5 Recovery,
        # or MTF long aligned, or holding above 200 SMA / within reach of 52w highs): LONG must win!
        is_structurally_bullish = (
            stage in (1, 2, 5)
            or (f.get("mtf_long") or 0.0) >= 1.0
            or (f.get("ext_pct") or 0.0) >= -10.0
        )
        has_long_plan = bool(L.get("stop") is not None and L.get("target") is not None)
        if has_long_plan or is_structurally_bullish or buy >= sell:
            W = L
        else:
            W = S
        W["mode"] = "NONE"
    else:
        candidates = [s for s in (L, S) if s["mode"] != "NONE"]
        long_candidates = [s for s in candidates if s["side"] == "long"]
        if long_candidates:
            W = max(long_candidates, key=lambda s: (s["act_code"] == 20, s["score"] or 0.0))
        else:
            W = max(candidates, key=lambda s: s["score"] or 0.0)
            W["flags"].append("short_levels_only")

    cs = W["side"]
    opp = (f["sell"] if cs == "long" else f["buy"]) or 0.0
    ext_pct = f["ext_pct"] or 0.0
    exhaustion = f["exhaustion"] or 0.0
    stage = int(round(f["stage"] or 0))
    regime = int(round(f["regime"] or 0))

    if cs == "long" and ext_pct >= 20 and exhaustion >= 0.3:
        W["flags"].append("exhaustion")
    if cs == "short" and ext_pct <= -20 and exhaustion >= 0.3:
        W["flags"].append("oversold")
    if opp >= 60:
        W["flags"].append("churn")
    if W["chased"]:
        W["flags"].append("chased")
    elif W["missed"]:
        W["flags"].append("pullback")
    if (cs == "long" and stage == 4) or (cs == "short" and stage == 2):
        W["flags"].append("stage_lag")
    if regime == 1:
        W["flags"].append("extended")
    if regime == 6:
        W["flags"].append("squeeze")

    return W


def tiebreak_score(rec: Dict[str, Any], f: Optional[Dict[str, Optional[float]]] = None) -> float:
    """Unvalidated tiebreak heuristic for deterministic WATCH candidate sorting.

    NOTE: Era-dependent (-0.02 pre-2016 vs +0.59 post-2016). Exists solely to make
    DEEP_RESEARCH_CAP selection deterministic, NOT as a proven predictor of alpha.
    """
    d = f if f is not None else rec
    price = d.get("price") or 0.0
    hv20 = d.get("hv20") or 0.0
    ext_pct = d.get("ext_pct") or 0.0
    ext_z = d.get("ext_z_self") or 0.0

    score = 0.0
    if price < P_RICH:
        score += 2.0
    if hv20 < HV_HIGH:
        score += 2.0
    score -= (ext_pct / 10.0)
    score -= ext_z
    return score


def _log_data_window_scrape(ticker: str, raw: dict, verdict: dict) -> None:
    try:
        log_dir = os.path.join("data", "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "data_window_scrapes.jsonl")
        from datetime import timezone
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker,
            "raw": raw,
            "verdict": {
                "triage": verdict.get("triage"),
                "mode": verdict.get("mode"),
                "reason": verdict.get("reason"),
                "chosen_side": verdict.get("chosen_side"),
                "action": verdict.get("action"),
            },
        }
        with open(log_file, "a", encoding="utf-8") as f_out:
            f_out.write(json.dumps(entry) + "\n")
    except Exception as e:
        logger.debug(f"Failed to log data window scrape: {e}")


# ---------------------------------------------------------------------------
# 4. Orchestrator
# ---------------------------------------------------------------------------
def run_data_window_filter(
    ticker: str, raw: dict, realvol_10d: Optional[float] = None, ret_10d: Optional[float] = None
) -> Dict[str, Any]:
    """Run the era-robust pre-filter for one ticker. Returns STEP 5 output dict."""
    f = parse_data_window(raw)

    is_proto2 = (f.get("rsi2_protocol") == 2.0) or (f.get("rsi2_events_pack") is not None)
    if is_proto2 and f.get("stage") is None:
        f["stage"] = 1.0  # default to Stage 1 basing for Protocol 2 setups without legacy stage

    # Young stock / IPO fallback: if MA200 or Weinstein MA150 don't exist yet because stock has < 200 bars,
    # proxy with MA50 so young setups are not falsely cut as 'bad_data'.
    baseline_ma = f.get("ma50") or f.get("ma20")
    if baseline_ma is not None:
        if f.get("ma50") is None:
            f["ma50"] = baseline_ma
        if f.get("ma200") is None:
            f["ma200"] = baseline_ma
        if f.get("weinstein") is None:
            f["weinstein"] = baseline_ma
        if f.get("ext_pct") is None and f.get("price"):
            try:
                f["ext_pct"] = (float(f["price"]) - float(baseline_ma)) / float(baseline_ma) * 100.0
            except Exception:
                pass

    core_fields_to_check = [fld for fld in _CORE_FIELDS if not (is_proto2 and fld == "stage")]
    if any(f.get(field) is None for field in core_fields_to_check):
        logger.info(f"[{ticker}] Data Window pre-filter: CUT (bad_data) — missing core field")
        verdict = {
            "ticker": ticker,
            "chosen_side": None,
            "mode": "NONE",
            "triage": "CUT",
            "reason": "bad_data",
            "conviction": None,
            "rev": None,
            "rr": None,
            "ev_r": None,
            "win_prob": None,
            "in_zone": None,
            "missed": None,
            "dir_prob": f.get("dir_prob"),
            "regime": f.get("regime"),
            "flags": [],
            "long_plan": _plan(f, "long"),
            "short_plan": _plan(f, "short"),
            "recency": decode_recency(f),
            "action_long": decode_action(f.get("action_long")),
            "action_short": decode_action(f.get("action_short")),
            "action": None,
            "action_actionable": False,
            "mtf_long": f.get("mtf_long"),
            "mtf_short": None,
            "realvol_10d": realvol_10d,
            "ret_10d": ret_10d,
            "ext_pct": f.get("ext_pct"),
            "rank_model_score": None,
            "bad_data": True,
            "triggers": None,
            "setup_lane": None,
            "lane_label": "CUT",
            "is_measured": False,
        }
        _log_data_window_scrape(ticker, raw, verdict)
        return verdict

    L = _assess_side("long", f)
    S = _assess_side("short", f)
    W = _choose_winner(L, S, f)

    price = f["price"]
    ext_pct = f["ext_pct"] or 0.0
    hv20 = f["hv20"] or 0.0
    stage = int(round(f["stage"] or 0))
    act_code = W["act_code"]

    # CUT MEANS "NO TRADE OF ANY KIND IS CONSTRUCTIBLE" -- it drops the name from the pipeline
    # entirely, so it is reserved for absurd/unbuildable states, NOT for merely negative ones.
    ext_z_self = f.get("ext_z_self") or 0.0
    rr_mkt = W["rr"]
    fade_long = f.get("fade_long")
    # No fresh LONG entry, but the name stays alive for a structure read. Missing Signal Pack fails closed.
    no_fresh_long = (fade_long == 1.0) or (fade_long is None) or (ext_z_self >= EXT_Z_SELF_MAX) or (act_code == 17)
    is_rsi2_setup = bool(
        W.get("mode") == "RSI2_LONG"
        or f.get("rsi2_setup_event")
        or f.get("rsi2_armed_event")
    )

    if act_code == 18:
        triage, reason = "CUT", "toxic_geometry"       # stop inside the noise floor: unbuildable
    elif stage == 0 and not is_rsi2_setup:
        triage, reason = "CUT", "warmup_stage_0"       # no history: nothing is computable
    elif W["target"] is None and W["chased"] and not is_rsi2_setup:
        # Per D2: chasing without target is no longer a CUT; clears to WATCH
        triage, reason = "WATCH", "chasing_without_target"
    # Code 20 (REVERSAL BUY): requires at-market R:R >= 2.0 per Phase 6
    elif act_code == 20 and rr_mkt is not None and rr_mkt >= rr_pass_floor():
        triage = "PASS"
        reason = "reversal_buy_lane"
    # THE BREADTH-VERIFIED LANE. Mirrors the chart's slate/teal callout exactly: in long zone AND
    # at-market R:R >= 2 AND fade off. PASS lanes require B1: the five-condition composite count >= 3
    # (Pine R:R >= 3, Ext Z < 0, PB funnel, IV rank > 80, HV20 below the universe median — see b1_label.py).
    elif (
        RR_LANE_ENABLED
        and W["side"] == "long"
        and not no_fresh_long
        and W["in_zone"]
        and rr_mkt is not None
        and rr_mkt >= rr_pass_floor()
        and act_code not in _ACTION_SOFT_CAUTION_CODES
    ):
        from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow
        gate_in = gate_inputs_from_datawindow(f)
        gate_ok, gate_reasons = is_actionable(gate_in, W)

        if gate_ok:
            triage = "PASS"
            reason = ("rr_at_market_lane_strong" if rr_mkt >= rr_strong_floor()
                      else "rr_at_market_lane" if rr_mkt >= GREEN_RR else "rr_at_market_lane_marginal")
        else:
            is_pb = bool(gate_in.get("signal_pack") and (int(round(float(gate_in["signal_pack"]))) & 32))
            has_tight_stop = any("stop width" in str(r).lower() for r in gate_reasons)
            non_stop_reasons = [r for r in gate_reasons if "stop width" not in str(r).lower()]
            atr_w = float(f.get("atr") or f.get("rsi2_atr14") or 0.0)
            # Pine exports Zone_Bot - 0.50*ATR on 99.5% of bars, so "stop width" fires alongside or without "not PB funnel".
            # Compute the dynamic structural/vol-regime stop first so both PB and Stage-2 RR_NO_PB lanes evaluate cleanly.
            dyn_rr_ok = False
            if has_tight_stop and atr_w > 0 and price and W.get("target") and W["target"] > price:
                from src.tracking.trade_rules import compute_dynamic_stop
                dyn = compute_dynamic_stop(
                    entry=price, atr=atr_w, side="LONG", horizon="SWING",
                    dw=f, lane=W.get("mode"), zone_low=float(f.get("long_zbot") or 0.0),
                    pine_stop=float(W.get("stop") or 0.0), close_only=True,
                )
                w_stop = dyn["stop"]
                w_rr = (W["target"] - price) / (price - w_stop) if price > w_stop else 0.0
                if w_rr >= rr_pass_floor() or (dyn["prefer_spread"] and w_rr >= max(1.25, rr_pass_floor() - 0.25)):
                    W["stop"] = w_stop
                    W["stop_basis"] = dyn["basis"]
                    W["close_only_stop"] = True
                    f["long_stop_loss"] = w_stop
                    W["rr"] = round(w_rr, 2)
                    dyn_rr_ok = True
                    if not non_stop_reasons:
                        triage = "PASS"
                        reason = "rr_at_market_lane_strong" if w_rr >= rr_strong_floor() else "rr_at_market_lane"
                        gate_ok = True
            if not gate_ok:
                reason = "rr_lane_no_pb" if not is_pb else "rr_lane_tight_stop"
                # Empirical pattern lab (n=48): RR_NO_PB expressed as defined-risk BULL_CALL_SPREAD averaged +1.06R/trade;
                # unlock Deep Research when PB bit is the ONLY remaining miss (after dynamic stop check) in Stage 2 / TREND_LONG.
                only_missing_pb = (
                    (list(gate_reasons) == ["not PB funnel"] or (dyn_rr_ok and non_stop_reasons == ["not PB funnel"]))
                    and (stage == 2 or W.get("mode") == "TREND_LONG")
                )
                if only_missing_pb:
                    triage = "PASS"
                elif is_rsi2_setup and not no_fresh_long:
                    # Never let a missing PB bit on the R:R branch shadow a valid RSI2 PASS setup (e.g. BLK)!
                    triage = "PASS"
                    reason = "rsi2_setup_lane"
                else:
                    triage = "WATCH"
    # Stage-4 defined-risk BEAR_PUT_SPREAD lane (80.8% live win rate, 21W/5L in SPY <= 20 EMA):
    # auto-promote to PASS ONLY when Stage == 4 and SPY <= 20 EMA (never naked short shares).
    elif (
        W["side"] == "short"
        and act_code != 18
        and W["in_zone"]
        and rr_mkt is not None
        and rr_mkt >= rr_pass_floor()
        and W["stop"] is not None
        and W["target"] is not None
        and W["stop"] > price > W["target"] > 0
    ):
        _spy_above = raw.get("spy_above_ema20")
        if _spy_above is None and not os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from src.ui.services.opportunity_service import _spy_above_ema20
                _spy_above = _spy_above_ema20()
            except Exception:
                _spy_above = None
        if stage == 4 and _spy_above is False:
            triage = "PASS"
            reason = "stage4_bear_put_lane"
        else:
            triage = "WATCH"
            reason = "short_shadow_watch"
    # RSI2 branch ranked below at-market R:R lane; requires not no_fresh_long per Phase 6
    elif is_rsi2_setup and not no_fresh_long:
        triage = "PASS"
        reason = "rsi2_setup_lane"
    # OVERSOLD / QUALITY_BOTTOM_FISH branch: separate oversold quality compounders from broken Stage-4 knives
    elif (
        W["side"] == "long"
        and ext_z_self <= -1.8
        and act_code != 18
        and W["stop"] is not None
        and W["target"] is not None
        and W["stop"] < price < W["target"]
    ):
        atr_val = f.get("atr") or f.get("rsi2_atr14") or 0.0
        # If stop is an ancient/detached outlier (> 2.5 ATR or > 25% below price), clamp to tight_stop or noise floor
        if atr_val > 0 and ((price - W["stop"]) > 2.5 * atr_val or W["stop"] < price * 0.75):
            if W.get("tight_stop") and 0 < W["tight_stop"] < price:
                W["stop"] = W["tight_stop"]
                f["long_stop_loss"] = W["tight_stop"]
            else:
                W["stop"] = round(price - STOP_ATR_MIN * atr_val, 2)
                f["long_stop_loss"] = W["stop"]

        ma200_v = f.get("ma200") or 0.0
        tk_u = str(ticker or "").upper().strip()
        is_quality_anchor = (
            stage in (1, 2, 5)
            or (ma200_v > 0 and price >= 0.90 * ma200_v and stage != 4)
            or tk_u in ("GOOGL", "GOOG", "AMZN", "MSFT", "AAPL", "NVDA", "META", "BRK.B")
        )
        try:
            open_v = float(str(raw.get("open") or raw.get("Open") or "").replace(",", "").replace("$", "").strip())
        except (TypeError, ValueError):
            open_v = None
        mkt_flush = bool(f.get("regime") in (-1, 0, 2) or no_fresh_long)
        green_stabilize = bool(open_v is None or price >= open_v)

        if is_quality_anchor and (mkt_flush or green_stabilize):
            # Give quality bottom-fish at least max(1.25x ATR, 3%) breathing room when R:R still >= 1.0
            bf_floor = round(price - max(1.25 * atr_val, price * 0.03), 2) if atr_val > 0 else W["stop"]
            if 0 < bf_floor < W["stop"] and (W["target"] - price) / max(0.01, price - bf_floor) >= 1.0:
                W["stop"] = bf_floor
                f["long_stop_loss"] = bf_floor
            m_risk = price - W["stop"]
            m_reward = W["target"] - price
            eff_rr = (m_reward / m_risk) if m_risk > 0 else 0.0
            if eff_rr >= 1.0:
                triage = "PASS"
                reason = "quality_bottom_fish_lane"
            else:
                triage = "WATCH"
                reason = "oversold_no_room"
        else:
            triage = "WATCH"
            reason = "oversold_knife_watch"
    # C1/C2: MOMENTUM_BREAKOUT lane (UNMEASURED) for stage-2 names above the zone
    elif (
        W["side"] == "long"
        and stage == 2
        and price is not None
        and (
            (f.get("long_ztop") is not None and price > f["long_ztop"])
            or bool(W.get("chased"))
        )
        and fade_long != 1.0
        and ext_z_self < EXT_Z_SELF_MAX
        and W.get("momentum_rr") is not None
        and W["momentum_rr"] >= 2.0
        and W.get("tight_stop") is not None
        and 0 < W["tight_stop"] < price
        and W.get("target") is not None
        and W["target"] > price
    ):
        triage = "WATCH"
        reason = "momentum_breakout_lane"
        # WATCH-plus with real stop/target and live limit price
        W["stop"] = W["tight_stop"]
        f["long_stop_loss"] = W["tight_stop"]
        f["long_entry"] = price
        W["rr"] = W["momentum_rr"]
    # D1: COIL detector (empirical pattern lab n=190: COIL + TREND_LONG averaged +1.08R on BULL_CALL_SPREAD)
    elif (
        W["side"] == "long"
        and stage in (1, 2)
        and (
            (f.get("energy_ivrank") is not None and float(f.get("energy_ivrank") or 0) <= 25.0)
            or (f.get("energy_state") in (0, 1))
            or str(raw.get("HV20 Low (Stagnation Flag)", "0")) == "1"
            or str(raw.get("HV20 Low Causal (Stagnation Flag)", "0")) == "1"
            or bool(raw.get("_is_active_bb_kc_squeeze"))
        )
    ):
        coil_neg_ev = False
        try:
            from src.tracking.forward_log import get_lane_measurement
            coil_neg_ev = get_lane_measurement("COIL").get("status") == "MEASURED_NEGATIVE"
        except Exception:
            coil_neg_ev = False
        coil_rr_ok = (
            not coil_neg_ev
            and stage == 2 and W.get("mode") == "TREND_LONG"
            and price is not None and W.get("stop") is not None and W.get("target") is not None
            and 0 < W["stop"] < price < W["target"]
            and (W["target"] - price) / (price - W["stop"]) >= 1.5
        )
        triage = "PASS" if coil_rr_ok else "WATCH"
        reason = "coil_compression_lane"
    # D2: V-Recovery MA50 / MA150 Reclaim above genuine rising MA200 (excludes <200-bar IPOs where MA200==MA50,
    # excludes <-6% 10d waterfall knives breaking DOWN through MA50, and requires >=2% upside room to target!)
    elif (
        W["side"] == "long"
        and stage in (1, 2)
        and f.get("_has_real_ma200") == 1.0
        and price is not None
        and f.get("ma200") is not None and f.get("ma50") is not None
        and float(f["ma50"]) > float(f["ma200"]) * 1.005
        and price > float(f["ma200"]) * 1.005
        and 0.985 * float(f["ma50"]) <= price <= 1.035 * float(f["ma50"])
        and (ret_10d is None or float(ret_10d) >= -6.0)
        and (W.get("target") is not None and float(W["target"]) >= price * 1.02)
        and fade_long != 1.0
    ):
        triage = "WATCH"
        reason = "ma_reclaim_lane"
        atr_est = float(f.get("rsi2_atr14") or raw.get("RSI2 ATR14") or (price * 0.028))
        stp_r = float(W.get("stop") or f.get("long_stop_loss") or round(float(f["ma200"]) - 0.25 * atr_est, 2))
        if f.get("long_zbot") is None or f.get("long_ztop") is None:
            anchor_hi = round(min(price, max(float(f["ma50"]), price - 0.05 * atr_est)), 2)
            anchor_lo = round(max(stp_r + max(0.75 * atr_est, 0.015 * price), anchor_hi - 0.35 * atr_est), 2)
            if stp_r < anchor_lo <= anchor_hi:
                f["long_zbot"], f["long_ztop"] = anchor_lo, anchor_hi
    elif no_fresh_long:
        # Negative for BUYING, but not unbuildable -- and measurably the best premium-SELLING state.
        triage = "WATCH"
        reason = "structure_only_no_fresh_long"
    else:
        # All other non-excluded setups clear to WATCH
        triage = "WATCH"
        reason = W["reason"] if W["reason"] != "setup" else "constructible_watch"

    # Soft demotions / caution flags
    flags = list(W["flags"])
    prev_ez = f.get("prev_ext_z")
    if prev_ez is not None and prev_ez > -2.0 and ext_z_self <= -2.0:
        flags.append("oversold_first_bar")
    if act_code in _ACTION_SOFT_CAUTION_CODES:
        flags.append("soft_caution_action")
    if fade_long == 1.0:
        flags.append("fade_do_not_chase")
    if ext_z_self >= EXT_Z_SELF_MAX:
        flags.append("extreme_extension_self_relative")
    if act_code == 17:
        flags.append("parabolic")
    if (f.get("ext_z_self") or 0.0) >= 1.5:
        flags.append("ext_z_self_elevated")
    if ret_10d is not None and ret_10d >= 12.9:
        flags.append("hot_10d_return")
    if realvol_10d is not None and realvol_10d >= 42.8:
        flags.append("hot_10d_volatility")
    if price >= P_RICH and hv20 >= HV_HIGH:
        flags.append("rich_high_volatility")

    # STRUCTURE READ -- what the context supports when a fresh long is off the table. Direction and
    # "will price reach a level" are ORTHOGONAL questions answered by different fields: the zone /
    # Rev Zone / stage terms that carry the long edge are noise for the touch question, while Ext Z
    # and IV rank -- flat for direction -- are the two that carry it (bible §17.2). Strike rules in
    # Exp Move Pct 21b, never a fixed %OTM: at a fixed distance a high IV rank makes assignment
    # MORE likely (24.3% vs 20.9% at 10% OTM) but LESS likely per unit of expected move (15.6% vs
    # 23.9% at 1.5x). This is timing/strike guidance only -- §17.5 shows the overlay's expectancy is
    # NOT established (it needs real option prices), so never present it as free income.
    iv_rank = f.get("energy_ivrank")
    exp_move = f.get("exp_move_pct")
    premium_rich = iv_rank is not None and iv_rank >= 80
    structure = None
    if no_fresh_long:
        # Extended / faded: the widest measured margin on the CALL side.
        structure = "call_credit_or_covered_call" if premium_rich else "call_side_no_fresh_long"
    elif ext_z_self <= -1.5 or (W["rev"] or 0.0) >= 10:
        # Washed out: put side, and P(DN touch) < P(UP touch) at every distance (30.2% vs 38.2%).
        structure = "cash_secured_put_or_put_credit" if premium_rich else "put_side_watch"
    elif premium_rich and (W["chased"] or W["missed"] or (rr_mkt is not None and rr_mkt < rr_pass_floor())):
        # Rich premium on a dead-geometry / chased bar: call credit or covered call
        structure = "call_credit_or_covered_call"
    elif iv_rank is not None and iv_rank <= 20:
        structure = "debit_long_premium_cheap"

    structure_strikes = None
    if structure is not None and exp_move and price:
        # 1.25x / 1.5x ExpMove: the two rungs whose touch odds are tabulated in bible §17.1.
        structure_strikes = {
            "call_1_25x": round(price * (1 + exp_move * 1.25 / 100.0), 2),
            "call_1_50x": round(price * (1 + exp_move * 1.50 / 100.0), 2),
            "put_1_25x": round(price * (1 - exp_move * 1.25 / 100.0), 2),
            "put_1_50x": round(price * (1 - exp_move * 1.50 / 100.0), 2),
        }

    conviction = W["score"]
    if triage == "PASS":
        conviction_str = "HIGH" if ((W["rev"] or 0.0) >= 10 or is_rsi2_setup) else "MED"
    else:
        conviction_str = "HIGH" if (conviction or 0.0) >= 75 else ("MED" if (conviction or 0.0) >= 50 else "LOW")

    bar_date = raw.get("bar_date") or raw.get("time") or raw.get("Time") or raw.get("Date")

    # LightGBM rank model removed; the column stays for schema compatibility.
    rank_model_score = None

    # Assign post-COVID empirical priors for PASS lanes; None for WATCH/CUT.
    # PB-split where the split was measured (R:R lanes with a Signal Pack), legacy otherwise.
    pb_prior = lane_prior(reason, f.get("pb_funnel")) if triage == "PASS" else None
    if pb_prior is not None:
        win_prob, ev_r = pb_prior
    else:
        win_prob, ev_r = None, None

    setup_lane = LANE_TO_SETUP_LANE.get(reason) or ("WATCH_SHADOW" if triage == "WATCH" else None)


    if setup_lane == "RSI2":
        if f.get("rsi2_fixed_stop") is not None:
            f["long_stop_loss"] = f["rsi2_fixed_stop"]
        if f.get("rsi2_fixed_target") is not None:
            f["long_target"] = f["rsi2_fixed_target"]
        if f.get("rsi2_entry") is not None:
            f["long_entry"] = f["rsi2_entry"]

    verdict = {
        "ticker": ticker,
        "bar_date": str(bar_date) if bar_date is not None else None,
        "chosen_side": W["side"],
        "mode": W["mode"],
        "triage": triage,
        "reason": reason,
        "setup_lane": setup_lane,
        "conviction": conviction,
        "conviction_str": conviction_str,
        "rev": W["rev"],
        "rr": W["rr"],
        "ev_r": ev_r,
        "win_prob": win_prob,
        "lane_prior_win": win_prob,
        "lane_prior_ev": ev_r,
        "in_zone": W["in_zone"],
        "missed": W["missed"],
        "dir_prob": f["dir_prob"],
        "stage": stage,
        "regime": f["regime"],
        "flags": flags,
        "long_plan": _plan(f, "long", lane=setup_lane),
        "short_plan": _plan(f, "short", lane=setup_lane),
        "recency": decode_recency(f),
        "action_long": decode_action(f.get("action_long")),
        "action_short": decode_action(f.get("action_short")),
        "action": decode_action(f.get("action_long") if W["side"] == "long" else f.get("action_short")),
        "action_actionable": action_is_actionable(f.get("action_long") if W["side"] == "long" else f.get("action_short")),
        "mtf_long": f.get("mtf_long"),
        "mtf_short": None,
        "realvol_10d": realvol_10d,
        "ret_10d": ret_10d,
        "ext_pct": f.get("ext_pct"),
        "tiebreak": tiebreak_score(W, f),
        "rank_model_score": rank_model_score,
        "bad_data": False,
        # Structure read (see the note above): no_fresh_long says "do not BUY here", which is not
        # the same as "no trade". Consumers should read these instead of re-deriving them.
        "no_fresh_long": no_fresh_long,
        "fade_long": f.get("fade_long"),
        "pb_funnel": f.get("pb_funnel"),
        "long_bot": f.get("long_zbot"),
        "long_top": f.get("long_ztop"),
        "structure": structure,
        "structure_strikes": structure_strikes,
        "iv_rank": iv_rank,
        "exp_move_pct": exp_move,
        "rr_at_market": f.get("long_rr_at_market"),
        "momentum_rr": W.get("momentum_rr"),
        "tight_stop": W.get("tight_stop"),
        "protocol_version": int(f["rsi2_protocol"]) if f.get("rsi2_protocol") is not None else 1,
        "rsi2_events_pack": int(f["rsi2_events_pack"]) if f.get("rsi2_events_pack") is not None else None,
        "rsi2_setup_event": f.get("rsi2_setup_event", False),
        "rsi2_armed_event": f.get("rsi2_armed_event", False),
        "cut_reason": reason if triage == "CUT" else None,
        "cut_spot": price if triage == "CUT" else None,
        "is_measured": bool(triage == "PASS"),
        "lane_label": "MEASURED" if triage == "PASS" else _live_lane_label(setup_lane),
    }

    # Attach human-readable Structural Posture, exact Unlock Trigger, & 10-year Measured Vehicle routing
    # so UI dossiers never render a cryptic `Lane / Mode: NONE` between single-bar Pine signals.
    m20, m50, m200 = f.get("ma20"), f.get("ma50"), f.get("ma200")
    if price and m200:
        if price > m200 and m50 and price >= m50:
            if m20 and price >= m20:
                posture = f"Stage-{stage} Advancing · Above 20 EMA (${m20:.2f}), 50 SMA (${m50:.2f}) & 200 SMA (${m200:.2f})"
            else:
                m20_s = f" · 20 EMA ${m20:.2f} overhead" if m20 else ""
                posture = f"MA50 Reclaim · Above 50 SMA (${m50:.2f}) & 200 SMA (${m200:.2f}){m20_s}"
        elif price > m200:
            m50_s = f" · Below 50 SMA (${m50:.2f})" if m50 else ""
            posture = f"Pullback Above 200 SMA (${m200:.2f}){m50_s}"
        else:
            posture = f"Below 200 SMA (${m200:.2f}) · Stage-{stage} Repair / Downtrend"
    else:
        posture = f"Stage {stage}"

    lp_z = verdict["long_plan"]["zone"]
    if W["side"] == "short":
        sp_z = verdict["short_plan"]["zone"]
        unlock = (f"Rally into short zone ${sp_z[0]:.2f}–${sp_z[1]:.2f} while SPY <= 20 EMA"
                  if sp_z[0] and sp_z[1] else "Fade rally into falling 20 EMA via Bear Put Spread")
    elif triage == "PASS":
        unlock = (f"Actionable now in zone ${lp_z[0]:.2f}–${lp_z[1]:.2f} ({W['rr']:.2f}R)"
                  if lp_z[0] and lp_z[1] and W.get("rr") else "Actionable setup active")
    elif m20 and price and price < m20 and lp_z[0] and lp_z[1]:
        unlock = f"Reclaim 20 EMA ${m20:.2f} on RVOL >= 1.2x OR scale pullback ${lp_z[0]:.2f}–${lp_z[1]:.2f}"
    elif m20 and price and price < m20:
        unlock = f"Daily close > 20 EMA ${m20:.2f} (or >=2.0R pullback toward 200 SMA ${m200:.2f})" if m200 else f"Close > 20 EMA ${m20:.2f}"
    elif lp_z[0] and lp_z[1]:
        unlock = f"Pullback into limit zone ${lp_z[0]:.2f}–${lp_z[1]:.2f} (stop ${verdict['long_plan']['stop']:.2f})" if verdict["long_plan"].get("stop") else f"Pullback into ${lp_z[0]:.2f}–${lp_z[1]:.2f}"
    else:
        unlock = "Await >=2.0R pullback to support or 20d high breakout"

    # Strict False-Positive Guards on `recommended_vehicle`:
    #   - Never recommend a bullish trade vehicle on a CUT ticker, an overextended `no_fresh_long` bar, or an unwashed Stage-4 downtrend!
    #   - Never recommend `CSP_THETA` unless SPY > 20 EMA (`SPY Above 20 EMA (Swing Gate) == 1`)!
    spy_gate_raw = raw.get("SPY Above 20 EMA (Swing Gate)")
    spy_bull_dw = (float(spy_gate_raw) >= 1.0) if spy_gate_raw is not None else None
    sym_up = str(ticker or "").upper().strip()
    if triage == "CUT":
        rec_veh = "STAND_ASIDE"
        veh_badge = "CUT — NO TRADE"
    elif sym_up in ("SPY", "QQQ", "IWM", "SMH", "DIA"):
        rec_veh = "INDEX_0DTE_CONDOR"
        veh_badge = None
    elif W["side"] == "short" or (stage == 4 and setup_lane not in ("CODE20", "OVERSOLD")):
        if spy_bull_dw is False:
            rec_veh = "BEAR_PUT_SPREAD"
            veh_badge = None
        else:
            rec_veh = "STAND_ASIDE"
            veh_badge = "STAGE-4 DOWNTREND — NO LONG"
    elif no_fresh_long:
        rec_veh = "STAND_ASIDE"
        veh_badge = "FADED / EXTENDED — DO NOT CHASE"
    elif iv_rank is not None and float(iv_rank) < 45.0:
        rec_veh = "BULL_CALL_SPREAD"
        veh_badge = None
    elif spy_bull_dw is True and iv_rank is not None and float(iv_rank) >= 40.0 and stage in (1, 2):
        rec_veh = "CSP_THETA"
        veh_badge = None
    else:
        rec_veh = "LAYERED_ENTRY"
        veh_badge = None
    if veh_badge is None:
        try:
            from src.tracking.forward_log import measurement_badge
            veh_badge = measurement_badge(rec_veh)
        except Exception:
            veh_badge = "MEASURED"

    verdict["structural_posture"] = posture
    verdict["unlock_trigger"] = unlock
    verdict["recommended_vehicle"] = rec_veh
    verdict["vehicle_badge"] = veh_badge

    # Buy-Trigger Gap Engine: compute how far the current bar is from each
    # actionable state.  Feature-flagged via TRIGGERS_ENABLED env.
    try:
        from src.logic.trigger_gaps import compute_triggers
        verdict["triggers"] = compute_triggers(f)
    except Exception:
        verdict["triggers"] = None

    if reason == "coil_compression_lane":
        verdict["triggers"] = verdict.get("triggers") or {}
        verdict["triggers"].update({
            "range_high_break": f.get("darvas_box_top") or f.get("avwap_resistance") or (round(price * 1.02, 2) if price else None),
            "volume_pace": "1.5x avg volume",
            "squeeze_release": True,
        })

    if reason in ("momentum_breakout_lane", "coil_compression_lane"):
        try:
            from src.tracking.forward_log import record_forward_observation
            if reason == "momentum_breakout_lane":
                record_forward_observation("MOMENTUM_BREAKOUT", ticker, {
                    "price": price,
                    "tight_stop": W.get("tight_stop"),
                    "target": W.get("target"),
                    "momentum_rr": W.get("momentum_rr"),
                })
            elif reason == "coil_compression_lane":
                record_forward_observation("COIL", ticker, {
                    "price": price,
                    "iv_rank": iv_rank,
                    "stage": stage,
                })
        except Exception:
            pass

    _log_data_window_scrape(ticker, raw, verdict)
    return verdict


def _plan(f: Dict[str, Optional[float]], side: str, lane: Optional[str] = None) -> Dict[str, Any]:
    from src.tracking.trade_rules import compute_dynamic_stop

    atr_v = f.get("atr") or f.get("rsi2_atr14")
    px = f.get("price")
    if side == "long":
        out: Dict[str, Any] = {
            "zone": [f["long_zbot"], f["long_ztop"]],
            "stop": f["long_stop_loss"],
            "target": f["long_target"],
        }
        zb, zt = f.get("long_zbot"), f.get("long_ztop")
        z_mid = (0.5 * (zb + zt)) if (zb and zt and zb > 0 and zt > 0) else None
        # When live spot already dipped inside/below zone midpoint, anchor dynamic stop from the lower live price
        fill_ref = min(px, z_mid) if (px and px > 0 and z_mid) else (z_mid or px)
        if lane != "RSI2" and atr_v and atr_v > 0 and fill_ref and fill_ref > 0:
            dyn = compute_dynamic_stop(
                entry=float(fill_ref), atr=float(atr_v), side="LONG", horizon="SWING",
                dw=f, lane=lane, zone_low=float(zb or 0.0), zone_high=float(zt or 0.0),
                pine_stop=float(f.get("long_stop_loss") or 0.0), close_only=True,
            )
            out["dynamic_stop"] = dyn["stop"]
            out["stop_anchor"] = dyn["anchor"]
            out["stop_basis"] = dyn["basis"]
            out["close_only_stop"] = True
            out["catastrophic_r"] = dyn["catastrophic_r"]
        return out
    out_s: Dict[str, Any] = {
        "zone": [f["short_zbot"], f["short_ztop"]],
        "stop": f["short_stop_loss"],
        "target": f["short_target"],
    }
    szb, szt = f.get("short_zbot"), f.get("short_ztop")
    sz_mid = (0.5 * (szb + szt)) if (szb and szt and szb > 0 and szt > 0) else None
    s_ref = max(px, sz_mid) if (px and px > 0 and sz_mid) else (sz_mid or px)
    if atr_v and atr_v > 0 and s_ref and s_ref > 0:
        dyn_s = compute_dynamic_stop(
            entry=float(s_ref), atr=float(atr_v), side="SHORT", horizon="SWING",
            dw=f, lane=lane, zone_low=float(szb or 0.0), zone_high=float(szt or 0.0),
            pine_stop=float(f.get("short_stop_loss") or 0.0), close_only=True,
        )
        out_s["dynamic_stop"] = dyn_s["stop"]
        out_s["stop_anchor"] = dyn_s["anchor"]
        out_s["stop_basis"] = dyn_s["basis"]
        out_s["close_only_stop"] = True
        out_s["catastrophic_r"] = dyn_s["catastrophic_r"]
    return out_s
def datawindow_gate(
    ticker: str,
    date_str: Optional[str] = None,
    dw: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, List[str]]:
    """Canonical gate on the Data Window's own Long Entry/Stop/Target (R:R derived at market).

    Pass an already-loaded *dw* (e.g. from load_fresh_datawindow) to avoid reloading a stale copy.
    """
    from src.data.datawindow_loader import load_datawindow
    from src.logic.actionable_gate import (
        dw_long_levels,
        dw_rr_at_market,
        gate_inputs_from_datawindow,
        is_actionable,
    )

    if dw is None:
        dw = load_datawindow(ticker, date_str)
    if not dw:
        return False, ["no Data Window"]
    lv = dw_long_levels(dw)
    rr = dw_rr_at_market(lv)
    gate_in = gate_inputs_from_datawindow(dw)
    eff_entry = lv["entry"] or lv["price"]
    eff_stop = lv["stop"]
    atr_v = gate_in.get("atr14")
    # Dynamic structural/vol-regime rescue when Pine's native stop (Zone_Bot - 0.50*ATR) sits inside daily noise
    if eff_entry and eff_stop and lv["target"] and atr_v and atr_v > 0:
        from src.tracking import rr_config as _rrc
        from src.tracking.trade_rules import compute_dynamic_stop

        if 0 < (eff_entry - eff_stop) / atr_v < _rrc.STOP_ATR_MIN:
            dyn_g = compute_dynamic_stop(
                entry=float(eff_entry), atr=float(atr_v), side="LONG", horizon="SWING",
                dw=dw, zone_low=float(lv.get("zone_low") or 0.0), pine_stop=float(eff_stop), close_only=False,
            )
            wide_s = dyn_g["stop"]
            if wide_s > 0 and lv["target"] > eff_entry > wide_s:
                wide_rr = round((lv["target"] - eff_entry) / (eff_entry - wide_s), 4)
                if wide_rr >= _rrc.min_rr():
                    eff_stop, rr = wide_s, wide_rr
    gate_in["long_rr_at_market"] = rr
    if eff_stop is not None:
        gate_in["long_stop_loss"] = eff_stop
    ok, fails = is_actionable(
        gate_in,
        {"side": "long", "entry": eff_entry, "stop": eff_stop, "t1": lv["target"], "rr": rr},
    )
    fails = list(fails)
    if rr is None:
        ok = False
        fails.append("R:R at market undefined from Data Window levels")
    return ok, fails


# ---------------------------------------------------------------------------
# 5. RANK — sort candidates for deep research selection
# ---------------------------------------------------------------------------
def deep_research_sort_key(
    rec: Dict[str, Any],
    spy_bull: Optional[bool] = None,
) -> Tuple[int, int, float, int, int, float, float, float]:
    """THE single ranking key for deep-research selection.

    Priority order (all derived from the gem/bible measured rules, NOT from
    cross-sectional ranking fields the gem forbids):
    1. PASS verdict outranks WATCH/CUT (RS Leaders rel10 >= +2% + B1 >= 3 sort first; mechanical
       shorts never take the top slot — 10-year IS/OOS measured PF 0.74 / 0.79).
    2. `pb_funnel` on the R:R lanes — the Signal Pack PB-funnel bit.
    3. `rr_at_market` (Long/Short RR At Market) — the field the gem's ⚖️ R:R callout gates on.
    4. REVERSAL BUY action code (action == "REVERSAL BUY").
    5. `is_rsi2` — RSI2 pullback long candidate.
    6. `ev_r` — expected-value ratio, side-guarded.
    7. `ext_pct` — DEMOTED to a tiebreak.
    8. `conviction` — final deterministic tiebreak.
    """
    if not rec:
        return (0, 0, 0, -1e9, 0, -1e9, 0.0, 0.0)

    # Unpack nested triage dict if outer record passed
    if isinstance(rec.get("triage"), dict):
        rec = rec["triage"]

    is_short = str(rec.get("chosen_side") or rec.get("side") or "").lower() == "short"

    # THIS KEY IS DIRECTIONAL-ONLY. no_fresh_long applies to LONG setups only — never demote a
    # Stage-4 SHORT because fade_long is active!
    if not is_short and rec.get("no_fresh_long"):
        return (0, 0, 0.0, 0, 0, -1e9, 0, -1e9, 0.0, 0.0)

    is_pass = 1 if rec.get("triage") == "PASS" else 0
    is_rev_buy = 1 if rec.get("action") == "REVERSAL BUY" else 0
    is_rsi2 = 1 if rec.get("mode") == "RSI2_LONG" else 0

    # Regime-aware slot priority:
    # - Shorts never take the top slot. The 10-year verbatim run measured mechanical shorting at
    #   PF 0.74 (IS) / 0.79 (OOS) across 9,112 trades, so bear tape buys cash, not short exposure.
    # - In bearish tape (SPY <= 20 EMA): RS Leaders (rel10_pre >= +2% + B1 >= 3) rank first as the
    #   shopping list for the regime flip; falling knives (rel10_pre <= -5%) drop to the bottom.
    # - In bullish tape (SPY > 20 EMA): PASS longs with RS Leader / B1 >= 3 sort first; FELL demoted.
    rel10 = rec.get("rel10_pre")
    try:
        rel10_f = float(rel10) if rel10 is not None else None
    except (TypeError, ValueError):
        rel10_f = None
    b1_n = int(rec.get("b1_n") or 0)
    ret10_raw = rec.get("ret_10d")
    try:
        ret10_f = float(ret10_raw) if ret10_raw is not None else None
    except (TypeError, ValueError):
        ret10_f = None
    ext_f = float(rec.get("ext_pct") or 0.0) if rec.get("ext_pct") is not None else None
    ivr_raw = rec.get("iv_rank") if rec.get("iv_rank") is not None else rec.get("energy_ivrank")
    try:
        ivr_f = float(ivr_raw) if ivr_raw is not None else None
    except (TypeError, ValueError):
        ivr_f = None

    # Empirical alpha tier (research_pattern_lab n=2,200+):
    # - Longs: Quiet Bases (ret10 -3..+3%: +2.39% alpha, 65.3% beat SPY), Shallow Pullbacks (ext -10..0%: +2.83%),
    #   RS Leaders (rel10 >= +2%: 66.0%), and Low-IV Coils (IVR < 30: +2.07%) rank first.
    # - Falling Knives (ret10 < -3% or ext < -10%: -3.2% to -6.9% alpha) are hard-demoted on LONG and boosted on STAGE4_BEAR_PUT!
    if is_short:
        is_stage4_put = (rec.get("setup_lane") == "STAGE4_BEAR_PUT" or rec.get("reason") == "stage4_bear_put_lane")
        regime_prio = 2 if (is_stage4_put and spy_bull is False) else (1 if is_stage4_put else 0)
    else:
        # QUALITY_BOTTOM_FISH is oversold by design (measured +5.74%/63d across all eras): the
        # falling-knife penalty would exactly cancel the lane's edge.
        qbf = str(rec.get("setup_lane") or "").upper() == "QUALITY_BOTTOM_FISH"
        if not qbf and ((ret10_f is not None and ret10_f < -3.0) or (ext_f is not None and ext_f < -10.0) or (rel10_f is not None and rel10_f <= -0.05)):
            regime_prio = -2 if (ret10_f is not None and ret10_f < -10.0) or (ext_f is not None and ext_f < -10.0) else -1
        else:
            alpha_pts = 0
            if rel10_f is not None and rel10_f >= 0.02:
                alpha_pts += 2 if b1_n >= 3 else 1
            if ret10_f is not None and -3.0 <= ret10_f <= 3.0:
                alpha_pts += 1
            if ext_f is not None and -10.0 <= ext_f <= 0.0:
                alpha_pts += 1
            if ivr_f is not None and ivr_f < 30.0:
                alpha_pts += 1
            regime_prio = min(3, alpha_pts)

    # closest_to_gate: 1 if in entry zone or momentum breakout
    closest_to_gate = 1 if (rec.get("in_zone") or rec.get("setup_lane") == "MOMENTUM_BREAKOUT") else 0
    # mover_score: live move since bar date
    mover_score = float(rec.get("move_since_bar_pct") or rec.get("mover_score") or 0.0)

    # pb_rank: 1 only for PB-funnel R:R longs (shorts are shadow-only, so they get no rank boost)
    reason = rec.get("reason") or ""
    pb_rank = 1 if (str(reason).startswith("rr_at_market_lane") and rec.get("pb_funnel") == 1.0) else 0

    rr_mkt_raw = rec.get("rr_at_market")
    if rr_mkt_raw is None and is_short:
        rr_mkt_raw = rec.get("rr")
    rr_mkt = float(rr_mkt_raw) if rr_mkt_raw is not None and float(rr_mkt_raw) > 0 else 0.0

    ev_r_raw = rec.get("ev_r")
    ev_r = float(ev_r_raw) if ev_r_raw is not None else 0.0

    # News penalties on the R-scale: a contradiction costs more than the gap between adjacent
    # candidates. Negative news only penalises longs; shorts are shadow-only and never ranked up.
    if rec.get("news_contradiction"):
        ev_r -= 3.0
    elif rec.get("news_negative"):
        ev_r -= 0.75

    ext_pct = float(rec.get("ext_pct") or 0.0)
    if (not is_short) and 25.0 <= ext_pct < 60.0:
        ext_pct -= 100.0

    conviction = float(rec.get("conviction") or 0.0)

    return (is_pass, regime_prio, closest_to_gate, mover_score, pb_rank, rr_mkt, is_rev_buy, is_rsi2, ev_r, ext_pct, conviction)

def index_stressed() -> bool:
    """QQQ inside the measured RSI2 ENTER band (3-15% below its 252-day closing high) — an index-stress
    day where the measured counter-trend lanes carry the edge. False when bars are unavailable."""
    try:
        from src.tracking.bars_store import fetch_daily
        from src.tracking.rsi2_scan import ENTER_BAND, qqq_off_high

        off = qqq_off_high(fetch_daily(["QQQ"], 400).get("QQQ") or [])
        return off is not None and ENTER_BAND[0] < off <= ENTER_BAND[1]
    except Exception:
        return False


def _measured_lane(rec: Dict[str, Any]) -> bool:
    """A lane with a measured edge on a stress tape: code-20 REVERSAL BUY, RSI2 hits, or an
    in-zone name whose R:R at market clears the floor. OVERSOLD/proxy-RR screen picks are not."""
    t = rec["triage"] if isinstance(rec.get("triage"), dict) else rec
    if t.get("action") == "REVERSAL BUY" or t.get("mode") == "RSI2_LONG":
        return True
    try:
        return bool(t.get("in_zone")) and float(t.get("rr_at_market") or 0.0) >= rr_pass_floor()
    except (TypeError, ValueError):
        return False


def rank_pass_tickers(pass_records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort candidates via `deep_research_sort_key`. On index-stress days the measured lanes
    (code 20 REVERSAL BUY, RSI2, in-zone RR@mkt>=floor) go to the head of the queue, ahead of
    proxy-RR screen picks — the 2026-11-05 dump queued 14 OVERSOLD names over 2 code-20 passes."""
    if index_stressed():
        return sorted(pass_records, key=lambda r: (1 if _measured_lane(r) else 0, deep_research_sort_key(r)),
                      reverse=True)
    return sorted(pass_records, key=deep_research_sort_key, reverse=True)


# ---------------------------------------------------------------------------
# 6. Alpaca news + sentiment gate
# ---------------------------------------------------------------------------
def fetch_alpaca_news(ticker: str) -> List[str]:
    items = []
    try:
        try:
            from src.clients.news_client import _fetch_finnhub_news
            finnhub_ctx = _fetch_finnhub_news(ticker, days=3)
            if finnhub_ctx:
                items = [block.split("\nSummary:")[0] for block in finnhub_ctx.split("\n\n") if block.strip()]
                if items:
                    return items
        except Exception:
            pass

        from datetime import datetime, timedelta
        import time as _time_mod
        import requests
        from src.tracking import bars_store as _bs

        alpaca_key = os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY_ID")
        alpaca_secret = os.getenv("ALPACA_SECRET_KEY")

        if alpaca_key and alpaca_secret and _time_mod.time() >= getattr(_bs, "_ALPACA_DOWN_UNTIL", 0.0):
            base_url = os.getenv("ALPACA_API_URL", "https://data.alpaca.markets")
            base_url = base_url.replace("paper-api.alpaca.markets", "data.alpaca.markets").replace(
                "api.alpaca.markets", "data.alpaca.markets"
            ).split("/v2")[0]

            headers = {"APCA-API-KEY-ID": alpaca_key, "APCA-API-SECRET-KEY": alpaca_secret}
            end_date = datetime.now()
            start_date = end_date - timedelta(days=3)
            params = {
                "symbols": ticker,
                "start": start_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": end_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit": 10,
            }
            try:
                resp = requests.get(f"{base_url}/v1beta1/news", headers=headers, params=params, timeout=(2.5, 4.0))
                if resp.status_code == 200:
                    items = [art.get("headline", "") for art in resp.json().get("news", []) if art.get("headline")]
                    if items:
                        return items
            except Exception:
                _bs._ALPACA_DOWN_UNTIL = _time_mod.time() + 600.0

        import yfinance as yf
        yf_news = yf.Ticker(ticker).news
        if yf_news:
            items = [art.get("title", "") for art in yf_news if art.get("title")]

    except Exception as e:
        logger.warning(f"[{ticker}] News fetch failed: {e}")

    return items


def _parse_sentiment(raw: str, ticker: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    if "</think>" in raw:
        raw = raw.split("</think>")[-1].strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(raw[start : end + 1])
    except Exception:
        return None
    label = str(data.get("sentiment", "neutral")).lower()
    if label not in ("positive", "neutral", "negative"):
        label = "neutral"
    return {"label": label, "summary": str(data.get("summary", "")).strip()}


def classify_sentiment(ticker: str, headlines: List[str]) -> Dict[str, Any]:
    if not headlines:
        return {"label": "neutral", "summary": "no recent news"}
    blob = "\n".join(f"- {h}" for h in headlines[:10])
    system_prompt = (
        "You are a concise equity-news sentiment classifier. Given recent "
        "headlines for a stock, output a single sentiment label and a one-line "
        "summary. Respond with JSON only: "
        '{"sentiment": "positive"|"neutral"|"negative", "summary": "<one line>"}'
    )
    user_prompt = f"TICKER: {ticker}\nRECENT HEADLINES:\n{blob}"

    from src.clients.llm_client import query_local_llm

    try:
        raw = query_local_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            json_mode=True,
            max_tokens=768,
            use_tools=False,
            disable_thinking=True,
            json_schema={
                "type": "object",
                "properties": {
                    "sentiment": {"type": "string", "enum": ["positive", "neutral", "negative"]},
                    "summary": {"type": "string"},
                },
                "required": ["sentiment", "summary"],
            },
        )
        res = _parse_sentiment(raw, ticker)
        if res:
            return res
    except Exception as e:
        logger.warning(f"[{ticker}] local sentiment classification failed: {e}")
    return {"label": "neutral", "summary": "classification unavailable"}


def triage_ticker(
    ticker: str,
    data_window: dict,
    fetch_news: bool = True,
    realvol_10d: Optional[float] = None,
    ret_10d: Optional[float] = None,
) -> Dict[str, Any]:
    verdict = run_data_window_filter(ticker, data_window, realvol_10d=realvol_10d, ret_10d=ret_10d)

    # Momentum Breakout Lane (Plan task C, UNMEASURED):
    # In triage_ticker, add a lane for stage 2 names above their zone.
    # Use existing momentum_rr and tight stop with momentum_rr >= 2.0 and not faded.
    # Return real stop and target. Label it unmeasured and add a forward log rule.
    raw_stage = data_window.get("stage") or data_window.get("context stage age pack")
    stage_val = None
    if raw_stage is not None:
        try:
            stage_val = int(round(float(raw_stage))) % 8
        except Exception:
            pass

    price = data_window.get("price") or data_window.get("close")
    if price is None and verdict.get("long_plan"):
        price = verdict["long_plan"].get("entry")

    ztop = verdict.get("long_top")
    long_p = verdict.get("long_plan") or {}
    if ztop is None and long_p.get("zone"):
        z = long_p["zone"]
        if isinstance(z, (list, tuple)) and len(z) > 1 and z[1] is not None:
            ztop = float(z[1])

    is_above_zone = (
        (price is not None and ztop is not None and float(price) > float(ztop))
        or bool(verdict.get("chased"))
        or bool(verdict.get("missed"))
        or ("chased" in (verdict.get("flags") or []))
    )
    not_faded = verdict.get("fade_long") != 1.0 and ("fade_do_not_chase" not in (verdict.get("flags") or []))

    m_rr = data_window.get("momentum_rr") or verdict.get("momentum_rr")
    t_stop = data_window.get("tight_stop") or verdict.get("tight_stop")
    target_val = long_p.get("target") or data_window.get("long_target") or data_window.get("target_1")

    if (m_rr is None or t_stop is None) and price is not None:
        zbot = verdict.get("long_bot") or (long_p.get("zone", [None])[0])
        ztop = verdict.get("long_top") or (long_p.get("zone", [None, None])[1] if len(long_p.get("zone", [])) > 1 else None)
        ma20 = data_window.get("ma20") or data_window.get("ma 20 fast") or data_window.get("ma 20")
        ma50 = data_window.get("ma50") or data_window.get("ma 50")
        atr_val = data_window.get("atr") or data_window.get("rsi2_atr14") or (float(price) * 0.02)
        try:
            price_flt = float(price)
            zbot_flt = float(zbot) if (zbot is not None and float(zbot) > 0) else None
            ztop_flt = float(ztop) if (ztop is not None and float(ztop) > 0) else None
            ma20_flt = float(ma20) if (ma20 is not None and float(ma20) > 0) else None
            ma50_flt = float(ma50) if (ma50 is not None and float(ma50) > 0) else None
            atr_flt = float(atr_val) if atr_val is not None else (price_flt * 0.02)
            min_buf_t = max(0.75 * atr_flt, price_flt * 0.015)
            max_stop_t = round(price_flt - min_buf_t, 2)

            # Breakout dynamic support (e.g. PWR above zone with rising 20 EMA)
            if ma20_flt is not None and ma20_flt < price_flt and (ztop_flt is None or ma20_flt > ztop_flt):
                t_stop = round(min(ma20_flt, max_stop_t), 2)
            elif zbot_flt is not None and zbot_flt < price_flt:
                # Safely below support zone floor (never inside [zbot, ztop], e.g. META, QCOM)
                t_stop = round(min(zbot_flt - (0.25 * atr_flt), price_flt * 0.95, max_stop_t), 2)
            else:
                sups_below = [s for s in (zbot_flt, ma20_flt, ma50_flt) if s is not None and s < price_flt]
                if sups_below:
                    t_stop = round(min(max(sups_below) - (0.25 * atr_flt), price_flt * 0.95, max_stop_t), 2)
                else:
                    t_stop = round(price_flt * 0.94, 2)
            if 0 < t_stop < price_flt:
                verdict["tight_stop"] = t_stop
            if target_val is not None and float(target_val) > price_flt and 0 < t_stop < price_flt:
                m_risk = price_flt - t_stop
                m_reward = float(target_val) - price_flt
                if m_risk > 0:
                    m_rr = round(m_reward / m_risk, 3)
        except Exception:
            pass

    if (
        (verdict.get("chosen_side") in ("long", None) or verdict.get("triage") in ("WATCH", "CUT", None))
        and (stage_val == 2 or (stage_val is None and data_window.get("ma50") and price and float(price) > float(data_window["ma50"])))
        and is_above_zone
        and not_faded
        and m_rr is not None
        and m_rr >= 2.0
        and t_stop is not None
        and price is not None
        and 0 < t_stop < float(price)
    ):
        verdict["setup_lane"] = "MOMENTUM_BREAKOUT"
        verdict["lane_label"] = _live_lane_label("MOMENTUM_BREAKOUT")
        verdict["reason"] = "momentum_breakout_lane"
        verdict["triage"] = "WATCH"
        verdict["is_measured"] = False
        verdict["chosen_side"] = "long"
        verdict["pursue"] = True
        verdict["momentum_rr"] = m_rr
        verdict["tight_stop"] = t_stop
        verdict["rr"] = m_rr

        real_target = float(target_val) if target_val is not None else round(float(price) + (float(price) - t_stop) * m_rr, 2)
        if not verdict.get("long_plan"):
            verdict["long_plan"] = {}
        verdict["long_plan"]["stop"] = round(t_stop, 2)
        verdict["long_plan"]["target"] = real_target
        verdict["long_plan"]["entry"] = round(float(price), 2)
        # Preserve original zone (do not overwrite with [tight_stop, price])
        verdict["long_plan"]["rr"] = m_rr

        try:
            from src.tracking.forward_log import record_forward_observation
            record_forward_observation(
                "MOMENTUM_BREAKOUT",
                ticker,
                {
                    "price": round(float(price), 2),
                    "tight_stop": round(t_stop, 2),
                    "target": real_target,
                    "momentum_rr": m_rr,
                    "stage": stage_val,
                },
            )
        except Exception as e_fwd:
            logger.debug(f"Failed to record forward observation for {ticker}: {e_fwd}")

    sentiment: Dict[str, Any] = {"label": "neutral", "summary": "", "headlines": []}
    if fetch_news:
        headlines = fetch_alpaca_news(ticker)
        sentiment["headlines"] = headlines
        if headlines:
            sentiment.update(classify_sentiment(ticker, headlines))
    verdict["sentiment"] = sentiment

    technical_pass = verdict["triage"] == "PASS"
    sentiment_negative = sentiment.get("label") == "negative"
    verdict["news_negative"] = sentiment_negative
    pursue = verdict["triage"] in ("PASS", "WATCH")
    if technical_pass and sentiment_negative:
        pursue_reason = "data_window_pass_with_negative_news"
    elif technical_pass:
        pursue_reason = "pass"
    elif pursue:
        pursue_reason = verdict["reason"] or "constructible_watch"
    else:
        pursue_reason = verdict["reason"] or "no_setup"

    verdict["pursue"] = pursue
    verdict["pursue_reason"] = pursue_reason
    return verdict


