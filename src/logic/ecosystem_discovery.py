"""
src/logic/ecosystem_discovery.py
================================
Grounded ecosystem / value-chain / theme discovery + quantitative lead-lag scoring.

Data sources (each verified live; every candidate ticker MUST trace to one):
  1. SEC EDGAR Full-Text Search (efts.sec.gov, free, no key) -> 10-K/10-Q/8-K supplier,
     customer-concentration (ASC 280) and bottleneck mentions with exact CIK + filing date.
  2. Finnhub /stock/peers + /stock/profile2 (FINHUB_API_KEY) -> peer-group expansion.
  3. Brave Answers (BRAVE_ANSWERS_SEARCH_KEY) -> cited earnings-call capex / teardown / policy.
  4. Google Grounded Search (GEMINI_API_KEY via google_grounding_client.ask_grounded) -> cited web.
  5. Local OHLCV (data/backtests/spx500_10y_ohlcv.pkl + alert_bars_v2.pkl) -> Stage-2 / RS / 5d lag.

Anti-hallucination: a ticker survives only if it is (a) in the known universe AND (b) named by at
least one grounded source. Pure LLM guesses are impossible because extraction is regex-over-retrieved-
text, not generation.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd

from src import config

logger = logging.getLogger(__name__)

EDGE_TTL_DAYS = 14
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
SPX_CSV_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
GICS_SUB_PATH = config.BASE_DIR / "data" / "backtests" / "gics_sub_industry.json"
GICS_NAME_PATH = config.BASE_DIR / "data" / "backtests" / "gics_company_names.json"

_TICKER_RE = re.compile(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)")
_EXPLICIT_TK = re.compile(r"(?:\(|[$:]\s*|\bTicker:\s*)([A-Z]{1,5})\b")
_UPPER_TOK = re.compile(r"\b[A-Z]{2,5}\b")
_STOP_TOKENS = {
    "THE", "AND", "FOR", "SEC", "CEO", "CFO", "IPO", "ETF", "GDP", "USA", "USD", "AI", "EPS",
    "QOQ", "YOY", "TTM", "API", "CPU", "GPU", "TPU", "NIC", "HBM", "DRAM", "SSD", "PDU", "UPS",
    "HVAC", "AC", "DC", "ALL", "NEW", "NOW", "BUY", "SELL", "RISK", "HIGH", "LOW", "MID",
    "NYSE", "NASD", "US", "UK", "EU", "SERDES", "DSP", "AEC", "DAC", "AOC", "PCIE", "CXL", "ASC", "GAAP", "OSAT",
}
# Short / English-word / acronym tickers that collide with prose ("IP" = intellectual property,
# "IT" = information technology, "ON" = preposition) — only accept in explicit ticker syntax!
_AMBIGUOUS_PROSE_TICKERS = {
    "IP", "IT", "ON", "SO", "OR", "AN", "BE", "DO", "GO", "ALL", "ARE", "CAN", "DAY", "FAST",
    "FREE", "GOOD", "HAS", "KEY", "LOW", "MAN", "NET", "NEXT", "NOW", "ONE", "OPEN", "OUT",
    "PAY", "PLUS", "REAL", "RUN", "SAVE", "SEE", "TECH", "TRUE", "TWO", "WAY", "WELL", "WORK",
}
_KW_STOP = {
    "which", "publicly", "traded", "companies", "company", "supply", "supplies", "supplier", "suppliers",
    "build", "builds", "depend", "depends", "this", "that", "with", "from", "into", "their", "name",
    "names", "exact", "component", "role", "listed", "buy", "buys", "what", "who", "and", "the", "for",
    "are", "all", "data", "center", "centers", "stock", "stocks", "beneficiaries", "beneficiary",
}


# ---------------------------------------------------------------- universe + GICS sub-industry

def _company_name_map() -> Dict[str, str]:
    """ticker -> company legal/security name (for SEC full-text queries, which need names not tickers)."""
    if GICS_NAME_PATH.exists():
        try:
            return json.loads(GICS_NAME_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    out: Dict[str, str] = {}
    try:
        req = urllib.request.Request(SPX_CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
        txt = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        import csv as _csv
        import io as _io

        for row in _csv.DictReader(_io.StringIO(txt)):
            sym = (row.get("Symbol") or "").strip().upper()
            sec_name = (row.get("Security") or "").strip()
            if sym and sec_name:
                out[sym] = sec_name
        if out:
            GICS_NAME_PATH.parent.mkdir(parents=True, exist_ok=True)
            GICS_NAME_PATH.write_text(json.dumps(out, indent=0), encoding="utf-8")
    except Exception as e:
        logger.debug(f"company name map fetch failed: {e}")
    return out


def _query_keywords(query: str, max_kw: int = 2) -> List[str]:
    """Short, quotable keyword terms from a natural-language theme question (SEC phrase search needs them)."""
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", str(query or "")) if w.lower() not in _KW_STOP]
    out: List[str] = []
    for w in words:
        if w.lower() not in {x.lower() for x in out}:
            out.append(w)
    return out[:max_kw]


def _gics_sub_industry_map(force: bool = False) -> Dict[str, str]:
    """ticker -> GICS Sub-Industry (130+ buckets), cached on disk. Falls back to {} on failure."""
    if GICS_SUB_PATH.exists() and not force:
        try:
            return json.loads(GICS_SUB_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    out: Dict[str, str] = {}
    try:
        req = urllib.request.Request(SPX_CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
        txt = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
        import csv as _csv
        import io as _io

        for row in _csv.DictReader(_io.StringIO(txt)):
            sym = (row.get("Symbol") or "").strip().upper()
            sub = (row.get("GICS Sub-Industry") or "").strip()
            if sym and sub:
                out[sym] = sub
        if out:
            GICS_SUB_PATH.parent.mkdir(parents=True, exist_ok=True)
            GICS_SUB_PATH.write_text(json.dumps(out, indent=0), encoding="utf-8")
    except Exception as e:
        logger.debug(f"GICS sub-industry fetch failed: {e}")
    return out


def _universe() -> Tuple[Dict[str, dict], Dict[str, str], Set[str], Dict[str, str]]:
    """(bars, sector_map, known_tickers, name_by_ticker) from local 10y + live caches."""
    from src.screener.rs_core_engine import _load_merged_bars_and_sectors

    bars, sec_map = _load_merged_bars_and_sectors()
    names: Dict[str, str] = {}
    try:
        from src.screener.universe import load_constituents

        names = {str(t).upper(): str(t).upper() for t in load_constituents()}
    except Exception:
        names = {}
    known = set(sec_map) | set(names) | {k for k in bars if k not in ("SPY", "QQQ", "IWM", "DIA", "^VIX")}
    # Include all US-listed equities & ADRs (e.g. TSM, ASML, AMKR, FN, ALAB, VRT, CRDO) from local SEC CIK map
    cik_p = config.BASE_DIR / "data" / "sec_cik_map.json"
    if cik_p.exists():
        try:
            cik_d = json.loads(cik_p.read_text(encoding="utf-8"))
            if isinstance(cik_d, dict):
                known |= {str(k).upper() for k in cik_d.keys() if 1 <= len(str(k)) <= 5 and str(k).isalpha()}
        except Exception:
            pass
    return bars, sec_map, known, names


# ---------------------------------------------------------------- edge cache

def _edge_db() -> sqlite3.Connection:
    p = config.research_watch_db_path()
    conn = sqlite3.connect(str(p), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ecosystem_edges (
            anchor_or_theme TEXT, ticker TEXT, relation TEXT, role_detail TEXT,
            source_type TEXT, source_ref TEXT, updated_at TEXT, meta_json TEXT,
            PRIMARY KEY (anchor_or_theme, ticker)
        );
        CREATE TABLE IF NOT EXISTS ecosystem_profiles (
            cache_key TEXT PRIMARY KEY,
            anchor_ticker TEXT,
            summary TEXT,
            concentration_note TEXT,
            bottlenecks_json TEXT,
            catalysts_json TEXT,
            citations_json TEXT,
            updated_at TEXT
        );
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ecosystem_edges)").fetchall()}
    if "meta_json" not in cols:
        conn.execute("ALTER TABLE ecosystem_edges ADD COLUMN meta_json TEXT")
        conn.commit()
    return conn


def _canonical_cache_key(query: str, anchor: str) -> str:
    """Normalize generic company supply-chain queries to `ANCHOR:<SYM>` so /research/{sym}/eco,
    Chat queries, and bellwether_ripple share one 14-day cache instead of re-querying Google."""
    q_low = str(query or "").strip().lower()
    if anchor and (not q_low or any(k in q_low for k in ("suppliers", "customers", "competitors", "supply chain", "ecosystem", "value chain")) and len(q_low.split()) <= 8):
        return f"ANCHOR:{anchor}"
    return f"{anchor}|{query}"[:180]


def _profile_get(key: str) -> Dict[str, Any]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=EDGE_TTL_DAYS)).isoformat()
    try:
        with _edge_db() as conn:
            conn.row_factory = sqlite3.Row
            r = conn.execute(
                "SELECT * FROM ecosystem_profiles WHERE cache_key = ? AND updated_at >= ?", (key, cutoff)
            ).fetchone()
            if not r:
                return {}
            return {
                "summary": r["summary"] or "",
                "concentration_note": r["concentration_note"] or "",
                "bottlenecks": json.loads(r["bottlenecks_json"] or "[]"),
                "catalysts": json.loads(r["catalysts_json"] or "[]"),
                "citations": json.loads(r["citations_json"] or "[]"),
                "cached_at": r["updated_at"],
            }
    except Exception:
        return {}


def _profile_put(key: str, anchor: str, prof: Dict[str, Any]) -> None:
    if not prof:
        return
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with _edge_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ecosystem_profiles VALUES (?,?,?,?,?,?,?,?)",
                (key, anchor, str(prof.get("summary") or "")[:600], str(prof.get("concentration_note") or "")[:360],
                 json.dumps(prof.get("bottlenecks") or []), json.dumps(prof.get("catalysts") or []),
                 json.dumps((prof.get("citations") or [])[:12]), now),
            )
            conn.commit()
    except Exception as e:
        logger.debug(f"ecosystem profile cache write failed: {e}")


def _reverse_cached_edges(anchor: str) -> List[Dict[str, Any]]:
    """Reuse already-cached relationships where another company named `anchor` as its supplier/customer."""
    if not anchor:
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=EDGE_TTL_DAYS)).isoformat()
    flip = {"SUPPLIER": "CUSTOMER", "CUSTOMER": "SUPPLIER", "COMPETITOR": "COMPETITOR"}
    out: List[Dict[str, Any]] = []
    try:
        with _edge_db() as conn:
            conn.row_factory = sqlite3.Row
            for r in conn.execute(
                "SELECT * FROM ecosystem_edges WHERE ticker = ? AND anchor_or_theme LIKE 'ANCHOR:%' AND updated_at >= ?",
                (anchor, cutoff),
            ).fetchall():
                other = str(r["anchor_or_theme"]).split(":", 1)[1].upper()
                if not other or other == anchor:
                    continue
                meta = {}
                try:
                    meta = json.loads(r["meta_json"] or "{}") or {}
                except Exception:
                    pass
                rev_dir = flip.get(str(meta.get("direction") or "").upper(), "COMPETITOR")
                out.append({
                    "ticker": other, "relation": rev_dir, "direction": rev_dir,
                    "role_detail": f"Linked via {other}'s cached map ({r['role_detail'][:80]})",
                    "source_type": r["source_type"] or "CACHED_GRAPH", "source_ref": r["source_ref"] or "",
                    "dependency_tier": "MODERATE", "switching_cost": "MEDIUM",
                })
    except Exception:
        pass
    return out


def _cache_get(key: str) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=EDGE_TTL_DAYS)).isoformat()
    try:
        with _edge_db() as conn:
            conn.row_factory = sqlite3.Row
            out = []
            for r in conn.execute(
                "SELECT * FROM ecosystem_edges WHERE anchor_or_theme = ? AND updated_at >= ?", (key, cutoff)
            ).fetchall():
                d = dict(r)
                meta = {}
                try:
                    meta = json.loads(d.pop("meta_json", None) or "{}") or {}
                except Exception:
                    meta = {}
                d.update(meta)
                out.append(d)
            return out
    except Exception as e:
        logger.debug(f"ecosystem cache read failed: {e}")
        return []


def _cache_put(key: str, rows: Iterable[Dict[str, Any]]) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _META_KEYS = ("direction", "dependency_pct", "dependency_disclosed", "dependency_tier",
                  "switching_cost", "if_lost", "if_new_orders")
    try:
        with _edge_db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO ecosystem_edges VALUES (?,?,?,?,?,?,?,?)",
                [(key, r["ticker"], r.get("relation") or "", r.get("role_detail") or "",
                  r.get("source_type") or "", r.get("source_ref") or "", now,
                  json.dumps({k: r.get(k) for k in _META_KEYS if r.get(k) is not None})) for r in rows],
            )
            conn.commit()
    except Exception as e:
        logger.debug(f"ecosystem cache write failed: {e}")


# ---------------------------------------------------------------- grounded sources

def _sec_query(query: str, anchor_name: str = "") -> str:
    """SEC phrase search only matches short quoted terms: `"<Company>" "kw1" "kw2"`."""
    kws = _query_keywords(query, max_kw=2)
    parts: List[str] = []
    if anchor_name:
        parts.append(f'"{anchor_name}"')
    parts.extend(f'"{k}"' for k in kws)
    return " ".join(parts)


def _parse_efts(payload: Dict[str, Any], limit: int = 25, role_hint: str = "") -> List[Dict[str, Any]]:
    """Extract filing-grounded tickers from an EDGAR full-text-search payload."""
    out: List[Dict[str, Any]] = []
    for h in (payload.get("hits", {}).get("hits") or [])[:limit]:
        src = h.get("_source") or {}
        form = str(src.get("form") or "")
        fdate = str(src.get("file_date") or "")[:10]
        for dn in (src.get("display_names") or []):
            for m in _TICKER_RE.finditer(str(dn)):
                out.append({
                    "ticker": m.group(1).upper(),
                    "relation": "SEC_FILING_MENTION",
                    "role_detail": f"{form} filed {fdate} mentions {role_hint}".strip(),
                    "source_type": "SEC_FILING",
                    "source_ref": f"efts.sec.gov {form} {fdate}",
                })
    return out


def _sec_efts(query: str, months: int = 18, limit: int = 25, anchor_name: str = "") -> List[Dict[str, Any]]:
    """SEC EDGAR full-text search across 10-K/10-Q/8-K -> filing-grounded tickers.

    SEC phrase search only matches short quoted terms, so the query is built as
    "<Company Name>" "keyword1" "keyword2" — never the raw natural-language sentence.
    """
    from src.clients.sec_edgar_client import SEC_WWW_HEADERS

    sec_q = _sec_query(query, anchor_name)
    if not sec_q:
        return []
    start = (datetime.now(timezone.utc) - timedelta(days=months * 30)).strftime("%Y-%m-%d")
    url = f"{EFTS_URL}?q={urllib.parse.quote(sec_q)}&forms=10-K,10-Q,8-K&dateRange=custom&startdt={start}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": SEC_WWW_HEADERS["User-Agent"], "Accept": "application/json"})
        payload = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore"))
    except Exception as e:
        logger.debug(f"SEC EFTS failed: {e}")
        return []
    return _parse_efts(payload, limit=limit, role_hint=", ".join(_query_keywords(query, 2)) or anchor_name)


def _finnhub_peers(anchor: str) -> List[Dict[str, Any]]:
    key = os.getenv("FINHUB_API_KEY") or os.getenv("FINNHUB_API_KEY")
    if not key or not anchor:
        return []
    try:
        url = f"https://finnhub.io/api/v1/stock/peers?symbol={urllib.parse.quote(anchor)}&token={key}"
        peers = json.loads(urllib.request.urlopen(url, timeout=10).read().decode("utf-8", errors="ignore"))
    except Exception as e:
        logger.debug(f"Finnhub peers failed: {e}")
        return []
    return [{
        "ticker": str(p).upper(), "relation": "PEER_GROUP",
        "role_detail": f"Finnhub industry peer of {anchor}",
        "source_type": "FINNHUB_PEER", "source_ref": f"finnhub:/stock/peers?symbol={anchor}",
    } for p in (peers or []) if isinstance(p, str) and p and p.upper() != anchor]


def _google(question: str) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from src.clients.google_grounding_client import ask_grounded

        res = ask_grounded(question) or {}
        cites = [{"title": c.get("title"), "url": c.get("url")} for c in (res.get("citations") or []) if c.get("url")]
        return str(res.get("text") or ""), cites
    except Exception as e:
        logger.debug(f"Google grounded failed: {e}")
        return "", []


def _parallel(question: str) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from src.clients.search_client import _search_parallel

        rows = _search_parallel(question, max_results=5) or []
    except Exception as e:
        logger.debug(f"Parallel search failed: {e}")
        return "", []
    text = "\n".join(f"{r.get('title', '')}: {r.get('body', '')}" for r in rows)
    cites = [{"title": r.get("title"), "url": r.get("url")} for r in rows if r.get("url")]
    return text, cites


def _ddg(question: str) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from src.clients.search_client import _search_ddgs

        rows = _search_ddgs(question, max_results=5) or []
    except Exception as e:
        logger.debug(f"DuckDuckGo search failed: {e}")
        return "", []
    text = "\n".join(f"{r.get('title', '')}: {r.get('body', '')}" for r in rows)
    cites = [{"title": r.get("title"), "url": r.get("url")} for r in rows if r.get("url")]
    return text, cites


def _brave(question: str) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from src.clients.search_client import ask_brave_answers

        res = ask_brave_answers(question) or {}
        cites = [{"title": c.get("title"), "url": c.get("url")} for c in (res.get("citations") or []) if c.get("url")]
        return str(res.get("text") or ""), cites
    except Exception as e:
        logger.debug(f"Brave Answers failed: {e}")
        return "", []


# Grounded-web precedence (user-specified): Google Grounded > Parallel > DuckDuckGo > Brave (tertiary).
# Names are resolved at call time (not frozen at import) so overrides/tests and hot reloads take effect.
_WEB_CHAIN = (
    ("GOOGLE_GROUNDED", "_google"),
    ("PARALLEL_GROUNDED", "_parallel"),
    ("DDG_GROUNDED", "_ddg"),
    ("BRAVE_GROUNDED", "_brave"),
)


def _web_answer(question: str) -> Tuple[str, List[Dict[str, Any]], str]:
    """First non-empty grounded source in precedence order; returns (text, citations, source_type)."""
    for src_type, fn_name in _WEB_CHAIN:
        fn = globals().get(fn_name)
        if fn is None:
            continue
        text, cites = fn(question)
        if str(text or "").strip():
            return text, cites, src_type
    return "", [], ""


def _snippet_for(text: str, ticker: str, width: int = 190) -> str:
    """The sentence/line that actually names this ticker (plus following role sub-bullet if heading-only)."""
    lines = str(text or "").replace("\r", "").split("\n")
    for idx, line in enumerate(lines):
        if re.search(rf"(?<![A-Z]){re.escape(ticker)}(?![A-Z])", line):
            clean = re.sub(r"[*#>`|]+", "", line).strip()
            if len(clean) < 75 and idx + 1 < len(lines) and not lines[idx + 1].lstrip().startswith("#"):
                nxt = re.sub(r"[*#>`|]+", "", lines[idx + 1]).strip()
                if nxt:
                    clean = f"{clean} — {nxt}"
            if len(clean) > 8:
                return clean[:width]
    return ""


def _extract_tickers(text: str, known: Set[str], anchor: str = "") -> List[str]:
    """Regex-only extraction (never generation) restricted to the known tradable universe.

    2-letter & common-word tickers (e.g. IP='intellectual property', IT='info tech', ON) require
    explicit ticker syntax like `(IP)`, `$IP`, `NYSE: IP`, or `Ticker: IP` so prose acronyms
    never masquerade as stocks.
    """
    src = text or ""
    explicit = {m.group(1) for m in _EXPLICIT_TK.finditer(src)}
    hits: List[str] = []
    for tok in _UPPER_TOK.findall(src):
        if tok in _STOP_TOKENS or tok == anchor or tok not in known:
            continue
        if (len(tok) <= 2 or tok in _AMBIGUOUS_PROSE_TICKERS) and tok not in explicit:
            continue
        if tok not in hits:
            hits.append(tok)
    return hits


# ---------------------------------------------------------------- scoring

def _score_one(tk: str, b: dict, sub_map: Dict[str, str], dr: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cs = pd.Series([float(x) for x in b.get("close") or []], dtype=float)
    if len(cs) < 130 or cs.iloc[-1] <= 0:
        return None
    px = float(cs.iloc[-1])
    rets = cs.pct_change().where(lambda r: (r > -0.60) & (r < 1.00), 0.0)
    norm = (1.0 + rets.fillna(0.0)).cumprod()
    if norm.iloc[-1] <= 0:
        return None
    clean = norm * (px / float(norm.iloc[-1]))
    s50 = float(clean.tail(50).mean())
    s200 = float(clean.tail(200).mean()) if len(clean) >= 200 else float(clean.mean())
    s200_prev = float(clean.iloc[-220:-20].mean()) if len(clean) >= 220 else s200
    hi60 = float(clean.tail(60).max())
    v60 = float(rets.tail(60).std()) or 0.02

    def _ret(n: int) -> Optional[float]:
        return round((norm.iloc[-1] / norm.iloc[-1 - n] - 1.0) * 100.0, 2) if len(norm) > n and norm.iloc[-1 - n] > 0 else None

    ret_5d, ret_6m, ret_12_1m = _ret(5), _ret(126), (round((norm.iloc[-21] / norm.iloc[-252] - 1.0) * 100.0, 1) if len(norm) > 252 and norm.iloc[-252] > 0 else None)
    rising_200 = bool(s200 > 0 and s200 >= s200_prev * 0.995)
    stage2 = bool(px > s50 > s200 and rising_200)
    broken = bool(px < s200 * 0.94 and not rising_200)
    dd60 = round((px / hi60 - 1.0) * 100.0, 1) if hi60 > 0 else 0.0
    ver = str((dr or {}).get("verdict") or "").upper()

    if broken:
        tag = "BROKEN_STAGE4"
    elif ret_5d is not None and ret_5d > 12.0:
        tag = "EXTENDED"
    elif rising_200 and px >= s200 * 0.94 and (ret_12_1m or 0.0) >= 20.0 and -25.0 <= dd60 <= -7.0:
        tag = "DRAWDOWN_SALE"
    elif stage2 and px <= s50 * 1.035:
        tag = "BASING_COIL"
    elif stage2:
        tag = "RS_CORE"
    else:
        tag = "WATCH"

    return {
        "ticker": tk, "price": round(px, 2), "sub_industry": sub_map.get(tk, ""),
        "ret_5d_pct": ret_5d, "ret_6m_pct": ret_6m, "ret_12_1m_pct": ret_12_1m,
        "pullback_60d_pct": dd60, "sma50": round(s50, 2), "sma200": round(s200, 2),
        "stage2_intact": stage2, "vol_60d_ann_pct": round(v60 * math.sqrt(252) * 100.0, 1),
        "setup_tag": tag, "dr_verdict": ver or None,
    }


def score_ecosystem_candidates(tickers: Iterable[str]) -> List[Dict[str, Any]]:
    """Join discovered tickers against local OHLCV + dossier verdicts; rank unmoved Stage-2 first."""
    bars, _sec, known, _names = _universe()
    sub_map = _gics_sub_industry_map()
    try:
        from src.screener.rs_core_engine import _latest_dr_verdicts

        dr_map = _latest_dr_verdicts(max_age_days=45)
    except Exception:
        dr_map = {}

    rows: List[Dict[str, Any]] = []
    for tk in dict.fromkeys(str(t).upper() for t in tickers if t):
        if tk not in known:
            continue
        r = _score_one(tk, bars[tk], sub_map, dr_map.get(tk) or {}) if tk in bars else None
        if r:
            rows.append(r)
        else:
            # Keep cited non-SPX / ADR supply-chain nodes (e.g. TSM, ASML, AMKR, FN) visible on the graph!
            ver = str((dr_map.get(tk) or {}).get("verdict") or "").upper() or None
            rows.append({
                "ticker": tk, "price": None, "sub_industry": sub_map.get(tk, ""),
                "ret_5d_pct": None, "ret_6m_pct": None, "ret_12_1m_pct": None,
                "pullback_60d_pct": None, "sma50": None, "sma200": None,
                "stage2_intact": False, "vol_60d_ann_pct": None,
                "setup_tag": "WATCH", "dr_verdict": ver,
            })

    _RANK = {"DRAWDOWN_SALE": 0, "RS_CORE": 1, "BASING_COIL": 2, "WATCH": 3, "EXTENDED": 4, "BROKEN_STAGE4": 5}
    rows.sort(key=lambda x: (
        _RANK.get(x["setup_tag"], 9),
        0 if (x["ret_5d_pct"] is not None and x["ret_5d_pct"] <= 3.5) else 1,
        -(x["ret_12_1m_pct"] or -999),
    ))
    return rows


# ---------------------------------------------------------------- main entry

def _infer_direction_and_dep(text: str, tk: str, fallback_rel: str) -> Dict[str, Any]:
    """Deterministic fallback classification (direction + disclosed % regex) when LLM structurer is unavailable."""
    snip = _snippet_for(text, tk, width=320)
    low = snip.lower()
    # Check section headings above the ticker line as well
    sec_ctx = ""
    for line in str(text or "").replace("\r", "").split("\n"):
        if line.strip().startswith("#") or "**" in line[:30]:
            sec_ctx = line.lower()
        if re.search(rf"(?<![A-Z]){re.escape(tk)}(?![A-Z])", line):
            break
    ctx = f"{sec_ctx} {low}"
    if any(k in ctx for k in ("competitor", "rival", "competes", "alternative")) or fallback_rel == "PEER_GROUP":
        direction = "COMPETITOR"
    elif any(k in ctx for k in ("customer", "buyer", "hyperscaler", "client", "revenue concentration", "accounts for", "end-customer", "downstream")):
        direction = "CUSTOMER"
    elif any(k in ctx for k in ("supplier", "foundry", "manufactur", "wafer", "fab", "upstream", "supplies", "substrate", "packaging", "component")):
        direction = "SUPPLIER"
    else:
        direction = "CUSTOMER" if any(k in low for k in ("cloud", "data center", "aws", "azure", "hyperscale")) else "SUPPLIER"

    m_pct = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", snip)
    pct = float(m_pct.group(1)) if m_pct and 0.5 <= float(m_pct.group(1)) <= 100.0 else None
    disclosed = pct is not None
    if pct is not None:
        tier = "CRITICAL" if pct >= 25 else ("HIGH" if pct >= 10 else ("MODERATE" if pct >= 3 else "LOW"))
    elif any(k in ctx for k in ("sole-source", "sole source", "primary", "largest", "dominant", "majority")):
        tier = "CRITICAL"
    elif any(k in ctx for k in ("major", "key", "significant", "top")):
        tier = "HIGH"
    else:
        tier = "MODERATE"
    sw = "HIGH" if any(k in ctx for k in ("sole", "foundry", "custom", "asic", "qualified", "switching")) else ("LOW" if direction == "COMPETITOR" else "MEDIUM")
    return {
        "direction": direction,
        "dependency_pct": pct,
        "dependency_disclosed": disclosed,
        "dependency_tier": tier,
        "switching_cost": sw,
    }


def _structure_edges_from_grounded(
    anchor: str, anchor_name: str, combined_text: str, rows: List[Dict[str, Any]], all_cites: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """One fast structured extraction pass (low reasoning, 4096 tok) strictly over the retrieved grounded text.

    Extracts BOTH:
      1. Per-ticker dependency metadata (direction, disclosed %, tier, switching_cost, concise role, if_lost, if_new_orders)
      2. High-value company brief (summary, 10-K concentration note, top bottlenecks, top order catalysts)
    Never invents new tickers or fabricates percentages.
    """
    if not rows or not combined_text.strip():
        return {}
    tks = [r["ticker"] for r in rows]
    sys_p = (
        "You extract structured value-chain intelligence strictly from the PROVIDED TEXT. "
        "NEVER invent tickers or fabricate percentages. If a percentage is NOT stated in the text, set dependency_pct to null. "
        "Return ONLY valid JSON with this exact shape:\n"
        '{"summary": "2-sentence overview of how this company sits in the supply chain and its core dependency risk",'
        ' "concentration_note": "1-sentence summary of disclosed customer/supplier concentration % (e.g. top 3 customers = 86% rev) or Undisclosed",'
        ' "bottlenecks": ["short bottleneck risk 1", "short bottleneck risk 2", "short bottleneck risk 3"],'
        ' "catalysts": ["short new-order/capex upside driver 1", "short driver 2", "short driver 3"],'
        ' "edges": [{"ticker": "...", "direction": "SUPPLIER|CUSTOMER|COMPETITOR", '
        '"dependency_pct": number_or_null, "dependency_tier": "CRITICAL|HIGH|MODERATE|LOW", '
        '"switching_cost": "HIGH|MEDIUM|LOW", "role": "concise 5-12 word role", '
        '"if_lost": "1 short clause if supplier fails or customer cuts orders", '
        '"if_new_orders": "1 short clause if orders/capex expand"}]}'
    )
    user_p = (
        f"ANCHOR COMPANY: {anchor} ({anchor_name})\n"
        f"VERIFIED TICKERS TO ANNOTATE (ONLY annotate tickers from this list): {', '.join(tks)}\n\n"
        f"GROUNDED TEXT:\n{combined_text[:12000]}"
    )
    try:
        from src.clients.llm_client import query_local_llm

        raw = query_local_llm(
            system_prompt=sys_p, user_prompt=user_p, json_mode=False, use_openrouter=True,
            use_tools=False, max_tokens=4096, reasoning_effort="low",
        ) or ""
        m = re.search(r"\{[\s\S]*\}", raw)
        parsed = json.loads(m.group(0)) if m else {}
        ann = {str(e.get("ticker") or "").upper(): e for e in (parsed.get("edges") or []) if isinstance(e, dict)}
    except Exception as e:
        logger.debug(f"ecosystem structured extraction fallback: {e}")
        return {}

    for r in rows:
        a = ann.get(r["ticker"])
        if not a:
            continue
        d = str(a.get("direction") or "").upper()
        if d in ("SUPPLIER", "CUSTOMER", "COMPETITOR"):
            r["direction"] = d
        dp = a.get("dependency_pct")
        if isinstance(dp, (int, float)) and 0.5 <= float(dp) <= 100.0:
            r["dependency_pct"] = round(float(dp), 1)
            r["dependency_disclosed"] = True
        tier = str(a.get("dependency_tier") or "").upper()
        if tier in ("CRITICAL", "HIGH", "MODERATE", "LOW"):
            r["dependency_tier"] = tier
        sw = str(a.get("switching_cost") or "").upper()
        if sw in ("HIGH", "MEDIUM", "LOW"):
            r["switching_cost"] = sw
        if a.get("role"):
            r["role_detail"] = str(a["role"]).strip()[:140]
        if a.get("if_lost"):
            r["if_lost"] = str(a["if_lost"]).strip()[:160]
        if a.get("if_new_orders"):
            r["if_new_orders"] = str(a["if_new_orders"]).strip()[:160]

    return {
        "summary": str(parsed.get("summary") or "").strip(),
        "concentration_note": str(parsed.get("concentration_note") or "").strip(),
        "bottlenecks": [str(x).strip() for x in (parsed.get("bottlenecks") or []) if str(x).strip()][:4],
        "catalysts": [str(x).strip() for x in (parsed.get("catalysts") or []) if str(x).strip()][:4],
        "citations": all_cites[:10],
    }


def discover_ecosystem(
    query: str,
    anchor_ticker: str = "",
    months: int = 18,
    allow_web: bool = True,
    cache_only: bool = False,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Grounded multi-source ecosystem discovery (14-day SQLite cached).

    - `cache_only=True`: return cached edges only (0 API/grounded calls; used by UI initial tab load).
    - `allow_web=False`: free SEC EFTS + Finnhub peers + local cache only (0 Google/Brave quota; used by background jobs).
    - `allow_web=True` (on-demand only): fires 1 focused grounded-web call (Google > Parallel > DDG > Brave).
    """
    query = str(query or "").strip()
    anchor = str(anchor_ticker or "").strip().upper()
    if not query and not anchor:
        return []
    key = _canonical_cache_key(query, anchor)
    if not force_refresh:
        cached = _cache_get(key)
        if cached:
            return cached
    if cache_only:
        return []

    bars, _sec, known, _names = _universe()
    anchor_name = _company_name_map().get(anchor, "") if anchor else ""
    ask_one = (
        f"For {anchor} ({anchor_name}), list its major publicly traded US UPSTREAM SUPPLIERS (foundry, OSAT, substrates, components), "
        f"DOWNSTREAM CUSTOMERS (include SEC 10-K customer revenue concentration % like 'Customer A / MSFT ~35%' or 'top 3 = 85%'), "
        f"and direct COMPETITORS. Also state top single-point supply bottlenecks and biggest upcoming order/capex catalysts."
        if anchor else
        f"{query}: which publicly traded US companies are UPSTREAM SUPPLIERS, DOWNSTREAM CUSTOMERS, or COMPETITORS? Name tickers, roles, disclosed dependency %, bottlenecks, and order catalysts."
    )

    edges: List[Dict[str, Any]] = _reverse_cached_edges(anchor)
    grounded_texts: List[str] = []
    all_cites: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(_sec_efts, query, months, 25, anchor_name): "sec",
            pool.submit(_finnhub_peers, anchor): "fh",
        }
        if allow_web and ask_one:
            futs[pool.submit(_web_answer, ask_one)] = "web0"
        for f in as_completed(futs):
            tag = futs[f]
            try:
                res = f.result()
            except Exception:
                continue
            if tag == "sec" or tag == "fh":
                for row in (res or []):
                    row.setdefault("direction", "COMPETITOR" if tag == "fh" else "SUPPLIER")
                    row.setdefault("dependency_tier", "MODERATE")
                    row.setdefault("switching_cost", "LOW" if tag == "fh" else "MEDIUM")
                    edges.append(row)
            else:
                text, cites, src_type = res
                # Guardrail: drop uncited web answers — every web ticker must carry a real URL citation.
                if not src_type or not cites:
                    continue
                grounded_texts.append(text)
                for c in cites:
                    u = c.get("url")
                    if u and u not in seen_urls:
                        seen_urls.add(u)
                        all_cites.append(c)
                ref = cites[0]["url"]
                for tk in _extract_tickers(text, known, anchor):
                    meta = _infer_direction_and_dep(text, tk, "VALUE_CHAIN_BENEFICIARY")
                    edges.append({
                        "ticker": tk, "relation": meta["direction"],
                        "role_detail": _snippet_for(text, tk) or f"cited in {src_type.split('_')[0].lower()} value-chain answer",
                        "source_type": src_type, "source_ref": ref,
                        **meta,
                    })

    # De-dupe: exclude anchor self-node across ALL sources (incl. SEC EFTS) & keep strongest citation
    prio = {"SEC_FILING": 0, "GOOGLE_GROUNDED": 1, "PARALLEL_GROUNDED": 2, "DDG_GROUNDED": 3,
            "BRAVE_GROUNDED": 4, "FINNHUB_PEER": 5, "CACHED_GRAPH": 6}
    best: Dict[str, Dict[str, Any]] = {}
    for e in edges:
        tk = e["ticker"]
        if tk == anchor or tk not in known:
            continue
        cur = best.get(tk)
        if cur is None or prio.get(e["source_type"], 9) < prio.get(cur["source_type"], 9):
            best[tk] = e
    rows = list(best.values())
    if rows and grounded_texts:
        prof = _structure_edges_from_grounded(anchor, anchor_name, "\n\n".join(grounded_texts), rows, all_cites)
        if prof:
            _profile_put(key, anchor, prof)
    if rows:
        _cache_put(key, rows)
    return rows


def discover_and_score_theme(
    query: str,
    anchor_ticker: str = "",
    queue_top_n: int = 0,
    allow_web: bool = True,
    cache_only: bool = False,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Freeform theme / supply-chain question -> citation-grounded, RS-scored, cached profile + optionally queued."""
    anchor_u = str(anchor_ticker or "").strip().upper()
    key = _canonical_cache_key(query, anchor_u)
    edges = discover_ecosystem(query, anchor_u, allow_web=allow_web, cache_only=cache_only, force_refresh=force_refresh)
    profile = _profile_get(key)
    scored = score_ecosystem_candidates([e["ticker"] for e in edges])
    by_tk = {e["ticker"]: e for e in edges}
    for s in scored:
        e = by_tk.get(s["ticker"]) or {}
        for k in ("relation", "role_detail", "source_type", "source_ref", "direction",
                  "dependency_pct", "dependency_disclosed", "dependency_tier", "switching_cost",
                  "if_lost", "if_new_orders"):
            s[k] = e.get(k)

    queued: List[str] = []
    if queue_top_n and queue_top_n > 0:
        try:
            from src.tracking.alert_db import queue_for_research

            today = datetime.now().strftime("%Y-%m-%d")
            for s in scored:
                if len(queued) >= int(queue_top_n):
                    break
                if s["setup_tag"] in ("BROKEN_STAGE4", "EXTENDED") or any(k in str(s.get("dr_verdict") or "").upper() for k in ("SKIP", "CUT", "REJECT")):
                    continue
                if queue_for_research(
                    symbol=s["ticker"], date_str=today, setup="ECOSYSTEM_THEME",
                    source="ecosystem_discovery",
                    reason=f"Theme '{query[:80]}': {s['setup_tag']}, 5d {s['ret_5d_pct']}%, cited {s.get('source_type')}",
                ):
                    queued.append(s["ticker"])
        except Exception as e:
            logger.debug(f"ecosystem queue failed: {e}")

    return {"query": query, "anchor_ticker": anchor_u or None, "cache_key": key, "profile": profile,
            "candidates": scored, "queued": queued, "edges_found": len(edges)}


# ---------------------------------------------------------------- stealth sub-industry clusters

def stealth_clusters(min_count: int = 3) -> List[Dict[str, Any]]:
    """GICS buckets where >= min_count Stage-2 leaders fire together.

    Tries the narrow GICS Sub-Industry first; when no bucket reaches min_count (e.g. TRV/AIZ/EG are
    P&C vs Multi-line vs Reinsurance), falls back to the broader GICS Sector so real clusters surface.
    """
    try:
        from src.screener.rs_core_engine import compute_rs_core_portfolio

        port = compute_rs_core_portfolio()
    except Exception as e:
        logger.debug(f"stealth_clusters portfolio failed: {e}")
        return []
    if not port.get("available"):
        return []
    sub_map = _gics_sub_industry_map()
    pool = list(port.get("leaders") or []) + list(port.get("drawdown_sale_leaders") or [])

    def _bucket(level: str) -> List[Dict[str, Any]]:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for r in pool:
            key = (sub_map.get(r["ticker"]) or r.get("sector") or "Other") if level == "SUB_INDUSTRY" else (r.get("sector") or "Other")
            groups.setdefault(key, []).append(r)
        found = []
        for k, members in groups.items():
            if len(members) >= min_count:
                found.append({
                    "level": level, "sub_industry": k, "sector": members[0].get("sector"),
                    "count": len(members), "tickers": [m["ticker"] for m in members],
                    "avg_ret_12_1m_pct": round(sum(float(m.get("ret_12_1m_pct") or 0) for m in members) / len(members), 1),
                    "members": members,
                })
        found.sort(key=lambda x: (-x["count"], -x["avg_ret_12_1m_pct"]))
        return found

    return _bucket("SUB_INDUSTRY") or _bucket("SECTOR")


# ---------------------------------------------------------------- bellwether ripple

def bellwether_ripple(today: str, max_queue: int = 2) -> Dict[str, Any]:
    """When a bellwether gaps up on an 8-K, queue unmoved Stage-2 peers/suppliers (lead-lag)."""
    try:
        from src.tracking.catalyst_ledger import db_path as _cat_db

        p = _cat_db()
        if not p.exists():
            return {"queued": [], "bellwethers": []}
        with sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            movers = [dict(r) for r in conn.execute(
                "SELECT * FROM mover WHERE date = ? AND dir = 'UP' AND gap_driven = 1 AND gap_pct >= 5.0", (today,)
            ).fetchall()]
    except Exception as e:
        logger.debug(f"bellwether_ripple read failed: {e}")
        return {"queued": [], "bellwethers": []}

    queued: List[str] = []
    seen: Set[str] = set()
    for mv in movers:
        if len(queued) >= max_queue:
            break
        bell = str(mv["ticker"]).upper()
        if bell in seen:
            continue
        seen.add(bell)
        # Background nightly job: NEVER burn paid grounded-search quota — use free SEC EFTS + Finnhub + local cache only!
        edges = discover_ecosystem(f"{bell} suppliers and customers", anchor_ticker=bell, allow_web=False)
        for s in score_ecosystem_candidates([e["ticker"] for e in edges]):
            if len(queued) >= max_queue:
                break
            if s["ticker"] in seen or not s["stage2_intact"] or s["dr_verdict"] in ("CASH_SKIP",):
                continue
            r5 = s["ret_5d_pct"]
            if r5 is None or not (-2.0 <= r5 <= 3.5):
                continue
            try:
                from src.tracking.alert_db import queue_for_research

                if queue_for_research(
                    symbol=s["ticker"], date_str=today, setup="ECOSYSTEM_RIPPLE", source="bellwether_ripple",
                    reason=f"{bell} gapped {mv['gap_pct']:+.1f}% on 8-K; {s['ticker']} unmoved ({r5:+.1f}% 5d, Stage-2)",
                ):
                    queued.append(s["ticker"])
                    seen.add(s["ticker"])
            except Exception as e:
                logger.debug(f"ripple queue failed for {s['ticker']}: {e}")
    return {"queued": queued, "bellwethers": sorted(seen)}


# ---------------------------------------------------------------- chat / research tool text

def format_theme_markdown(result: Dict[str, Any], max_rows: int = 18) -> str:
    """Compact citable markdown table for Chat / Deep Research tool output."""
    rows = result.get("candidates") or []
    if not rows:
        return f"No grounded candidates for '{result.get('query')}'. Every ticker must appear in an SEC filing, Finnhub peer list, or cited web source."
    lines = [
        f"**Grounded ecosystem: {result.get('query')}**" + (f" (anchor {result['anchor_ticker']})" if result.get("anchor_ticker") else ""),
        "| Ticker | Role / relation | Setup | 5d % | 6m % | 12-1m % | Pullback 60d | DR | Citation |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows[:max_rows]:
        src = str(r.get("source_type") or "?")
        ref = str(r.get("source_ref") or "")[:70]
        role = str(r.get("role_detail") or r.get("relation") or "")[:60].replace("|", "/")
        lines.append(
            f"| **{r['ticker']}** | {role} | `{r['setup_tag']}` | {r.get('ret_5d_pct')} | {r.get('ret_6m_pct')} | "
            f"{r.get('ret_12_1m_pct')} | {r.get('pullback_60d_pct')}% | {r.get('dr_verdict') or 'unvetted'} | {src}: {ref} |"
        )
    if result.get("queued"):
        lines.append(f"\nQueued for Deep Research: **{', '.join(result['queued'])}**")
    return "\n".join(lines)
