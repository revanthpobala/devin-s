"""Batch Deep Research Runner for Reversal / Bottom-Fishing Candidates.

Systematically processes qualified capitulation reversal candidates from
schwab_survivors.json through Deep Research (Model A + Model B + Senior PM Contract),
saving comprehensive reports, structured watch levels, and syncing to SQLite/Tastytrade.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import config
from src.logic.deep_research import run_deep_research
from run_watch_alerts import sync_reports_to_watchlist

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (ReversalBatch) %(message)s"
)
logger = logging.getLogger(__name__)

REVERSAL_CANDIDATES = [
    "ALNY", "BKR", "BWA", "BROS", "VICR", "AXSM", "SPXC", "ORCL", "SNEX"
]


def run_batch(target_date: str = "2026-11-17", tier: str = "MID", tickers: list[str] = None):
    targets = tickers or REVERSAL_CANDIDATES
    logger.info("=" * 70)
    logger.info(f"STARTING BATCH DEEP RESEARCH: {len(targets)} TICKERS [{tier}]")
    logger.info(f"Targets: {', '.join(targets)}")
    logger.info("=" * 70)

    completed = []
    failed = []

    for idx, sym in enumerate(targets, 1):
        sym = sym.strip().upper()
        logger.info(f"\n>>> [{idx}/{len(targets)}] PROCESSING {sym} <<<")
        t_start = time.time()
        try:
            run_deep_research(
                date_str=target_date,
                target_ticker=sym,
                force=True,
                tier=tier,
            )
            elapsed = time.time() - t_start
            logger.info(f">>> [{idx}/{len(targets)}] {sym} COMPLETE in {elapsed:.1f}s <<<")
            completed.append(sym)
            
            # Sync to watchlist after each ticker so UI updates immediately
            try:
                sync_res = sync_reports_to_watchlist(target_date=target_date, target_ticker=sym, sync_tastytrade=None)
                logger.info(f"[{sym}] Watchlist synced: {int(sync_res)} target(s) indexed, {getattr(sync_res, 'tt_alerts_count', 0)} TT alert(s).")
            except Exception as e_sync:
                logger.warning(f"[{sym}] Watchlist sync warning: {e_sync}")

        except Exception as e:
            logger.error(f">>> [{idx}/{len(targets)}] {sym} FAILED: {e} <<<", exc_info=True)
            failed.append((sym, str(e)))

    logger.info("=" * 70)
    logger.info(f"BATCH COMPLETE: {len(completed)} succeeded, {len(failed)} failed.")
    if failed:
        logger.info(f"Failed tickers: {failed}")
    logger.info("=" * 70)


if __name__ == "__main__":
    date_arg = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "" else "2026-11-17"
    run_batch(target_date=date_arg)
