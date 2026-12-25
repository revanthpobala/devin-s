"""context_builder.py — prompt block formatters and full prompt assembly for deep research."""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from src import config

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Low-level block formatters  (previously at module level in deep_research.py)
# ---------------------------------------------------------------------------

def format_flags_block(flags: list) -> str:
    if not flags:
        return ""
    return "--- 2d. ENGINE FLAGS ---\n" + "\n".join(f"  • {f}" for f in flags)


def format_engine_math_block(rec: dict) -> str:
    if not isinstance(rec, dict) or not rec:
        return ""
    lines = ["--- 2d-i. ENGINE MATH (deterministic — do not recompute) ---"]
    keys = [
        "action_code", "action_long_code", "action_short_code",
        "triage", "verdict", "action",
        "long_entry_zone_bot", "long_entry_zone_top",
        "long_stop_loss", "long_target", "long_target_t1",
        "short_entry_zone_bot", "short_entry_zone_top",
        "short_stop_loss", "short_target",
        "long_rr_at_market", "rr_to_target",
        "stage", "regime",
        "ext_pct_vs_ma200", "ext_z_self_relative",
        "z_velocity", "buy_score", "sell_score",
        "energy_state", "energy_iv30", "energy_hv20", "energy_iv_rank",
        "adx_14",
    ]
    content_lines = []
    for k in keys:
        v = rec.get(k)
        if v is not None:
            content_lines.append(f"  {k}: {v}")
    # Also include any keys not in the explicit list
    for k, v in rec.items():
        if k not in keys and v is not None and not isinstance(v, (dict, list)):
            content_lines.append(f"  {k}: {v}")
    if not content_lines:
        return ""
    return "\n".join(lines + content_lines)


def format_triggers_block(triage_record: dict) -> str:
    if not isinstance(triage_record, dict):
        return ""
    triggers = triage_record.get("triggers")
    if not triggers:
        return ""
    if isinstance(triggers, str):
        return f"--- 2d-ii. BUY-TRIGGER GAP ENGINE ---\n{triggers}"
    lines = ["--- 2d-ii. BUY-TRIGGER GAP ENGINE (deterministic gate distances) ---"]
    if isinstance(triggers, dict):
        for gate, info in triggers.items():
            if isinstance(info, dict):
                dist = info.get("distance_pct")
                price = info.get("trigger_price")
                lines.append(f"  {gate}: trigger=${price}, dist={dist}%")
            else:
                lines.append(f"  {gate}: {info}")
    elif isinstance(triggers, list):
        for t in triggers:
            lines.append(f"  {t}")
    return "\n".join(lines)


def format_scenario_block(scenarios: list) -> str:
    if not scenarios:
        return ""
    lines = ["--- 2d-iii. PRICE SCENARIO TRAJECTORY ---"]
    for s in scenarios:
        if isinstance(s, dict):
            candidate = s.get("candidate_price", "?")
            ma50 = s.get("ma50_proj", "?")
            ma200 = s.get("ma200_proj", "?")
            ext = s.get("ext_pct", "?")
            lane = s.get("lane", "?")
            lane_edge = s.get("lane_edge", "?")
            zone_top = s.get("zone_top", "?")
            zone_bot = s.get("zone_bot", "?")
            lines.append(
                f"  Zone=[{zone_bot},{zone_top}] Entry=${candidate} "
                f"MA50=${ma50} MA200=${ma200} Ext={ext}% "
                f"Lane={lane} ({lane_edge})"
            )
        else:
            lines.append(f"  {s}")
    return "\n".join(lines)


def format_state_response_block(f_parsed: dict, scenarios: list) -> str:
    if not f_parsed:
        return ""
    try:
        from src.logic.response_model import state_response
        stage = f_parsed.get("stage")
        regime = f_parsed.get("regime")
        action_code = f_parsed.get("action_long_code") or f_parsed.get("action_code")
        result = state_response(f_parsed)
        if result:
            return f"--- 2d-iv. STATE RESPONSE (historical, honest) ---\n{result}"
    except Exception as e:
        logger.debug(f"State response lookup failed: {e}")
    return ""


def format_decoded_pine_telemetry(
    dw_dict: dict,
    f: dict | None = None,
    setup_lane: str | None = None,
    header: str = "--- 1b-ii. DECODED PINE TELEMETRY (pre-decoded bitpacks — never do bit math on the raw integers) ---",
) -> str:
    """Pre-decode every custom Pine bitpack/level into plain text so no model ever does bit math.

    Reuses data_window_filter.parse_data_window + decode_recency (the same decoders the
    deterministic gate uses) — raw mask integers are meaningless to an LLM, the decoded
    names are the actual signal.
    """
    if not isinstance(dw_dict, dict) or not dw_dict:
        return ""
    try:
        from src.logic.data_window_filter import decode_recency, parse_data_window
    except Exception:
        return ""
    if not isinstance(f, dict) or not f:
        try:
            f = parse_data_window(dw_dict)
        except Exception:
            return ""
    def _f2(val) -> str:
        try:
            return f"{float(val):.2f}"
        except (TypeError, ValueError):
            return str(val)

    def _fg(val) -> str:
        try:
            return f"{float(val):g}"
        except (TypeError, ValueError):
            return str(val)

    lines = [header]
    out = []

    if f.get("signal_pack") is not None:
        bits = [
            f"PB_FUNNEL={'YES' if f.get('pb_funnel') == 1.0 else 'no'}",
            f"fade_active={'YES (do not chase)' if f.get('fade_long') == 1.0 else 'no'}",
        ]
        if f.get("strong_buy") == 1.0:
            bits.append("strong_buy=YES")
        if f.get("strong_sell") == 1.0:
            bits.append("strong_sell=YES")
        if f.get("is_topping") == 1.0:
            bits.append("isTopping=YES")
        if f.get("is_bottoming") == 1.0:
            bits.append("isBottoming=YES")
        out.append("  Signal Pack decoded: " + " | ".join(bits))

    try:
        rec = decode_recency(f)
    except Exception:
        rec = {}
    if rec.get("reversals_fresh"):
        out.append(f"  Reversal patterns FRESH: {', '.join(rec['reversals_fresh'])}"
                   + (f" (age {rec.get('reversals_age')} bars)" if rec.get("reversals_age") is not None else ""))
    if rec.get("warnings_fresh"):
        out.append(f"  Bear warnings FRESH: {', '.join(rec['warnings_fresh'])}"
                   + (f" (age {rec.get('warnings_age')} bars)" if rec.get("warnings_age") is not None else ""))
    if rec.get("weak_levels"):
        out.append(f"  Weak levels FRESH: {', '.join(rec['weak_levels'])}"
                   + (f" (age {rec.get('weak_levels_age')} bars)" if rec.get("weak_levels_age") is not None else ""))

    if f.get("mtf_long") is not None:
        out.append(f"  MTF long aligned (0-3): {_fg(f['mtf_long'])}")
    rev_parts = [f"{lbl} {_fg(f[k])}" for lbl, k in (("long", "rev_l"), ("short", "rev_s")) if f.get(k) is not None]
    if rev_parts:
        out.append("  Rev zone: " + " | ".join(rev_parts))
    sig_parts = [f"{lbl} {_f2(f[k])}" for lbl, k in (("buy", "buy_sigma_evidence"), ("sell", "sell_sigma_evidence")) if f.get(k) is not None]
    if sig_parts:
        out.append("  Sigma evidence: " + " / ".join(sig_parts))

    vp_parts = [
        f"{lbl} {_f2(f[k])}"
        for lbl, k in (("POC", "vp_poc"), ("VAH", "vp_vah"), ("VAL", "vp_val"),
                       ("HVN above", "vp_hvn_above"), ("HVN below", "vp_hvn_below"))
        if f.get(k) is not None
    ]
    if vp_parts:
        out.append("  Volume Profile: " + " | ".join(vp_parts))
    av_parts = [f"{lbl} {_f2(f[k])}" for lbl, k in (("support", "avwap_support"), ("resistance", "avwap_resistance")) if f.get(k) is not None]
    if av_parts:
        out.append("  AVWAP: " + " | ".join(av_parts))

    if setup_lane:
        try:
            from src.tracking.forward_log import lane_label
            out.append(f"  Setup lane: {setup_lane} [{lane_label(setup_lane)}]")
        except Exception:
            out.append(f"  Setup lane: {setup_lane}")

    if not out:
        return ""
    return "\n".join(lines + out)


def format_unmasked_recency_block(dw_dict: dict, setup_lane: str | None = None) -> str:
    if not isinstance(dw_dict, dict):
        return ""
    mask_keys = {
        "Reversal Pattern Mask", "Reversal Pattern Age",
        "Bear Warning Mask", "Bear Warning Age",
        "Weak Level Mask", "Weak Level Age",
        "Signal Pack", "PreMove Pack", "Pre-Move Pack", "Premove Pack", "premove_pack",
        "MTF Long Short Pack",
    }
    lines = ["--- 1b. UNMASKED PATTERN & RECENCY SIGNALS ---"]
    found = False
    for k in sorted(mask_keys):
        v = dw_dict.get(k)
        if v is not None:
            lines.append(f"  {k}: {v}")
            found = True
    sig = dw_dict.get("Signal Pack") if dw_dict.get("Signal Pack") is not None else dw_dict.get("signal_pack")
    if sig is not None:
        try:
            pb = bool(int(round(float(sig))) & 32)
            # Pre-decoded so the model never does bit math on the pack integer.
            lines.append(f"  PB funnel (Signal Pack bit 32): {'yes' if pb else 'no'}")
            found = True
        except (TypeError, ValueError):
            pass
    decoded = format_decoded_pine_telemetry(dw_dict, setup_lane=setup_lane)
    if decoded:
        lines.append(decoded)
        found = True
    if not found:
        return ""
    return "\n".join(lines)


def build_preloaded_block(pre_ctx: dict) -> str:
    prior_res = str(pre_ctx.get('prior_research') or "")
    if prior_res:
        import re
        prior_res = re.sub(r"#### Prior Plan A Levels:.*?(?=\n####|\Z)", "", prior_res, flags=re.DOTALL)
        prior_res = re.sub(r"### Plan A.*?(?=\n###|\n##|\Z)", "", prior_res, flags=re.DOTALL).strip()

    return f"""
        --- 2g. PRE-LOADED DETERMINISTIC QUANT, TA-LIB & VOLATILITY ANALYTICS ---
        [DETERMINISTIC CPU MONTE CARLO PROBABILITIES (20,000 PATHS), VRP & CORE MOVING AVERAGE EXTENSIONS]:
        {pre_ctx.get('monte_carlo')}

        [QUANTITATIVE PLUGINS (Order Flow, Squeeze, HTF Confluence, VP Nodes)]:
        {pre_ctx.get('quant_plugins')}

        [TA-LIB MULTI-TIMEFRAME CANDLESTICK & PATTERN SIGNALS]:
        {pre_ctx.get('candlestick_patterns')}

        [TASTYTRADE VOLATILITY & IV RANK / HV SPREAD]:
        {pre_ctx.get('tastytrade_volatility')}

        [CORE-EARNINGS VALUATION & BUY PRICE (SEC XBRL, NO MARK-TO-MARKET NOISE)]:
        {pre_ctx.get('valuation')}

        [HISTORICAL REGIME & STATE ANALYTICS (60 BARS)]:
        {pre_ctx.get('historical_analytics')}

        [PRIOR 14-DAY RESEARCH DOSSIER (Macro / Catalyst Context Only — Do NOT Anchor to Prior Levels)]:
        {prior_res}

        ⚡ OPTIONS & QUANT DIRECTIVE: The 20,000-path Monte Carlo trajectory, IV/HV volatility risk premium, and core moving average extensions are ALREADY pre-computed above on the CPU. Formulate your directional thesis, options plan, and target expiration window directly from these deterministic probabilities. Emit tool calls (`fetch_options_chain` or `scrape_tradingview_options_finder`) to retrieve the exact strikes and expirations tailored to your trade plan.
        """


# ---------------------------------------------------------------------------
# Daily alert history block
# ---------------------------------------------------------------------------

def build_daily_alerts_block(ticker: str, raw_dir: Path) -> tuple[str, list[str]]:
    """Query SQLite watch_alerts + survivors.json for recent signals.

    Returns ``(formatted_block, alerts_list)`` where *alerts_list* is reused
    by the arbitration judge.
    """
    alerts_list = []
    try:
        watch_db = config.research_watch_db_path()
        if watch_db.exists():
            from src.tracking.db_locks import readonly_connection
            with readonly_connection(watch_db, timeout=15.0) as wconn:
                wcur = wconn.cursor()
                wrows = wcur.execute(
                    "SELECT date, trigger_type, message, spot_price, triggered_at "
                    "FROM watch_alerts WHERE ticker = ? ORDER BY id DESC LIMIT 5",
                    (ticker.upper(),),
                ).fetchall()
                for wr in wrows:
                    alerts_list.append(f"- [{wr[0]} | {wr[1]}] Spot: ${wr[3]:.2f} — {wr[2]}")
    except Exception as e:
        logger.debug(f"Could not load watch_alerts for {ticker}: {e}")

    try:
        for fname in ("survivors.json", "schwab_survivors.json"):
            surv_file = raw_dir / fname
            if not surv_file.exists():
                continue
            s_data = json.loads(surv_file.read_text(encoding="utf-8"))
            for s_item in s_data:
                if (s_item.get("Ticker") or s_item.get("ticker") or "").upper() == ticker.upper():
                    alerts_list.append(
                        f"- Daily Screener Setup Flag: {s_item.get('screener_setup', 'Active Candidate')} "
                        f"(Source: {s_item.get('source', 'screener')})"
                    )
    except Exception:
        pass

    header = "--- 2f-i. RECENT DAILY TRADINGVIEW & TRIGGER ALERTS ---"
    body = "\n".join(alerts_list) if alerts_list else f"No prior trigger alerts recorded for {ticker}."
    return f"{header}\n{body}\n", alerts_list


# ---------------------------------------------------------------------------
# Pine Script benchmark block
# ---------------------------------------------------------------------------

def build_true_market_and_pead_block(ticker: str, dw_dict: dict, cache_only: bool = False) -> str:
    """Codified True-Market SPY Regime + PEAD Drift block (replaces any on-chart HUD text).

    Reads the invisible Data Window exports from revanth-volume-profile.pine first, falling back
    to rs_core_engine.compute_rs_core_portfolio() (or its warm cache when `cache_only=True`).
    """
    dw = dw_dict or {}
    def _num(k):
        v = dw.get(k)
        try:
            return float(v) if v not in (None, "", "N/A", "NaN") else None
        except (TypeError, ValueError):
            return None

    spy_abv = _num("SPY Above 20 EMA (Swing Gate)")
    spy_dd = _num("SPY 52w Drawdown Pct")
    spy_tr = _num("SPY Drawdown Tranche (0-3)")
    spy_rv = _num("SPY RV20 Ann Pct")
    spy_vs = _num("SPY Vol Scale (Core)")

    if spy_abv is None or spy_dd is None:
        try:
            from src.screener import rs_core_engine as _rce
            rc = None
            if cache_only:
                _ck = (_rce.TOP_K_CORE, _rce.MAX_PER_SECTOR, round(float(_rce.TARGET_VOL_ANNUAL), 4))
                if isinstance(_rce._CORE_CACHE, tuple) and len(_rce._CORE_CACHE) >= 3 and _rce._CORE_CACHE[0] == _ck:
                    rc = _rce._CORE_CACHE[2]
                if rc is None:
                    # A cold RS-Core cache must not silently delete the tape block; compute once.
                    try:
                        rc = _rce.compute_rs_core_portfolio()
                    except Exception:
                        rc = None
            else:
                rc = _rce.compute_rs_core_portfolio()
            rg = (rc or {}).get("regime") or {}
            if (rc or {}).get("available"):
                spy_abv = 1.0 if rg.get("spy_above_ema20") else 0.0
                spy_dd = rg.get("spy_dd_52w_pct")
                spy_tr = rg.get("dd_tranche_level")
                spy_rv = rg.get("spy_rv20_pct")
                spy_vs = rg.get("vol_scale")
        except Exception:
            pass

    lines = ["--- TRUE-MARKET TAPE REGIME & PEAD CONTEXT (codified; zero chart-HUD clutter) ---"]
    try:
        from src.screener.rs_core_engine import spy_regime as _spy_regime_fn
        _spy_reg = _spy_regime_fn(cache_only=cache_only) or {}
    except Exception:
        _spy_reg = {}
    _phase = _spy_reg.get("phase")
    if spy_abv is not None or _phase:
        # 4-phase tape model (10y replay): a binary SPY <= 20 EMA gate misreads V-rebounds.
        # REBOUND_RECOVERY (200 SMA rising, SPY > 5 EMA, >= +2% off the 10d low) is the strongest
        # RS-leader phase (+2.31%/21d, 64.9% win) — the swing gate is OPEN. What stays paused in
        # ACTIVE_WATERFALL is only the tight-stop market-order CHASE; resting ARMED pullback limits
        # (RR_SETUP +PB), RSI2 ceiling limits, PEAD, defined-risk options, and QUALITY_BOTTOM_FISH
        # (>= 1.25 ATR daily-close structural stops) are permitted in every non-SECULAR_BEAR phase.
        swing_open = bool(spy_abv >= 0.5) if spy_abv is not None else False
        if _phase:
            swing_open = bool(_spy_reg.get("swing_gate_open"))
        tr_i = int(spy_tr or 0)
        if swing_open:
            gate_txt = f"OPEN ({_phase or 'SPY > 20 EMA'} — swings permitted)"
        elif _phase == "ACTIVE_WATERFALL":
            gate_txt = ("CHASE-PAUSED (ACTIVE_WATERFALL — no tight-stop market-order chasing; resting ARMED pullback "
                        "limits, RSI2, PEAD, defined-risk options, and QUALITY_BOTTOM_FISH remain permitted)")
        elif _phase == "SECULAR_BEAR":
            gate_txt = "PAUSED (SECULAR_BEAR — falling 200 SMA; long tight-stop swings gated, bear-defense posture)"
        else:
            gate_txt = "PAUSED (SPY <= 20 EMA — do NOT take tight-stop swings)"
        lines.append(f"- Short-Term Tight-Stop Swing Gate: {gate_txt}")
        if spy_dd is not None:
            lines.append(
                f"- SPY 52w Drawdown: {spy_dd:+.1f}% | Long-Term Drawdown Tranche: {tr_i}/3 "
                f"({'staged no-tight-stop accumulation unlocked for broad index ETFs / rising-200SMA leaders' if tr_i > 0 else 'normal uptrend'})"
            )
        if spy_rv is not None and spy_vs is not None:
            lines.append(f"- SPY 20d Realized Vol (RV20): {spy_rv:.1f}% -> RS-Core Vol-Target Scale: {round(spy_vs * 100)}%")

    tk_clean = str(ticker or "").strip().upper()
    if tk_clean and tk_clean not in ("PORTFOLIO", "GENERAL", "MARKET", "NONE"):
        pead_act = _num("PEAD Drift Active")
        pead_days = _num("PEAD Bars Since Gap")
        pead_low = _num("PEAD Reaction Low")
        if pead_act is not None and pead_act >= 0.5 and pead_low:
            lines.append(
                f"- PEAD Earnings-Drift ({tk_clean}): ACTIVE (Day {int(pead_days or 0)}/21, gap >=5% & RVOL >=2x holding reaction-day low ${pead_low:.2f}; proven +0.95% aEW IS/OOS — do NOT fade as overextended)"
            )
        else:
            lines.append(f"- PEAD Earnings-Drift ({tk_clean}): INACTIVE")
    return ("\n".join(lines) + "\n") if len(lines) > 1 else ""


def build_pine_benchmark_block(ticker: str, dw_dict: dict) -> str:
    pine_entry_bot = float(dw_dict.get("Long Entry Zone Bot") or 0.0)
    pine_entry_top = float(dw_dict.get("Long Entry Zone Top") or 0.0)
    pine_stop = float(dw_dict.get("Long Stop Loss") or 0.0)
    pine_target1 = float(dw_dict.get("Long Target") or dw_dict.get("Long Target T1 Waypoint") or 0.0)
    pine_score = dw_dict.get("Long Setup Score", "N/A")
    pine_code = dw_dict.get("Action Long Code", "N/A")
    pine_rr = dw_dict.get("RR To Target", "N/A")
    pine_rr_at_mkt = dw_dict.get("Long RR At Market") or dw_dict.get("long_rr_at_market") or dw_dict.get("rr_at_market")
    mkt_rr_str = f"{float(pine_rr_at_mkt):.2f}:1" if pine_rr_at_mkt not in (None, "", "N/A") else "N/A"
    tape_pead = build_true_market_and_pead_block(ticker, dw_dict)

    if pine_entry_bot > 0 and pine_entry_top > 0 and pine_stop > 0:
        return tape_pead + "\n" + f"""--- 🎯 PINE SCRIPT TRADE BENCHMARK (GROUND TRUTH SETUP) ---
The TradingView Pine Script quantitative engine has mathematically computed the following structural setup:
- Pine Script Buy Zone: [${pine_entry_bot:.2f} – ${pine_entry_top:.2f}]
- Pine Script Tactical Stop Loss: ${pine_stop:.2f}
- Pine Script Profit Target 1 (T1): ${pine_target1:.2f}
- Pine Script Setup Score: {pine_score} | Action Code: {pine_code} | Planned R:R: {pine_rr} | At-Market R:R: {mkt_rr_str}

⚠️ CRITICAL SUPERFORECASTING EVALUATION DIRECTIVE:
You MUST anchor your `## 🔮 SUPERFORECASTING PREDICTIONS` directly to this Pine Script trade setup!
Do NOT invent arbitrary prices or random numbers. Evaluate the exact mathematical probability that:
1. {ticker} enters/tests the Pine Script Buy Zone [${pine_entry_bot:.2f} – ${pine_entry_top:.2f}] within 14 days.
2. {ticker} reaches Pine Script Profit Target 1 of ${pine_target1:.2f} before Stop Loss within 30 days.
3. {ticker} closes below Pine Script Tactical Stop Loss of ${pine_stop:.2f} before Target within 45 days.
"""
    return tape_pead


# ---------------------------------------------------------------------------
# Sanitize data window for independent model
# ---------------------------------------------------------------------------

def sanitize_dw_for_independent(dw: dict) -> str:
    """Remove proprietary Pine Script signals from *dw* for Model B (independent)."""
    if not dw:
        return "{}"
    blacklist = [
        "action", "pine", "entry", "stop loss", "long stop", "short stop",
        "long target", "short target", "setup score", "pressure score",
        "long rr", "rr to target", "rev zone", "long ignition", "long anchor",
        "long_zone", "long zone", "short zone", "sigma", "evidence",
        "overextension", "exhaustion gradient", "ext z", "ext pct",
        "pattern mask", "pattern age", "warning mask", "warning age",
        "level mask", "level age", "signal pack", "premove pack",
        "zone rr flags", "fade gate", "ignition fresh", "revanth",
        "bible", "pillar", "entry at market", "mtf long", "mtf short",
        "zone 0 long", "zone 0 short", "_premove", "_long_zone",
        "_consecutive_bars_in_long_zone", "_long_anchor_name",
        "buy score", "sell score", "dir prob", "directional probability", "direction prob",
        "target_1", "target_2", "stop_loss", "tactical_stop", "_monte_carlo_markdown",
        "energy iv30", "energy iv rank", "energy iv hv",
    ]

    def is_proprietary(key: str) -> bool:
        k = key.lower()
        if any(b in k for b in blacklist):
            return True
        if "stage" in k and any(x in k for x in ["1=", "1 base", "age"]):
            return True
        if "regime" in k and any(x in k for x in ["0hlt", "0 hlt", "0="]):
            return True
        return False

    cleaned = {}
    _pine_mc_keys = {"p_target_first_pct", "p_stop_first_pct", "p_neither_pct", "p_reach_target_pct", "p_reach_stop_pct"}
    for k, v in dw.items():
        if is_proprietary(k):
            continue
        if k == "monte_carlo_horizons" and isinstance(v, dict):
            cleaned[k] = {
                hk: {ik: iv for ik, iv in hv.items() if ik not in _pine_mc_keys} if isinstance(hv, dict) else hv
                for hk, hv in v.items()
            }
        else:
            cleaned[k] = v
    # Reconcile legacy pre-fix snapshots where Energy IV30 overwrote iv30/vrp_regime alongside live tastytrade_iv_30d
    try:
        tt_iv = float(dw.get("tastytrade_iv_30d") or 0)
        hv_20 = float(dw.get("hv20") or dw.get("HV20 Ann Pct") or 0)
        if tt_iv > 0 and hv_20 > 0 and dw.get("vol_regime_source") != "tastytrade":
            diff = round(tt_iv - hv_20, 2)
            cleaned["iv30"] = round(tt_iv, 2)
            cleaned["iv_hv_diff"] = diff
            cleaned["vol_regime_source"] = "tastytrade"
            if dw.get("tastytrade_volatility_regime"):
                cleaned["vrp_regime"] = dw["tastytrade_volatility_regime"]
            elif diff > 25:
                cleaned["vrp_regime"] = "EXTREME_VOLATILITY_INFLATION (Favor Defined-Risk Credit Spreads / High Premium Selling)"
            elif diff > 8:
                cleaned["vrp_regime"] = "MODERATE_VOLATILITY_INFLATION (Credit Spreads favored over outright Long calls/puts)"
            elif diff < -8:
                cleaned["vrp_regime"] = "NEGATIVE_VRP (IV below realized HV20 — Favor Debit Spreads / LEAPS)"
            else:
                cleaned["vrp_regime"] = "FAIRLY_PRICED_VOLATILITY (Balanced Debit / Credit Regime)"
    except (TypeError, ValueError):
        pass
    return json.dumps(cleaned, separators=(",", ":"))


def build_independent_mc_block(dw: dict) -> str:
    """Render objective, Pine-free 20,000-path HV20 price cones & volatility regime for Model B (Section 2f)."""
    if not isinstance(dw, dict) or not dw:
        return ""
    mc = dw.get("monte_carlo_horizons")
    parts = []
    spot = dw.get("spot_price") or dw.get("close") or dw.get("Close")
    hv20 = dw.get("hv20") or dw.get("HV20 Ann Pct")
    iv30 = dw.get("tastytrade_iv_30d") or dw.get("iv30")
    vrp = dw.get("tastytrade_volatility_regime") or dw.get("vrp_regime")
    if spot is not None or hv20 is not None or iv30 is not None:
        try:
            s_str = f"Spot ${float(spot):.2f}" if spot is not None else ""
            hv_str = f"HV20 {float(hv20):.1f}%" if hv20 is not None else ""
            iv_str = f"Broker IV30 {float(iv30):.1f}%" if iv30 is not None else ""
            vrp_str = f"VRP Regime: {vrp}" if vrp else ""
            parts.append("- " + " | ".join(x for x in (s_str, hv_str, iv_str, vrp_str) if x))
        except (TypeError, ValueError):
            pass
    if isinstance(mc, dict) and mc:
        parts.append("20,000-Path Zero-Drift HV20 Price Cones (pre-computed on host CPU — do NOT re-simulate GBM in Python):")
        parts.append("| Horizon | 5th Pct | 25th Pct | Median | 75th Pct | 95th Pct | Objective Barrier Touches |")
        parts.append("|---|---|---|---|---|---|---|")
        for hk in sorted(mc.keys(), key=lambda x: int(str(x)) if str(x).isdigit() else 999):
            r = mc[hk]
            if not isinstance(r, dict) or r.get("median") is None:
                continue
            bt = r.get("barrier_touches") or {}
            bt_s = ", ".join(f"{bk}: {bv}%" for bk, bv in bt.items()) if isinstance(bt, dict) and bt else "None"
            parts.append(
                f"| {hk}d | ${float(r['p05']):.2f} | ${float(r['p25']):.2f} | ${float(r['median']):.2f} "
                f"| ${float(r['p75']):.2f} | ${float(r['p95']):.2f} | {bt_s} |"
            )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Debate payload
# ---------------------------------------------------------------------------

def build_debate_payload(
    ticker: str,
    date_str: str,
    data_window_str: str,
    live_quote_block: str,
    unmasked_recency_block: str,
    news_dossier: str,
    fresh_news: str,
    macro_news: str,
    av_block: str,
    grounded_block: str,
    macro_grounded_block: str,
    gex_block: str,
    flags_block: str,
    engine_math_block: str,
    earnings_fact_block: str,
    preloaded_block: str,
    active_pos_block: str = "",
    darkpool_block: str = "",
) -> str:
    return f"""
        RESEARCH DATE: {date_str}

        {active_pos_block}

        --- 1. DATA WINDOW (Exact Math State from TradingView) ---
        {data_window_str}

        --- 1a. LIVE QUOTE ---
        {live_quote_block}

        {unmasked_recency_block}

        --- 2. NEWS RESEARCH DOSSIER ---
        {news_dossier}

        --- 2a. FRESH NEWS (LIVE) ---
        {fresh_news}

        --- 2b. MACRO NEWS (LIVE) ---
        {macro_news}

        --- 2c. FUNDAMENTAL & CATALYST INTEL ---
        {av_block}
        {grounded_block}
        {macro_grounded_block}

        {gex_block}

        {darkpool_block}

        --- 2d. ENGINE FLAGS ---
        {flags_block}
        {engine_math_block}

        --- 2e. EARNINGS DATE ---
        {earnings_fact_block}

        {preloaded_block}
        """



# ---------------------------------------------------------------------------
# Main Pass 2 user prompt
# ---------------------------------------------------------------------------

def build_user_prompt(
    ticker: str,
    date_str: str,
    data_window_str: str,
    live_quote_block: str,
    unmasked_recency_block: str,
    news_dossier: str,
    fresh_news: str,
    macro_news: str,
    av_block: str,
    institutional_block: str,
    grounded_block: str,
    macro_grounded_block: str,
    flags_block: str,
    engine_math_block: str,
    triggers_block: str,
    scenario_block: str,
    state_response_block: str,
    earnings_fact_block: str,
    preloaded_block: str,
    debate_block: str,
    daily_alerts_block: str,
    pine_setup_benchmark_block: str,
    csv_path: Path,
    dw_path: Path,
    options_block: str = "",
    active_pos_block: str = "",
    stale: bool = False,
    prior_plan_outcome_block: str = "",
    darkpool_block: str = "",
    sec_block: str = "",
    use_vision: bool = False,
    doc_side: str | None = None,
) -> str:
    side_directive = (
        "\n        ⚠️ CODE-LOCKED DOCUMENT SIDE: SHORT (SHADOW_SHORT — defined-risk put / fade-short research).\n"
        "        The deterministic pre-gate rejected the LONG lane on this bar. Evaluate the SHORT / defined-risk\n"
        "        bearish setup (or recommend CASH_SKIP / standing aside if short R:R or structure fails); do NOT pitch a fresh LONG entry.\n"
        if str(doc_side or "").upper() == "SHORT"
        else ""
    )
    prior_plan_section = (
        f"""
--- 0a. PRIOR PLAN OUTCOME (what the previous plan's levels actually did) ---
{prior_plan_outcome_block}
⚠️ This is HISTORY, not levels to copy: it tells you which levels were crossed, when,
and whether they held on close — including whether a breakout trigger fired and held,
failed and closed back, or was never reached. Derive your fresh levels from the CURRENT
Data Window below; never conclude a level was untriggered from the spot price alone.

"""
        if prior_plan_outcome_block
        else ""
    )
    vision_section = (
        f"## 2B. MULTIMODAL CHART STATE (Vision Chart Images Attached)\n"
        f"- Image 1 (`{ticker}_chart_plain.png`): Clean naked candlesticks & volume sub-pane for swing pivots, pin bars, and gaps.\n"
        f"- Image 2 (`{ticker}_chart_zoom.png`): 90-day indicator overlay with Darvas boxes, VP POC/VAH/VAL, and AVWAPs."
        if use_vision else
        "## 2B. PRICE ACTION & STRUCTURE SOURCE (Deterministic 340-Bar OHLCV CSV + Plugins)\n"
        "- All swing pivots, rejection tails (pin bars), Darvas compression boxes, zone dwell/touch counts, Volume Profile POC/VAH/VAL/HVN, and Anchored VWAPs are provided deterministically in the Data Window, Analytics Plugins, and `df` CSV (`get_candles` / `execute_python_code`) — use those exact numeric series directly."
    )
    return f"""
        RESEARCH DATE: {date_str}   (SYSTEM/TODAY: {datetime.now().strftime("%Y-%m-%d")})
        VERIFY every macro, CPI, Fed, and earnings reference against this date. Do NOT assume
        prior-session news is current.

        I am requesting a Deep Research Validation for the ticker: {ticker}.
{side_directive}
        {active_pos_block}

{prior_plan_section}
        --- 1. DATA WINDOW (Exact Math State from TradingView — the last CLOSED bar) ---
        {data_window_str}

        {pine_setup_benchmark_block}

        --- 1a. LIVE QUOTE (pre-fetched at run time — where the market is NOW) ---
        {live_quote_block}

        {unmasked_recency_block}

        ⚠️ CRITICAL BITMASK RULE FOR REVERSAL PATTERN MASK:
        When filling the Reversal Pattern Mask table row in your output report, you MUST copy the exact pattern names and polarities from Section 1b (UNMASKED PATTERN & RECENCY SIGNALS). Do NOT infer or change suffixes.
        - Bit 256 IS HIKKAKE_BULL (Bullish) — NOT Hikkake Bear
        - Bit 1024 IS OOPS_BULL (Bullish) — NOT Oops Bear
        - Bit 512 IS HIKKAKE_BEAR (Bearish)
        - Bit 2048 IS OOPS_BEAR (Bearish)

        --- 2. NEWS RESEARCH DOSSIER (Pre-compiled by Local Pipeline) ---
        {news_dossier}
        {"(NOTE: this cached dossier is STALE — written on a different date. Prefer live tools.)" if stale else ""}

        --- 2a. FRESH NEWS (LIVE) ---
        {fresh_news}

        --- 2b. MACRO NEWS (LIVE) ---
        {macro_news}

        --- 2c. FUNDAMENTAL & CATALYST INTEL (fetched live for this ticker) ---
        {av_block}
        {institutional_block}
        {grounded_block}

        {sec_block}

        --- 2c-ii. MACRO GROUNDING (Google Search) ---
        {macro_grounded_block}

        --- 2c-iv. OPTIONS MARKET & GEX (live chain + TV strategies) ---
        {options_block}

        {darkpool_block}

        --- 2d. ENGINE FLAGS (deterministic) ---
        {flags_block}

        --- 2d-i. ENGINE MATH (deterministic — already computed, do not recompute) ---
        {engine_math_block}

        --- 2d-ii. BUY-TRIGGER GAP ENGINE (deterministic gate distances) ---
        {triggers_block}

        --- 2d-iii. PRICE SCENARIO TRAJECTORY ---
        {scenario_block}

        --- 2d-iv. STATE RESPONSE (historical, honest) ---
        {state_response_block}

        --- 2e. EARNINGS DATE (deterministic where available) ---
        {earnings_fact_block}

        {preloaded_block}

        {debate_block}

        {daily_alerts_block}

        {vision_section}

        --- 2g. QUANTITATIVE SANDBOX & 1-YEAR HISTORICAL DATA DICTIONARY (`df` & `dw`) ---
        The quantitative sandbox (`execute_python_code`) automatically pre-loads:
        - `df`: 300 daily bars x 85 columns (CSV File: `{csv_path}`) — column semantics per the Revanth Bible in the system prompt:
          OHLCV/RVOL `time open high low close Volume` `RVOL Vs Avg` `Z Volume` | MAs `Sprint Line EMA` `Hull Baseline HMA` `MA 20 Fast` `MA 50 Mid` `MA 200 Slow` `Weinstein MA 150` `Golden Cross` `Death Cross` |
          scores/stages `Buy Score` `Sell Score` `Buy Sigma Evidence` `Sell Sigma Evidence` `Stage 1 Base 2 Up 3 Top 4 Down` `Stage Age Bars` `Action Long Code` `Regime 0 Hlt 1 Ext 2 Clmx 3 Dist 4 Dn 5 Ign 6 Sqz` |
          zones/RR `Long Entry Zone Bot` `Long Entry Zone Top` `Long Stop Loss` `Long Target` `Long Target T1 Waypoint` `Short Entry Zone Bot` `Short Entry Zone Top` `Short Stop Loss` `Short Target` `Long RR At Market` `RR To Target` `Entry At Market 0No 1L 2S 3Both` `Long Ignition Fresh Breakout` |
          extension/momentum `Ext Pct vs MA200` `Exhaustion Gradient` `Ext Z Self Relative` `Z Velocity` `Z RSI` `Z Elasticity` `Trend Bars Up` |
          VP/AVWAP `Darvas Box Top` `VP POC` `VP VAH` `VP VAL` `VP HVN Above` `VP HVN Below` `AVWAP Support` `AVWAP Resistance` |
          vol/energy `HV20 Ann Pct` `Energy IV30 Ann Pct` `Energy IV Rank Pct` `Energy IV HV Spread` `Energy State 3 Exp 2 Warm 1 Sqz 0 Dorm` `Exp Move Pct 21b` `ADX 14` `DMI DI Plus` `DMI DI Minus` |
          masks `Signal Pack` (bit 32 = PB-funnel gate) `Reversal Pattern Mask` `Bear Warning Mask` `Weak Level Mask` `MTF Long Short Pack`
        - `dw`: Latest closed bar dictionary (JSON File: `{dw_path}`)
        - `np`, `pd`, `scipy`, `stats`, `math`, `json`, `datetime`

        LIVE TOOLS: `detect_candlestick_patterns` (1y OHLCV patterns), `fetch_finnhub_news`, `fetch_alpaca_news`,
        `search_web`, `fetch_options_chain` (Greeks, short-dated + LEAPS strikes, real contract quotes),
        `run_quantitative_plugin` ('monte_carlo','candlestick_patterns','order_flow','earnings_history','squeeze_expansion','htf_confluence','valuation','all'),
        `fetch_prior_research` (most recent prior report, last 14 days — audit thesis drift and stalk states; never copy or anchor to its levels: all tactical levels come strictly from the CURRENT Pine Data Window),
        `execute_python_code` (bespoke quant only — Monte Carlo, IV/HV and MA extensions in 2g are already pre-computed; use them directly).

        Form your OWN independent verdict from the Data Window, chart, news, and the LIVE data you pull - do not 
        assume any prior read is correct. Act as Senior Quantitative Portfolio Manager and EMIT a single-pass, high-conviction trade thesis:
        - ACCURATE STRUCTURAL R:R: Calculate mathematical R:R as `(Target 1 - Entry) / (Entry - Tactical Stop)`. Adhere strictly to validated zone geometry, stop levels, and measured R:R requirements; do not override or invent artificial floors to bypass zone rules.
        - OPTIONS PLAN (ACTIONABLE POSITIVE EXPECTANCY): For bullish directional setups, prioritize BULL CALL DEBIT SPREADS (30-45 DTE, ATM long / OTM short at Target 1, targeting >= 1.5:1 to 3:1 R:R in trader's favor) or Deep ITM LEAPS (0.75-0.85 delta). FORBIDDEN: NEVER propose near-the-money credit spreads with short strikes inside 5% of spot or above the tactical stop loss (risking > 3:1 to make 1 is mathematically flawed). If an edge-appropriate options structure collecting >= 25% of width strictly below the stop does not exist, set options structure to NONE and trade equity shares.
        - CONVICTION and risk/reward rationale.
        
        CRITICAL: Emit your final Portfolio Manager Thesis EXACTLY as instructed in the system prompt format.
        CRITICAL: At the very end of your response, you MUST append a strict JSON array of falsifiable predictions with exact probabilities (the "SUPERFORECASTING PREDICTIONS" block) exactly as shown in the example.
        """


# ---------------------------------------------------------------------------
# Independent (Model B) user prompt
# ---------------------------------------------------------------------------

def build_independent_user_prompt(
    ticker: str,
    date_str: str,
    independent_dw_str: str,
    live_quote_block: str,
    news_dossier: str,
    fresh_news: str,
    macro_news: str,
    av_block: str,
    institutional_block: str,
    grounded_block: str,
    macro_grounded_block: str,
    earnings_fact_block: str,
    csv_path: Path,
    dw_path: Path,
    sec_block: str = "",
    quant_facts_block: str = "",
    mc_baseline_block: str = "",
) -> str:
    sec_2f_body = "\n\n".join(x for x in (mc_baseline_block.strip(), quant_facts_block.strip()) if x)
    sec_2f = (
        f"\n        --- 2f. DETERMINISTIC QUANTITATIVE BASELINE, PRICE CONES & EMPIRICAL BASE RATES (CPU) ---\n{sec_2f_body}\n"
        if sec_2f_body
        else ""
    )
    return f"""
        RESEARCH DATE: {date_str}   (SYSTEM/TODAY: {datetime.now().strftime("%Y-%m-%d")})
        VERIFY every macro, CPI, Fed, and earnings reference against this date.

        I am requesting an INDEPENDENT Macro & Technical Analysis for the ticker: {ticker}.

        --- 1. OBJECTIVE MARKET DATA & VOLUME PROFILE (TradingView Closed Bar Snapshot) ---
        {independent_dw_str}

        --- 1a. LIVE QUOTE (pre-fetched at run time) ---
        {live_quote_block}

        --- 2. NEWS RESEARCH DOSSIER ---
        {news_dossier}

        --- 2a. FRESH NEWS (LIVE) ---
        {fresh_news}

        --- 2b. MACRO NEWS (LIVE) ---
        {macro_news}

        --- 2c. FUNDAMENTAL & CATALYST INTEL ---
        {av_block}
        {institutional_block}
        {grounded_block}

        {sec_block}

        --- 2c-ii. MACRO GROUNDING ---
        {macro_grounded_block}

        --- 2e. EARNINGS DATE ---
        {earnings_fact_block}
{sec_2f}
        ## MULTIMODAL CHART STATE (Vision Image Provided)
        - Image 1: Naked Japanese candlesticks & raw volume (pure price action, support/resistance structure).

        --- QUANTITATIVE SANDBOX & 1-YEAR HISTORICAL DATAFRAME (`df`) ---
        The quantitative sandbox (`execute_python_code`) pre-loads:
        - `df`: 300 daily bars historical dataframe (CSV File: `{csv_path}`)
        - `dw`: Latest closed bar dictionary (JSON File: `{dw_path}`)
        - `np`, `pd`, `scipy`, `stats`, `talib` (all 161 TA-Lib indicator & candlestick C-routines), `math`, `json`, `datetime`
        - Live tools: `fetch_options_chain`, `detect_candlestick_patterns`, `run_quantitative_plugin`.

        MANDATORY QUANTITATIVE WORKFLOW (EXECUTE BEFORE WRITING REPORT):
        1. Act as Lead Quantitative Trader & Macro Strategist operating independently.
        2. MANDATORY TOOL EXECUTION: You MUST emit any needed tools (`fetch_options_chain`, `detect_candlestick_patterns`, and any specialized plugins or bespoke `execute_python_code`) SIMULTANEOUSLY in PARALLEL in your first response batch before writing narrative text.
           - NOTE: 20,000-path Monte Carlo price cones, empirical forward-return base rates, macro event ISO dates, 52W High/Low, and moving average extensions are ALREADY pre-computed on the host CPU in Section 2f above. Cite those exact baselines directly and do NOT re-simulate GBM Monte Carlo in `execute_python_code`.
           - In `fetch_options_chain`, retrieve the live options chain to price actionable calls, puts, and spreads.
        3. FINAL REPORT: Only after receiving and verifying the quantitative tool calculations, synthesize the macro backdrop vs micro company catalysts and output your final structured Markdown thesis following the independent format.
        """
