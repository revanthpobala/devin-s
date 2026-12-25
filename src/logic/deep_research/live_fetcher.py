"""live_fetcher.py — parallel live context retrieval (news, quotes, GEX, AV, Finnhub, Google)."""
from __future__ import annotations

import concurrent.futures
import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class LiveContext:
    fresh_news: str = ""
    av_block: str = ""
    institutional_block: str = ""
    grounded_block: str = ""
    grounded_sections: list = None
    macro_grounded_block: str = ""
    live_quote_block: str = ""
    gex_block: str = ""
    darkpool_block: str = ""
    market_sentiment_block: str = ""
    social_block: str = ""
    earnings_fact_block: str = ""
    market_events_sections: list = None
    source_links: list = None
    market_tape: dict = None
    market_tape_block: str = ""
    sec_sections: list = None


def _fetch_safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        logger.debug(f"Live fetch task failed: {e}")
        return ""


# ---------------------------------------------------------------------------
# Fresh + macro news
# ---------------------------------------------------------------------------

def pull_macro_news(date_str: str) -> str:
    """Pull macro/VIX/sector news for *date_str*."""
    from src.clients import news_client
    try:
        return news_client.get_macro_news(date_str) or ""
    except Exception as e:
        logger.debug(f"Macro news fetch failed: {e}")
        return ""


def pull_fresh_news(ticker: str, date_str: str) -> str:
    """Fetch fresh ticker-specific news via search + Alpaca."""
    from src.clients import news_client
    try:
        return news_client.get_fresh_news(ticker, date_str) or ""
    except Exception as e:
        logger.debug(f"Fresh news fetch failed for {ticker}: {e}")
        return ""


# ---------------------------------------------------------------------------
# Quote + GEX (disk-cached)
# ---------------------------------------------------------------------------

def _load_or_fetch_quote(ticker: str, quote_path: Path, tdir: Path, date_str: str) -> str:
    """Return a live-quote string, loading from *quote_path* cache when fresh."""
    if quote_path.exists():
        import time as _time
        try:
            if _time.time() - quote_path.stat().st_mtime < 300:
                q = json.loads(quote_path.read_text(encoding="utf-8")).get("quote", "")
                if q:
                    return q
        except Exception:
            pass

    try:
        from src.logic.deep_research import feed

        result = feed.quote_text(ticker)
        if result and not result.startswith("[STALE"):
            safe_path = tdir / f"{ticker.replace(':', '_')}_quote.json"
            safe_path.write_text(
                json.dumps({"ticker": ticker, "quote": result, "date": date_str}, indent=2),
                encoding="utf-8",
            )
        return result
    except Exception as e:
        logger.warning(f"[{ticker}] Live quote pre-fetch failed: {e}")
        return ""


def _load_or_fetch_gex(ticker: str, gex_path: Path, tdir: Path, date_str: str) -> str:
    """Return a GEX block string, loading from *gex_path* cache when fresh."""
    from src.clients import options_client

    if gex_path.exists():
        try:
            cached = json.loads(gex_path.read_text(encoding="utf-8"))
            # Freshness: the cache is only valid for the session it was fetched for. Without
            # this, a stale GEX block from a prior date silently feeds today's prompt.
            if str(cached.get("date") or "") == str(date_str):
                return cached.get("gex", "")
        except Exception:
            pass

    try:
        result = options_client.format_gex_block(ticker, intraday=False) or ""
        try:
            from src.data.etf_flow_engine import get_etf_regime_summary
            etf_sum = get_etf_regime_summary()
            if etf_sum:
                result = f"{result}\n\n{etf_sum}".strip() if result else etf_sum
        except Exception as e_etf:
            logger.debug(f"ETF regime summary injection failed: {e_etf}")

        if result:
            safe_path = tdir / f"{ticker.replace(':', '_')}_gex.json"
            safe_path.write_text(
                json.dumps({"ticker": ticker, "gex": result, "date": date_str}, indent=2),
                encoding="utf-8",
            )
        return result
    except Exception as e:
        logger.warning(f"[{ticker}] GEX block failed: {e}")
        return ""


def _grounded_pack(ticker: str, raw_dir: Path, date_str: str, dw_dict: dict, planner_context: dict | None) -> list:
    """Targeted grounded questions, disk-cached per (ticker, date)."""
    from src.logic.deep_research import grounded_pack

    return grounded_pack.fetch_grounded_pack(
        ticker,
        Path(raw_dir) / ticker.replace(":", "_"),
        date_str=date_str,
        dw_dict=dw_dict,
        planner_context=planner_context,
    )


def _market_events(date_str: str, raw_dir: Path) -> dict:
    """One shared market-events scan per date, disk-cached under raw/_MARKET."""
    from src.logic.deep_research import market_events

    return market_events.fetch_market_events(date_str, Path(raw_dir))


def _market_tape(ticker: str, raw_dir: Path) -> dict:
    """Code-computed cross-asset tape: TAPE basket + ticker + sector ETF, cached bars."""
    from src.logic.deep_research import market_events
    from src.logic.deep_research.quant_facts import _cache_dir, _sector_etf

    cache = _cache_dir(Path(raw_dir))
    _, etf = _sector_etf(ticker, cache)
    return market_events.market_tape(ticker, cache, sector_etf=etf)


def _sec_sections(ticker: str) -> list:
    """Citable verified-feed sections: SEC XBRL actuals, the 8-K earnings release, and
    broker fundamentals (Schwab quote + Tastytrade metrics). Heavy 8-K releases (>2.5k chars)
    are distilled verbatim via the external fast summarizer to keep local GPU prefill tight."""
    from src.clients.llm_client import summarize_heavy_tool_external
    from src.clients.sec_edgar_client import broker_fundamentals_section, sec_8k_section, sec_xbrl_section

    out = []
    for fn in (sec_xbrl_section, sec_8k_section, broker_fundamentals_section):
        try:
            s = fn(ticker)
            if s:
                if fn is sec_8k_section and isinstance(s, tuple) and len(s) == 2 and len(str(s[1])) > 2500:
                    distilled = summarize_heavy_tool_external(
                        "fetch_earnings_release",
                        str(s[1]),
                        focus="Extract verbatim GAAP/non-GAAP revenue, EPS, gross/operating margins, next-quarter/FY guidance ranges, YoY growth, cash/debt, share count/dilution, and SEC filing date/URL.",
                        max_chars=2200,
                    )
                    s = (s[0], distilled)
                out.append(s)
        except Exception as e:
            logger.debug(f"[{ticker}] {fn.__name__} failed: {e}")
    return out


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def fetch_live_context(
    ticker: str,
    tdir: Path,
    raw_dir: Path,
    date_str: str,
    dossier_path: Path,
    paths: dict,
    dw_dict: dict,
    planner_context: dict | None = None,
) -> LiveContext:
    """Fetch all live context for *ticker* in parallel and return a :class:`LiveContext`.

    Disk-cached quote/GEX snapshots are loaded when available; fresh data is
    written back to disk for auditability.
    """
    from src.clients import alphavantage_client, earnings_client, finnhub_client, google_grounding_client, options_client

    # Let live tools fall back to this ticker if the model omits the arg
    options_client.set_active_ticker(ticker)

    ctx = LiveContext()

    # Load earnings synchronously (cheap, synchronous, deterministic)
    ctx.earnings_fact_block = earnings_client.format_earnings_fact_block(ticker, dw=dw_dict)
    try:
        from src.logic.prefetch_facts import build_earnings_packet, format_earnings_packet

        spot = float(dw_dict.get("close") or dw_dict.get("Close") or 0) or None
        ctx.earnings_fact_block += "\n\n" + format_earnings_packet(build_earnings_packet(ticker, spot, dw=dw_dict))
    except Exception as e_pkt:
        logger.warning(f"[{ticker}] earnings packet skipped: {e_pkt}")

    logger.info(f"[{ticker}] ⚡ Parallel live context retrieval (News, AlphaVantage, Finnhub, Google Grounding, Dark Pool)...")
    from src.data import darkpool

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        fut_news = executor.submit(_fetch_safe, pull_fresh_news, ticker, date_str)
        fut_av = executor.submit(_fetch_safe, alphavantage_client.format_av_block, ticker)
        fut_inst = executor.submit(_fetch_safe, finnhub_client.format_finnhub_institutional_block, ticker)
        fut_fund = executor.submit(_fetch_safe, finnhub_client.format_finnhub_fundamentals_block, ticker)
        fut_dp = executor.submit(_fetch_safe, darkpool.format_darkpool_block, ticker)
        fut_ground = executor.submit(_fetch_safe, _grounded_pack, ticker, raw_dir, date_str, dw_dict, planner_context)
        fut_events = executor.submit(_fetch_safe, _market_events, date_str, raw_dir)
        fut_tape = executor.submit(_fetch_safe, _market_tape, ticker, raw_dir)
        fut_sec = executor.submit(_fetch_safe, _sec_sections, ticker)
        def _macro_grounded_cached() -> str:
            cache_file = raw_dir.parent / f"_macro_grounded_{date_str}.json" if date_str else None
            if cache_file and cache_file.exists():
                try:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    txt = str(cached.get("text") or "").strip()
                    if txt and "(unavailable)" not in txt:
                        return txt
                except Exception:
                    pass
            txt = google_grounding_client.format_grounded_block(
                "MACRO",
                f"US Macroeconomic news today {date_str}, including any CPI, NFP, or FOMC data released",
            )
            if cache_file and txt and "(unavailable)" not in txt:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(json.dumps({"date": date_str, "text": txt}, indent=2), encoding="utf-8")
                except Exception:
                    pass
            return txt

        fut_macro_ground = executor.submit(_fetch_safe, _macro_grounded_cached)

        ctx.fresh_news = fut_news.result() or "No fresh news could be retrieved via live search."
        av_txt = fut_av.result() or ""
        ctx.av_block = (av_txt if "PE Ratio:" in av_txt else "") + (fut_fund.result() or "") or av_txt
        ctx.institutional_block = fut_inst.result() or ""
        ctx.darkpool_block = fut_dp.result() or ""
        pack = fut_ground.result() or []
        if isinstance(pack, dict):  # cache-hit marker path returns the list; anything else -> no pack
            pack = []
        from src.logic.deep_research import grounded_pack as _gp

        ctx.grounded_sections = _gp.pack_sections(pack)
        ctx.grounded_block = _gp.pack_block(ticker, pack)
        ctx.macro_grounded_block = fut_macro_ground.result() or ""

        event_item = fut_events.result() or {}
        ctx.market_events_sections = _gp.pack_sections([event_item]) if event_item.get("text") else []
        ctx.source_links = [
            {"title": c.get("title") or "", "url": c.get("url") or "", "topic": item.get("topic") or ""}
            for item in [*pack, *([event_item] if isinstance(event_item, dict) else [])]
            if isinstance(item, dict)
            for c in (item.get("citations") or [])
            if isinstance(c, dict) and str(c.get("url") or "").lower().startswith(("https://", "http://"))
        ]
        from src.logic.deep_research import market_events as _me

        ctx.market_tape = fut_tape.result() or {}
        ctx.market_tape_block = _me.tape_section(ctx.market_tape)
        ctx.sec_sections = fut_sec.result() or []

    # Quote + GEX (disk-cached, sequential — both hit the same options API)
    ctx.live_quote_block = _load_or_fetch_quote(ticker, paths["quote"], tdir, date_str)
    if not ctx.live_quote_block:
        ctx.live_quote_block = (
            "(unavailable — say so explicitly and anchor on the Data Window bar close; "
            "do NOT invent a live price)"
        )

    ctx.gex_block = _load_or_fetch_gex(ticker, paths["gex"], tdir, date_str)

    return ctx


# ---------------------------------------------------------------------------
# Persist deep context snapshot
# ---------------------------------------------------------------------------

def save_deep_context(
    tdir: Path,
    ticker: str,
    date_str: str,
    ctx: LiveContext,
    tv_strat_block: str,
) -> None:
    """Write ``{ticker}_deep_context.json`` for auditability."""
    payload = {
        "ticker": ticker,
        "date": date_str,
        "fresh_news": ctx.fresh_news,
        "macro_news": "",  # populated by caller from module-level macro_news
        "market_sentiment": ctx.market_sentiment_block,
        "av_block": ctx.av_block,
        "social_block": ctx.social_block,
        "earnings_fact_block": ctx.earnings_fact_block,
        "institutional_block": ctx.institutional_block,
        "darkpool_block": ctx.darkpool_block,
        "grounded_block": ctx.grounded_block,
        "macro_grounded_block": ctx.macro_grounded_block,
        "live_quote_block": ctx.live_quote_block,
        "gex_block": ctx.gex_block,
        "tv_strat_block": tv_strat_block,
    }

    try:
        safe = ticker.replace(":", "_")
        (tdir / f"{safe}_deep_context.json").write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
    except Exception as e:
        logger.debug(f"[{ticker}] Failed to write deep_context.json: {e}")
