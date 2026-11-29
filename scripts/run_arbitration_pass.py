"""
scripts/run_arbitration_pass.py

Fast-path standalone Senior PM Ponytail Arbitration runner.
Runs Stage 5 (Senior PM Judicial Arbitration) for any ticker where Model A & Model B
reports already exist, without needing to re-run the expensive tool-calling passes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Set up project root
BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from src import config
from src.logic.deep_research.arbitration import run_arbitration
from src.plugins.schwab_plugin import format_active_position_block

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (FastArbitration) %(message)s",
)
logger = logging.getLogger(__name__)


def run_ticker_arbitration(ticker: str, date_str: str | None = None) -> bool:
    ticker_u = ticker.strip().upper()
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")

    tdir = config.BASE_DIR / "data" / "triage" / date_str
    raw_dir = config.BASE_DIR / "data" / "raw" / date_str
    reports_dir = config.BASE_DIR / "reports" / date_str
    reports_dir.mkdir(parents=True, exist_ok=True)

    # 1. Locate Model A (summary) and Model B (independent)
    sum_candidates = [
        reports_dir / f"{ticker_u}_summary.md",
        tdir / "force" / ticker_u / f"{ticker_u}_gemini_thesis.md",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_gemini_thesis.md",
        raw_dir / ticker_u / f"{ticker_u}_summary.md",
    ]
    ind_candidates = [
        reports_dir / f"{ticker_u}_independent.md",
        tdir / "force" / ticker_u / f"{ticker_u}_independent_thesis.md",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_independent_thesis.md",
        raw_dir / ticker_u / f"{ticker_u}_independent_thesis.md",
    ]

    from src.logic.deep_research.deterministic import strip_contract_wrap

    clean_response = None
    for c in sum_candidates:
        if c.exists() and c.stat().st_size > 500:
            raw_sum = c.read_text(encoding="utf-8")
            clean_response = strip_contract_wrap(raw_sum) if c.parent == reports_dir else raw_sum
            logger.info(f"[{ticker_u}] Found Model A report at {c} ({len(clean_response)} chars)")
            break

    clean_ind_response = None
    for c in ind_candidates:
        if c.exists() and c.stat().st_size > 500:
            raw_ind = c.read_text(encoding="utf-8")
            clean_ind_response = strip_contract_wrap(raw_ind) if c.parent == reports_dir else raw_ind
            logger.info(f"[{ticker_u}] Found Model B report at {c} ({len(clean_ind_response)} chars)")
            break

    if not clean_response:
        logger.error(f"[{ticker_u}] Model A summary report not found in candidates: {sum_candidates}")
        return False
    if not clean_ind_response:
        logger.error(f"[{ticker_u}] Model B independent report not found in candidates: {ind_candidates}")
        return False

    # Ensure reports directory has the canonical copies
    canon_sum = reports_dir / f"{ticker_u}_summary.md"
    if not canon_sum.exists():
        canon_sum.write_text(clean_response, encoding="utf-8")
    canon_ind = reports_dir / f"{ticker_u}_independent.md"
    if not canon_ind.exists():
        canon_ind.write_text(clean_ind_response, encoding="utf-8")

    # 2. Locate Data Window JSON
    dw_candidates = [
        tdir / "force" / ticker_u / f"{ticker_u}_datawindow.json",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_datawindow.json",
        raw_dir / ticker_u / f"{ticker_u}_datawindow.json",
        config.BASE_DIR / "data" / "artifacts" / date_str / ticker_u / f"{ticker_u}_datawindow.json",
    ]
    dw_dict = {}
    dw_json_path = None
    for c in dw_candidates:
        if c.exists():
            try:
                dw_dict = json.loads(c.read_text(encoding="utf-8"))
                if dw_dict:
                    dw_json_path = c
                    logger.info(f"[{ticker_u}] Loaded Data Window from {c}")
                    break
            except Exception as e:
                logger.debug(f"Failed parsing {c}: {e}")

    # Data Window CSV (required by the contract engine for bar math)
    csv_candidates = [
        tdir / "force" / ticker_u / f"{ticker_u}_datawindow.csv",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_datawindow.csv",
        raw_dir / ticker_u / f"{ticker_u}_datawindow.csv",
        config.BASE_DIR / "data" / "artifacts" / date_str / ticker_u / f"{ticker_u}_datawindow.csv",
    ]
    dw_csv_path = next((c for c in csv_candidates if c.exists() and c.stat().st_size > 100), None)

    # 3. Locate thesis / triage record
    thesis_candidates = [
        tdir / "force" / ticker_u / f"{ticker_u}_thesis.json",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_thesis.json",
        raw_dir / ticker_u / f"{ticker_u}_thesis.json",
    ]
    thesis_data = {}
    for c in thesis_candidates:
        if c.exists():
            try:
                thesis_data = json.loads(c.read_text(encoding="utf-8"))
                if thesis_data:
                    break
            except Exception:
                pass

    triage_record = thesis_data.get("triage", {}) if isinstance(thesis_data, dict) else {}
    f_parsed = triage_record if isinstance(triage_record, dict) else {}

    # 4. Deep context JSON
    deep_ctx_candidates = [
        tdir / "force" / ticker_u / f"{ticker_u}_deep_context.json",
        tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_deep_context.json",
        raw_dir / ticker_u / f"{ticker_u}_deep_context.json",
    ]
    deep_ctx = {}
    for c in deep_ctx_candidates:
        if c.exists():
            try:
                deep_ctx = json.loads(c.read_text(encoding="utf-8"))
                if deep_ctx:
                    break
            except Exception:
                pass

    live_quote_block = deep_ctx.get("live_quote_block", "")
    earnings_fact_block = deep_ctx.get("earnings_fact_block", "")
    macro_news = deep_ctx.get("macro_news", "")
    macro_grounded_block = deep_ctx.get("macro_grounded_block", "")
    alerts_list = deep_ctx.get("alerts_list", [])

    from src.logic.deep_research.deterministic import _has_position

    # Active broker position
    active_pos_block = format_active_position_block(ticker_u)
    is_held = _has_position(active_pos_block)
    kind = "MANAGE" if is_held else "NEW"

    resolved_lane = f_parsed.get("setup_lane", "RR_SETUP") if isinstance(f_parsed, dict) else "RR_SETUP"
    triage_reason = f_parsed.get("reason", "no_setup") if isinstance(f_parsed, dict) else "no_setup"
    lane_prior_win = f_parsed.get("lane_prior_win") if isinstance(f_parsed, dict) else None
    lane_prior_ev = f_parsed.get("lane_prior_ev") if isinstance(f_parsed, dict) else None

    # Track in SQLite
    db_path = config.research_watch_db_path()
    job_id = f"arb_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{ticker_u}"
    if db_path.exists():
        try:
            with sqlite3.connect(str(db_path), timeout=10.0) as conn:
                conn.cursor().execute("""
                    INSERT OR REPLACE INTO active_research_jobs
                    (job_id, ticker, mode, pid, stage, status, started_at, target_date)
                    VALUES (?, ?, 'arbitration', ?, 'ARBITRATION', 'RUNNING', ?, ?)
                """, (job_id, ticker_u, os.getpid(), datetime.now(timezone.utc).isoformat(), date_str))
                conn.commit()
        except Exception as e:
            logger.debug(f"SQLite tracking error: {e}")

    # Contract-first: when the Data Window + CSV exist, the deterministic
    # contract engine owns levels and suggested structures (authoritative for
    # the research ledger). Legacy LLM arbitration only runs when the raw
    # artifacts the contract needs are absent.
    use_contract = bool(dw_dict) and dw_csv_path is not None
    logger.info(f"⚖️ [{ticker_u}] Running {'contract' if use_contract else 'legacy'} arbitration...")
    t0 = time.time()
    if use_contract:
        from src.logic.deep_research import market_events as _me
        from src.logic.deep_research.context_builder import build_true_market_and_pead_block
        from src.logic.deep_research.deterministic import choose_side, run_contract

        raw_sym_dir = raw_dir / ticker_u.replace(":", "_")
        # Backfill live quote, GEX, grounded dossiers, news dossier, debate, position, and market tape from disk
        if not live_quote_block:
            rt_q = raw_sym_dir / f"{ticker_u.replace(':', '_')}_get_realtime_quote.json"
            if rt_q.exists():
                try:
                    rt_obj = json.loads(rt_q.read_text(encoding="utf-8"))
                    if isinstance(rt_obj.get("data"), str):
                        live_quote_block = rt_obj["data"]
                except Exception:
                    pass
        if not earnings_fact_block:
            try:
                from src.logic.prefetch_facts import build_earnings_packet, format_earnings_packet
                earnings_fact_block = format_earnings_packet(build_earnings_packet(ticker_u, dw=dw_dict))
            except Exception:
                pass
        if not macro_news:
            try:
                from src.clients.macro_client import get_upcoming_macro_events
                macro_news = get_upcoming_macro_events(current_date_str=date_str)
            except Exception:
                pass
        gex_block = deep_ctx.get("gex_block", "")
        if not gex_block and (raw_sym_dir / f"{ticker_u.replace(':', '_')}_gex.json").exists():
            try:
                gx = json.loads((raw_sym_dir / f"{ticker_u.replace(':', '_')}_gex.json").read_text(encoding="utf-8"))
                gex_block = gx.get("data") if isinstance(gx.get("data"), str) else json.dumps(gx)
            except Exception:
                pass
        news_dossier = ""
        for nc in (
            raw_sym_dir / f"{ticker_u.replace(':', '_')}_news_dossier.md",
            raw_sym_dir / f"{ticker_u.replace(':', '_')}_news.md",
            tdir / "force" / ticker_u / f"{ticker_u}_news_dossier.md",
            tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_news_dossier.md",
        ):
            if nc.exists() and nc.stat().st_size > 50:
                news_dossier = nc.read_text(encoding="utf-8", errors="ignore")
                break
        grounded_sections = []
        source_links = []
        if raw_sym_dir.exists():
            for gp in sorted(raw_sym_dir.glob(f"{ticker_u.replace(':', '_')}_grounded_*.json")):
                if gp.name.endswith("_grounded_plan.json"):
                    continue
                try:
                    gd = json.loads(gp.read_text(encoding="utf-8"))
                    txt = str(gd.get("text") or gd.get("data") or "").strip()
                    title = str(gd.get("title") or gd.get("topic") or gp.stem)
                    if txt:
                        grounded_sections.append((f"Grounded: {title}", txt))
                    for lk in gd.get("sources") or gd.get("links") or []:
                        if isinstance(lk, dict) and lk.get("url"):
                            source_links.append({**lk, "topic": gd.get("topic") or title})
                except Exception:
                    pass
        debate_md = ""
        for dc in (
            reports_dir / f"{ticker_u}_debate.md",
            tdir / "force" / ticker_u / f"{ticker_u}_debate.md",
            tdir / "_DEEP_RESEARCH" / ticker_u / f"{ticker_u}_debate.md",
        ):
            if dc.exists() and dc.stat().st_size > 200:
                raw_deb = dc.read_text(encoding="utf-8", errors="ignore")
                debate_md = strip_contract_wrap(raw_deb) if dc.parent == reports_dir else raw_deb
                break
        mt_obj = {}
        try:
            mt_obj = _me.market_tape(ticker_u, raw_dir)
        except Exception:
            pass
        if not (mt_obj or {}).get("rows"):
            prior_rep = reports_dir / f"{ticker_u}_report.json"
            if prior_rep.exists():
                try:
                    mt_obj = json.loads(prior_rep.read_text(encoding="utf-8")).get("market_tape") or {}
                except Exception:
                    pass
        mt_block = _me.tape_section(mt_obj) if mt_obj else ""
        active_pos = None
        if is_held:
            try:
                from src.clients.schwab_client import get_active_position_for_ticker
                active_pos = get_active_position_for_ticker(ticker_u)
            except Exception:
                active_pos = None

        doc_side = choose_side(dw_dict, resolved_lane, held=is_held)
        captured_at = datetime.fromtimestamp(dw_json_path.stat().st_mtime) if dw_json_path else datetime.now()
        sources = [
            ("Live quote", live_quote_block),
            ("Options / GEX", gex_block),
            ("Earnings packet", earnings_fact_block),
            ("News dossier", news_dossier),
            *grounded_sections,
            ("Macro", macro_news),
            ("Macro grounded", macro_grounded_block),
            ("Alert context", "\n".join(str(a) for a in alerts_list) if alerts_list else ""),
            ("Market tape (code)", mt_block),
            ("True-Market Regime & PEAD (code/DW)", build_true_market_and_pead_block(ticker_u, dw_dict)),
        ]
        inputs_text = (
            f"REPORT A\n{clean_response}\n\nREPORT B\n{clean_ind_response}"
            + (f"\n\nBULL / BEAR DEBATE\n{debate_md}" if debate_md else "")
        )
        contract_res = run_contract(
            ticker_u, date_str, dw_dict, side=doc_side, setup_lane=resolved_lane, kind=kind,
            captured_at=captured_at, inputs_md=inputs_text, sources=sources,
            position_block=active_pos_block, tdir=tdir, raw_dir=raw_dir,
            reports_dir=reports_dir, csv_path=dw_csv_path,
            lane_prior_win=lane_prior_win, lane_prior_ev=lane_prior_ev,
            report_a=clean_response, report_b=clean_ind_response,
            debate_md=debate_md, source_links=source_links,
            market_tape=mt_obj, position=active_pos,
        )
        res = json.dumps(contract_res)
    else:
        if not dw_dict:
            logger.warning(f"[{ticker_u}] No Data Window JSON — falling back to legacy LLM arbitration")
        elif dw_csv_path is None:
            logger.warning(f"[{ticker_u}] No Data Window CSV — falling back to legacy LLM arbitration")
        res = run_arbitration(
            ticker=ticker_u,
            date_str=date_str,
            clean_response=clean_response,
            clean_ind_response=clean_ind_response,
            f_parsed=f_parsed,
            dw_dict=dw_dict,
            live_quote_block=live_quote_block,
            earnings_fact_block=earnings_fact_block,
            alerts_list=alerts_list,
            macro_news=macro_news,
            macro_grounded_block=macro_grounded_block,
            active_pos_block=active_pos_block,
            tdir=tdir,
            raw_dir=raw_dir,
            reports_dir=reports_dir,
            kind=kind,
            setup_lane=resolved_lane,
            triage_reason=triage_reason,
            lane_prior_win=lane_prior_win,
            lane_prior_ev=lane_prior_ev,
        )
    elapsed = round(time.time() - t0, 2)
    logger.info(f"✅ [{ticker_u}] Arbitration completed in {elapsed}s (length: {len(str(res))} chars)")

    # Sync watchlist
    try:
        from run_watch_alerts import sync_reports_to_watchlist
        sync_res = sync_reports_to_watchlist(target_date=date_str, target_ticker=ticker_u, sync_tastytrade=None)
        logger.info(f"[{ticker_u}] Watchlist sync: {int(sync_res)} targets indexed, {getattr(sync_res, 'tt_alerts_count', 0)} TT alerts registered.")
    except Exception as e:
        logger.warning(f"[{ticker_u}] Watchlist sync error: {e}")

    # Mark complete in SQLite
    if db_path.exists():
        try:
            with sqlite3.connect(str(db_path), timeout=10.0) as conn:
                conn.cursor().execute("""
                    UPDATE active_research_jobs
                    SET status = 'COMPLETED', stage = 'DONE', stage_detail = 'Senior PM Arbitration Complete', completed_at = ?
                    WHERE ticker = ? AND status = 'RUNNING'
                """, (datetime.now(timezone.utc).isoformat(), ticker_u))
                conn.commit()
        except Exception as e:
            logger.debug(f"SQLite completion update error: {e}")

    return bool(res)


def main():
    parser = argparse.ArgumentParser(description="Run Senior PM Ponytail Arbitration for candidates with Model A & B reports.")
    parser.add_argument("--ticker", "-t", required=True, help="Ticker symbol (e.g. PEP)")
    parser.add_argument("--date", "-d", default=None, help="Target date YYYY-MM-DD (defaults to today)")
    args = parser.parse_args()

    success = run_ticker_arbitration(ticker=args.ticker, date_str=args.date)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
