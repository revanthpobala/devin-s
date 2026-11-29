from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from src import config
from src.logic.process_survivor import _find_artifact, generate_thesis_task, prefilter_ticker

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] (LocalResearch) %(message)s"
)


def _move_ticker_artifacts(src_dir: Path, target_dir: Path, ticker: str):
    """Copy a ticker's complete artifact set from src_dir into target_dir so the
    triage folder is self-contained while preserving golden copies in data/raw."""
    safe = ticker.replace(":", "_")
    target_ticker_dir = target_dir / safe
    target_ticker_dir.mkdir(parents=True, exist_ok=True)

    src_ticker_dir = src_dir / safe
    if src_ticker_dir.exists() and src_ticker_dir.is_dir():
        for item in src_ticker_dir.iterdir():
            if item.is_file():
                shutil.copy2(str(item), str(target_ticker_dir / item.name))
        return

    for fname in (
        f"{safe}_chart.png",
        f"{safe}_chart_zoom.png",
        f"{safe}_chart_plain.png",
        f"{safe}_datawindow.json",
        f"{safe}_datawindow.csv",
        f"{safe}_news_research.md",
        f"{safe}_thesis.json",
        f"{safe}_triage.json",
        f"{safe}_tv_strategies.json",
        f"{safe}_quote.json",
        f"{safe}_gex.json",
        f"{safe}_deep_context.json",
    ):
        src = src_dir / fname
        if src.exists():
            shutil.copy2(str(src), str(target_ticker_dir / fname))


def _consolidate_ledger(out_dir: Path):
    """Rebuild data/{date}/consolidate/consolidated_results.json from every
    per-ticker _thesis.json on disk. Each _thesis.json is written by a single
    worker (no race), so this is the authoritative, complete decision ledger."""
    ledger_dir = out_dir / "consolidate"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ledger_dir / "consolidated_results.json"

    consolidated = {}
    # Source _thesis.json files live in out_dir, but deep-research-flagged ones
    # are MOVED into data/triage/<date>/_DEEP_RESEARCH by Phase 2E. Glob both
    # locations so a rerun does not drop those decisions from the persisted
    # ledger. Without this, an out_dir-only glob misses moved files and rebuilds
    # an incomplete ledger on every rerun.
    search_dirs = [out_dir]
    triage_dir = config.BASE_DIR / "data" / "triage" / out_dir.name
    for sub in ("_DEEP_RESEARCH", "force"):
        d = triage_dir / sub
        if d.exists():
            search_dirs.append(d)
    for base in search_dirs:
        for p in base.glob("**/*_thesis.json"):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            ticker = rec.get("ticker")
            if ticker:
                # Later glob wins on collision; out_dir copy (freshest from this
                # run) is searched first, so it takes precedence.
                consolidated.setdefault(ticker, rec)

    with open(ledger_path, "w", encoding="utf-8") as f:
        json.dump(consolidated, f, indent=2)
    logger.info(f"Consolidated {len(consolidated)} ticker decisions -> {ledger_path}")


def _load_survivors(out_dir: Path, target_ticker: str | None = None):
    manifest = out_dir / "survivors.json"
    
    if target_ticker:
        tgt_clean = target_ticker.strip().upper()
        # 1. Check primary survivors.json if exists
        if manifest.exists():
            try:
                with open(manifest, "r", encoding="utf-8") as f:
                    survivors = json.load(f)
                matched = [
                    s for s in survivors
                    if (s.get("ticker") or s.get("Ticker") or s.get("Symbol") or "").upper() == tgt_clean
                ]
                if matched:
                    return matched
            except Exception as e:
                logger.debug(f"Could not read survivors.json: {e}")

        # 2. Check alternative screener manifests (schwab_survivors.json, short_survivors.json)
        for alt_fname in ("schwab_survivors.json", "short_survivors.json"):
            alt_path = out_dir / alt_fname
            if alt_path.exists():
                try:
                    with open(alt_path, "r", encoding="utf-8") as f:
                        alt_cands = json.load(f)
                    matched = [
                        s for s in alt_cands
                        if (s.get("ticker") or s.get("Ticker") or s.get("Symbol") or "").upper() == tgt_clean
                    ]
                    if matched:
                        return matched
                except Exception as e:
                    logger.debug(f"Could not read {alt_fname}: {e}")

        # 3. Fallback: synthesize single-ticker survivor so local research can always run on target_ticker
        logger.info(f"Target ticker override: synthesized survivor entry for {tgt_clean}")
        return [
            {
                "Ticker": tgt_clean,
                "Symbol": tgt_clean,
                "source": "cli_override",
                "_sheet_type": "trades",
            }
        ]

    # Merge the research queue and the screener manifests. After the split, survivors.json
    # is the research queue and schwab_survivors.json is the screener snapshot; reading only
    # the first found would silently drop screener candidates when the queue has rows.
    survivors = []
    seen = set()
    for fpath in (manifest, out_dir / "schwab_survivors.json", out_dir / "short_survivors.json"):
        if not fpath.exists():
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                rows = json.load(f)
            for s in rows:
                sym = (s.get("ticker") or s.get("Ticker") or s.get("Symbol") or "").upper()
                if sym and sym not in seen:
                    seen.add(sym)
                    survivors.append(s)
        except Exception as e:
            logger.debug(f"Could not read {fpath.name}: {e}")
    if not survivors and not manifest.exists():
        logger.error(
            f"No survivors.json at {manifest}. Run run_swing_research.py (scrape phase) first."
        )
    return survivors


def run_local_research(
    target_date: str | None = None,
    target_ticker: str | None = None,
    force_tickers: set | None = None,
    regenerate: bool = False,
):
    from src.tracking.research_gate import set_research_active
    tgt = target_ticker.upper() if target_ticker else None
    set_research_active(True, duration_seconds=600.0, reason=f"Local research: {tgt or 'survivors'}")
    try:
        _run_local_research_body(target_date, target_ticker, force_tickers, regenerate)
    finally:
        set_research_active(False)


def _run_local_research_body(
    target_date: str | None = None,
    target_ticker: str | None = None,
    force_tickers: set | None = None,
    regenerate: bool = False,
):
    logger.info("=" * 60)
    logger.info("STARTING LOCAL-LLM RESEARCH PHASE (News + Triage, FREE)")
    logger.info("=" * 60)

    from src.clients.llm_client import assert_local_llm_ready
    assert_local_llm_ready()

    force_tickers = {t.upper() for t in (force_tickers or set())}
    tgt = target_ticker.upper() if target_ticker else None
    today_str = target_date or datetime.now().strftime("%Y-%m-%d")
    out_dir = config.BASE_DIR / "data" / "raw" / today_str
    if not out_dir.exists():
        logger.error(f"Raw dir missing: {out_dir}. Run the scrape phase first.")
        return

    survivors = _load_survivors(out_dir, target_ticker)
    if not survivors:
        logger.info("No survivors to research. Done.")
        return

    logger.info(f"Local-LLM research for {len(survivors)} survivor(s) on {today_str}")

    # Phase 2A-Auto: Mandatory Chart & Data Window Scraping for Local Research.
    # Every local research pass MUST have scraped charts and Data Windows. Never evaluate
    # an un-scraped ticker with blank data.
    missing_scrape = []
    for s in survivors:
        sym = (s.get("Ticker") or s.get("Symbol") or s.get("ticker", "")).strip().upper()
        if not sym:
            continue
        safe_sym = sym.replace(":", "_")
        chart_p = _find_artifact(out_dir, f"{safe_sym}_chart.png")
        chart_z = _find_artifact(out_dir, f"{safe_sym}_chart_zoom.png")
        dw_json = _find_artifact(out_dir, f"{safe_sym}_datawindow.json")
        dw_csv = _find_artifact(out_dir, f"{safe_sym}_datawindow.csv")
        has_chart = chart_p.exists() or chart_z.exists()
        has_dw = dw_json.exists() or dw_csv.exists()
        if not (has_chart and has_dw):
            missing_scrape.append(sym)

    if missing_scrape:
        logger.info(
            f"📸 Scraping missing TradingView charts & Data Windows for {len(missing_scrape)} ticker(s): {missing_scrape}..."
        )
        from run_swing_research import run_swing_pipeline
        for s_sym in missing_scrape:
            try:
                run_swing_pipeline(target_date=today_str, target_ticker=s_sym, headless=True)
            except Exception as e_sc:
                logger.error(f"Failed auto-scrape for {s_sym} during local research: {e_sc}")

    # Phase 2C (PASS 1 — deterministic prefilter, CHEAP, no local-LLM call):
    # rank every survivor by reproducible rank_score so we only spend the
    # expensive Qwen enrichment on the top-N (proposal A). This saves ~100
    # local-LLM calls/run — Qwen notes for non-top-N WATCH names were never read.
    num_workers = min(10, len(survivors))
    logger.info(f"\n--- PHASE 2C-1: DETERMINISTIC PREFILTER ({num_workers} workers, no LLM) ---")

    prefilter_futures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as executor:
        for index, survivor in enumerate(survivors):
            worker_id = (index % num_workers) + 1
            prefilter_futures.append(
                executor.submit(
                    prefilter_ticker, survivor, out_dir, today_str, worker_id, regenerate
                )
            )

        prefilter_results = []
        for future in concurrent.futures.as_completed(prefilter_futures):
            try:
                res = future.result()
                if res:
                    prefilter_results.append(res)
            except Exception as e:
                logger.error(f"Prefilter worker thread failed: {e}")
    # Globally rank and select the top-N for enrichment via the SHARED
    # deep_research_sort_key — the exact same ordering the paid cap uses in
    # deep_research.py, so the two stages can never rank by different criteria.
    # Eligibility is QUALITY-driven (det-PASS OR high-conviction WATCH via the
    # quality_pass flag), so we select from that subset rather than only literal
    # in-zone PASS names — otherwise the paid pass starves on days when few
    # tickers are physically in their entry zone. Force-requested always enrich.
    from src.logic.data_window_filter import deep_research_sort_key

    enrich_n = config.ENRICH_TOP_N
    force_set = {t.upper() for t in force_tickers}
    send_results = [
        r for r in prefilter_results if not r.get("enriched") and r.get("send_for_deep_research")
    ]
    # Rank on the deterministic triage record (carries ev_r/rr/in_zone/regime/
    # dir_prob/conviction + news_negative). Contradiction isn't known pre-LLM, so
    # it's simply absent here; the paid cap re-ranks once it is.
    _spy_bull_rank = None
    try:
        from src.ui.services.opportunity_service import _spy_above_ema20
        _spy_bull_rank = _spy_above_ema20()
    except Exception:
        _spy_bull_rank = None
    ranked = sorted(
        send_results,
        key=lambda r: deep_research_sort_key(r.get("triage") or {}, spy_bull=_spy_bull_rank),
        reverse=True,
    )
    selected = ranked[:enrich_n] if enrich_n > 0 else ranked

    # Exploration arm: a seeded random daily sample of gate-blocked names that still have a complete plan.
    # They ride the force path with the pre-gates bypassed, so deep research on them measures the gates.
    explore_file = config.BASE_DIR / "data" / "triage" / today_str / "explore.json"
    try:
        explore = {str(t).upper() for t in json.loads(explore_file.read_text(encoding="utf-8"))}
    except Exception:
        explore = set()
    if config.EXPLORE_SAMPLE_N > 0 and not target_ticker and len(explore) < config.EXPLORE_SAMPLE_N:
        import random

        def _planned(r):
            t = r.get("triage") or {}
            p = (t.get("short_plan") if str(t.get("chosen_side") or "").lower() == "short" else t.get("long_plan")) or {}
            return (t.get("triage") in ("PASS", "WATCH") and all(v is not None for v in (p.get("zone") or [None]))
                    and p.get("stop") is not None and p.get("target") is not None)

        pool = sorted(r["ticker"].upper() for r in prefilter_results
                      if not r.get("send_for_deep_research") and _planned(r) and r["ticker"].upper() not in explore)
        explore |= set(random.Random(f"{today_str}{len(explore)}").sample(pool, min(config.EXPLORE_SAMPLE_N - len(explore), len(pool))))
        explore_file.parent.mkdir(parents=True, exist_ok=True)
        explore_file.write_text(json.dumps(sorted(explore)), encoding="utf-8")
        logger.info(f"Exploration arm: {len(explore)} gate-blocked names sampled for deep research ({sorted(explore)}).")
    force_set |= explore
    force_tickers |= explore
    enrich_targets = {r["ticker"].upper() for r in selected} | force_set
    logger.info(
        f"PHASE 2C-1 done: {len(prefilter_results)} prefiltered, "
        f"{len(send_results)} send-eligible, enriching {len(selected)} "
        f"+ {len(force_set)} forced "
        f"(ENRICH_TOP_N={enrich_n or 'uncapped'})."
    )

    # Phase 2C (PASS 2 — Qwen enrichment, top-N or uncapped):
    # only selected tickers hit local LLM + Finnhub news + yfinance earnings.
    # Quota-bound clients (Alpha Vantage, Adanos) run on the paid pass in deep_research.py.
    # The rest keep their deterministic-only _thesis.json from pass 1.
    # The enrichment pool is capped at LLM_LOCAL_CONCURRENCY (= the server's
    # --parallel) so we never oversubscribe the local GPU server.
    llm_workers = min(config.LLM_LOCAL_CONCURRENCY, len(enrich_targets)) or 1
    logger.info(
        f"\n--- PHASE 2C-2: QWEN ENRICHMENT ({len(enrich_targets)} tickers, {llm_workers} LLM workers) ---"
    )
    thesis_futures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=llm_workers) as executor:
        for index, survivor in enumerate(survivors):
            tk = (
                (survivor.get("Ticker") or survivor.get("Symbol") or survivor.get("ticker", ""))
                .strip()
                .upper()
                .replace(":", "_")
            )
            if tk not in enrich_targets:
                continue
            worker_id = (index % llm_workers) + 1
            thesis_futures.append(
                executor.submit(
                    generate_thesis_task, survivor, out_dir, today_str, worker_id, regenerate, True
                )
            )

        batch_updates = []
        for future in concurrent.futures.as_completed(thesis_futures):
            try:
                res = future.result()
                if res:
                    batch_updates.append(res)
            except Exception as e:
                logger.exception(f"Thesis worker thread failed: {type(e).__name__}: {e!r}")

    # Rebuild the staging ledger from the authoritative per-ticker _thesis.json
    # files. The parallel workers' per-ticker ledger writes can race (lost
    # updates), but each _thesis.json is written by exactly one worker, so a
    # final sweep from disk guarantees a complete, correct consolidated file.
    _consolidate_ledger(out_dir)

    # Consolidate updates from this run (batch_updates) with any decisions
    # already staged in research_ledger.json (supports reruns / partial runs).
    # The ledger is the authoritative pre-Sheets staging file. Keyed by
    # row_index, falling back to Trade ID when a row_index isn't available
    # (e.g. a single-ticker run that resolved the row only by Trade ID).
    # Only push to Sheets rows that have a sheet _row_index. generate_thesis_task
    # now returns a record for EVERY ticker (so deep-research segregation works
    # even without a row), but the Sheets batch must stay limited to tickers that
    # actually map to a sheet row. Tickers without _row_index are segregated for
    # deep research but never pushed to Sheets.
    def _ukey(u):
        return u.get("row_index") or f"tid:{u.get('trade_id')}"

    updates_by_row = {_ukey(u): u for u in batch_updates if u.get("row_index") and _ukey(u)}
    ledger_path = out_dir / "consolidate" / "consolidated_results.json"
    if ledger_path.exists():
        try:
            with open(ledger_path, "r", encoding="utf-8") as f:
                ledger = json.load(f)
            for rec in ledger.values():
                key = _ukey(rec)
                if key and key not in updates_by_row:
                    updates_by_row[key] = rec
        except Exception as e:
            logger.error(f"Failed to read research ledger for Sheets update: {e}")
    all_updates = list(updates_by_row.values())

    # A targeted --ticker run must only (re)write that ticker's sheet row. Never
    # replay the entire consolidated ledger (which holds every ticker from prior
    # runs) back onto the sheet, or a single-ticker re-run would clobber all rows.
    if target_ticker:
        tgt = target_ticker.upper()
        all_updates = [u for u in all_updates if (u.get("ticker") or "").upper() == tgt]

    if all_updates:
        logger.info(f"Phase 2D: {len(all_updates)} research decisions persisted to consolidated ledger (Sheets disabled).")

    # Phase 2E: Segregate tickers routed to DEEP RESEARCH.
    # The deep-research folder is the single triage output: tickers whose local
    # triage set send_for_deep_research == True are MOVED (chart + data window +
    # news dossier + thesis) into data/triage/<date>/_DEEP_RESEARCH so the paid
    # Minimax pass has a self-contained input. Tickers passed via --force are
    # MOVED into data/triage/<date>/force (manual override of the LLM gate).
    # PASS/WATCH/CUT tickers that are neither flagged nor forced are NOT copied
    # anywhere — they remain in data/raw alongside their artifacts.
    if target_ticker:
        logger.info(f"\n--- PHASE 2E: SEGREGATING 'FORCE' TICKER ({target_ticker}) ---")
        tgt = target_ticker.upper()
    else:
        logger.info("\n--- PHASE 2E: SEGREGATING 'DEEP_RESEARCH' TICKERS ---")

    triage_dir = config.BASE_DIR / "data" / "triage" / today_str
    deep_dir = triage_dir / "_DEEP_RESEARCH"
    force_dir = triage_dir / "force"

    # Read every ticker's decision from disk (the consolidated ledger), NOT just
    # the enriched batch — the deterministic-only pass-1 tickers also carry a
    # send_for_deep_research verdict and must be segregated too.
    all_thesis = {}
    ledger_path = out_dir / "consolidate" / "consolidated_results.json"
    if ledger_path.exists():
        try:
            with open(ledger_path, "r", encoding="utf-8") as f:
                all_thesis = json.load(f)
        except Exception as e:
            logger.error(f"Failed to read consolidated ledger for segregation: {e}")

    # Determine the full set of tickers that SHOULD be in each folder this run,
    # then drop any stale artifacts left over from a previous --regenerate run so
    # the folder never shows names the current run did not flag.
    # The deep-research folder is uncapped by default (DEEP_RESEARCH_CAP=0) so all
    # eligible names are processed. Full tier runs for every eligible name in rank order
    # (DEEP_RESEARCH_FULL_CAP=0), dispatched sequentially via dedicated queue slots.
    from src.logic.data_window_filter import rank_pass_tickers

    cap = int(os.getenv("DEEP_RESEARCH_CAP", "0"))
    deep_candidates, force_candidates = [], []
    for rec in all_thesis.values():
        ticker = rec.get("ticker")
        if not ticker:
            continue
        if tgt and ticker.upper() != tgt:
            continue
        llm_data = rec.get("llm_data", {})
        is_forced = ticker.upper() in force_tickers
        if is_forced:
            force_candidates.append(ticker.upper())
        elif llm_data.get("send_for_deep_research") is True and llm_data.get("enriched") is True:
            # Rank on the FLATTENED triage dict (carries ev_r/regime/in_zone at
            # top level), NOT the whole consolidated record — otherwise those
            # fields read as None, every candidate ties, and the stable sort
            # silently falls back to alphabetical order. This matches the record
            # shape _load_triage_record builds for the paid pass, so segregation
            # and the paid cap rank identically.
            tr = dict(rec.get("triage") or {})
            tr["ticker"] = ticker.upper()
            deep_candidates.append(tr)
    ranked_deep = rank_pass_tickers(deep_candidates)
    kept_deep = ranked_deep if cap <= 0 else ranked_deep[:cap]
    keep_deep = {str(r.get("ticker", "")).upper() for r in kept_deep}
    keep_force = set(force_candidates)
    if cap > 0 and len(deep_candidates) > cap:
        logger.info(
            f"Deep-research cap {cap}: {len(deep_candidates)} flagged -> "
            f"{len(keep_deep)} kept ({sorted(keep_deep)}); "
            f"{len(deep_candidates) - cap} deferred."
        )
    else:
        logger.info(
            f"Deep-research uncapped: all {len(keep_deep)} eligible tickers kept."
        )

    # Only prune stale artifacts on full batch runs; NEVER wipe other tickers on single-ticker runs!
    if not tgt:
        for stale_dir, keep in ((deep_dir, keep_deep), (force_dir, keep_force)):
            if not stale_dir.exists():
                continue
            # If this run flagged nothing for a folder, DO NOT wipe it — preserve the
            # prior run's artifacts (charts, theses) instead of nuking them. Only
            # prune when we actually have a non-empty set to keep.
            if not keep:
                logger.info(f"No keepers for {stale_dir.name}; preserving existing artifacts.")
                continue
            for old in stale_dir.glob("*"):
                # A file belongs to a kept ticker if its name starts with that ticker
                # followed by '_' or '.' (e.g. AAPL_chart.png, AAPL_thesis.json,
                # AAPL.png). Anything else is a leftover from a previous run.
                name = old.name.upper()
                is_stale = True
                for tk in keep:
                    if name == tk or name.startswith(tk + "_") or name.startswith(tk + "."):
                        is_stale = False
                        break
                if is_stale:
                    try:
                        if old.is_file() or old.is_symlink():
                            old.unlink()
                        elif old.is_dir():
                            import shutil

                            shutil.rmtree(old)
                    except Exception as e:
                        logger.warning(f"Failed to remove stale artifact {old}: {e}")

    segregated_count = 0
    for rec in all_thesis.values():
        ticker = rec.get("ticker")
        if not ticker:
            continue
        if tgt and ticker.upper() != tgt:
            continue
        is_forced = ticker.upper() in force_tickers
        # Only move tickers that survived the cap (keep_deep / keep_force).
        # send_for_deep_research==True alone is ELIGIBILITY, not selection; the
        # capped keep-sets above are what actually get deep-researched.
        if is_forced:
            if ticker.upper() not in keep_force:
                continue
        else:
            if ticker.upper() not in keep_deep:
                continue

        dest_dir = force_dir if is_forced else deep_dir
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Move the ticker's full artifact set into the destination folder so it
        # is self-contained. Everything else stays in data/raw.
        _move_ticker_artifacts(out_dir, dest_dir, ticker)

        segregated_count += 1

    if segregated_count:
        logger.info(
            f"Segregation complete. {segregated_count} tickers' artifacts moved to data/triage (_DEEP_RESEARCH / force)."
        )
    else:
        logger.info("No tickers flagged for deep research — nothing segregated.")

    logger.info("=" * 60)
    logger.info("LOCAL-LLM RESEARCH PHASE COMPLETE.")
    logger.info("Deep research (paid Minimax) runs only on tickers flagged send_for_deep_research.")
    logger.info("=" * 60)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run local-LLM news + triage research (free)")
    parser.add_argument(
        "date",
        nargs="?",
        default=None,
        help="Target date (YYYY-MM-DD). If a non-date token is given, "
        "it is treated as --ticker using today's date.",
    )
    parser.add_argument("--ticker", type=str, help="Run only on a specific ticker")
    parser.add_argument(
        "--force",
        type=str,
        default="",
        help="Comma-separated tickers to force into deep research "
        "regardless of the local-LLM send_for_deep_research gate.",
    )
    parser.add_argument(
        "--regenerate",
        action="store_true",
        help="Ignore the _thesis.json cache guard and regenerate every "
        "ticker's thesis (re-runs the local-LLM triage + applies the "
        "current send_for_deep_research gate + social sentiment). "
        "Use after changing gate logic without deleting files.",
    )

    args = parser.parse_args()

    target_date = args.date
    target_ticker = args.ticker

    # Smart positional: a token that doesn't look like YYYY-MM-DD is a ticker.
    import re

    if target_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", target_date) and not target_ticker:
        target_ticker = target_date
        target_date = None

    force_tickers = {t.strip().upper() for t in args.force.split(",") if t.strip()}
    run_local_research(target_date, target_ticker, force_tickers, regenerate=args.regenerate)
