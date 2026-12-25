"""pipeline.py — thin orchestrator for the deep research pipeline.

This is the new home of ``run_deep_research()`` after the monolith was
decomposed into focused sub-modules.  The function itself is now ~120 lines;
all heavy logic lives in the sibling modules.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import config
from src.logic.thesis_drift import ThesisDriftChecker

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Standalone Ponytail PM review (was at module level in the old file)
# ---------------------------------------------------------------------------

def run_ponytail_pm_review(
    ticker: str,
    date_str: str,
    triage_record: dict,
    dw_dict: dict,
    news_dossier: str,
    fresh_news: str,
    macro_news: str,
    force_local: bool = False,
) -> str:
    """Run a quick local Ponytail PM review pass (no multimodal, no tools).

    Returns the LLM text response.
    """
    from src.clients.llm_client import query_local_llm
    from src.logic.deep_research.context_builder import (
        format_engine_math_block,
        format_flags_block,
    )

    flags = triage_record.get("flags") or [] if isinstance(triage_record, dict) else []
    flags_block = format_flags_block(flags)
    engine_math_block = format_engine_math_block(triage_record)
    data_window_str = __import__("json").dumps(dw_dict, indent=2) if dw_dict else "{}"

    ponytail_path = config.BASE_DIR / "gems" / "ponytail_finance.md"
    ponytail_text = ponytail_path.read_text(encoding="utf-8") if ponytail_path.exists() else ""

    system_prompt = (
        f"--- PONYTAIL FINANCE (Occam's Razor & PM Discipline) ---\n{ponytail_text}\n\n"
        "You are the Ponytail Senior Portfolio Manager. Perform a quick no-frills review."
    )
    user_prompt = (
        f"TICKER: {ticker} | DATE: {date_str}\n\n"
        f"--- DATA WINDOW ---\n{data_window_str}\n\n"
        f"{flags_block}\n\n{engine_math_block}\n\n"
        f"--- NEWS DOSSIER ---\n{news_dossier}\n\n"
        f"--- FRESH NEWS ---\n{fresh_news}\n\n"
        f"--- MACRO NEWS ---\n{macro_news}\n\n"
        "Issue your concise PM verdict."
    )

    return query_local_llm(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        use_openrouter=not force_local,
        use_tools=False,
        disable_thinking=True,
        max_tokens=2048,
    )


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def run_deep_research(
    date_str: str,
    target_ticker: Optional[str] = None,
    force_local: bool = False,
    force: bool = False,
    tier: str = "MID",
    job_id: Optional[str] = None,
):
    """
    Automates the Deep Research validation phase using OpenAI-compatible tool calling.

    Tiers:
      - LITE: Bull/Bear Debate + Dual Models (tool rounds capped at 1) + PM Arbitration.
      - MID (default): Bull/Bear Debate + Dual Models (tool rounds capped at MID_MAX_TOOL_ROUNDS=4) + PM Arbitration.
      - FULL: Full multi-pass flow (Bull/Bear Debate, Model A, Model B, PM Arbitration).
      - CLOUD: MID depth, but every LLM call (debate, Models A/B, judge, planner, drift check)
        is routed to the external provider. Requires a remote key; no local fallback.
    """
    tier = str(tier or os.getenv("DEEP_RESEARCH_TIER", "MID")).upper().strip()
    if tier not in ("LITE", "MID", "FULL", "CLOUD"):
        tier = "MID"
    is_cloud = tier == "CLOUD"
    if is_cloud and force_local:
        logger.error("CLOUD tier requires an external model; --local is incompatible. Aborting.")
        return
    if is_cloud:
        # Every LLM helper in this process (grounded planner, drift check, contract writer)
        # reads this flag and routes to the external provider.
        os.environ["DEEP_RESEARCH_CLOUD"] = "1"
    elif force_local:
        os.environ["FORCE_LOCAL_WRITER"] = "1"

    import time
    from src.tracking.watch_manager import record_research_timing
    from src.logic.deep_research.artifact_loader import (
        load_data_window,
        load_news_dossier,
        resolve_artifact_paths,
        resolve_triage,
    )
    from src.logic.deep_research.arbitration import run_arbitration
    from src.logic.deep_research.context_builder import (
        build_daily_alerts_block,
        build_debate_payload,
        build_independent_user_prompt,
        build_pine_benchmark_block,
        build_true_market_and_pead_block,
        build_preloaded_block,
        build_user_prompt,
        format_engine_math_block,
        format_flags_block,
        format_scenario_block,
        format_state_response_block,
        format_triggers_block,
        format_unmasked_recency_block,
        sanitize_dw_for_independent,
    )
    from src.logic.deep_research.debate import format_debate_block, format_debate_markdown, run_debate
    from src.logic.deep_research.live_fetcher import (
        fetch_live_context,
        pull_macro_news,
        save_deep_context,
    )
    from src.logic.deep_research.output_writer import save_model_a_report, save_model_b_report
    from src.logic.deep_research.pass2 import run_pass2, _call_model, _detect_provider
    from src.clients.llm_client import LocalLLMUnreachableError, assert_local_llm_ready
    from src.logic.deep_research.tv_strategies import load_tv_strategies

    triage_dir = config.BASE_DIR / "data" / "triage" / date_str
    deep_dir = triage_dir / "_DEEP_RESEARCH"
    raw_dir = config.BASE_DIR / "data" / "raw" / date_str
    try:
        _explore = {str(t).upper() for t in json.loads((triage_dir / "explore.json").read_text(encoding="utf-8"))}
    except Exception:
        _explore = set()

    # ------------------------------------------------------------------
    # Helper: find artifact sub-directory for a ticker
    # ------------------------------------------------------------------
    def _triage_subdir_for(tkr: str) -> Path | None:
        safe = tkr.replace(":", "_")
        for d in (deep_dir / safe, deep_dir, triage_dir / "force" / safe, triage_dir / "force"):
            if (d / f"{safe}_chart.png").exists() or (d / f"{safe}_thesis.json").exists():
                return d
        if (raw_dir / safe).exists() and any((raw_dir / safe).iterdir()):
            return raw_dir / safe
        return None

    _held_cache: Optional[set[str]] = None

    def _is_held_in_portfolio(sym: str) -> bool:
        nonlocal _held_cache
        if _held_cache is None:
            held: set[str] = set()
            try:
                from src.tracking.position_state import list_open
                positions = list_open()
                pos_list = positions.values() if isinstance(positions, dict) else positions
                held.update(str(p.get("ticker", "")).upper() for p in pos_list)
            except Exception:
                pass
            try:
                from src.clients.schwab_client import get_all_active_positions
                held.update(str(p.get("ticker", "")).upper() for p in get_all_active_positions())
            except Exception:
                pass
            _held_cache = held
        return sym.upper().strip() in _held_cache

    def _has_recent_unchanged_research(sym: str, target_date: str, dw: dict) -> bool:
        if force or sym.upper() in _explore:
            return False
        try:
            from src.tracking.watch_manager import get_last_researched
            rec = get_last_researched(sym)
            if not rec:
                return False

            last_dt_str = rec.get("last_researched_date")
            if not last_dt_str:
                return False

            from datetime import datetime
            t_dt = datetime.strptime(target_date, "%Y-%m-%d").date()
            r_dt = datetime.strptime(last_dt_str, "%Y-%m-%d").date()
            diff_days = (t_dt - r_dt).days

            # Only skip if within 3 trading days (~5 calendar days)
            if not (0 <= diff_days <= 5):
                return False

            # Compare action code, in-zone, R:R at market, stop and target
            try:
                cur_ac_raw = dw.get("Action Long Code")
                if cur_ac_raw is None and dw.get("Context Action Pack") is not None:
                    cur_ac = int(round(float(dw.get("Context Action Pack")))) % 32
                elif cur_ac_raw is not None:
                    cur_ac = int(round(float(cur_ac_raw)))
                else:
                    cur_ac = 0
            except (ValueError, TypeError):
                cur_ac = 0
            try:
                raw_z = dw.get("Zone RR Flags Pack") or dw.get("zone_rr_flags_pack")
                if raw_z is not None:
                    cur_iz = int(round(float(raw_z))) & 1
                else:
                    cur_iz = 1 if (dw.get("Long In Zone") or dw.get("in_zone")) else 0
            except (ValueError, TypeError):
                cur_iz = 0
            try:
                cur_rr_mkt = float(dw.get("Long RR At Market") or dw.get("rr_at_market") or 0.0)
            except (ValueError, TypeError):
                cur_rr_mkt = 0.0
            try:
                cur_stop = float(dw.get("Long Stop Loss") or dw.get("tactical_stop") or 0.0)
            except (ValueError, TypeError):
                cur_stop = 0.0
            try:
                cur_tgt = float(dw.get("Long Target") or dw.get("target_1") or 0.0)
            except (ValueError, TypeError):
                cur_tgt = 0.0

            try:
                old_ac = int(round(float(rec.get("action_code") or 0)))
            except (ValueError, TypeError):
                old_ac = 0
            old_iz = int(rec.get("in_zone") or 0)
            try:
                old_rr_mkt = float(rec.get("rr_at_market") or 0.0)
            except (ValueError, TypeError):
                old_rr_mkt = 0.0
            try:
                old_stop = float(rec.get("stop") or 0.0)
            except (ValueError, TypeError):
                old_stop = 0.0
            try:
                old_tgt = float(rec.get("target") or 0.0)
            except (ValueError, TypeError):
                old_tgt = 0.0

            # Key on gate state and Pine zone/stop within 0.25 ATR (not recomputed RR)
            atr_val = None
            for k in ("RSI2 ATR14", "rsi2_atr14", "atr14", "ATR 14", "ATR", "atr"):
                if dw.get(k) is not None:
                    try:
                        v = float(dw[k])
                        if v > 0:
                            atr_val = v
                            break
                    except (ValueError, TypeError):
                        pass
            if atr_val is None and rec.get("atr_at_signal") is not None:
                try:
                    v = float(rec["atr_at_signal"])
                    if v > 0:
                        atr_val = v
                except (ValueError, TypeError):
                    pass
            if atr_val is None or atr_val <= 0:
                return False
            tol = 0.25 * atr_val

            if cur_ac == old_ac and cur_iz == old_iz:
                if abs(cur_stop - old_stop) <= tol and abs(cur_tgt - old_tgt) <= tol:
                    return True
        except Exception as e:
            logger.debug(f"Error checking last_researched for {sym}: {e}")
        return False

    # ------------------------------------------------------------------
    # Resolve ticker list
    # ------------------------------------------------------------------
    chart_files: list[str] = []

    if target_ticker:
        target_tickers = [t.strip() for t in target_ticker.split(",") if t.strip()]
        for single_ticker in target_tickers:
            safe_target = single_ticker.replace(":", "_")
            tdir = _triage_subdir_for(single_ticker)
            target_file = (tdir or (raw_dir / safe_target) or raw_dir) / f"{safe_target}_chart.png"
            dw_check = (tdir or (raw_dir / safe_target) or raw_dir) / f"{safe_target}_datawindow.json"

            if not target_file.exists() or not dw_check.exists():
                logger.info(
                    f"[{single_ticker}] Fresh chart/DataWindow missing for {date_str}. "
                    f"Running targeted scrape + local research..."
                )
                try:
                    base_cmd = [config.get_python_exe()]
                    subprocess.run(
                        base_cmd + [str(config.BASE_DIR / "run_swing_research.py"), date_str, "--ticker", single_ticker],
                        check=True,
                    )
                    # CLOUD runs every LLM call externally; the deterministic Data Window
                    # triage below is enough, so skip the local-LLM research pass.
                    if not is_cloud:
                        subprocess.run(
                            base_cmd + [str(config.BASE_DIR / "run_local_research.py"), date_str, "--ticker", single_ticker],
                            check=True,
                        )
                except Exception as e:
                    logger.error(f"[{single_ticker}] Error running scraper: {e}")

            # Re-check after potential scrape
            tdir = _triage_subdir_for(single_ticker)
            target_file = (tdir or (raw_dir / safe_target) or raw_dir) / f"{safe_target}_chart.png"
            if not target_file.exists():
                target_file = raw_dir / f"{safe_target}_chart.png"

            if target_file.exists():
                chart_files.append(str(target_file))
            else:
                logger.error(
                    f"[{single_ticker}] Target artifacts not found for date {date_str}. "
                    f"Aborting to avoid using stale cross-date data."
                )
    else:
        # Batch mode: discover from _DEEP_RESEARCH and force folders
        flagged_map = {}
        flagged = []
        for sub in ("_DEEP_RESEARCH", "force"):
            sd = triage_dir / sub
            if not sd.exists():
                continue
            for thesis_file in glob.glob(str(sd / "**" / "*_thesis.json"), recursive=True):
                t = Path(thesis_file).name.replace("_thesis.json", "").upper()
                if t not in flagged_map:
                    t_parent = Path(thesis_file).parent
                    from src.logic.deep_research.artifact_loader import load_triage_record
                    rec = load_triage_record(raw_dir, deep_dir, t, tdir=t_parent)
                    if isinstance(rec, dict):
                        if not rec.get("ticker"):
                            rec["ticker"] = t
                    else:
                        rec = {"ticker": t}
                    flagged_map[t] = rec
                    flagged.append((t, rec))

        from src.logic.data_window_filter import rank_pass_tickers
        cap = int(os.getenv("DEEP_RESEARCH_CAP", "0"))
        ranked_recs = rank_pass_tickers([r for _, r in flagged if r])
        
        # Build ordered list of ranked tickers
        ranked_tickers = []
        for r in ranked_recs:
            sym = str(r.get("ticker", "")).upper()
            if sym and sym not in ranked_tickers:
                ranked_tickers.append(sym)
        for t, _ in flagged:
            if t.upper() not in ranked_tickers:
                ranked_tickers.append(t.upper())

        kept_tickers = ranked_tickers if cap <= 0 else ranked_tickers[:cap]
        keep = set(kept_tickers)
        logger.info(
            f"Deep-research cap {cap or 'uncapped'}: {len(flagged)} flagged -> "
            f"{len(keep)} kept ({kept_tickers})."
        )

        for t, rec in flagged:
            if rec and cap > 0 and t.upper() not in keep:
                logger.info(f"[{t}] Below deep-research cap ({cap}) - deferred.")

        # Build chart_files strictly in prioritized ranked order
        for t in kept_tickers:
            tdir = _triage_subdir_for(t) or (raw_dir / t) or raw_dir
            matches = glob.glob(str(tdir / f"{t}_*.png")) or glob.glob(str(raw_dir / f"{t}_*.png"))
            if matches:
                chart_files.append(matches[0])
            else:
                target_file = tdir / f"{t}_chart.png"
                if target_file.exists():
                    chart_files.append(str(target_file))
                else:
                    raw_target = raw_dir / f"{t}_chart.png"
                    if raw_target.exists():
                        chart_files.append(str(raw_target))

        # Deduplicate while strictly preserving ranked priority order
        seen_charts = set()
        chart_files = [cf for cf in chart_files if not (cf in seen_charts or seen_charts.add(cf))]

    if not chart_files:
        logger.warning("No charts found for deep research.")
        return

    # ------------------------------------------------------------------
    # Load gem / system prompt files (once per run — prefix-cache friendly)
    # ------------------------------------------------------------------
    gem_dir = config.BASE_DIR / "gems"
    original_gem_path = gem_dir / "revanth-original-gem.md"
    response_path = gem_dir / "response.md"
    bible_path = gem_dir / "revanth-bible.md"
    ponytail_path = gem_dir / "ponytail_finance.md"
    independent_gem_path = gem_dir / "independent_gem.md"
    independent_response_path = gem_dir / "independent_response.md"

    if not (original_gem_path.exists() and response_path.exists() and bible_path.exists()):
        logger.error("Cannot find Deep Research Gem files.")
        return

    gem_text = original_gem_path.read_text(encoding="utf-8")
    response_text = response_path.read_text(encoding="utf-8")
    from src.logic.deep_research.bible_slice import route_bible, slim_bible

    bible_raw = bible_path.read_text(encoding="utf-8")
    bible_slim = slim_bible(bible_raw)
    ponytail_text = ponytail_path.read_text(encoding="utf-8") if ponytail_path.exists() else ""
    independent_gem_text = independent_gem_path.read_text(encoding="utf-8") if independent_gem_path.exists() else ""
    independent_response_text = independent_response_path.read_text(encoding="utf-8") if independent_response_path.exists() else ""

    few_shot_example = ""
    example_path = gem_dir / "few_shot_template.md"
    if example_path.exists():
        few_shot_example = example_path.read_text(encoding="utf-8")

    # Fail fast: if this run resolves to the local GPU (no remote key, or --local),
    # a dead llama-server must abort here instead of letting every ticker burn its
    # prefetch/debate budget and then write a contract report with an empty Model A.
    will_use_remote, provider_label = _detect_provider(not force_local)
    logger.info(f"Deep research provider: {provider_label}")
    if is_cloud and not will_use_remote:
        logger.error(
            "CLOUD tier selected but no external model key is configured "
            "(META_AI_API_KEY / OPENROUTER_KEY / OPENROUTER_API_KEY / CHAT_OPENROUTER_API_KEY). Aborting."
        )
        return
    if not will_use_remote:
        assert_local_llm_ready()

    def _model_a_system_prompt(dw: dict) -> str:
        # On local GPU, use fixed slim_bible() so the ~70k [TOOLS + SYSTEM] prefix stays byte-identical
        # across tickers and hits llama-server's KV prefix cache (~12 min prefill -> ~2 min on ticker #2+).
        b_txt = route_bible(bible_raw, dw) if will_use_remote else bible_slim
        return (
            f"--- PONYTAIL FINANCE (Occam's Razor & PM Discipline) ---\n{ponytail_text}\n\n"
            f"{gem_text}\n\n"
            f"--- REVANTH BIBLE (Rules & Framework) ---\n{b_txt}\n\n"
            f"--- STRICT EXAMPLE OF THE EXACT FORMAT, ASCII ART, AND DEPTH YOU MUST OUTPUT ---\n{few_shot_example}\n\n"
            f"{response_text}"
        )
    system_prompt_independent = (
        f"--- PONYTAIL FINANCE (Occam's Razor & PM Discipline) ---\n{ponytail_text}\n\n"
        f"{independent_gem_text}\n\n"
        f"{independent_response_text}"
    )

    logger.info(
        f"Starting Agentic Deep Research Phase for {len(chart_files)} tickers "
        f"(Dual Report Mode: Proprietary + Independent)..."
    )

    _drift_checker = ThesisDriftChecker()
    macro_news = pull_macro_news(date_str)

    # ------------------------------------------------------------------
    # Per-ticker loop
    # ------------------------------------------------------------------
    seen_tickers: set[str] = set()
    for chart_path in chart_files:
        raw_name = Path(chart_path).name.replace("_chart.png", "")
        ticker = raw_name.split("_")[-1].upper()
        if ticker in seen_tickers:
            continue
        seen_tickers.add(ticker)

        # Full tier runs for every eligible name; or uses explicit tier passed
        chosen_tier = tier

        t_ticker_start = time.time()
        logger.info(f"[{ticker}] Initiating Deep Research (Tier: {chosen_tier})...")

        ticker_raw_dir = raw_dir / ticker
        ticker_raw_dir.mkdir(parents=True, exist_ok=True)
        tdir = _triage_subdir_for(ticker) or ticker_raw_dir

        paths = resolve_artifact_paths(ticker, tdir, raw_dir)
        out_path = tdir / f"{ticker}_gemini_thesis.md"

        # 1. Load data window
        dw_dict = load_data_window(ticker, paths["dw_json"])
        if not dw_dict:
            logger.error(
                f"[{ticker}] No valid Data Window found on disk for {date_str} at {paths['dw_json']}. "
                f"Aborting to prevent hallucinated thesis."
            )
            continue
        _has_zone = bool(dw_dict.get("Long Entry Zone Bot") or dw_dict.get("Long Entry Zone Top"))
        if _has_zone and not dw_dict.get("Long Entry") and not dw_dict.get("Long Stop Loss"):
            logger.error(
                f"[{ticker}] Data Window has long zone but null Long Entry/Stop/Target: stale TradingView "
                f"script build at scrape. Re-apply indicator to chart and re-scrape. Aborting (no null thesis)."
            )
            continue

        force_t = force or ticker.upper() in _explore
        # Check holding (MANAGE vs NEW)
        is_held = _is_held_in_portfolio(ticker)
        kind = "MANAGE" if is_held else "NEW"

        # 2. Resolve triage record
        triage_record, verdict_record = resolve_triage(ticker, dw_dict, raw_dir, deep_dir, tdir)
        if not (isinstance(triage_record, dict) and triage_record.get("setup_lane")) and dw_dict:
            try:
                from src.logic.data_window_filter import run_data_window_filter
                dw_filter_res = run_data_window_filter(ticker, dw_dict)
                if dw_filter_res.get("setup_lane"):
                    if not isinstance(triage_record, dict):
                        triage_record = {}
                    triage_record["setup_lane"] = dw_filter_res["setup_lane"]
                    if not verdict_record:
                        verdict_record = dw_filter_res
            except Exception as e_dwf:
                logger.debug(f"[{ticker}] DataWindowFilter triage lane derivation failed: {e_dwf}")

        # Explicit ticker / held checks come FIRST
        if target_ticker:
            triage_val = str(
                (triage_record.get("triage") if isinstance(triage_record, dict) else "")
                or (verdict_record.get("triage") if isinstance(verdict_record, dict) else "")
                or (triage_record.get("action") if isinstance(triage_record, dict) else "")
                or (verdict_record.get("action") if isinstance(verdict_record, dict) else "")
            ).upper()
            if is_held:
                kind = "MANAGE"
            elif triage_val == "CUT" and not force_t:
                logger.info(f"[{ticker}] Explicit ticker resolved to CUT triage and is not held in portfolio. Skipping deep research.")
                continue
            elif triage_val == "WATCH":
                if isinstance(triage_record, dict):
                    triage_record["setup_lane"] = "WATCH_SHADOW"
        elif not is_held and _has_recent_unchanged_research(ticker, date_str, dw_dict):
            # For non-held batch candidates, skip if researched within 3 trading days and key levels unchanged
            logger.info(f"[{ticker}] Already researched within 3 trading days with unchanged key levels. Skipping deep research.")
            continue

        from src.logic.data_window_filter import parse_data_window
        f_parsed = parse_data_window(dw_dict) if dw_dict else {}

        # ------------------------------------------------------------------
        # Pre-gate Evaluation: Far-from-gate shortcut (GATE_ONLY)
        # ------------------------------------------------------------------
        from src.tracking.rr_config import min_rr as _min_rr
        active_floor = _min_rr()

        rr_val = None
        for k in ("Long RR At Market", "long_rr_at_market", "rr_at_market"):
            if dw_dict.get(k) is not None:
                try:
                    rr_val = float(dw_dict[k])
                    break
                except (ValueError, TypeError):
                    pass

        # A resting limit above price is judged at the zone top (same basis as validate_levels), so a name
        # waiting for a pullback is not cut here for its at-market ratio.
        try:
            _zt = float(dw_dict.get("Long Entry Zone Top"))
            _st = float(dw_dict.get("Long Stop Loss"))
            _tg = float(dw_dict.get("Long Target"))
            _px = float(dw_dict.get("Close") or dw_dict.get("close"))
            if _st < _zt < _tg and _px > _zt and (_px - _zt) <= 0.5 * (_tg - _zt):
                rr_val = max(rr_val if rr_val is not None else 0.0, (_tg - _zt) / (_zt - _st))
        except (TypeError, ValueError):
            pass

        is_far_from_gate = False
        far_gate_reason = ""
        # A bearish candidate is not a failed long: a short-chosen triage row,
        # an exhaustion/extended action code, or a Stage 3/4 name is a defined-risk put candidate.
        _chosen = str((triage_record or {}).get("chosen_side") or "").lower() if isinstance(triage_record, dict) else ""
        _lane_pre = str((triage_record or {}).get("setup_lane") or "").upper() if isinstance(triage_record, dict) else ""
        _stage = 0
        try:
            _stage_raw = (triage_record or {}).get("stage") if isinstance(triage_record, dict) else None
            if _stage_raw is None:
                _stage_raw = f_parsed.get("stage")
            _stage = int(round(float(_stage_raw or 0)))
        except (TypeError, ValueError):
            _stage = 0
        # _pine_short is excluded: TradingView exports Short Stop/Target structure lines on ~95%
        # of charts (even Stage-2 bull stocks), so it disabled GATE_ONLY on almost every long and
        # routed 18 non-bearish tickers into SHADOW_SHORT in Nov. Structural short levels do not
        # make a short candidate — an actual short signal or Stage-3/4 does.
        short_candidate = bool(
            not is_held and (
                _chosen == "short"
                or f_parsed.get("action_long") in (17, 18)
                or _stage in (3, 4)
            )
        )
        if not force_t and not is_held:
            # RSI2 uses RSI2 ceiling/stop (not Long RR At Market) and QUALITY_BOTTOM_FISH uses
            # structural wide stops; do not pre-kill them with GATE_ONLY on tight Pine R:R.
            if rr_val is not None and rr_val < (active_floor * 0.5) and _lane_pre not in ("RSI2", "QUALITY_BOTTOM_FISH"):
                is_far_from_gate = True
                far_gate_reason = f"R:R at market ({rr_val:.2f}) is below half the active floor ({active_floor*0.5:.2f})"
            elif f_parsed.get("action_long") in (17, 18):
                is_far_from_gate = True
                far_gate_reason = f"Hard-blocked action code {f_parsed.get('action_long')} (EXHAUSTION / EXTENDED)"

        if is_far_from_gate and not force_t and not short_candidate:
            logger.info(f"[{ticker}] Pre-gate: Far from gate ({far_gate_reason}). Writing GATE_ONLY report (no LLM GPU time burned).")
            reports_dir = config.BASE_DIR / "reports" / date_str
            reports_dir.mkdir(parents=True, exist_ok=True)
            gate_only_md = (
                f"# {ticker} | GATE_ONLY PRE-FILTER ({date_str})\n\n"
                f"> **Verdict**: **CASH_SKIP / GATE_ONLY** | **Reason**: {far_gate_reason}\n\n"
                f"Candidate is far from the actionable execution gate. Deep research LLM inference skipped to preserve GPU slots."
            )
            (reports_dir / f"{ticker}_summary.md").write_text(gate_only_md, encoding="utf-8")
            (reports_dir / f"{ticker}_arbitration.md").write_text(gate_only_md, encoding="utf-8")
            elapsed_gate = round(time.time() - t_ticker_start, 3)
            record_research_timing(
                ticker=ticker, target_date=date_str, stage="GATE_ONLY", seconds=elapsed_gate,
                tier=chosen_tier, job_id=job_id, details=far_gate_reason,
            )
            record_research_timing(
                ticker=ticker, target_date=date_str, stage="TOTAL", seconds=elapsed_gate,
                tier=chosen_tier, job_id=job_id, details="GATE_ONLY complete",
            )
            continue

        contract_mode = os.getenv("RESEARCH_ENGINE", "contract").strip().lower() != "legacy"
        resolved_lane = (triage_record.get("setup_lane") if isinstance(triage_record, dict) else None) or "RR_SETUP"
        from datetime import datetime as _dt
        from src.logic.deep_research.deterministic import bar_is_forming, choose_side, load_bars, run_contract

        captured_at = _dt.fromtimestamp(paths["dw_json"].stat().st_mtime) if paths["dw_json"].exists() else _dt.now()
        _forming_side = bar_is_forming(dw_dict.get("bar_date") or dw_dict.get("time"), captured_at,
                                       (config.MARKET_CLOSE_HOUR, config.MARKET_CLOSE_MINUTE))
        _bars_side = load_bars(paths["dw_csv"]) if _forming_side else None
        doc_side = choose_side(dw_dict, resolved_lane, held=(kind == "MANAGE"),
                               allow_shadow_short=short_candidate, force=bool(force_t),
                               bars=_bars_side, forming=_forming_side)
        if doc_side == "SHORT":
            resolved_lane = "SHADOW_SHORT"
            logger.info(f"[{ticker}] SHADOW_SHORT: defined-risk put research (no live equity ticket)")
        flags = (triage_record.get("flags") if isinstance(triage_record, dict) else None) or []

        # No plan and nothing held: the contract can only write the NO TRADE stub,
        # so skip the live fetch, debate and Models A/B entirely.
        if contract_mode and doc_side is None:
            logger.info(f"[{ticker}] no long plan and not held: skipping Models A/B (NO TRADE)")
            t_stub_start = time.time()
            reports_dir = config.BASE_DIR / "reports" / date_str
            reports_dir.mkdir(parents=True, exist_ok=True)
            run_contract(ticker, date_str, dw_dict, side=None, setup_lane=resolved_lane, kind=kind,
                         captured_at=captured_at, inputs_md="", sources=[], position_block="",
                         tdir=tdir, raw_dir=raw_dir, reports_dir=reports_dir, csv_path=paths["dw_csv"])
            stub_sec = round(time.time() - t_stub_start, 3)
            record_research_timing(ticker=ticker, target_date=date_str, stage="ARBITRATION",
                                   seconds=stub_sec, tier=chosen_tier, job_id=job_id,
                                   details="NO TRADE stub: no long plan, not held")
            record_research_timing(ticker=ticker, target_date=date_str, stage="TOTAL",
                                   seconds=round(time.time() - t_ticker_start, 3), tier=chosen_tier, job_id=job_id,
                                   details="NO TRADE stub (Models A/B skipped)")
            continue

        # 3. Format deterministic blocks
        flags_block = format_flags_block(flags)
        engine_math_block = format_engine_math_block(verdict_record)
        data_window_str = json.dumps(dw_dict, separators=(",", ":"))

        triggers_src = verdict_record
        if not (isinstance(verdict_record, dict) and verdict_record.get("triggers")) and f_parsed:
            from src.logic.trigger_gaps import compute_triggers
            triggers_src = {"triggers": compute_triggers(f_parsed)}
        triggers_block = format_triggers_block(triggers_src)

        # Build scenarios
        scenarios = []
        try:
            from src.logic.scenario_model import build_scenario
            prices = []
            for key in ("long_target", "ma50", "ma200"):
                v = f_parsed.get(key)
                if v is not None:
                    try:
                        prices.append(float(v))
                    except (ValueError, TypeError):
                        pass
            for raw_key in ("52 Week High", "52 week high"):
                v = dw_dict.get(raw_key)
                if v is not None:
                    try:
                        prices.append(float(v))
                    except (ValueError, TypeError):
                        pass
            ma200 = f_parsed.get("ma200")
            if ma200 is not None:
                try:
                    prices.append(float(ma200) * 0.95)
                except (ValueError, TypeError):
                    pass
            candidate_prices = sorted({round(p, 2) for p in prices})
            scenarios = build_scenario(f_parsed, None, candidate_prices)
        except Exception as e:
            logger.warning(f"[{ticker}] scenario build failed: {e}")

        scenario_block = format_scenario_block(scenarios)
        state_response_block = format_state_response_block(f_parsed, scenarios)
        unmasked_recency_block = format_unmasked_recency_block(dw_dict, setup_lane=resolved_lane)

        # ------------------------------------------------------------------
        # Stage 1: PREFETCH
        # ------------------------------------------------------------------
        t_prefetch_start = time.time()
        # 4. Load news dossier
        news_dossier = load_news_dossier(ticker, paths["dossier"], paths["thesis"])
        from src.logic.deep_research.artifact_loader import _dossier_stale_check
        stale = _dossier_stale_check(paths["dossier"], date_str)

        # 5. Fetch live context in parallel
        planner_context = {
            "kind": kind,
            "triage": triage_record,
            "verdict": verdict_record,
            "scenarios": scenarios,
            "news_dossier": news_dossier,
        }
        ctx = fetch_live_context(
            ticker, tdir, raw_dir, date_str, paths["dossier"], paths, dw_dict,
            planner_context=planner_context,
        )

        # 6. TV strategies
        tv_strat_block = load_tv_strategies(ticker, tdir, raw_dir, dw_dict)
        options_block = f"{ctx.gex_block}\n\n{tv_strat_block}".strip()
        save_deep_context(tdir, ticker, date_str, ctx, tv_strat_block)

        # 7. Prefetch quant context
        from src.logic.deep_research.prefetch import prefetch_deep_research_context
        from src.plugins.schwab_plugin import format_active_position_block
        pre_ctx = prefetch_deep_research_context(ticker, date_str)
        preloaded_block = build_preloaded_block(pre_ctx)
        try:
            from src.logic.prefetch_facts import build_prefetch_block

            _pf = build_prefetch_block(ticker, float(dw_dict.get("close") or dw_dict.get("Close") or 0) or None)
            if _pf:
                preloaded_block += "\n\n" + _pf
        except Exception as e_pf:
            logger.debug(f"[{ticker}] prefetch facts skipped: {e_pf}")
        try:
            from src.clients.schwab_client import get_active_position_for_ticker
            active_pos = get_active_position_for_ticker(ticker)
        except Exception:
            active_pos = None
        active_pos_block = format_active_position_block(ticker, active_pos)

        prefetch_sec = round(time.time() - t_prefetch_start, 3)
        record_research_timing(ticker=ticker, target_date=date_str, stage="PREFETCH", seconds=prefetch_sec, tier=chosen_tier, job_id=job_id)

        # ------------------------------------------------------------------
        # Stage 2: DEBATE
        # ------------------------------------------------------------------
        skip_debate = os.getenv("SKIP_DEBATE", "0").lower() in ("1", "true", "yes")
        debate_md = ""
        debate_block = ""
        if not skip_debate:
            t_debate_start = time.time()
            try:
                debate_payload = build_debate_payload(
                    ticker=ticker, date_str=date_str,
                    data_window_str=data_window_str, live_quote_block=ctx.live_quote_block,
                    unmasked_recency_block=unmasked_recency_block, news_dossier=news_dossier,
                    fresh_news=ctx.fresh_news, macro_news=macro_news, av_block=ctx.av_block,
                    grounded_block=ctx.grounded_block, macro_grounded_block=ctx.macro_grounded_block,
                    gex_block=ctx.gex_block, flags_block=flags_block, engine_math_block=engine_math_block,
                    earnings_fact_block=ctx.earnings_fact_block, preloaded_block=preloaded_block,
                    active_pos_block=active_pos_block, darkpool_block=ctx.darkpool_block,
                )
                os.environ["_DR_ACTIVE_TIER"] = chosen_tier
                debate_result = run_debate(
                    ticker, date_str, debate_payload, tdir, dw_str=data_window_str,
                    force_local=force_local, force_remote=is_cloud,
                )
                debate_block = format_debate_block(debate_result)
                debate_md = format_debate_markdown(ticker, date_str, debate_result)
                if debate_md:
                    reports_dir_init = config.BASE_DIR / "reports" / date_str
                    reports_dir_init.mkdir(parents=True, exist_ok=True)
                    (reports_dir_init / f"{ticker.replace(':', '_')}_debate.md").write_text(debate_md, encoding="utf-8")
                debate_sec = round(time.time() - t_debate_start, 3)
                record_research_timing(ticker=ticker, target_date=date_str, stage="DEBATE", seconds=debate_sec, tier=chosen_tier, job_id=job_id)
            except Exception as e_deb:
                logger.warning(f"[{ticker}] Bull/Bear debate failed ({e_deb}); continuing to Pass 2.")
                debate_sec = round(time.time() - t_debate_start, 3)
                record_research_timing(ticker=ticker, target_date=date_str, stage="DEBATE", seconds=debate_sec, tier=chosen_tier, job_id=job_id, details=f"Failed: {e_deb}")
        else:
            debate_block = "(Debate skipped via SKIP_DEBATE)"
            record_research_timing(ticker=ticker, target_date=date_str, stage="DEBATE", seconds=0.0, tier=chosen_tier, job_id=job_id, details="Skipped via SKIP_DEBATE")

        # 9. Daily alerts + Pine benchmark
        daily_alerts_block, alerts_list = build_daily_alerts_block(ticker, raw_dir)
        pine_benchmark_block = build_pine_benchmark_block(ticker, dw_dict)

        # 8b. PRIOR PLAN OUTCOME — what the previous plan's levels actually did
        # (crossed / when / held on close + the live-price judgment), built from daily and
        # intraday highs/lows since the prior plan's date. Injected into the pass-2 and
        # judge prompts below; history, never levels to copy.
        prior_plan_outcome_block = ""
        try:
            from src.logic.deep_research.deterministic import live_last as _live_last
            from src.tracking.plan_outcome import build_prior_plan_outcome, plan_outcome_markdown

            _seed_live = _live_last([("Live quote", ctx.live_quote_block)])
            prior_plan_outcome = build_prior_plan_outcome(ticker, plan_date=date_str, live_price=_seed_live)
            prior_plan_outcome_block = plan_outcome_markdown(prior_plan_outcome)
        except Exception as e_ppo:
            logger.debug(f"[{ticker}] prior plan outcome unavailable: {e_ppo}")

        # 10. Assemble prompts
        system_prompt = _model_a_system_prompt(dw_dict)
        logger.info(f"[{ticker}] Model A system prompt: {len(system_prompt):,} chars (~{len(system_prompt) // 4:,} tokens)")
        sec_block = "\n\n".join(
            f"--- 2c-iii. {t.upper()} (verified feed — cite these for actuals) ---\n{b}"
            for t, b in (ctx.sec_sections or [])
        )
        prompt_blocks = dict(
            data_window_str=data_window_str,
            live_quote_block=ctx.live_quote_block, unmasked_recency_block=unmasked_recency_block,
            news_dossier=news_dossier, fresh_news=ctx.fresh_news, macro_news=macro_news,
            av_block=ctx.av_block, institutional_block=ctx.institutional_block,
            grounded_block=ctx.grounded_block, macro_grounded_block=ctx.macro_grounded_block,
            flags_block=flags_block, engine_math_block=engine_math_block,
            triggers_block=triggers_block, scenario_block=scenario_block,
            state_response_block=state_response_block,
            earnings_fact_block=ctx.earnings_fact_block, preloaded_block=preloaded_block,
            debate_block=debate_block, daily_alerts_block=daily_alerts_block,
            pine_setup_benchmark_block=pine_benchmark_block,
            options_block=options_block, active_pos_block=active_pos_block,
            prior_plan_outcome_block=prior_plan_outcome_block,
            sec_block=sec_block, darkpool_block=ctx.darkpool_block,
        )
        use_vision = (chosen_tier == "FULL") or (os.getenv("DEEP_RESEARCH_VISION", "0").strip().lower() in ("1", "true", "yes"))
        user_prompt = build_user_prompt(
            ticker=ticker, date_str=date_str, csv_path=paths["dw_csv"], dw_path=paths["dw_json"],
            stale=stale, use_vision=use_vision, doc_side=doc_side, **prompt_blocks,
        )
        biggest = sorted(((len(str(v or "")), k) for k, v in prompt_blocks.items()), reverse=True)[:6]
        logger.info(f"[{ticker}] Model A user prompt: {len(user_prompt):,} chars; largest: "
                    + ", ".join(f"{k} {n:,}" for n, k in biggest))

        independent_dw_str = sanitize_dw_for_independent(dw_dict)

        # Sanitize CSV and JSON for Model B so it never sees proprietary Pine script columns
        ind_csv_path = None
        ind_json_path = None
        try:
            target_out_dir = tdir or (raw_dir / ticker) or raw_dir
            if paths["dw_csv"].exists():
                import pandas as pd
                df_raw = pd.read_csv(paths["dw_csv"])
                drop_cols = [c for c in df_raw.columns if any(b in c.lower() for b in [
                    "action", "pine", "entry", "stop loss", "target", "score", "pressure",
                    "rev zone", "ignition", "anchor", "sigma", "overextension", "gradient",
                    "mask", "signal pack", "premove", "fade gate", "bible", "pillar",
                    "zone 0", "buy score", "sell score", "prob"
                ])]
                df_clean = df_raw.drop(columns=drop_cols, errors="ignore")
                ind_csv_clean = target_out_dir / f"{ticker.replace(':', '_')}_datawindow_independent.csv"
                df_clean.to_csv(ind_csv_clean, index=False)
                ind_csv_path = ind_csv_clean

            ind_json_clean = target_out_dir / f"{ticker.replace(':', '_')}_datawindow_independent.json"
            ind_json_clean.write_text(independent_dw_str, encoding="utf-8")
            ind_json_path = ind_json_clean
        except Exception as e_ind_art:
            logger.debug(f"[{ticker}] Failed creating sanitized Model B artifacts: {e_ind_art}")

        ind_quant_block = ""
        ind_mc_block = ""
        _qf_ind = None
        if os.getenv("SKIP_MODEL_B", "0").lower() not in ("1", "true", "yes"):
            try:
                from src.logic.deep_research import quant_facts as _ind_qf_mod
                from src.logic.deep_research.context_builder import build_independent_mc_block
                from src.logic.deep_research.deterministic import _f as _df, atr_from_bars as _afb, load_bars as _lb, registry as _reg_fn

                _bars_ind = _lb(paths["dw_csv"])
                _atr_ind = _df(dw_dict.get("RSI2 ATR14")) or _df(dw_dict.get("atr14")) or _afb(_bars_ind)
                _reg_ind = _reg_fn(dw_dict, _atr_ind, _bars_ind)
                _qf_ind = _ind_qf_mod.build_quant_facts(
                    ticker, dw_dict, _bars_ind, raw_dir=raw_dir, reg=_reg_ind, atr=_atr_ind, date_str=date_str
                )
                ind_quant_block = _ind_qf_mod.format_quant_facts(_qf_ind, include_pine_levels=False)
                ind_mc_block = build_independent_mc_block(dw_dict)
            except Exception as e_iqf:
                logger.debug(f"[{ticker}] independent quant facts skipped: {e_iqf}")

        independent_user_prompt = build_independent_user_prompt(
            ticker=ticker, date_str=date_str, independent_dw_str=independent_dw_str,
            live_quote_block=ctx.live_quote_block, news_dossier=news_dossier,
            fresh_news=ctx.fresh_news, macro_news=macro_news, av_block=ctx.av_block,
            institutional_block=ctx.institutional_block, grounded_block=ctx.grounded_block,
            macro_grounded_block=ctx.macro_grounded_block,
            earnings_fact_block=ctx.earnings_fact_block,
            csv_path=ind_csv_path, dw_path=ind_json_path,
            sec_block=sec_block,
            quant_facts_block=ind_quant_block,
            mc_baseline_block=ind_mc_block,
        )

        # 11. Image paths: FULL includes vision charts; MID/LITE run pure text off the 340-bar CSV + plugins
        if use_vision:
            image_paths_model_a = [
                p for p in (str(paths["chart_plain"]), str(paths["chart_zoom"]))
                if Path(p).exists()
            ] or ([str(paths["chart_wide"])] if paths["chart_wide"].exists() else [])
            image_paths_model_b = (
                [str(paths["chart_plain"])] if paths["chart_plain"].exists()
                else ([str(paths["chart_wide"])] if paths["chart_wide"].exists() else [])
            )
        else:
            image_paths_model_a = []
            image_paths_model_b = []

        # ------------------------------------------------------------------
        # Stage 3 & 4: MODEL_A and MODEL_B
        # ------------------------------------------------------------------
        try:
            # MID runs the EXACT SAME stages & vision charts as FULL — differing ONLY in tool-loop & token budgets:
            # MID: 2 + 2 (+ 1 Judge) = ~5 total tool loops, 6144 Pass-2 tokens; FULL: 5 + 5 (+ 3 Judge) = ~10-13 loops, 16384 tokens.
            from src.utils.research_wrap_up import is_wrap_up_requested
            _wrap_p2 = is_wrap_up_requested(ticker=ticker)
            if _wrap_p2:
                logger.info(f"[{ticker}] ⚡ Wrap-up requested — running Pass 2 with 0 extra tool loops to finalize report fast.")
            mid_tool_limit = int(os.getenv("MID_MAX_TOOL_ROUNDS", "1"))
            full_tool_limit = int(os.getenv("FULL_MAX_TOOL_ROUNDS", "5"))
            mid_like = chosen_tier in ("MID", "CLOUD")
            max_tools_a = 0 if _wrap_p2 else (1 if chosen_tier == "LITE" else (mid_tool_limit if mid_like else full_tool_limit))
            max_tools_b = 0 if _wrap_p2 else (1 if chosen_tier == "LITE" else (mid_tool_limit if mid_like else full_tool_limit))
            pass2_max_toks = 8192 if chosen_tier == "LITE" else (int(os.getenv("MID_PASS2_MAX_TOKENS", "8192")) if mid_like else int(os.getenv("FULL_PASS2_MAX_TOKENS", "16384")))

            stats_a = {}
            stats_b = {}

            skip_b = os.getenv("SKIP_MODEL_B", "0").lower() in ("1", "true", "yes")
            reports_dir = config.BASE_DIR / "reports" / date_str
            reports_dir.mkdir(parents=True, exist_ok=True)

            existing_sum = out_path if contract_mode else reports_dir / f"{ticker}_summary.md"
            existing_ind = (tdir / f"{ticker}_independent_thesis.md") if contract_mode else reports_dir / f"{ticker}_independent.md"
            existing_arb = reports_dir / f"{ticker}_arbitration.md"
            has_valid_dual = (
                existing_sum.exists() and existing_sum.stat().st_size > 1000
                and (skip_b or (existing_ind.exists() and existing_ind.stat().st_size > 1000))
            )
            needs_arb_only = has_valid_dual and (contract_mode or not existing_arb.exists() or existing_arb.stat().st_size < 500)
            if has_valid_dual and paths["dw_json"].exists() and existing_sum.stat().st_mtime < paths["dw_json"].stat().st_mtime:
                logger.info(f"[{ticker}] Model A/B predate the current Data Window scrape; re-running them instead of reusing.")
                has_valid_dual = needs_arb_only = False

            if needs_arb_only and not os.getenv("FORCE_REDO_MODELS") and not is_cloud:
                logger.info(
                    f"[{ticker}] ⚡ Valid Model A & Model B reports already exist on disk. "
                    f"Skipping expensive pass 2 tool loops and proceeding directly to Stage 5: Senior PM Arbitration!"
                )
                clean_response = existing_sum.read_text(encoding="utf-8")
                clean_ind_response = existing_ind.read_text(encoding="utf-8") if existing_ind.exists() else ""
            else:
                p2 = run_pass2(
                    ticker=ticker, date_str=date_str,
                    system_prompt=system_prompt, user_prompt=user_prompt,
                    system_prompt_independent=system_prompt_independent,
                    independent_user_prompt=independent_user_prompt,
                    image_paths_model_a=image_paths_model_a,
                    image_paths_model_b=image_paths_model_b,
                    force_local=force_local,
                    skip_model_b=skip_b,
                    max_tool_batches_a=max_tools_a,
                    max_tool_batches_b=max_tools_b,
                    stats_a=stats_a,
                    stats_b=stats_b,
                    max_tokens=pass2_max_toks,
                )

                record_research_timing(
                    ticker=ticker, target_date=date_str, stage="MODEL_A",
                    seconds=stats_a.get("seconds", 0.0),
                    tool_rounds=stats_a.get("tool_rounds", 0),
                    tool_calls=stats_a.get("tool_calls", 0),
                    tokens=stats_a.get("tokens", 0),
                    tier=chosen_tier, job_id=job_id,
                    details="" if p2.response else "MODEL_A_FAILED (empty response)",
                )

                if not skip_b and p2.ind_response:
                    record_research_timing(
                        ticker=ticker, target_date=date_str, stage="MODEL_B",
                        seconds=stats_b.get("seconds", 0.0),
                        tool_rounds=stats_b.get("tool_rounds", 0),
                        tool_calls=stats_b.get("tool_calls", 0),
                        tokens=stats_b.get("tokens", 0),
                        tier=chosen_tier, job_id=job_id, details="Independent macro thesis completed",
                    )
                else:
                    record_research_timing(
                        ticker=ticker, target_date=date_str, stage="MODEL_B",
                        seconds=0.0, tier=chosen_tier, job_id=job_id,
                        details=f"Skipped via SKIP_MODEL_B" if skip_b else "MODEL_B_FAILED (empty response)",
                    )

                if not str(p2.response or "").strip():
                    logger.error(
                        f"[{ticker}] Model A returned an empty report — refusing to write a "
                        f"contract thesis with no LLM output. Skipping ticker."
                    )
                    continue

                clean_response, _ = save_model_a_report(
                    ticker, date_str, p2.response, tdir, out_path, reports_dir, _drift_checker, dw_dict=dw_dict
                )
                if not clean_response:
                    logger.error(
                        f"[{ticker}] Model A output was rejected as empty/too short — refusing to publish an incomplete report without Model A."
                    )
                    continue
                clean_ind_response = save_model_b_report(
                    ticker, date_str, p2.ind_response, tdir, reports_dir, dw_dict=dw_dict
                )

            resolved_lane = (
                "SHADOW_SHORT"
                if doc_side == "SHORT"
                else ((triage_record.get("setup_lane") if isinstance(triage_record, dict) else None) or "RR_SETUP")
            )
            triage_reason = str(
                (triage_record.get("reason") if isinstance(triage_record, dict) else None)
                or (verdict_record.get("reason") if isinstance(verdict_record, dict) else "")
                or ""
            )
            from src.logic.data_window_filter import LANE_TO_SETUP_LANE, lane_prior
            _pb = triage_record.get("pb_funnel") if isinstance(triage_record, dict) else None
            _reason = triage_reason or next(
                (r for r, lane in LANE_TO_SETUP_LANE.items() if lane == resolved_lane), None
            )
            prior = lane_prior(_reason, _pb)
            lane_prior_win, lane_prior_ev = prior if prior is not None else (None, None)
            if lane_prior_win is None and isinstance(triage_record, dict):
                lane_prior_win = triage_record.get("lane_prior_win")
                lane_prior_ev = triage_record.get("lane_prior_ev")

            # ------------------------------------------------------------------
            # Stage 5: ARBITRATION
            # ------------------------------------------------------------------
            t_arb_start = time.time()
            try:
                _rt_q = raw_dir / ticker.replace(":", "_") / f"{ticker.replace(':', '_')}_get_realtime_quote.json"
                _pre_q = tdir / f"{ticker.replace(':', '_')}_quote.json"
                if _rt_q.exists() and (not _pre_q.exists() or _rt_q.stat().st_mtime > _pre_q.stat().st_mtime):
                    _rt_obj = json.loads(_rt_q.read_text(encoding="utf-8"))
                    if _rt_obj.get("_date") == date_str and str(_rt_obj.get("data") or "").startswith("REAL-TIME QUOTE"):
                        ctx.live_quote_block = _rt_obj["data"]
            except Exception:
                pass
            if contract_mode:
                sources = [
                    ("Live quote", ctx.live_quote_block), ("Options / GEX", ctx.gex_block),
                    ("Earnings packet", ctx.earnings_fact_block), ("Fundamentals", ctx.av_block),
                    *(ctx.sec_sections or []),
                    ("Institutional", ctx.institutional_block), ("Fresh news", ctx.fresh_news),
                    ("News dossier", news_dossier),
                    *(ctx.grounded_sections or [("Grounded search", ctx.grounded_block)]),
                    ("Macro", macro_news), ("Macro grounded", ctx.macro_grounded_block),
                    ("Prefetched facts", preloaded_block), ("Prior plan outcome", prior_plan_outcome_block),
                    *(ctx.market_events_sections or []),
                    ("Market tape (code)", ctx.market_tape_block),
                    ("True-Market Regime & PEAD (code/DW)", build_true_market_and_pead_block(ticker, dw_dict)),
                ]
                inputs_text = (
                    f"REPORT A\n{clean_response}"
                    + (f"\n\nREPORT B\n{clean_ind_response}" if clean_ind_response else "")
                    + (f"\n\nBULL / BEAR DEBATE\n{debate_block}" if debate_md else "")
                )
                run_contract(ticker, date_str, dw_dict, side=doc_side, setup_lane=resolved_lane, kind=kind,
                             captured_at=captured_at, inputs_md=inputs_text,
                             sources=sources, position_block=active_pos_block, tdir=tdir, raw_dir=raw_dir,
                             reports_dir=reports_dir, csv_path=paths["dw_csv"], lane_prior_win=lane_prior_win,
                             lane_prior_ev=lane_prior_ev, report_a=clean_response, report_b=clean_ind_response,
                             debate_md=debate_md,
                             market_tape=ctx.market_tape,
                             position=active_pos,
                             tier=chosen_tier,
                             precomputed_quant=_qf_ind,
                             source_links=ctx.source_links)
            else:
                run_arbitration(
                    ticker=ticker, date_str=date_str,
                    clean_response=clean_response, clean_ind_response=clean_ind_response,
                    f_parsed=f_parsed, dw_dict=dw_dict,
                    live_quote_block=ctx.live_quote_block,
                    earnings_fact_block=ctx.earnings_fact_block,
                    alerts_list=alerts_list, macro_news=macro_news,
                    macro_grounded_block=ctx.macro_grounded_block,
                    active_pos_block=active_pos_block,
                    tdir=tdir, raw_dir=raw_dir, reports_dir=reports_dir,
                    kind=kind,
                    setup_lane=resolved_lane,
                    triage_reason=triage_reason,
                    lane_prior_win=lane_prior_win,
                    lane_prior_ev=lane_prior_ev,
                    prior_plan_outcome_block=prior_plan_outcome_block,
                    debate_block=debate_block if debate_md else "",
                    force_remote=is_cloud,
                )
            arb_sec = round(time.time() - t_arb_start, 3)
            record_research_timing(
                ticker=ticker, target_date=date_str, stage="ARBITRATION",
                seconds=arb_sec, tier=chosen_tier, job_id=job_id,
            )

            total_ticker_sec = round(time.time() - t_ticker_start, 3)
            record_research_timing(
                ticker=ticker, target_date=date_str, stage="TOTAL",
                seconds=total_ticker_sec, tier=chosen_tier, job_id=job_id, details=f"{chosen_tier} deep research completed",
            )

        except LocalLLMUnreachableError:
            raise
        except Exception as e:
            logger.error(f"[{ticker}] Deep Research failed: {e}", exc_info=True)
