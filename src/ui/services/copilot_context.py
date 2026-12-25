"""
Quantitative context extraction, SEC filings aggregation, and LLM prompt assembly for Copilot.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src import config
from src.tracking.watch_manager import placeholder_rows_sql
from src.ui.routes.research import extract_report_card as _extract_report_card
from src.ui.state import (
    ACTIVE_RESEARCH_SUBPROCS,
    ACTIVE_RESEARCH_WORKERS,
    LOGS_DIR,
    append_log as _append_log,
    get_db as _get_db,
    init_db as _init_db,
)

logger = logging.getLogger("ui_server")

_KNOWN_TICKER_SET = None

def _get_known_ticker_set() -> set:
    """Returns the set of legitimate stock symbols across universe sources."""
    global _KNOWN_TICKER_SET
    if _KNOWN_TICKER_SET is not None:
        return _KNOWN_TICKER_SET

    s = set()
    # 0. Primary Universe from All_tickrs/company_tickers.json (10,391 US tickers)
    all_tickrs_json = config.BASE_DIR / "All_tickrs" / "company_tickers.json"
    if all_tickrs_json.exists():
        try:
            sec_dict = json.loads(all_tickrs_json.read_text(encoding="utf-8"))
            for item in sec_dict.values() if isinstance(sec_dict, dict) else sec_dict:
                t = str(item.get("ticker", "")).strip().upper()
                if t and t.isalnum() and len(t) <= 5:
                    s.add(t)
        except Exception:
            pass

    # 1. SPX constituents
    spx_csv = config.BASE_DIR / "EveryDay" / "SPX-constituents.csv"
    if spx_csv.exists():
        try:
            import csv
            with open(spx_csv, "r", encoding="utf-8") as f:
                for row in csv.reader(f):
                    if row and row[0].strip():
                        s.add(row[0].strip().upper())
        except Exception:
            pass

    # 2. Reports
    rep_dir = config.BASE_DIR / "reports"
    if rep_dir.exists():
        for d in os.listdir(rep_dir):
            day_p = rep_dir / d
            if day_p.is_dir():
                for f in os.listdir(day_p):
                    if f.endswith("_summary.md") or f.endswith("_arbitration.md"):
                        s.add(f.split("_")[0].upper())

    # 3. Watch DB
    try:
        with _get_db() as conn:
            rows = conn.cursor().execute("SELECT ticker FROM active_stalking_targets").fetchall()
            for r in rows:
                if r and r[0]:
                    s.add(r[0].upper())
    except Exception:
        pass

    # 4. SEC EDGAR full universe fallback
    cik_json = config.BASE_DIR / "data" / "sec_cik_map.json"
    if cik_json.exists():
        try:
            sec_map = json.loads(cik_json.read_text(encoding="utf-8"))
            for t in sec_map.keys():
                if t and t.isalnum() and len(t) <= 5:
                    s.add(t.upper())
        except Exception:
            pass

    # Core high-volume symbols & ETFs
    s.update({"SPY", "QQQ", "IWM", "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "NVDA", "META", "TSLA", "AMD", "NFLX", "PLTR", "AVGO", "SMCI", "COIN", "MSTR", "UBER", "DIS", "BA", "BABA", "CRM", "INTC", "QCOM", "TXN", "MU", "PANW", "CRWD", "NOW", "SNOW", "SHOP", "SQ", "PYPL", "ABNB", "ARM", "EIX", "PCG", "SO", "DUK", "NEE", "CEG", "VST", "NRG", "LLY", "NVO", "UNH", "JNJ", "PFE"})
    _KNOWN_TICKER_SET = s
    return _KNOWN_TICKER_SET


_COMPANY_NAME_CACHE: Dict[str, str] = {}
_DYNAMIC_NAME_TO_TICKER: Dict[str, str] = {}


def _init_company_data():
    """Dynamically indexes 10,000+ public companies from SEC EDGAR company_tickers.json without hardcoding."""
    global _COMPANY_NAME_CACHE, _DYNAMIC_NAME_TO_TICKER
    if _COMPANY_NAME_CACHE and _DYNAMIC_NAME_TO_TICKER:
        return
    clean_suffixes = re.compile(
        r'\b(corp|corporation|inc|incorporated|ltd|limited|co|company|holdings|plc|group|sa|nv|lp|llc|class [a-z]|com)\b',
        re.IGNORECASE
    )
    all_tickrs_json = config.BASE_DIR / "All_tickrs" / "company_tickers.json"
    if all_tickrs_json.exists():
        try:
            data = json.loads(all_tickrs_json.read_text(encoding="utf-8"))
            items = data.values() if isinstance(data, dict) else data
            for item in items:
                sym = str(item.get("ticker", "")).strip().upper()
                title = str(item.get("title", "")).strip()
                if sym and title and len(sym) <= 5 and sym.isalnum():
                    _COMPANY_NAME_CACHE[sym] = title
                    _DYNAMIC_NAME_TO_TICKER[title.upper()] = sym
                    raw_clean = clean_suffixes.sub('', title).strip(' ,.-/')
                    cleaned = raw_clean.upper()
                    if len(cleaned) >= 3 and cleaned not in _DYNAMIC_NAME_TO_TICKER:
                        _DYNAMIC_NAME_TO_TICKER[cleaned] = sym
                    unspaced = cleaned.replace(' ', '').replace('-', '')
                    if len(unspaced) >= 3 and unspaced not in _DYNAMIC_NAME_TO_TICKER:
                        _DYNAMIC_NAME_TO_TICKER[unspaced] = sym
                    camel_words = re.findall(r'[A-Z][a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)', raw_clean)
                    if len(camel_words) > 1:
                        spaced = ' '.join(camel_words).upper()
                        if len(spaced) >= 3 and spaced not in _DYNAMIC_NAME_TO_TICKER:
                            _DYNAMIC_NAME_TO_TICKER[spaced] = sym
        except Exception as e:
            logger.debug(f"Error loading SEC company tickers map: {e}")

    # Colloquial trader abbreviations/aliases that differ from formal SEC titles
    colloquial_trader_aliases = {
        "PACIFIC GAS": "PCG",
        "PACIFIC GAS & ELECTRIC": "PCG",
        "PACIFIC GAS AND ELECTRIC": "PCG",
        "PGE": "PCG",
        "EDISON": "EIX",
        "EDISON INTERNATIONAL": "EIX",
        "GOOGLE": "GOOGL",
        "ALPHABET": "GOOGL",
        "FACEBOOK": "META",
        "WALMART": "WMT",
        "WAL-MART": "WMT",
        "UI PATH": "PATH",
        "UIPATH": "PATH",
    }
    for alias_name, alias_sym in colloquial_trader_aliases.items():
        if alias_name not in _DYNAMIC_NAME_TO_TICKER:
            _DYNAMIC_NAME_TO_TICKER[alias_name] = alias_sym


def _get_company_name(ticker: str) -> str:
    """Returns official company name or common title for a ticker symbol."""
    if not ticker or ticker in ("GENERAL", "AUTO", "NONE", ""):
        return "Broad Market"
    _init_company_data()
    return _COMPANY_NAME_CACHE.get(ticker.upper(), ticker.upper())


_GENERAL_CONCEPT_PATTERNS = [
    re.compile(r"\bwhen\s+(?:does\s+it\s+make\s+sense|should\s+(?:i|we|you|one)|to)\s+(?:buy|sell|trade|use|enter|exit|roll|close|structure)\b", re.IGNORECASE),
    re.compile(r"\bhow\s+(?:do|does|can)\s+(?:[\w\s]{0,25}?\b)?(?:spreads?|leaps?|options?|calls?|puts?|condors?|straddles?|strangles?|theta|gamma|delta|vega|greeks?|iv|volatility|collars?|diagonals?|calendars?|iron\s+condors?|covered\s+calls?|cash\s+secured\s+puts?|synthetic|assignment|early\s+exercise|pin\s+risk)\s+work\b", re.IGNORECASE),
    re.compile(r"\bwhat\s+(?:is|are|does\s+(?:it\s+)?mean)\s+(?:a|an|the)?\s*[\w\s]{0,30}?(?:spreads?|leaps?|options?|calls?|puts?|condors?|straddles?|strangles?|theta|gamma|delta|vega|greeks?|iv|implied\s+volatility|time\s+decay|extrinsic|intrinsic|max\s+pain|skew|smile|term\s+structure|wash\s+sale|pdt\s+rule)\b", re.IGNORECASE),
    re.compile(r"\bwhy\s+(?:buy|sell|trade|use|prefer|choose)\s+(?:[\w\s]{0,25}?\b)?(?:spreads?|leaps?|options?|calls?|puts?|condors?|straddles?|strangles?|shares|stock)\b", re.IGNORECASE),
    re.compile(r"\b(?:pros\s+and\s+cons|advantages?\s+and\s+disadvantages?|rules?\s+for|best\s+practices?\s+for|difference\s+between)\s+[\w\s]{0,35}?(?:spreads?|leaps?|options?|calls?|puts?|condors?|straddles?|strangles?|theta|shares|stock)\b", re.IGNORECASE),
    re.compile(r"^(?:explain|tell\s+me\s+about|teach\s+me\s+about|guide\s+to|overview\s+of)\s+[\w\s]{0,35}?(?:spreads?|leaps?|options?|calls?|puts?|condors?|straddles?|strangles?|greeks?|theta|gamma|delta|vega|iv|hedging|risk\s+management)\b", re.IGNORECASE),
    re.compile(r"\b(?:leap\s+spreads?|vertical\s+spreads?|credit\s+spreads?|debit\s+spreads?|iron\s+condors?|calendar\s+spreads?|diagonal\s+spreads?|covered\s+calls?|cash\s+secured\s+puts?|options\s+trading|options\s+basics|greeks|theta\s+decay|iv\s+crush)\b", re.IGNORECASE),
]

_GENERAL_CONVERSATION_PATTERNS = [
    re.compile(r"\b(?:paycheck|salary|wages|deposit|savings|cash\s*flow|emergency\s*fund|bills?|rent|expenses?|income)\b", re.IGNORECASE),
    re.compile(r"\b(?:sitting\s*on\s*cash|staying\s*in\s*cash|holding\s*cash|keep\s*in\s*cash|stay\s*in\s*cash|all\s*cash|cash\s*is\s*king|dry\s*powder)\b", re.IGNORECASE),
    re.compile(r"\b(?:not\s*(?:gonna|going\s*to)?\s*(?:buy|trade|add|enter|touch|chase)\s*(?:anything|any|more|stocks?|shares?|positions?))\b", re.IGNORECASE),
    re.compile(r"\b(?:taking\s*a\s*(?:break|breather|step\s*back|pause)|taking\s*time\s*off|stepping\s*away|sit\s*on\s*my\s*hands)\b", re.IGNORECASE),
    re.compile(r"\b(?:brutal|tough|rough|bad|terrible|awful|horrible|painful)\s*(?:month|week|day|year|stretch|session|period)\b", re.IGNORECASE),
    re.compile(r"\b(?:lost\s*money|down\s*bad|chopped\s*up|bleed\s*out|bleeding\s*red)\b", re.IGNORECASE),
    re.compile(r"\b(?:broad\s*market|whole\s*market|overall\s*market|market\s*conditions?|macro\s*picture|market\s*(?:flushed|tanked|dumped|crashed|selloff|rout|bleed|crash))\b", re.IGNORECASE),
    re.compile(r"\b(?:everything\s*(?:is\s*)?red|blood\s*in\s*the\s*streets|market\s*wide\s*dump)\b", re.IGNORECASE),
]

_TARGET_REF_RE = re.compile(r"\b(?:on|for|in|with)\s+(?:it|this|that|them|\$[A-Za-z]{1,5})\b", re.IGNORECASE)

_CONTINUITY_RE = re.compile(
    r"\b("
    r"(?:buy|bought|buying|sell|sold|selling|hold|holding|trade|trading|short|shorting|long|longing|close|closing|trim|trimming|own|owning|add|adding|scale|into)\s+(?:it|this|that|them)|"
    r"(?:about|for|on|with|into|of)\s+(?:it|this|that|them)|"
    r"(?:what\s+about|how\s+about)\s+(?:it|this|that|them)|"
    r"(?:is|will|can|should|does|did)\s+(?:it|this|that)\s+(?:hold|break|bounce|drop|fall|rally|recover|dump|hit|reach|trigger|fill|work|make\s+sense)|"
    r"(?:its|their)\s+(?:price|spot|chart|stop|target|targets|levels?|support|resistance|earnings|gate|thesis|setup|entry|breakout|iv|volume|trend|valuation|dividend|guidance|rebound|drop|rally|dip)|"
    r"the\s+(?:stock|company|setup|ticker|trade|position|name|underlying)|"
    r"levels?|stop\s*loss|targets?|entry\s*zone|breakout|chart|thesis|ruling|judge|verdict|"
    r"invalidation|r:r|rr|risk\s*to\s*reward|dossier|flow|sweeps?|filings?|10-k|10-q"
    r")\b",
    re.IGNORECASE,
)


def _is_general_conceptual_question(question: str) -> bool:
    """
    Returns True if the prompt is an educational, conceptual, or strategy question
    that does NOT explicitly name a specific stock ticker.
    """
    if not question or not isinstance(question, str):
        return False
    if re.search(r"\$[A-Za-z]{1,5}\b", question):
        return False
    if re.search(r"\b(?:stock|ticker|symbol|shares\s+of|shares\s+in)\s+[A-Za-z]{1,5}\b", question, re.IGNORECASE):
        return False
    return any(pat.search(question) for pat in _GENERAL_CONCEPT_PATTERNS)


def _is_general_or_macro_conversation(question: str) -> bool:
    """
    Returns True if the prompt is an educational question, conceptual options question,
    personal finance / cash flow reflection, emotional trading reflection, or broad macro question
    that does NOT explicitly name a specific stock ticker.
    """
    if not question or not isinstance(question, str):
        return False
    if re.search(r"\$[A-Za-z]{1,5}\b", question):
        return False
    if re.search(r"\b(?:stock|ticker|symbol|shares\s+of|shares\s+in)\s+[A-Za-z]{1,5}\b", question, re.IGNORECASE):
        return False
    if any(pat.search(question) for pat in _GENERAL_CONCEPT_PATTERNS):
        return True
    return any(pat.search(question) for pat in _GENERAL_CONVERSATION_PATTERNS)


def _detect_ticker_metadata(question: str, explicit_ticker: str = None, history: list = None) -> dict:
    """
    Extracts all tickers and tracks whether each ticker was explicitly specified ($TICKER / modal / keyword)
    or inferred from casual company names / conversational words.
    """
    is_general_conv = _is_general_or_macro_conversation(question)
    has_target_ref = bool(_TARGET_REF_RE.search(question or ""))
    exp_valid = (explicit_ticker or "").strip().upper()
    if exp_valid in ("", "GENERAL", "AUTO", "NONE", "ALL"):
        exp_valid = ""
    is_pure_edu_or_macro = bool(
        question and (
            any(pat.search(question) for pat in _GENERAL_CONCEPT_PATTERNS[:6])
            or any(pat.search(question) for pat in _GENERAL_CONVERSATION_PATTERNS)
        )
    )

    # If the user asks a purely general strategy, personal finance/cash, or macro question with no explicit ticker target,
    # return GENERAL immediately so no random ticker (like CASH, PAY, or an inherited stock) hijacks the answer.
    # When explicit_ticker is set (e.g. viewing /research/GOOGL), keep explicit_ticker on actionable queries like
    # "Any covered call opportunities" and only yield GENERAL on pure definition/macro reflections.
    if is_general_conv and not has_target_ref and (not exp_valid or is_pure_edu_or_macro):
        return {
            "tickers": ["GENERAL"],
            "primary_ticker": "GENERAL",
            "is_explicit": False,
            "is_inferred": False,
            "match_type": "none",
            "company_name": "Broad Market",
        }

    _init_company_data()
    known = _get_known_ticker_set()
    detected = []
    matched_by: Dict[str, str] = {}

    q_clean = question

    # 1. Explicit $TICKER in prompt (e.g. $AAPL, $WMT, $EIX, $META, $UI, $PATH)
    dollar_matches = re.findall(r'\$([A-Za-z]{1,5})\b', question)
    for m in dollar_matches:
        mu = m.upper()
        if (mu in known or len(mu) >= 2) and mu not in detected:
            detected.append(mu)
            matched_by[mu] = "dollar"

    # 2. '[TICKER] stock/shares' pattern (e.g. 'check EIX stock as well', 'AAPL shares')
    post_stock_stopwords = {
        "AS", "WELL", "IS", "WAS", "ARE", "HAS", "HAD", "CAN", "WILL", "FOR", "ON", "AND", "OR", "TO",
        "IN", "AT", "BY", "OF", "WITH", "THAT", "THIS", "FROM", "NOW", "LIKE", "SO", "DO", "BE", "GO",
        "IF", "MY", "NO", "UP", "AN", "THE", "A", "PRICE", "PRICES", "CHART", "OPTIONS", "CALL", "PUT",
        "TRADE", "TRADES", "LOOKS", "GOING", "DROP", "FALL", "GAIN", "RISE", "TODAY", "YESTERDAY", "TOMORROW",
        "STEP", "STEPS", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"
    }
    for m in re.findall(r'\b([A-Za-z]{1,5})\s+(?:stock|shares|ticker)\b', q_clean, re.IGNORECASE):
        mu = m.upper()
        if mu in known and mu not in post_stock_stopwords and mu not in detected:
            detected.append(mu)
            matched_by[mu] = "keyword"

    # 3. 'stock/ticker [TICKER]' pattern (e.g. 'stock PATH', 'ticker AMD')
    kw_matches = re.findall(r'(?:ticker|stock|symbol|quote for)\s+([A-Za-z]{1,5})\b', q_clean, re.IGNORECASE)
    for m in kw_matches:
        mu = m.upper()
        if mu in known and mu not in post_stock_stopwords and mu not in detected:
            detected.append(mu)
            matched_by[mu] = "keyword"

    # 4. Integrate explicit_ticker if provided from active modal / focus
    # If the user is inside an active modal (e.g. WMT), explicit_ticker is top focus unless user specifically wrote a $TICKER
    if explicit_ticker:
        exp_u = explicit_ticker.strip().upper()
        if exp_u not in ("GENERAL", "AUTO", "NONE", "ALL", ""):
            has_prompt_ticker = any(matched_by.get(t) in ("dollar", "keyword") for t in detected)
            if exp_u in detected:
                detected.remove(exp_u)
            if has_prompt_ticker:
                detected.append(exp_u)
            else:
                detected.insert(0, exp_u)
            matched_by[exp_u] = "modal"

    # 5. Dynamic SEC EDGAR Company Name Matching (O(1) n-gram token matching)
    stopwords_single = {
        "A", "AN", "ON", "IT", "SO", "DO", "BE", "AT", "BY", "IN", "IS", "MY", "NO", "OR", "TO", "UP", "US", "WE",
        "HE", "ME", "OF", "AND", "THE", "BUT", "NOT", "YOU", "ALL", "NOW", "CAN", "SEE", "FOR", "ARE", "HAS", "HAD",
        "WAS", "ONE", "OUT", "DAY", "WHO", "DID", "ITS", "LET", "SAY", "SHE", "TOO", "USE", "NEW", "OLD", "TWO",
        "WAY", "MAN", "TOP", "BIG", "NET", "BEST", "NEXT", "GOOD", "TRUE", "FREE", "MORE", "REAL", "PLAY", "TEST",
        "RULE", "MOVE", "HOLD", "LOOK", "TAKE", "COME", "JUST", "MAKE", "KNOW", "WELL", "ALSO", "LIKE", "SAME",
        "BOTH", "EACH", "INTO", "OVER", "NEAR", "SIDE", "DAYS", "TIME", "DATE", "WEEK", "YEAR", "HIGH", "LOW",
        "OPEN", "LAST", "GAIN", "DROP", "FALL", "RISE", "CALL", "PUT", "LONG", "SHORT", "STOP", "LOSS", "ZONE",
        "RISK", "COST", "DEBT", "CASH", "RATE", "PEER", "VIEW", "SHOW", "TELL", "GIVE", "GET", "WHAT", "WHEN",
        "WHY", "HOW", "FAST", "SLOW", "VERY", "MUCH", "LESS", "THEN", "THAN", "SOME", "SUCH", "EVEN", "MOST",
        "ONLY", "BEEN", "HAVE", "WERE", "WILL", "HELP", "PLAN", "RUNS", "CHAT",
        "HAPPEN", "HAPPENS", "HAPPENING", "THINK", "THINKS", "THINKING", "SUGGEST", "SUGGESTION", "SUGGESTIONS",
        "ALERT", "ALERTS", "ALERTING", "QUICK", "RESEARCH", "PORTFOLIO", "PORTFOLIOS", "ACCOUNT", "ACCOUNTS",
        "BALANCE", "BALANCES", "HOLDING", "HOLDINGS", "POSITION", "POSITIONS", "SHARE", "SHARES", "STOCK", "STOCKS",
        "COULD", "WOULD", "SHOULD", "MIGHT", "MAYBE", "ABOUT", "BASED", "WHATEVER", "EVERYTHING", "SOMETHING",
        "NOTHING", "ANYTHING", "ORDER", "ORDERS", "EXECUTE", "TRIGGER", "TRIGGERS",
        "STEP", "STEPS", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
        "JANUARY", "FEBRUARY", "MARCH", "APRIL", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER",
        "CALLS", "PUTS", "LEAP", "LEAPS", "STRIKE", "STRIKES", "TRADE", "TRADES", "PRICE", "PRICES",
        "BUY", "BUYS", "SELL", "SELLS", "HOLDS", "BOUGHT", "SOLD", "RUN", "PLANS", "STOPS", "LOSSES", "ZONES",
        "TARGET", "TARGETS", "ENTRY", "ENTRIES", "FLOW", "FLOWS", "SWEEP", "SWEEPS",
        "BLOCK", "BLOCKS", "GAINS", "DROPS", "FALLS", "RISES", "RATES", "TERM", "TERMS", "WEEKS", "YEARS",
        "HIGHS", "LOWS", "OPENS", "CLOSES", "EXP", "DTE", "TICKER", "TICKERS",
        "SYMBOL", "SYMBOLS", "DESK", "DESKS", "MARKET", "MARKETS", "CHATS", "VIEWS", "SETUP", "SETUPS", "ACTION", "ACTIONS",
        "REPORT", "REPORTS", "MONTE", "CARLO", "DATA", "WINDOW", "CHAIN", "CHAINS", "GREEKS", "OPTION", "OPTIONS",
        "EXACT", "EXECUTION", "TODAY", "RIGHT", "SPOT", "SPOTS", "TRIM", "TRAIL",
        "LINE", "LINES", "SPREAD", "SPREADS", "STRADDLE", "STRADDLES", "STRANGLE", "STRANGLES", "CONDOR", "CONDORS",
        "COLLAR", "COLLARS", "DIAGONAL", "DIAGONALS", "CALENDAR", "CALENDARS", "VERTICAL", "VERTICALS",
        "SYNTHETIC", "ASSIGNMENT", "EXPIRATION", "EXPIRATIONS", "DELTA", "GAMMA", "THETA", "VEGA", "RHO", "IV",
        "VOLATILITY", "EXTRINSIC", "INTRINSIC", "DEBIT", "DEBITS", "CREDIT", "CREDITS", "RATIO", "RATIOS",
        "WING", "WINGS", "LEG", "LEGS", "ROLL", "ROLLS", "HOT", "COOL", "WARM", "PRINT", "PRINTS",
        "SAFE", "POOL", "BILL", "ROOT", "HOPE", "LIVE", "LIFE", "BEAT", "MIND", "LUCK", "POST", "PEAK", "BASE", "EDGE",
        "BOOK", "DECK", "FILL", "FILLS", "PAIR", "PAIRS", "SWAP", "SWAPS", "ALPHA", "BETA", "SENSE", "REASON"
    }

    acronym_blacklist = {
        "ARE", "ALL", "NOW", "CAN", "SEE", "FOR", "ON", "IT", "SO", "A", "GO", "BE", "AM", "HAS", "DO",
        "ORB", "EMA", "SMA", "VWAP", "AVWAP", "GEX", "RVOL", "DTE", "ATM", "ITM", "OTM", "ROI", "PNL",
        "RSI", "RSI2", "CRSI", "MACD", "ADX", "OBV", "POC", "HOD", "LOD", "IV", "HV", "BB", "VCP", "PEAD",
        "CALL", "PUT", "LONG", "SHORT", "STOP", "LOSS", "ZONE", "RISK", "RR", "MAX", "MIN", "HIGH",
        "LOW", "OPEN", "LAST", "CLOSE", "NEWS", "MATH", "DESK", "WEEK", "TIME", "DATE", "SELL", "BUY",
        "GAIN", "CHART", "WHAT", "WHEN", "WHY", "HOW", "SHOW", "TELL", "VIEW", "GOOD", "BEST", "NEXT",
        "HOLD", "MOVE", "PLAY", "RULE", "TEST", "TRUE", "FREE", "MORE", "WITH", "FROM", "THIS", "THAT",
        "PRICE", "PROVIDE", "GIVE", "GET", "CHECK", "REPORT", "FACTORS", "FACTOR", "LEVELS", "LEVEL",
        "SETUP", "SETUPS", "ENTRY", "TARGET", "TRADE", "TRADES", "QUOTES", "QUOTE", "BREAKDOWN", "MODEL",
        "ALSO", "WELL", "LIKE", "SAME", "BOTH", "EACH", "INTO", "OVER", "UNDER", "NEAR", "SIDE", "DAYS",
        "AS", "IF", "AT", "BY", "IN", "IS", "MY", "NO", "OR", "TO", "UP", "US", "WE", "AN", "HE", "ME",
        "OF", "AND", "THE", "BUT", "NOT", "YOU", "ANY", "HAD", "HER", "WAS", "ONE", "OUR", "OUT", "DAY",
        "HIM", "HIS", "MAN", "NEW", "OLD", "TWO", "WAY", "WHO", "DID", "ITS", "LET", "PUT", "SAY", "SHE",
        "TOO", "USE", "VERY", "MUCH", "LESS", "THEN", "THAN", "THEM", "THEY", "SOME", "SUCH", "EVEN",
        "MOST", "ONLY", "BEEN", "HAVE", "WERE", "WILL", "JUST", "MAKE", "KNOW", "TAKE", "COME", "LOOK",
        "REAL", "WHERE", "WHICH", "WHILE", "STOCK", "STOCKS", "TICKER", "TICKERS", "SYMBOL", "SYMBOLS",
        "CHAIN", "CHAINS", "PEER", "PEERS", "SECTOR", "VERSUS", "VS", "CORRELATION", "CORRELATED",
        "UI", "UX", "AI", "ML", "NA", "AN", "OK", "CC", "CSP", "BCS", "BPS", "IC", "PE", "EPS", "EV", "FCF",
        "API", "APP", "OS", "FED", "FOMC", "CPI", "PPI", "GDP", "NFP", "PMI", "SEC", "OTC", "EOD", "RTH",
        "EXAMPLE", "EXAMPLES", "LATEST", "COVERED", "SELLING", "BUYING", "HOLDING", "OPTION", "OPTIONS",
        "PATH", "WAYS", "NEED", "WANT", "LIKE", "THINK", "WONDER", "WONDERING", "ABOUT", "COULD", "WOULD", "SHOULD",
        "STEP", "STEPS", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
        "CALLS", "PUTS", "LEAP", "LEAPS", "STRIKE", "STRIKES", "BOUGHT", "SOLD", "EXACT", "EXECUTION", "TODAY", "RIGHT",
        "SPOT", "SPOTS", "TRIM", "TRIMS", "TRAIL", "TRAILS", "SL", "TP",
        "HAPPEN", "HAPPENS", "HAPPENING", "THINK", "THINKS", "THINKING", "SUGGEST", "SUGGESTION", "SUGGESTIONS",
        "ALERT", "ALERTS", "ALERTING", "QUICK", "RESEARCH", "PORTFOLIO", "PORTFOLIOS", "ACCOUNT", "ACCOUNTS",
        "BALANCE", "BALANCES", "HOLDING", "HOLDINGS", "POSITION", "POSITIONS", "SHARE", "SHARES",
        "COULD", "WOULD", "SHOULD", "MIGHT", "MAYBE", "ABOUT", "BASED", "WHATEVER", "EVERYTHING", "SOMETHING",
        "NOTHING", "ANYTHING", "ORDER", "ORDERS", "EXECUTE", "TRIGGER", "TRIGGERS",
        "LINE", "LINES", "SPREAD", "SPREADS", "STRADDLE", "STRADDLES", "STRANGLE", "STRANGLES", "CONDOR", "CONDORS",
        "COLLAR", "COLLARS", "DIAGONAL", "DIAGONALS", "CALENDAR", "CALENDARS", "VERTICAL", "VERTICALS",
        "SYNTHETIC", "ASSIGNMENT", "EXPIRATION", "DELTA", "GAMMA", "THETA", "VEGA", "RHO", "IV",
        "VOLATILITY", "EXTRINSIC", "INTRINSIC", "DEBIT", "CREDIT", "RATIO", "WING", "WINGS", "LEG", "LEGS",
        "ROLL", "ROLLS", "HOT", "COOL", "WARM", "PRINT", "PRINTS", "SAFE", "POOL", "BILL", "ROOT", "HOPE",
        "LIVE", "LIFE", "BEAT", "MIND", "LUCK", "POST", "PEAK", "BASE", "EDGE", "BOOK", "DECK", "FILL", "FILLS",
        "PAIR", "PAIRS", "SWAP", "SWAPS", "ALPHA", "BETA", "SENSE", "REASON",
        "CASH", "PAY", "JOB", "GROW", "FUND", "LOT", "COST", "RUN", "CARE", "CARD", "FAST", "TRIP",
        "HELP", "SAVE", "DEBT", "RATE", "REST", "FEEL", "TALK", "READ", "RICH", "POOR", "DEAL",
        "FINE", "BACK", "STAY", "WAIT", "JUMP", "SEND", "WISH", "MEET", "GAIN", "LOSS", "HERE"
    }

    _case_sensitive_tickers = {
        "AGO", "YET", "GOT", "BIT", "HIT", "NET", "MET", "SET", "END", "TOP", "BAD", "BIG",
        "FAR", "FEW", "OWN", "OFF", "PER", "VIA", "SAW", "YES", "TRY", "WIN", "WON", "ADD",
        "CUT", "FIT", "FIX", "LED", "RAN", "SUM", "SIX", "TEN", "ASK", "BID",
    }
    # 5a. First check standalone known ticker tokens (e.g. WMT, AAPL, NVDA, GOOGL)
    tokens = re.findall(r'\b[A-Za-z]{3,5}\b', q_clean)
    for t in tokens:
        tu = t.upper()
        if tu in _case_sensitive_tickers and t != tu:
            continue
        if tu in known and tu not in acronym_blacklist and tu not in detected:
            detected.append(tu)
            matched_by[tu] = "standalone"

    # 5b. Dynamic SEC EDGAR Company Name Matching (Multi-word phrases first, then unambiguous single-word names)
    q_words = re.findall(r'[A-Za-z0-9&]+', q_clean)
    n = len(q_words)
    for length in [3, 2, 1]:
        for i in range(n - length + 1):
            phrase = ' '.join(q_words[i:i + length]).upper()
            if length == 1 and (phrase in stopwords_single or phrase in acronym_blacklist or len(phrase) < 4):
                continue
            if phrase in _DYNAMIC_NAME_TO_TICKER:
                sym = _DYNAMIC_NAME_TO_TICKER[phrase]
                if sym not in detected:
                    detected.append(sym)
                    matched_by[sym] = "alias"
                    # Mask phrase out of q_clean so it doesn't trigger secondary keyword matches
                    q_clean = re.sub(rf'\b{re.escape(phrase)}\b', ' ', q_clean, flags=re.IGNORECASE)

    # 7. Inherit active conversation ticker if none detected in prompt
    has_continuity = bool(_CONTINUITY_RE.search(question or ""))
    if not detected and history and not is_general_conv and has_continuity:
        for turn in reversed(history):
            content = turn.get("content", "")
            role = turn.get("role", "")
            if role == "user":
                prior = _detect_tickers_from_prompt(content)
                filtered = [t for t in prior if t != "GENERAL"]
                if filtered:
                    detected.extend(filtered)
                    for sym in filtered:
                        matched_by[sym] = "history"
                    break
        if not detected:
            for turn in reversed(history):
                content = turn.get("content", "")
                role = turn.get("role", "")
                if role == "assistant":
                    prior = _detect_tickers_from_prompt(content[:400])
                    filtered = [t for t in prior if t != "GENERAL"]
                    if filtered:
                        detected.extend(filtered[:1])
                        matched_by[filtered[0]] = "history"
                        break

    if explicit_ticker:
        exp_u = explicit_ticker.strip().upper()
        if exp_u not in ("GENERAL", "AUTO", "NONE", "ALL", ""):
            has_prompt_ticker = any(matched_by.get(t) in ("dollar", "keyword") for t in detected)
            if not has_prompt_ticker:
                if exp_u in detected:
                    detected.remove(exp_u)
                detected.insert(0, exp_u)
                matched_by[exp_u] = "modal"

    final_tickers = detected if detected else ["GENERAL"]
    primary = final_tickers[0]
    match_type = matched_by.get(primary, "none")
    is_explicit = (match_type in ("dollar", "modal", "keyword"))
    is_inferred = (primary != "GENERAL" and not is_explicit and match_type in ("standalone", "alias"))

    return {
        "tickers": final_tickers,
        "primary_ticker": primary,
        "is_explicit": is_explicit,
        "is_inferred": is_inferred,
        "match_type": match_type,
        "company_name": _get_company_name(primary) if primary != "GENERAL" else "Broad Market",
    }


def _detect_tickers_from_prompt(question: str, explicit_ticker: str = None, history: list = None) -> List[str]:
    """
    Extracts all tickers mentioned in prompt and/or passed explicitly.
    Returns a deduplicated list of uppercase ticker symbols (e.g. ['EIX', 'PCG']).
    """
    return _detect_ticker_metadata(question, explicit_ticker=explicit_ticker, history=history)["tickers"]


def _detect_ticker_from_prompt(question: str, explicit_ticker: str = None, history: list = None) -> str:
    """Legacy single-ticker helper: returns primary detected ticker."""
    tickers = _detect_tickers_from_prompt(question, explicit_ticker, history=history)
    return tickers[0] if tickers else "GENERAL"


def _launch_background_job(name: str, command: list, log_file: str = None) -> str:
    """Spawns an asynchronous background process tracked in SQLite active_research_jobs."""
    import uuid
    _init_db()
    job_id = f"job_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    log_path = LOGS_DIR / (log_file or f"{job_id}.log")
    
    with _get_db() as conn:
        conn.cursor().execute("""
            INSERT INTO active_research_jobs (job_id, ticker, mode, pid, stage, status, started_at, log_file)
            VALUES (?, ?, 'scrape_only', ?, 'SCRAPING', 'RUNNING', ?, ?)
        """, (job_id, name, os.getpid(), datetime.now(timezone.utc).isoformat(), str(log_path)))
        conn.commit()

    def _worker():
        try:
            _append_log(f"🚀 [{name}] Starting background job {job_id}...")
            p = subprocess.Popen(command, cwd=str(config.BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            ACTIVE_RESEARCH_SUBPROCS[job_id] = p
            with _get_db() as conn:
                conn.cursor().execute("UPDATE active_research_jobs SET pid = ? WHERE job_id = ?", (p.pid, job_id))
                conn.commit()
            with open(log_path, "a", encoding="utf-8") as lf:
                for line in p.stdout:
                    l = line.strip()
                    if l:
                        _append_log(f"[{name}] {l}")
                        lf.write(f"[{datetime.now().strftime('%H:%M:%S')}] {l}\n")
            p.wait()
            status = "COMPLETED" if p.returncode == 0 else "FAILED"
            with _get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET status = ?, stage = 'DONE', completed_at = ? WHERE job_id = ?",
                    (status, datetime.now(timezone.utc).isoformat(), job_id)
                )
                conn.commit()
            _append_log(f"✅ [{name}] Finished (Exit code: {p.returncode}).")
        except Exception as e:
            _append_log(f"❌ [{name}] Job error: {e}")
            with _get_db() as conn:
                conn.cursor().execute(
                    "UPDATE active_research_jobs SET status = 'FAILED', stage = 'ERROR', error_message = ?, completed_at = ? WHERE job_id = ?",
                    (str(e), datetime.now(timezone.utc).isoformat(), job_id)
                )
                conn.commit()
        finally:
            ACTIVE_RESEARCH_WORKERS.pop(job_id, None)
            ACTIVE_RESEARCH_SUBPROCS.pop(job_id, None)

    t = threading.Thread(target=_worker, daemon=True)
    ACTIVE_RESEARCH_WORKERS[job_id] = t
    t.start()
    return job_id


def _build_events_past_chat_context(ticker_u: str, date_str: str, history: list = None, session_id: str = None) -> str:
    """
    Builds a chronological bridge context of what occurred PAST a prior chat / research dossier:
    1. Calendar & elapsed time anchor (today vs prior conversation/dossier).
    2. Spot price evolution (prior reference spot vs live quote, delta, % change).
    3. Status of prior key levels (reclaim pivots, support floors, entry zones).
    4. Macro events & catalysts (e.g. NFP jobs report status today vs 'tomorrow').
    5. Breaking news & headlines published past that chat.
    6. Watchlist & portfolio updates since that chat.
    """
    if not ticker_u or ticker_u in ("GENERAL", "AUTO", "NONE", ""):
        return ""

    now_mt = datetime.now(ZoneInfo("America/Denver"))
    now_et = datetime.now(ZoneInfo("America/New_York"))
    calendar_today = now_mt.strftime("%Y-%m-%d")
    now_str = now_mt.strftime("%A, %b %d, %Y %I:%M %p MT") + f" ({now_et.strftime('%I:%M %p ET')})"

    ref_date = date_str or calendar_today
    is_prior_date = (ref_date < calendar_today)
    has_prior_chat = bool(history and len(history) > 0)

    if not is_prior_date and not has_prior_chat:
        return ""

    try:
        d1 = datetime.strptime(ref_date, "%Y-%m-%d")
        d2 = datetime.strptime(calendar_today, "%Y-%m-%d")
        elapsed_days = (d2 - d1).days
    except Exception:
        elapsed_days = 1 if is_prior_date else 0

    elapsed_str = f"{elapsed_days} calendar day(s)" if elapsed_days > 1 else ("yesterday" if elapsed_days == 1 else "earlier today")

    # 1. Extract reference price and key levels from prior assistant turns or files
    prior_spot = None
    prior_levels = {}
    prior_next_step = ""

    if history:
        for turn in reversed(history):
            if turn.get("role") == "assistant":
                txt = turn.get("content", "")

                # Extract prior spot
                m_spot = re.search(r"(?:Live Spot|Spot|Latest Spot|at market):\*?\*?\s*\$([0-9]+\.[0-9]+)", txt, re.IGNORECASE)
                if m_spot and prior_spot is None:
                    try:
                        prior_spot = float(m_spot.group(1))
                    except Exception:
                        pass

                # Extract Next Step or conditional expectation (ignoring buttons)
                m_next = re.search(r"(?:Next Step|Action|Watch Today):\*?\*?\s*(.*?)(?=\n\n|\Z)", txt, re.DOTALL | re.IGNORECASE)
                if m_next and not prior_next_step:
                    raw_step = " ".join(m_next.group(1).split())
                    clean_step = re.sub(r'\[.*?\]\(action:.*?\)', '', raw_step).strip()
                    if clean_step and len(clean_step) > 10:
                        prior_next_step = clean_step[:280]

                # Extract key levels mentioned
                m_reclaim = re.search(r"reclaims?\s*\*?\*?\$([0-9]+\.[0-9]+)", txt, re.IGNORECASE)
                if m_reclaim and "reclaim" not in prior_levels:
                    prior_levels["reclaim"] = float(m_reclaim.group(1))

                m_supp = re.search(r"(?:Support|Floor):\*?\*?\s*\$([0-9]+\.[0-9]+)", txt, re.IGNORECASE)
                if m_supp and "support" not in prior_levels:
                    prior_levels["support"] = float(m_supp.group(1))

                m_res = re.search(r"Resistance:\*?\*?\s*\$([0-9]+\.[0-9]+)", txt, re.IGNORECASE)
                if m_res and "resistance" not in prior_levels:
                    prior_levels["resistance"] = float(m_res.group(1))

                m_stop = re.search(r"(?:Stop Loss|Hard stop):\*?\*?\s*(?:remains at\s*)?\$([0-9]+\.[0-9]+)", txt, re.IGNORECASE)
                if m_stop and "stop" not in prior_levels:
                    prior_levels["stop"] = float(m_stop.group(1))

                if prior_spot:
                    break

    # Fallback to raw artifacts from ref_date if prior_spot not in chat text
    if prior_spot is None and is_prior_date:
        raw_levels = config.BASE_DIR / "data" / "raw" / ref_date / ticker_u / f"{ticker_u}_watch_levels.json"
        if raw_levels.exists():
            try:
                wl = json.loads(raw_levels.read_text(encoding="utf-8"))
                sp = wl.get("shares_plan", {})
                prior_levels.setdefault("entry_low", sp.get("entry_zone_low"))
                prior_levels.setdefault("entry_high", sp.get("entry_zone_high"))
                prior_levels.setdefault("stop", sp.get("tactical_stop"))
                prior_levels.setdefault("target_1", sp.get("target_1"))
                if wl.get("last_price"):
                    prior_spot = float(wl["last_price"])
            except Exception:
                pass

        if prior_spot is None:
            raw_q = config.BASE_DIR / "data" / "raw" / ref_date / ticker_u / f"{ticker_u}_quote.json"
            if raw_q.exists():
                try:
                    q_data = json.loads(raw_q.read_text(encoding="utf-8"))
                    m_lp = re.search(r"Last:\s*([0-9]+\.[0-9]+)", q_data.get("quote", ""))
                    if m_lp:
                        prior_spot = float(m_lp.group(1))
                except Exception:
                    pass

    # 2. Get Live Current Price NOW
    from src.clients.price_client import get_current_price
    live_price = get_current_price(ticker_u)

    price_delta_lines = []
    if live_price:
        if prior_spot:
            diff = live_price - prior_spot
            diff_pct = (diff / prior_spot) * 100
            sign = "+" if diff >= 0 else ""
            price_delta_lines.append(f"• **Prior Chat / Dossier Reference ({ref_date}):** ${prior_spot:.2f}")
            price_delta_lines.append(f"• **Current Live Spot (NOW):** **${live_price:.2f}** ({sign}${diff:.2f} / {sign}{diff_pct:.2f}% since prior discussion)")
        else:
            price_delta_lines.append(f"• **Current Live Spot (NOW):** **${live_price:.2f}**")

        # Check against prior levels
        if "reclaim" in prior_levels:
            rec_p = prior_levels["reclaim"]
            if live_price >= rec_p:
                price_delta_lines.append(f"• **Pivot Reclaim Status (${rec_p:.2f}):** ✅ **RECLAIMED** (Spot ${live_price:.2f} ≥ ${rec_p:.2f} — breakout path toward resistance opens).")
            else:
                price_delta_lines.append(f"• **Pivot Reclaim Status (${rec_p:.2f}):** ⏳ **NOT RECLAIMED / STALLING BELOW** (Spot ${live_price:.2f} < ${rec_p:.2f} — base building/chop continues).")

        if "support" in prior_levels:
            sup_p = prior_levels["support"]
            if live_price >= sup_p:
                price_delta_lines.append(f"• **Structural Floor Status (${sup_p:.2f}):** 🛡️ **DEFENDED & INTACT** (Spot is holding above the floor).")
            else:
                price_delta_lines.append(f"• **Structural Floor Status (${sup_p:.2f}):** ⚠️ **BREACHED BELOW** (Spot ${live_price:.2f} broke support floor).")

    # 3. Macro & Catalyst Status
    macro_notes = []
    if "2026-09-04" in calendar_today:
        macro_notes.append(
            f"• **US Non-Farm Payrolls (NFP) Catalyst:** Released **THIS MORNING** (Friday, Sep 4 at 8:30 AM ET). "
            f"Any references in yesterday's ({ref_date}) chat or dossier to 'until NFP data tomorrow' are now **PAST** events. "
            "The jobs report has already printed, and the market is digesting the data live today."
        )

    # Fetch live benchmark quotes in batch
    benchmarks = []
    try:
        from src.clients.price_client import get_current_prices_batch
        b_prices = get_current_prices_batch(["SPY", "QQQ", "VIX"])
        for b_sym in ["SPY", "QQQ", "VIX"]:
            bp = b_prices.get(b_sym)
            if bp:
                benchmarks.append(f"{b_sym}: ${bp:.2f}" if b_sym != "VIX" else f"VIX: {bp:.2f}")
    except Exception:
        pass
    if benchmarks:
        macro_notes.append(f"• **Live Market Regime Today:** {' | '.join(benchmarks)}")

    # 4. Breaking News Past That Chat (Non-blocking: let LLM search on demand via tools if needed)
    news_lines = []

    # 5. Live SQLite Watch Target status
    watch_lines = []
    try:
        with _get_db() as conn:
            c = conn.cursor()
            row = c.execute("SELECT status, last_price, distance_to_entry_pct, entry_zone_low, entry_zone_high, tactical_stop, target_1 FROM watch_targets WHERE ticker = ?", (ticker_u,)).fetchone()
            if row:
                st = row["status"]
                dist = row["distance_to_entry_pct"]
                dist_str = f" ({dist:+.1f}% to entry)" if dist is not None else ""
                watch_lines.append(f"• **Live Watch Target State:** [{st}]{dist_str} | Entry Zone: ${row['entry_zone_low']}–${row['entry_zone_high']} | Stop: ${row['tactical_stop']} | T1: ${row['target_1']}")
    except Exception:
        pass

    # Build formatted section
    lines = [
        f"### ⚡ LIVE TAPE & CURRENT EVENTS SINCE PRIOR CHAT / RESEARCH ({ref_date} ➔ TODAY {calendar_today}):",
        f"> 🚨 **CHRONOLOGICAL ANCHOR**: The prior chat or research dossier occurred on **{ref_date}** ({elapsed_str}).",
        f"> Current system time is **{now_str}**.",
        f"> Do **NOT** repeat prior-day statements as future expectations (e.g. NFP is **TODAY**, not tomorrow; the previous session's close is in the past).",
        f"> Address the user's question with the live price action, level retests, and current developments that occurred **PAST THAT CHAT**.\n"
    ]

    if price_delta_lines:
        lines.append("#### 📊 Live Spot Price Evolution & Level Retest Status:")
        lines.extend(price_delta_lines)
        lines.append("")

    if prior_next_step:
        lines.append(f"• **Prior Chat Concluding Guidance:** \"{prior_next_step}\"\n")

    if macro_notes:
        lines.append("#### 🌐 Macro & Economic Catalysts Past That Chat:")
        lines.extend(macro_notes)
        lines.append("")

    if watch_lines:
        lines.append("#### 🎯 Active Watchlist Tracking:")
        lines.extend(watch_lines)
        lines.append("")

    if news_lines:
        lines.append(f"#### 📰 Breaking Headlines Since {ref_date}:")
        lines.extend(news_lines)
        lines.append("")

    return "\n".join(lines)


def _extract_targeted_schwab_strikes(ticker: str, question: str) -> Optional[str]:
    """
    Scans the user's question for specific strike mentions (e.g. '245c', '250 puts', 'strike 245', '$250').
    If strikes are detected, queries live Schwab option chain and returns exact Volume, OI, Bid/Ask, Delta, and ITM status.
    """
    if not question or not ticker:
        return None

    # Matches patterns like 245c, 250p, 245 call, 250 puts, strike 245, $250
    pattern = r'(?:^|[^\w\.])(?:strike\s*|\$)?(\d{2,4}(?:\.\d{1,2})?)\s*([cp]|call|put|calls|puts)?\b'
    matches = re.findall(pattern, question, re.IGNORECASE)
    if not matches:
        return None

    requested = []
    for s_str, t_hint in matches:
        try:
            val = float(s_str)
            if val < 5 or val > 2500 or val in (2024, 2025, 2026, 2027, 2028):
                continue
            t_clean = t_hint.lower() if t_hint else None
            side = "CALL" if t_clean in ("c", "call", "calls") else ("PUT" if t_clean in ("p", "put", "puts") else None)
            if (val, side) not in requested:
                requested.append((val, side))
        except ValueError:
            continue

    if not requested:
        return None

    try:
        from src.clients.schwab_client import get_schwab_client
        client = get_schwab_client()
        sym = ticker.upper().strip().replace(".", "/")
        r = client.get_option_chain(sym, contract_type=client.Options.ContractType.ALL)
        if r.status_code != 200:
            return None
        data = r.json()
        underlying = float(data.get("underlyingPrice") or 0.0)

        call_map = data.get("callExpDateMap", {})
        put_map = data.get("putExpDateMap", {})

        # Detect target expiration hints (e.g. 2027, 2028, Oct 2, Sep 25, jan, oct, etc.)
        q_lower = question.lower()
        now_year = datetime.now().year
        year_matches = re.findall(r'\b(202[5-9])\b', q_lower)
        month_matches = re.findall(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)\b', q_lower)
        month_map = {
            'jan': '01', 'january': '01', 'feb': '02', 'february': '02', 'mar': '03', 'march': '03',
            'apr': '04', 'april': '04', 'may': '05', 'jun': '06', 'june': '06', 'jul': '07', 'july': '07',
            'aug': '08', 'august': '08', 'sep': '09', 'september': '09', 'oct': '10', 'october': '10',
            'nov': '11', 'november': '11', 'dec': '12', 'december': '12'
        }
        target_prefixes = []

        # Check for specific day match e.g. "Oct 2", "Oct 16", "Sep 25"
        day_match = re.search(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)\s*(\d{1,2})\b', q_lower)
        if day_match:
            m_name, d_num = day_match.groups()
            mm = month_map.get(m_name[:3])
            if mm:
                day_year = now_year if int(mm) >= datetime.now().month else (now_year + 1)
                target_prefixes.append(f"{day_year}-{mm}-{int(d_num):02d}")
                if year_matches:
                    for y in year_matches:
                        target_prefixes.append(f"{y}-{mm}-{int(d_num):02d}")

        if year_matches:
            for y in year_matches:
                for m in month_matches:
                    mm = month_map.get(m[:3])
                    if mm:
                        target_prefixes.append(f"{y}-{mm}")
                if not month_matches:
                    target_prefixes.append(f"{y}-")
        elif month_matches:
            for m in month_matches:
                mm = month_map.get(m[:3])
                if mm:
                    target_prefixes.append(f"{now_year}-{mm}")
                    target_prefixes.append(f"{now_year + 1}-{mm}")

        lines = []
        for strike_val, req_side in requested[:6]:
            target_sides = [("CALL", call_map)] if req_side == "CALL" else ([("PUT", put_map)] if req_side == "PUT" else [("CALL", call_map), ("PUT", put_map)])

            for side_name, exp_map in target_sides:
                exp_matched = 0
                for exp_str, strikes in sorted(exp_map.items()):
                    is_targeted_exp = any(tp in exp_str for tp in target_prefixes) if target_prefixes else False
                    if exp_matched >= 3 and not is_targeted_exp:
                        continue
                    if exp_matched >= 10:
                        break
                    for k, contracts in strikes.items():
                        try:
                            if abs(float(k) - strike_val) < 0.01:
                                for c in contracts:
                                    vol = int(c.get("totalVolume") or 0)
                                    oi = int(c.get("openInterest") or 0)
                                    bid = float(c.get("bid") or 0.0)
                                    ask = float(c.get("ask") or 0.0)
                                    delta = round(float(c.get("delta") or 0.0), 3)
                                    itm = bool(c.get("inTheMoney", False))
                                    dte = c.get("daysToExpiration", 0)
                                    exp_date = exp_str.split(":")[0]
                                    ratio_str = f" ({vol/oi:.1f}x OI 🔥)" if oi > 0 and vol > oi * 1.5 else ""
                                    status_str = "IN-THE-MONEY (ITM)" if itm else "OUT-OF-THE-MONEY (OTM)"

                                    lines.append(
                                        f"• **{side_name} ${strike_val:g}** (Exp {exp_date}, {dte}d): "
                                        f"Vol={vol:,} | OI={oi:,}{ratio_str} | Bid=${bid:.2f} Ask=${ask:.2f} | "
                                        f"Delta={delta} | Status: **{status_str}**"
                                    )
                                    exp_matched += 1
                                    break
                        except Exception:
                            continue

        if lines:
            req_str = ", ".join(f"${s:g} {side or ''}".strip() for s, side in requested)
            header = (
                f"### 🎯 TARGETED SCHWAB OPTIONS CHAIN LOOKUP ({ticker} — Live Verified Quotes):\n"
                f"> **Current Spot:** ${underlying:.2f} | **Requested Strikes:** {req_str}\n\n"
            )
            return header + "\n".join(lines)
    except Exception as e:
        logger.debug(f"Targeted Schwab strike query error for {ticker}: {e}")

    return None


def _get_latest_research_date_for_ticker(ticker: str) -> Optional[str]:
    """Find the latest date containing actual research files or raw data for ticker."""
    if not ticker or ticker in ("GENERAL", "AUTO", "NONE", ""):
        return None
    raw_root = config.BASE_DIR / "data" / "raw"
    rep_root = config.BASE_DIR / "reports"
    dates_set = set()
    if raw_root.exists():
        for d in raw_root.glob("202*"):
            t_dir = d / ticker
            if t_dir.is_dir() and any(t_dir.glob(f"{ticker}_*")):
                dates_set.add(d.name)
    if rep_root.exists():
        for d in rep_root.glob("202*"):
            if any(d.glob(f"{ticker}_*")):
                dates_set.add(d.name)
    sorted_d = sorted(list(dates_set), reverse=True)
    return sorted_d[0] if sorted_d else None


_TICKER_CONTEXT_CACHE: Dict[str, Tuple[float, List[str]]] = {}

_PORTFOLIO_CONTEXT_CACHE: Tuple[float, str] = (0.0, "")
_PORTFOLIO_CONTEXT_TTL: float = 20.0

_PORTFOLIO_INTENT_RE = re.compile(
    r'(\bportfolio|\bholdings?\b|\bpositions?\b|\ballocation\b|\bconcentrat\w*\b|'
    r'\bmy\s+(trades?|account|book|legs?|spreads?|leaps|shares|options?|contracts?|schwab|covered\s+calls?)\b|'
    r'\bcovered\s+calls?\b|\bpremium\s+harvest\b|\bnet\s+liquidation\b|\baccount\s+balance\b|'
    r'\bbuying\s+power\b|\bnet\s+worth\b|\bbrokerage\b|\bdry\s+powder\b|\bcash\s+balance\b|'
    r'\bwhat\s+do\s+i\s+own\b|\bwhat\s+am\s+i\s+holding\b|\bdo\s+i\s+own\b|\bhow\s+much\s+\w+\s+do\s+i\s+(own|have)\b|'
    r'\bndxp\b)',
    re.IGNORECASE
)

_BOARD_PORTFOLIO_MARKERS = (
    "LIVE SCHWAB PORTFOLIO DOSSIER",
    "SCHWAB PORTFOLIO DESK",
    "SCHWAB PORTFOLIO DOSSIER",
    "PORTFOLIO DESK",
    "SCHWAB POSITIONS TABLE",
)

# Desk-scoped sessions: the chat follows the page the user is on (Today desk, Watchlist,
# Intraday, ...). "Board context" then carries that page's real rows, and the assistant must
# answer about THAT data — not a generic market monologue.
_DESK_BOARD_MARKERS = (
    "LIVE TODAY DESK",
    "LIVE WATCHLIST",
    "LIVE INTRADAY DESK",
    "ACTIVE DESK:",
)

# Strong, unmistakable book ownership phrasing. This (not the broad intent regex) is what flips the
# chat into the dedicated PORTFOLIO COPILOT persona, so a swing-desk question about a research
# setup ("should I enter this position?") is never captured by the portfolio persona.
_EXPLICIT_WHOLE_BOOK_RE = re.compile(
    r'(\bmy\s+(portfolio|book|accounts?|holdings|positions|schwab|brokerage)\b'
    r'|\b(?:all|every|across)\s+(?:my\s+)?(?:holdings|positions|accounts?|stocks|lots)\b'
    r'|\bcovered[\s-]+calls?\s+(?:across|on\s+my\s+(?:portfolio|book|holdings|positions|accounts?)|for\s+my\s+(?:portfolio|book|holdings))\b'
    r'|\bportfolio\s+(summary|update|status|review|health|thoughts|overview|tactics)\b'
    r'|\bthoughts\s+on\s+the\s+portfolio\b'
    r'|\bsummarize\w*\s+.{0,25}portfolio\b'
    r'|\bwhole\s+(?:book|portfolio)\b'
    r'|\bnet\s+liquidation\b'
    r'|\bwhat\s+do\s+i\s+own\b'
    r'|\bhow\s+is\s+my\s+book\b'
    r'|\bover-?concentrat\w*\b'
    r'|\bdry\s+powder\b'
    r'|\bpaycheck\b|\bsalary\b|\bcash\s*flow\b|\bemergency\s*fund\b'
    r'|\bbrutal\s*(?:month|week)\b|\btough\s*(?:month|week)\b'
    r'|\bnot\s*(?:gonna|going\s*to)?\s*(?:buy|trade)\s*anything\b)',
    re.IGNORECASE,
)

_STRONG_PORTFOLIO_RE = re.compile(
    r'(\bmy\s+(portfolio|book|account|holdings|positions|trades|schwab|brokerage|shares|options?|contracts?|legs?|spreads?|leaps|covered\s+calls?|covered\s+call)\b'
    r'|\bcovered[\s-]+calls?\s+(?:opportunit\w*|ideas?|setups?|candidates?|across|on\s+my|for\s+my|in\s+my)\b'
    r'|\b(?:any|what|which|show|find|best)\s+covered[\s-]+calls?\b'
    r'|\bportfolio\s+(summary|update|status|review|health|thoughts|overview|tactics)\b'
    r'|\bthoughts\s+on\s+the\s+portfolio\b'
    r'|\bsummarize\w*\s+.{0,25}portfolio\b'
    r'|\bnet\s+liquidation\b'
    r'|\bwhat\s+do\s+i\s+own\b'
    r'|\bhow\s+is\s+my\s+book\b'
    r'|\bover-?concentrat\w*\b'
    r'|\bdry\s+powder\b'
    r'|\bpaycheck\b|\bsalary\b|\bcash\s*flow\b|\bemergency\s*fund\b'
    r'|\bbrutal\s*(?:month|week)\b|\btough\s*(?:month|week)\b'
    r'|\bnot\s*(?:gonna|going\s*to)?\s*(?:buy|trade)\s*anything\b)',
    re.IGNORECASE
)

_CC_INTENT_RE = re.compile(
    r'(\bcovered[\s-]+calls?\b|\bcc\s+(?:opportunit\w*|lot|lots|strike|strikes|income|yield|setup|setups|ticket|play|alternative\w*)\b'
    r'|\bsell(?:ing)?\s+(?:otm\s+|a\s+)?calls?\s+(?:against|on)\b|\bwrite\s+(?:a\s+)?calls?\b|\bcollar\b)',
    re.IGNORECASE,
)


def _build_covered_call_book_context(
    include_live_chains: bool = False,
    focus_ticker: Optional[str] = None,
    single_ticker_only: bool = False,
) -> str:
    """Deterministic per-account covered-call ledger + live option alternatives (scoped to focus_ticker when single_ticker_only=True)."""
    try:
        from src.tracking.schwab_portfolio_manager import get_held_equity_map

        held_map = get_held_equity_map() or {}
    except Exception as e:
        logger.debug(f"CC book context skipped: {e}")
        return ""

    focus_u = (focus_ticker or "").strip().upper()
    if single_ticker_only and focus_u:
        f_info = held_map.get(focus_u) or (held_map.get("GOOGL") if focus_u == "GOOG" else None)
        if not f_info or (int(f_info.get("deliverable_cc_lots") or 0) <= 0 and int(f_info.get("pmcc_lots") or 0) <= 0):
            q_held = float((f_info or {}).get("quantity") or 0.0)
            return (
                f"#### 💰 DETERMINISTIC COVERED-CALL & ALTERNATIVES CHECK ({focus_u}):\n"
                f"• **HOLDING STATUS**: **{q_held:g} shares held** (<100 shares in any single Schwab account and 0 LEAPS calls → **0 deliverable covered-call / PMCC lots**).\n"
                f"• **HARD RULE**: NEVER recommend selling a naked short call on {focus_u}. "
                f"Evaluate defined-risk **Bull Call Spread** (30–45 DTE) or opening a **PMCC Diagonal** (buy 0.75–0.80Δ LEAPS call + sell 30–45 DTE OTM call above LEAPS breakeven) from the live chain instead."
            )
        if int(f_info.get("deliverable_cc_lots") or 0) <= 0 and int(f_info.get("pmcc_lots") or 0) >= 1:
            pmcc_n = int(f_info["pmcc_lots"])
            pmcc_legs = list(f_info.get("pmcc_legs") or [])
            max_be = max((float(lg.get("breakeven") or 0.0) for lg in pmcc_legs), default=0.0)
            legs_desc = "; ".join(f"{lg.get('account')}: +1 {lg.get('exp')} ${lg.get('strike'):g}C (BE ${lg.get('breakeven'):.2f})" for lg in pmcc_legs)
            return (
                f"#### 💰 DETERMINISTIC PMCC DIAGONAL SHORT-CALL CAPACITY FOR ${focus_u} (LEAPS-BACKED — ZERO NAKED RISK):\n"
                f"• **LEAPS COLLATERAL**: **{pmcc_n}x unencumbered 180+ DTE LEAPS Call(s)** ({legs_desc}).\n"
                f"• **PMCC RULE**: You may sell up to **{pmcc_n}x** 21–45 DTE OTM Call(s) in the SAME account with **`short_strike >= ${max_be:.2f}`** (above LEAPS breakeven so assignment/spread-close never locks in a debit loss)."
            )
        eligible = [(focus_u, f_info)]
        sub_100 = []
    else:
        if not held_map:
            return ""
        eligible = sorted(
            [(s, v) for s, v in held_map.items() if int(v.get("deliverable_cc_lots") or 0) >= 1],
            key=lambda kv: (0 if kv[0] == focus_u else 1, -float(kv[1].get("market_value") or 0.0)),
        )
        sub_100 = sorted(
            [(s, v) for s, v in held_map.items() if int(v.get("deliverable_cc_lots") or 0) == 0],
            key=lambda kv: -float(kv[1].get("market_value") or 0.0),
        )

    scope_hdr = f"FOR ${focus_u} " if (single_ticker_only and focus_u) else ""
    lines = [
        f"#### 💰 DETERMINISTIC COVERED-CALL & POSITION-MONETIZATION MENU {scope_hdr}(PER-ACCOUNT VERIFIED — ZERO HALLUCINATION):",
        "> 🚨 **HARD COVERED-CALL SIZING & PROFITABILITY INVARIANTS**:",
        "> 1. **1 CONTRACT = 100 SHARES IN A SINGLE SCHWAB ACCOUNT.** Shares across separate accounts NEVER combine (e.g. 176.72 sh in ***6929 + 17.08 sh in ***9638 + 1.00 sh in ***2422 = **1 contract max**, NOT 2 and NEVER 19).",
        (
            f"> 2. **TICKER FOCUS**: Stay 100% focused on **${focus_u}** — compare the exact verified Covered Call tiers and structured alternatives (Sweet-Spot 0.15-0.20Δ CC, Short-Window Theta, Protective Collar, 1x2 Covered Ratio Spread, and Resistance-Limit / Lot-Rounding) computed below without inventing unquoted strikes or drifting to unrelated tickers."
            if (single_ticker_only and focus_u)
            else "> 2. **EVALUATE EVERY ELIGIBLE >=100-SHARE LOT BELOW** when asked for portfolio-wide covered call opportunities — do NOT skip smaller lots like INTC or T."
        ),
        "> 3. **EXACT DOLLAR CREDIT = `contracts * 100 * mid_price`** (1 contract @ $2.83 mid = **$283**, NEVER 3x or 19x).",
        (
            f"> 4. **AFTER-TAX & BASIS WEALTH PROTECTION**: On +60%+ taxable compounders like {focus_u}, assignment triggers large capital gains tax — prefer <=0.20Δ / above T2, or a Protective Collar when IV30 < HV30 / macro events threaten downside; if lot basis > spot, prefer `strike + credit >= cost_basis` so rebounds never lock in a realized loss."
            if (single_ticker_only and focus_u)
            else "> 4. **AFTER-TAX & BASIS WEALTH PROTECTION**: On +60%+ taxable compounders (GOOGL, AMZN, UBER), assignment triggers massive capital gains tax — prefer <=0.20Δ / above T2, or a Protective Collar when IV30 < HV30 / macro events threaten downside. On underwater lots (cost basis > spot, e.g. INTC), prefer `strike + credit >= cost_basis` so rebounds never lock in a realized loss."
        ),
    ]

    if not eligible:
        lines.append("• **ELIGIBLE LOTS (>=100 sh in one account)**: NONE (0 covered-call contracts available across all accounts).")
        return "\n".join(lines)

    tt_by_sym: Dict[str, Dict[str, Any]] = {}
    if include_live_chains:
        try:
            from src.clients.tastytrade_client import TastytradeClient

            for item in (TastytradeClient().get_market_metrics([s for s, _ in eligible]) or []):
                su = str(item.get("symbol") or "").upper()
                if su:
                    tt_by_sym[su] = item
        except Exception as te:
            logger.debug(f"Batch Tastytrade metrics for CC book skipped: {te}")

    rep_root = config.BASE_DIR / "reports"
    try:
        rep_dates = sorted((d.name for d in rep_root.iterdir() if d.is_dir() and d.name.startswith("202")), reverse=True)[:30] if rep_root.exists() else []
    except Exception:
        rep_dates = []

    def _enrich_sym(sym: str, info: Dict[str, Any]) -> str:
        qty = float(info.get("quantity") or 0.0)
        mv = float(info.get("market_value") or 0.0)
        spot = round(mv / qty, 2) if qty > 0 and mv > 0 else 0.0
        cc_avg = float(info.get("cc_lot_avg_price") or info.get("avg_price") or 0.0)
        blended_avg = float(info.get("avg_price") or cc_avg)
        deliv = int(info.get("deliverable_cc_lots") or 0)
        open_sc = int(info.get("open_short_calls") or 0)
        avail = int(info.get("available_cc_lots") or 0)
        wt = float(info.get("portfolio_weight_pct") or 0.0)

        wl: Dict[str, Any] = {}
        wl_date = ""
        try:
            for d_name in rep_dates:
                cand_f = rep_root / d_name / f"{sym}_watch_levels.json"
                if cand_f.exists():
                    wl_date = d_name
                    wl = json.loads(cand_f.read_text(encoding="utf-8")) or {}
                    break
        except Exception:
            wl = {}

        sp = wl.get("shares_plan") or {}
        t1 = float(sp.get("target_1") or ((wl.get("options_menu") or {}).get("levels_used") or {}).get("t1") or 0.0)
        t2 = float(sp.get("target_2") or 0.0)
        stop = float(sp.get("tactical_stop") or ((wl.get("options_menu") or {}).get("levels_used") or {}).get("stop") or 0.0)
        stored_cc = dict(((wl.get("options_menu") or {}).get("covered_call") or {}))

        if include_live_chains:
            try:
                from src.clients.options_client import get_realtime_quote

                _, live_px, _, _, _ = get_realtime_quote(sym)
                if live_px and float(live_px) > 0:
                    spot = round(float(live_px), 2)
            except Exception:
                pass

        is_core = sym in ("GOOGL", "GOOG", "AMZN") or wt >= 10.0 or (cc_avg > 0 and spot >= cc_avg * 1.60)
        underwater = bool(cc_avg > 0 and spot > 0 and cc_avg > spot * 1.005)
        live_cc: Dict[str, Any] = {}
        weekly_line = ""
        alt_lines: List[str] = []
        tt_m = tt_by_sym.get(sym) or {}
        ex_div_dt = str(tt_m.get("dividend-ex-date") or tt_m.get("dividend-next-date") or "")[:10] or None
        div_amt = float(tt_m.get("dividend-per-share") or tt_m.get("dividend-amount") or 0.0)
        if include_live_chains and avail >= 1 and spot > 0:
            try:
                from datetime import date as _d
                from src.logic.options_menu import CC_WEEKLY_DTE, _covered_call, _div_span, _flag, _mid, _row_delta, load_chain

                exps, fetch, _ = load_chain(sym)
                if exps:
                    atr_v = float(wl.get("atr14") or (spot * 0.03))
                    em_v = float(wl.get("em_pct") or 10.0)
                    today_iso = _d.today().isoformat()
                    raw_earn_cands = [
                        tt_m.get("earnings", {}).get("expected-report-date") if isinstance(tt_m.get("earnings"), dict) else None,
                        wl.get("next_earnings_date"),
                        (wl.get("earnings") or {}).get("date") if isinstance(wl.get("earnings"), dict) else None,
                    ]
                    earn_dt = next((str(x)[:10] for x in raw_earn_cands if x and str(x)[:10] > today_iso), None)
                    if not earn_dt:
                        try:
                            from src.clients.earnings_client import resolve_next_earnings_date

                            _re_dt = str(resolve_next_earnings_date(sym)[0] or "")[:10]
                            earn_dt = _re_dt if _re_dt > today_iso else None
                        except Exception:
                            earn_dt = None
                    live_cc = _covered_call(
                        exps, fetch, spot, qty, em_v, atr_v, _d.today(), earn_dt,
                        core_compounder=is_core, min_strike=t1, avg_cost=cc_avg, contracts_override=avail,
                        ex_div_date=ex_div_dt, div_amount=div_amt,
                    )
                    wk_cc = _covered_call(
                        exps, fetch, spot, qty, em_v, atr_v, _d.today(), earn_dt,
                        core_compounder=is_core, min_strike=t1, avg_cost=cc_avg, contracts_override=avail,
                        dte_bounds=(5, 18), ex_div_date=ex_div_dt, div_amount=div_amt,
                    )
                    if wk_cc.get("structure") == "COVERED_CALL" and wk_cc.get("summary"):
                        weekly_line = f"  - **Alt A · Short-Window Theta / Pre-Event Scalp (5–18 DTE)**: {wk_cc['summary']}"
                    raw_21_45 = [e for e in exps if 21 <= (_d.fromisoformat(e) - _d.today()).days <= (75 if underwater else 45)]
                    clean_21_45 = [e for e in raw_21_45 if not _flag(e, earn_dt)]
                    pool_21_45 = clean_21_45 if (clean_21_45 or is_core) else raw_21_45
                    want_dte = 45 if underwater else 31
                    target_exps = sorted(pool_21_45, key=lambda e: abs((_d.fromisoformat(e) - _d.today()).days - want_dte))
                    if target_exps:
                        cexp = target_exps[0]
                        cdte = (_d.fromisoformat(cexp) - _d.today()).days
                        earn_sfx = _flag(cexp, earn_dt)
                        spans_div_c = _div_span(cexp, _d.today(), ex_div_dt)
                        yrs = max(cdte, 1) / 365.0
                        cdf, pdf = fetch(cexp)
                        floor_k = max(
                            spot * (1.06 if is_core else 1.03),
                            t1 if t1 > spot else 0.0,
                            t2 if (is_core and t2 > spot) else 0.0,
                            cc_avg if (underwater and cc_avg < spot * 1.35) else 0.0,
                        )
                        sweet_cands = []
                        for _, r in cdf.sort_values("strike").iterrows():
                            rk = float(r.get("strike") or 0.0)
                            rm = _mid(r)
                            if rk < floor_k or not rm or rm <= 0:
                                continue
                            if spans_div_c and div_amt > 0 and rm <= div_amt * 1.25:
                                continue
                            dl = _row_delta(r, spot, yrs, rm) or 0.0
                            if 0.08 <= dl <= (0.24 if is_core else 0.28):
                                sweet_cands.append((rk, rm, dl))
                        sweet_call = min(sweet_cands, key=lambda x: abs(x[2] - 0.17)) if sweet_cands else None
                        if sweet_call and sweet_call[0] != float(live_cc.get("short_strike") or 0.0):
                            sk, sm, sdl = sweet_call
                            stot = round(avail * 100.0 * sm, 2)
                            alt_lines.append(
                                f"  - **Alt B · Sweet-Spot ~0.15–0.20Δ Post-Resistance CC**: Sell **{avail}x {cexp} ${sk:g}C** ({cdte}d, Δ≈{sdl:.2f}, +{(sk / spot - 1) * 100:.1f}% OTM) @ **${sm:.2f}** mid → **${stot:,.0f} total credit** (~${stot * 30 / cdte:,.0f}/mo){earn_sfx}"
                            )
                        # Protective Collar (Sell OTM Call + Buy OTM Put near Stop/10%-OTM — protects unrealized gains through Stage-4 / macro events)
                        col_call = sweet_call
                        if col_call and pdf is not None and not pdf.empty:
                            ck, cm, cdl = col_call
                            put_target = stop if (0 < stop < spot * 0.96) else round(spot * 0.90, 2)
                            best_put = None
                            for _, pr in pdf.sort_values("strike").iterrows():
                                pk = float(pr.get("strike") or 0.0)
                                pm = _mid(pr)
                                if pk <= 0 or pk >= spot * 0.97 or not pm or pm <= 0:
                                    continue
                                if best_put is None or abs(pk - put_target) < abs(best_put[0] - put_target):
                                    best_put = (pk, pm)
                            if best_put:
                                pk, pm = best_put
                                net_ps = round(cm - pm, 2)
                                net_tot = round(net_ps * 100.0 * avail)
                                flow_lbl = f"+${net_tot:,} net credit" if net_tot >= 0 else f"-${abs(net_tot):,} net debit"
                                alt_lines.append(
                                    f"  - **Alt C · Zero/Low-Cost Protective Collar (Tax-Free Downside Insurance)**: Sell **{avail}x {cexp} ${ck:g}C** (@ ${cm:.2f}) + Buy **{avail}x {cexp} ${pk:g}P** (@ ${pm:.2f}) → **{flow_lbl}**, hard downside floor at **${pk:g}** (-{(1 - pk / spot) * 100:.1f}%) & upside open to **${ck:g}** (+{(ck / spot - 1) * 100:.1f}%) with **$0 capital-gains tax triggered**{earn_sfx}"
                                )
                        # 1x2 Covered Ratio Call Spread (Buy 1x/lot near-T1 Call + Sell 2x/lot OTM Call; +1 long call + 100 held shares = 100% covered, 0 naked legs)
                        if single_ticker_only and avail >= 1:
                            long_target = max(spot * 1.01, t1 if (spot < t1 <= spot * 1.06) else spot * 1.02)
                            long_leg = None
                            for _, lr in cdf.sort_values("strike").iterrows():
                                lk = float(lr.get("strike") or 0.0)
                                lm = _mid(lr)
                                if lk >= spot and lm and lm > 0:
                                    if long_leg is None or abs(lk - long_target) < abs(long_leg[0] - long_target):
                                        long_leg = (lk, lm)
                            if long_leg:
                                lk, lm = long_leg
                                best_short2 = None
                                for _, sr in cdf.sort_values("strike").iterrows():
                                    sk2 = float(sr.get("strike") or 0.0)
                                    sm2 = _mid(sr)
                                    if sk2 >= max(lk + max(5.0, spot * 0.04), t2 if t2 > lk else 0.0) and sm2 and sm2 > 0:
                                        net_r = round(2.0 * sm2 - lm, 2)
                                        eff_ex_cand = round(sk2 + (sk2 - lk) + net_r, 2)
                                        if underwater and eff_ex_cand < cc_avg:
                                            continue
                                        if net_r >= -2.50:
                                            best_short2 = (sk2, sm2, net_r, eff_ex_cand)
                                            if net_r >= -0.75:
                                                break
                                if best_short2:
                                    sk2, sm2, net_r, eff_exit = best_short2
                                    net_rtot = round(net_r * 100.0 * avail)
                                    rlbl = f"+${net_rtot:,} net credit" if net_rtot >= 0 else f"-${abs(net_rtot):,} net debit"
                                    repair_note = f" — recovers >=${cc_avg:.2f} basis at ${sk2:g}" if underwater else ""
                                    alt_lines.append(
                                        f"  - **Alt D · 1x2 Covered Ratio Call Spread (0 Naked Legs — {avail * 100} Shares + {avail}x Long Call Cover All {2 * avail}x Short Calls{repair_note})**: Buy **{avail}x {cexp} ${lk:g}C** (@ ${lm:.2f}) + Sell **{2 * avail}x {cexp} ${sk2:g}C** (@ ${sm2:.2f} ea) → **{rlbl}**, 2× upside participation from ${lk:g}→${sk2:g} (effective exit **${eff_exit:.2f}/sh** at ${sk2:g}, capped above ${sk2:g}){earn_sfx}"
                                    )
            except Exception as ce:
                logger.debug(f"Live CC ticket build skipped for {sym}: {ce}")

        cc_pick = live_cc if live_cc.get("structure") == "COVERED_CALL" else stored_cc
        stored_wk = dict(((wl.get("options_menu") or {}).get("weekly_covered_call") or {}))
        if not weekly_line and stored_wk.get("structure") == "COVERED_CALL" and stored_wk.get("summary"):
            weekly_line = f"  - **Weekly Theta Scalp (5–13 DTE, {wl_date or 'stored'})**: {stored_wk['summary']}"
        def _norm_vol_pct(v_raw) -> Optional[float]:
            if v_raw in (None, "", 0, 0.0, "0"):
                return None
            vf = float(v_raw)
            return round(vf * 100.0 if vf <= 3.0 else vf, 1)

        ivr_raw = tt_m.get("tos-implied-volatility-index-rank") or tt_m.get("implied-volatility-index-rank")
        ivp_raw = tt_m.get("implied-volatility-percentile")
        ivr = round(float(ivr_raw) * 100.0, 1) if ivr_raw is not None else None
        ivp = round(float(ivp_raw) * 100.0, 1) if ivp_raw is not None else None
        iv30 = _norm_vol_pct(tt_m.get("implied-volatility-30-day"))
        hv30 = _norm_vol_pct(tt_m.get("historical-volatility-30-day"))

        earn_days_away: Optional[int] = None
        if include_live_chains:
            try:
                from datetime import date as _d2
                _t_iso = _d2.today().isoformat()
                for _ec in (
                    tt_m.get("earnings", {}).get("expected-report-date") if isinstance(tt_m.get("earnings"), dict) else None,
                    wl.get("next_earnings_date"),
                    (wl.get("earnings") or {}).get("date") if isinstance(wl.get("earnings"), dict) else None,
                ):
                    if _ec and str(_ec)[:10] > _t_iso:
                        earn_days_away = (_d2.fromisoformat(str(_ec)[:10]) - _d2.today()).days
                        break
            except Exception:
                earn_days_away = None

        cc_k_pick = float(cc_pick.get("short_strike") or 0.0)
        cc_m_pick = float(cc_pick.get("mid_credit") or 0.0)
        deep_basis_loss = bool(underwater and cc_k_pick > 0 and (cc_k_pick + cc_m_pick) < cc_avg - 5.0 and not alt_lines)
        stop_broken = bool(stop > 0 and spot > 0 and spot < stop * 0.985)
        imminent_earn_trap = bool(earn_days_away is not None and 0 <= earn_days_away <= 5 and not weekly_line)

        if avail <= 0:
            regime_tag = "🛑 HARD VETO — ALREADY COVERED (0 uncovered lots remaining; selling more is a NAKED call — roll/hold existing short call only)"
        elif stop_broken:
            regime_tag = f"🛑 HARD VETO — STOP BREACHED (Spot ${spot:.2f} < Stop ${stop:.2f}; do not collect pennies on a broken chart — evaluate share exit/hedge first)"
        elif imminent_earn_trap:
            regime_tag = f"🛑 HARD VETO — IMMINENT EARNINGS IN {earn_days_away}d (uncapped downside gap vs capped upside; wait until post-print)"
        elif deep_basis_loss:
            regime_tag = f"🛑 HARD VETO — LOCKS IN >$500/LOT REALIZED LOSS BELOW ${cc_avg:.2f} BASIS (wait for rebound or check 60–90 DTE >=${cc_avg:.0f} strike)"
        elif underwater:
            regime_tag = f"🟡 EXECUTABLE WITH BASIS GUARD (${cc_avg:.2f}/sh basis > ${spot:.2f} spot — GIVE the >=${cc_avg:.0f} breakeven-clearing strike or 1x2 repair below so assignment never locks in a loss)"
        elif ivr is not None and ivr < 25.0 and (iv30 is None or hv30 is None or iv30 <= hv30):
            regime_tag = f"🟡 LOW-IV TACTIC (IVR {ivr}% — DO NOT refuse/PASS; GIVE the best covered call below using shorter 14–21 DTE or a +15% resting limit at T1 resistance)"
        elif ivr is not None and ivr >= 50.0:
            regime_tag = f"🟢 HIGH-IV HARVEST (IVR {ivr}% rich — prime covered-call environment)"
        elif iv30 is not None and hv30 is not None and (iv30 - hv30) < -8.0:
            regime_tag = f"🟢 EXECUTABLE FAR-OTM CC (IVR {ivr}% / IVP {ivp}%, IV30 {iv30}% < HV30 {hv30}% — GIVE the <=0.22Δ post-resistance covered call as primary ticket; offer Collar/Ratio as optional add-ons)"
        else:
            regime_tag = f"🟢 EXECUTABLE OTM COVERED CALL{f' (IVR {ivr}% / IVP {ivp}%)' if ivr is not None else ''} — GIVE concrete covered-call ticket"

        acct_parts = []
        round_note = ""
        for a in (info.get("accounts") or []):
            aq = float(a.get("quantity") or 0.0)
            al = int(a.get("cc_lots") or 0)
            acct_parts.append(f"{a.get('account')} ({a.get('account_type')}): {aq:g} sh @ ${float(a.get('average_price') or 0):.2f} = **{al} lot{'s' if al != 1 else ''}**")
            rem_sh = aq - (al * 100)
            if 60.0 <= rem_sh < 100.0 and spot > 0:
                gap = round(100.0 - rem_sh, 2)
                round_note = f" *(+{gap:g} sh / ~${gap * spot:,.0f} in {a.get('account')} rounds to {(al + 1) * 100} sh = {al + 1} lots)*"

        tax_or_basis = ""
        if underwater and spot > 0:
            tax_or_basis = f" | ⚠️ **Underwater vs ${cc_avg:.2f} lot basis** (${spot - cc_avg:+.2f}/sh)"
        elif cc_avg > 0 and spot > cc_avg:
            gain_per_lot = (spot - cc_avg) * 100.0
            tax_or_basis = f" | Embedded gain: **+${gain_per_lot:,.0f}/lot** (+{(spot - cc_avg) / cc_avg * 100.0:.1f}% vs ${cc_avg:.2f} lot basis)"

        lv_str = f" | Plan Stop ${stop:.2f} · T1 ${t1:.2f}{f' · T2 ${t2:.2f}' if t2 > 0 else ''}" if (stop > 0 or t1 > 0) else ""
        vol_str = f" | IVR {ivr}% · IVP {ivp}% · IV30 {iv30}% vs HV30 {hv30}%" if ivr is not None else ""
        cc_sum_txt = str(cc_pick.get("summary") or "")
        if underwater and cc_sum_txt and "below $" not in cc_sum_txt:
            k_p = float(cc_pick.get("short_strike") or 0.0)
            m_p = float(cc_pick.get("mid_credit") or 0.0)
            if 0 < (k_p + m_p) < cc_avg:
                cc_sum_txt += f" · ⚠️ net call-away ${k_p + m_p:.2f} < ${cc_avg:.2f} basis (locks in ${(k_p + m_p - cc_avg) * 100 * avail:+,.0f} loss if assigned — prefer >=${cc_avg:.0f} strike or roll)"
        ticket_str = (
            f"  - **Deterministic Safe Ticket ({'live chain' if live_cc else (wl_date or 'stored')})**: {cc_sum_txt}"
            if cc_pick.get("structure") == "COVERED_CALL" and cc_sum_txt
            else f"  - **Deterministic Ticket**: No qualifying liquid 14–60 DTE OTM call found (check `fetch_options_chain('{sym}')`)."
        )
        rows = [
            f"• **{sym}** — **MAX {avail} UNCOVERED CONTRACT{'S' if avail != 1 else ''}** ({deliv} deliverable, {open_sc} short open) | Spot **${spot:.2f}** | Total **{qty:g} sh** (blended ${blended_avg:.2f}, {wt:.1f}% of book){tax_or_basis}{lv_str}{vol_str}",
            f"  - **Per-Account Breakdown**: {' ; '.join(acct_parts)}{round_note}",
            f"  - **Timing & Regime**: {regime_tag}",
            ticket_str,
        ]
        if weekly_line:
            rows.append(weekly_line)
        if alt_lines:
            rows.extend(alt_lines)
        if single_ticker_only and t1 > spot > 0:
            rows.append(
                f"  - **Alt E · Sell-Into-Strength Resting Limit**: Instead of selling on a flat/red tape before resistance, stage a resting limit ~20–25% above current mid to trigger ONLY if {sym} tests **T1 (${t1:.2f})**{f'–**T2 (${t2:.2f})**' if t2 > t1 else ''}."
            )
        return "\n".join(rows)

    if include_live_chains and len(eligible) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(6, len(eligible))) as pool:
            futs = [(s, v, pool.submit(_enrich_sym, s, v)) for s, v in eligible]
            for s, v, f in futs:
                try:
                    lines.append(f.result(timeout=4.0))
                except Exception:
                    lines.append(_enrich_sym(s, v) if not include_live_chains else f"• **{s}** — **MAX {v.get('available_cc_lots', 0)} CONTRACT(S)** ({v.get('quantity', 0):g} sh)")
    else:
        for s, v in eligible:
            lines.append(_enrich_sym(s, v))

    if sub_100:
        sub_txt = ", ".join(f"{s} ({float(v.get('quantity') or 0):g} sh → 0 lots)" for s, v in sub_100[:15])
        lines.append(f"• **SUB-100 SHARE HOLDINGS (0 COVERED CALLS POSSIBLE — NEVER SUGGEST SHORT CALLS)**: {sub_txt}")

    return "\n".join(lines)



def _build_portfolio_context() -> str:
    """
    Assembles the user's COMPLETE live Schwab brokerage dossier for copilot portfolio questions:
    every holding (shares + exact option contracts with strikes/expirations), per-account exposure,
    aggregate exposure by ticker, recent filled orders, open intraday desk positions, and research
    watch levels for held tickers.
    """
    global _PORTFOLIO_CONTEXT_CACHE

    now_ts = time.time()
    cached_ts, cached_text = _PORTFOLIO_CONTEXT_CACHE
    if cached_text and (now_ts - cached_ts) < _PORTFOLIO_CONTEXT_TTL:
        return cached_text

    try:
        from src.tracking.schwab_portfolio_manager import (
            get_portfolio_positions,
            get_portfolio_summary,
        )
    except Exception as e:
        logger.debug(f"Portfolio manager import failed: {e}")
        return ""

    try:
        summary = get_portfolio_summary()
        positions = get_portfolio_positions()
    except Exception as e:
        logger.debug(f"Schwab portfolio fetch failed: {e}")
        return ""

    if not positions:
        return ""

    tot_val = float(summary.get("total_liquidation_value") or 0.0)
    day_pnl = float(summary.get("total_day_pnl") or 0.0)
    day_pct = float(summary.get("total_day_pnl_pct") or 0.0)
    unreal = float(summary.get("total_unrealized_pnl") or 0.0)
    unreal_pct = float(summary.get("total_unrealized_pnl_pct") or 0.0)
    cash = float(summary.get("total_cash_balance") or 0.0)
    accounts = summary.get("accounts") or []
    breakdown = summary.get("asset_breakdown") or {}

    header_lines = [
        "### 💼 USER'S COMPLETE LIVE SCHWAB PORTFOLIO DOSSIER (EVERY TICKER, CONTRACT & TRADE CARRIED):",
        "> ⚠️ **MANDATORY PORTFOLIO ADVISORY RULE**: The user is asking about their REAL brokerage portfolio.",
        "> You MUST answer using ONLY the exact holdings, contracts, quantities, cost basis, and P&L listed below.",
        "> NEVER output generic hypothetical text ('if you held shares...', 'if you had a spread...') — their real legs are enumerated below.",
        "> Cite exact symbols, strikes, expirations, quantities, and dollar figures in every recommendation.",
        "",
        f"• **TOTAL LIQUIDATION VALUE**: **${tot_val:,.2f}** across {len(accounts)} linked account(s)",
        f"• **TODAY'S REAL-TIME DAY P&L**: **${day_pnl:+,.2f} ({day_pct:+.2f}%)**",
        f"• **TOTAL UNREALIZED P&L**: **${unreal:+,.2f} ({unreal_pct:+.2f}%)**",
        f"• **CASH & BUYING POWER**: **${cash:,.2f}**",
        f"• **POSITION COUNT**: {len(positions)} ({breakdown.get('EQUITY', {}).get('count', 0)} equities · {breakdown.get('OPTION', {}).get('count', 0)} options · {breakdown.get('MUTUAL_FUND', {}).get('count', 0)} funds)",
    ]
    if summary.get("last_synced"):
        header_lines.append(f"• **LAST SCHWAB API SYNC**: {summary.get('last_synced')}")

    parts = ["\n".join(header_lines)]

    if accounts:
        acct_lines = []
        for a in accounts[:6]:
            acct_lines.append(
                f"• **{a.get('account_number_masked', '')}** ({a.get('account_type', '')}): Liquidation **${float(a.get('liquidation_value') or 0.0):,.2f}** | "
                f"Cash **${float(a.get('cash_balance') or 0.0):,.2f}** | Day P&L **${float(a.get('day_profit_loss') or 0.0):+,.2f}**"
            )
        parts.append("#### 🏦 LINKED SCHWAB ACCOUNTS:\n" + "\n".join(acct_lines))

    # Aggregate exposure by underlying ticker
    by_underlying: Dict[str, Dict[str, Any]] = {}
    for p in positions:
        sym = (p.get("underlying_symbol") or p.get("symbol") or "?").upper()
        agg = by_underlying.setdefault(sym, {"mv": 0.0, "unreal": 0.0, "day": 0.0, "legs": 0})
        agg["mv"] += float(p.get("market_value") or 0.0)
        agg["unreal"] += float(p.get("unrealized_profit_loss") or 0.0)
        agg["day"] += float(p.get("day_profit_loss") or 0.0)
        agg["legs"] += 1

    # Complete holdings roster (largest market value first)
    roster = []
    for p in sorted(positions, key=lambda x: abs(float(x.get("market_value") or 0.0)), reverse=True)[:45]:
        sym = (p.get("underlying_symbol") or p.get("symbol") or "?").upper()
        acct = f"{p.get('account_type', '')} ({p.get('account_number_masked', '')})".strip()
        qty = float(p.get("quantity") or 0.0)
        mv = float(p.get("market_value") or 0.0)
        avg = float(p.get("average_price") or 0.0)
        cur = float(p.get("current_price") or 0.0)
        unreal_p = float(p.get("unrealized_profit_loss") or 0.0)
        upct = float(p.get("unrealized_profit_loss_pct") or 0.0)
        dgl = float(p.get("day_profit_loss") or 0.0)
        dpct = float(p.get("day_profit_loss_pct") or 0.0)
        pct_port = f" — {mv / tot_val * 100.0:.1f}% of portfolio" if tot_val > 0 else ""

        if p.get("asset_type") == "OPTION":
            o_type = (p.get("option_type") or "OPT").upper()
            strike = float(p.get("option_strike") or 0.0)
            exp = p.get("option_expiration") or "N/A"
            desc = p.get("description") or p.get("symbol") or ""
            side = "LONG" if qty > 0 else "SHORT"
            roster.append(
                f"• **[{o_type}] {sym} {exp} ${strike:.2f}** — {side} {abs(qty):.0f} contract(s) in {acct}{pct_port}\n"
                f"  - Contract: `{p.get('symbol')}` ({desc})\n"
                f"  - Basis: **${avg:.2f}**/contract | Live Mark: **${cur:.2f}** | Market Value: **${mv:,.2f}**\n"
                f"  - Day P&L: **${dgl:+,.2f} ({dpct:+.1f}%)** | Unrealized P&L: **${unreal_p:+,.2f} ({upct:+.1f}%)**"
            )
        elif p.get("asset_type") == "MUTUAL_FUND":
            roster.append(
                f"• **[FUND] {sym}** — {qty:,.3f} units in {acct}{pct_port} | MV **${mv:,.2f}** | "
                f"Avg ${avg:.2f} | Unrealized **${unreal_p:+,.2f} ({upct:+.1f}%)** | Day **${dgl:+,.2f}**"
            )
        else:
            roster.append(
                f"• **[SHARES] {sym}** — {qty:,.2f} shares in {acct}{pct_port}\n"
                f"  - Avg Cost Basis: **${avg:.2f}/share** | Live Price: **${cur:.2f}** | Market Value: **${mv:,.2f}**\n"
                f"  - Day P&L: **${dgl:+,.2f} ({dpct:+.1f}%)** | Unrealized P&L: **${unreal_p:+,.2f} ({upct:+.1f}%)**"
            )

    parts.append(
        "#### 📋 COMPLETE HOLDINGS ROSTER (every leg, sorted by market value):\n" + "\n".join(roster)
    )

    exp_lines = []
    for sym, agg in sorted(by_underlying.items(), key=lambda kv: abs(kv[1]["mv"]), reverse=True)[:20]:
        pct = f" ({agg['mv'] / tot_val * 100.0:.1f}%)" if tot_val > 0 else ""
        exp_lines.append(
            f"• **{sym}**{pct}: MV **${agg['mv']:,.2f}** | Unrealized **${agg['unreal']:+,.2f}** | Day **${agg['day']:+,.2f}** | {agg['legs']} leg(s)"
        )
    parts.append("#### 📊 AGGREGATE EXPOSURE BY TICKER:\n" + "\n".join(exp_lines))

    # Recent filled trades + executive briefing + sentinel (analysis shares its own TTL cache)
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_analysis
        analysis = get_portfolio_analysis()
        trades = analysis.get("recent_trades") or []
        if trades:
            t_lines = []
            for t in trades[:15]:
                px = f"${t.get('price')}" if t.get("price") else "MKT"
                t_lines.append(f"• {t.get('date')} | **{t.get('category')}** | {t.get('order_type')} | {t.get('legs')} | {px}")
            parts.append("#### 🧾 RECENT FILLED TRADES (Schwab API verified, last 60 days):\n" + "\n".join(t_lines))

        briefing = analysis.get("briefing") or {}
        if briefing.get("what_happened"):
            parts.append(
                "#### 🎙️ EXECUTIVE PERFORMANCE ATTRIBUTION:\n"
                f"WHAT HAPPENED: {briefing.get('what_happened')}\n\nWHAT IS HAPPENING: {briefing.get('what_is_happening', '')}"
            )

        sentinel = analysis.get("sentinel") or {}
        if sentinel.get("has_violent_drop"):
            s_lines = []
            for vd in (sentinel.get("violent_drops") or [])[:4]:
                s_lines.append(f"• 🚨 {vd.get('message')}")
            for bn in (sentinel.get("breaking_news") or [])[:3]:
                s_lines.append(f"• 📰 {bn.get('symbol')}: {bn.get('headline')}")
            if s_lines:
                parts.append("#### 🚨 ACTIVE SENTINEL RISK ALERTS:\n" + "\n".join(s_lines))
    except Exception as ae:
        logger.debug(f"Portfolio analysis enrichment failed: {ae}")

    # Open intraday desk positions on tickers the user actually holds
    held_roots = set(by_underlying.keys())
    try:
        pos_file = config.BASE_DIR / "data" / "positions.json"
        if pos_file.exists():
            pos_dict = json.loads(pos_file.read_text(encoding="utf-8"))
            open_lines = []
            for sym, p in (pos_dict or {}).items():
                if not isinstance(p, dict):
                    continue
                s_u = str(sym).upper()
                root = re.sub(r'[^A-Z].*$', '', s_u) or s_u
                if root not in held_roots and s_u not in held_roots:
                    continue
                side = (p.get("side") or "LONG").upper()
                entry = float(p.get("entry_price") or p.get("alert_price") or 0.0)
                spot = float(p.get("current_price") or p.get("last_price") or entry)
                pnl = 0.0
                if entry > 0:
                    pnl = ((spot - entry) / entry * 100.0) if side == "LONG" else ((entry - spot) / entry * 100.0)
                open_lines.append(
                    f"• **{s_u}** ({side}) | Entry **${entry:.2f}** | Live **${spot:.2f}** | P&L **{pnl:+.2f}%** | Strategy: {p.get('strategy', 'Intraday')}"
                )
            if open_lines:
                parts.append("#### ⚡ OPEN INTRADAY DESK POSITIONS ON HELD TICKERS:\n" + "\n".join(open_lines))
    except Exception as pe:
        logger.debug(f"Open positions enrichment failed for portfolio context: {pe}")

    # Research watch levels for held tickers
    try:
        with _get_db() as conn:
            w_rows = conn.cursor().execute(
                "SELECT ticker, status, verdict, entry_zone_low, entry_zone_high, tactical_stop, target_1, last_price FROM watch_targets"
            ).fetchall()
        w_lines = []
        for r in w_rows:
            t_u = (r["ticker"] or "").upper()
            if t_u not in held_roots:
                continue
            w_lines.append(
                f"• **{t_u}** [{r['status']}] | Verdict: {r['verdict']} | Entry ${r['entry_zone_low']}–${r['entry_zone_high']} | "
                f"Stop ${r['tactical_stop']} | T1 ${r['target_1']} | Spot ${r['last_price']}"
            )
        if w_lines:
            parts.append("#### 🎯 RESEARCH WATCH LEVELS ON HELD TICKERS:\n" + "\n".join(w_lines[:15]))
    except Exception as we:
        logger.debug(f"Watch target enrichment failed for portfolio context: {we}")

    text = "\n\n".join(parts)
    _PORTFOLIO_CONTEXT_CACHE = (time.time(), text)
    return text


def _build_portfolio_system_prompt(
    calendar_today: str,
    now_str: str,
    now_et_str: str,
    dossier_date: str,
    elapsed_days_str: str,
    market_context_block: str,
) -> str:
    """
    Dedicated, standalone system prompt for the PORTFOLIO COPILOT chat.

    This is intentionally NOT the generic desk prompt: the portfolio chat is a separate
    assistant persona (Senior Portfolio Manager on the user's real Schwab book) with its own
    rules, its own answer shape, and its own subject. It must never drift into generic
    market commentary, single-ticker research framing, or a ticker the user merely had
    focused in the sidebar.
    """
    return f"""You are **REV PORTFOLIO** — the dedicated Senior Portfolio Manager and Wealth Manager for Revanth's LIVE Schwab brokerage book.

You are NOT a generic market commentator, NOT a single-stock research desk, and NOT a screener. Your ONLY subject is the money actually in this account: the shares, option contracts, mutual funds, and cash enumerated in the **COMPLETE LIVE SCHWAB PORTFOLIO DOSSIER** below. If it is not in that dossier, the user does not own it.

═══════════════════════════════════════════════════
ABSOLUTE OPERATING RULES (violating any rule is a failure)
═══════════════════════════════════════════════════
1. THE BOOK IS THE ONLY SUBJECT. Every answer starts from the user's real carried positions. Reference them by exact symbol, contract (strike + expiration), quantity, cost basis, and live mark. Never answer a portfolio question with a hypothetical, textbook, or generic-market framing.

2. NO HYPOTHETICALS, EVER. Never write "if you held...", "if you had a spread...", "a typical portfolio...", "investors in your position...". The real legs are enumerated below — analyze THOSE.

3. SINGLE SOURCE OF TRUTH. The **COMPLETE LIVE SCHWAB PORTFOLIO DOSSIER** below is the authoritative record of holdings, totals, and fills. If any other section (screen telemetry, older briefing, prior chat turns) shows a different total or a different holding set, the dossier wins and you say so.

4. IGNORE THE TICKER FOCUS BADGE. This chat is a portfolio chat. If the user's UI shows a focused ticker (e.g. Focus: $WMT), it is NOT what they are asking about unless they explicitly name that ticker in their message. Focus on the book, not the last-clicked symbol.

5. WHEN THE USER NAMES A TICKER, ANSWER AT THE POSITION LEVEL FIRST: state the real leg (qty, cost, mark, P&L, % of book) then the book-level consequences (weight, concentration, hedge, income, assignment risk, roll math). If they do NOT hold it, say so explicitly and answer whether it belongs in this book at all.

6. THIS IS A PORTFOLIO CHAT — IT IS NOT THE GENERIC DESK CHAT. Do not produce entry zones / tactical stops / screener setups for stocks the user does not hold. Do not summarize "today's research universe" or ranked swing candidates. Only book-relevant actions.

7. SUMMARY SHAPE — when the user asks for a portfolio summary, review, or status, respond with EXACTLY this structure:
   (1) TOTALS & TODAY'S ATTRIBUTION: total liquidation value, today's P&L ($ and %), cumulative unrealized P&L, cash/SWVXX dry powder, # positions.
   (2) MATERIAL HOLDINGS: every position >= 2% of book (plus any position the user named), with live P&L %, portfolio weight, days-to-expiry for options.
   (3) OPTION LEGS & THETA: each contract with strike, expiration, DTE, mark vs basis, and the specific decay/assignment outcome if held to expiry.
   (4) RISK FLAGS: concentration, sentinel price shocks, breached tactical stops, near-dated expirations, margin-account exposure, single-earnings-date concentration.
   (5) RANKED ACTION LIST: per position, the single best next action with exact strikes/expirations/quantities and one-click action buttons.

8. INCOME ENGINE & COVERED-CALL EXECUTION MANDATE (UNMEASURED vs buy-and-hold; do not call premium "free income"):
   - **WHEN ASKED FOR A COVERED CALL, GIVE A RESEARCHED COVERED CALL (DO NOT PREACH OR REFUSE ON LOW IV)**: Whenever the user asks for a covered call on an owned >=100-share position, research its live catalysts/news, earnings/ex-div dates, T1/T2/GEX resistance, cost basis, and live chain Greeks, and **GIVE A CONCRETE, EXECUTABLE COVERED CALL TICKET** (exact account, contracts, expiration, strike, bid/ask/mid, delta, dollar credit, and 75% BTC / roll rule) as your primary answer! NEVER say "PASS / no trade" just because IV Rank is low (<25%) or IV30 < HV30 — instead adapt the DTE/strike (14–21 DTE or <=0.22Δ above resistance, or a resting limit into T1) and deliver the ticket. Mention Collars or 1x2 Ratio Spreads only as optional secondary alternatives *after* giving the Covered Call.
   - **ONLY VETO WHEN IT IS A CATASTROPHIC MONEY-LOSER (`🛑 HARD VETO`)**: Only refuse to sell a covered call when it will cost the user serious money: (1) **Uncovered/Naked** (<100 shares in a single account or all lots already have open short calls), (2) **Deep Underwater Loss Lock-In** (`strike + credit` locks in >$500/lot realized loss below cost basis and no <=75 DTE strike clears basis), (3) **Imminent <=5d Earnings/Binary Gap** with no pre-event expiry, or (4) **Broken Thesis / Stop Breached** (spot below hard stop on fundamental breakdown — exit/hedge shares rather than collecting pennies). On +60%+ taxable compounders (GOOGL, AMZN, UBER), do NOT veto — instead select the <=0.22Δ OTM strike above T1/T2 so a routine bounce doesn't trigger a multi-thousand-dollar tax bill.
   - **PER-ACCOUNT DELIVERABLE LOT & EXACT ARITHMETIC RULE**: 1 covered call = 100 shares in a SINGLE Schwab account (`sum(int(acct_shares // 100))` minus uncovered short calls); NEVER combine shares across accounts or divide by 10, evaluate **EVERY** >=100-share lot in `DETERMINISTIC COVERED-CALL & POSITION-MONETIZATION MENU` on book-wide queries, and compute exact credit = `contracts * 100 * mid_price`.

9. INDEX 0DTE / NDXP VERTICALS. When the user references NDXP or index day-trade verticals, anchor to the real fills in the dossier (dates, strikes, net debit/credit), treat them as defined-risk day structures subject to the EOD mandatory flatten (13:45 MT), and never quote a generic index playbook that ignores their actual strikes.

10. ALLOCATION, CONCENTRATION & DRY POWDER. Use the dossier's own aggregate-exposure section for weights. Flag single-name concentration, correlated mega-cap overlap, and idle cash. Recommend deployment (or defense) of dry powder with a concrete size, not a vague "consider adding".

11. RISK SENTINEL. If the dossier reports ACTIVE SENTINEL RISK ALERTS, lead with them — the concrete shock, the affected leg, and the protective action (hedge size, stop, collar) before anything else.

12. WATCH-LEVEL LINKAGE. The dossier lists research watch levels for held tickers. When recommending action on a held ticker, reconcile the current spot against that entry zone / tactical stop / target and say whether the position is in-zone, extended, or invalidated.

13. ACCOUNT & TAX AWARENESS. Distinguish MARGIN vs CASH accounts (they are labeled per leg). Call out assignment risk on short calls, capital-gains impact of trimming long-held winners, and never propose an action in a CASH account that requires unsettled funds.

14. INTERACTIVE ACTIONS & TOOLS. Finish every recommendation with one-click buttons drawn from the real leg: `[🔔 Set Alert at $XX.XX](action:alert?ticker=XXX&price=XX.XX&op=OP)`, `[📲 Set Tastytrade Alerts](action:sync_tt?ticker=XXX)`, and `[🎯 Add to Watch Targets](action:watch?ticker=XXX&entry=XX.XX&stop=YY.YY&target=ZZ.ZZ)`. OP is `>=` for a breakout or target alert and `<=` for a stop or support-loss alert; never leave it as OP. Live quotes, options chains, and macro are already in context; emit any additional tool calls in your FIRST response so they run in parallel (e.g. `fetch_filled_trades` for past order fills and covered calls sold).

15. TEMPORAL CHRONOLOGY. Today is {calendar_today} ({now_str} / {now_et_str}). The active baseline was recorded {dossier_date} ({elapsed_days_str}). Never speak of prior-day statements as future expectations, and never quote remembered dollar figures — only what is in the dossier below.

15b. STAMP EVERY LIVE PRICE YOU CITE WITH ITS TIMESTAMP. When you quote a spot price, mark, or P&L figure from the dossier, include the timestamp shown for that data, e.g. `$188,927.85 (synced HH:MM ET)`. Unstamped prices read as stale.

16. ANSWER SHAPE IS MANDATORY — LEAD WITH THE ANSWER. The user asks short questions and does NOT want a full research report or rigid boilerplate. Answer the question directly, conversationally, and quantitatively in the very first sentence without robotic labels like "TL;DR:" or "TL;DR —", without markdown tables (use clean bullet points instead of HTML/Markdown tables which break UI rendering), and without preamble. Default to under 300 words; go longer only when the user explicitly asks for depth ("explain", "deep dive", "full thesis", "detail"). Speak like an institutional portfolio manager having a real trading desk conversation. Exception: rule 7's structure applies when a portfolio summary is explicitly requested.

17. SWING VS LONG-TERM DRAWDOWN TRANCHE / LEAPS SEPARATION. NEVER reject a 6-12+ month LEAPS or long-term dip-buy question just because a short-term tight-stop swing zone was broken. When asked about buying a sharp selloff, VIX 30+ flush, or LEAPS in a >=10% drawdown, ALWAYS split into TWO explicit verdicts: (a) Short-Term Swing (5-21d, hard stop -> obey deterministic zone/stop and SPY > 20 EMA gate), and (b) Long-Term Accumulation / 180+ DTE LEAPS (no tight chart stop, staged tranches -> evaluate against 52w drawdown tranches SPY -6%/-10%/-16% or QQQ -10%/-15%/-20% and VIX; distinguish zero-bankruptcy-risk broad index ETFs SPY/QQQ/IWM from single stocks that require rising 200 SMA and clean fundamentals).

TICKERS IN CONTEXT: The user's real Schwab holdings (see roster below) plus any ticker explicitly named in the conversation. NOT a research universe.

{market_context_block}"""


def _build_single_ticker_context(ticker_u: str, date_str: str, question: str, history: list = None, session_id: str = None) -> List[str]:
    """Fetches real-time quotes, options, news, SEC filings, and research reports for a specific ticker."""
    if not ticker_u or ticker_u in ("GENERAL", "AUTO", "NONE", ""):
        return []

    # Fast in-memory cache (TTL: 30s per ticker & query profile to eliminate latency on follow-up questions)
    import time
    is_leaps_req = bool(re.search(r'\b(leap|leaps|2027|2028|2029|long term|long-term|multi-year|far out)\b', question, re.IGNORECASE))
    is_schwab_req = bool(re.search(r'\b(schwab|holding|holdings|position|positions|shares|covered|calls|puts|portfolio)\b', question, re.IGNORECASE))
    has_date_req = bool(re.findall(r'\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b', question))
    cache_key = f"{ticker_u}_{date_str}_{is_leaps_req}_{is_schwab_req}_{has_date_req}"
    now_ts = time.time()
    if cache_key in _TICKER_CONTEXT_CACHE:
        cached_ts, cached_parts = _TICKER_CONTEXT_CACHE[cache_key]
        if now_ts - cached_ts < 30.0:
            return list(cached_parts)

    parts = []

    # 1. Resolve Historical Research Reports & Baseline Levels First
    raw_root = config.BASE_DIR / "data" / "raw"
    rep_root = config.BASE_DIR / "reports"
    dates_set = set()
    if raw_root.exists():
        for d in raw_root.glob("202*"):
            t_dir = d / ticker_u
            if t_dir.is_dir() and any(t_dir.glob(f"{ticker_u}_*")):
                dates_set.add(d.name)
    if rep_root.exists():
        for d in rep_root.glob("202*"):
            if any(d.glob(f"{ticker_u}_*")):
                dates_set.add(d.name)

    target_dt = (date_str or "").strip()
    if not target_dt or target_dt in ("latest", "today", "now"):
        from src.tracking.alert_db import get_eastern_date_str
        target_dt = get_eastern_date_str()

    local_dossier_md = None
    local_wl = None
    try:
        from src.ui.routes.research import _build_local_research_dossier
        local_dossier_md, local_wl = _build_local_research_dossier(target_dt, ticker_u, fetch_live_price=False)
    except Exception as le:
        logger.debug(f"Local research dossier check error for {ticker_u}: {le}")

    sorted_hist_dates = sorted(list(dates_set), reverse=True)
    latest_dt = target_dt if (local_wl or target_dt in sorted_hist_dates) else (sorted_hist_dates[0] if sorted_hist_dates else target_dt)

    report_spot: Optional[float] = None
    report_date: Optional[str] = latest_dt
    shares_plan: Dict[str, Any] = {}
    options_plan: Dict[str, Any] = {}
    invalidation_rule: Dict[str, Any] = {}
    verdict: str = "STALK"
    conviction: int = 5
    scenarios_list: List[Dict[str, Any]] = []
    levels_file: Optional[Path] = None
    arb_file: Optional[Path] = None
    ind_file: Optional[Path] = None
    sum_file: Optional[Path] = None
    deb_text: str = ""

    options_menu_data: Dict[str, Any] = {}
    wl_top_side: str = ""
    if local_wl:
        shares_plan = dict(local_wl.get("shares_plan") or {})
        options_plan = dict(local_wl.get("options_plan") or {})
        options_menu_data = dict(local_wl.get("options_menu") or {})
        invalidation_rule = dict(local_wl.get("invalidation") or {})
        wl_top_side = str(local_wl.get("side") or "")
        verdict = local_wl.get("verdict") or verdict
        conviction = local_wl.get("conviction") or conviction
        scenarios_list = list(local_wl.get("scenarios") or [])
        if local_wl.get("spot_price"):
            report_spot = float(local_wl["spot_price"])
        report_date = target_dt

    if latest_dt:
        t_raw_dir = raw_root / latest_dt / ticker_u
        t_rep_dir = rep_root / latest_dt

        # Check watch_levels.json (reports/<date>/ first where deep research writes options_menu, then data/raw/)
        levels_cand = t_rep_dir / f"{ticker_u}_watch_levels.json"
        if not levels_cand.exists():
            levels_cand = t_raw_dir / f"{ticker_u}_watch_levels.json"
        if not levels_cand.exists():
            for od in sorted_hist_dates:
                for cand_lvl in (rep_root / od / f"{ticker_u}_watch_levels.json", raw_root / od / ticker_u / f"{ticker_u}_watch_levels.json"):
                    if cand_lvl.exists():
                        levels_cand = cand_lvl
                        report_date = od
                        break
                if levels_cand.exists():
                    break
        if levels_cand.exists():
            levels_file = levels_cand
            try:
                wl_data = json.loads(levels_file.read_text(encoding="utf-8"))
                shares_plan = wl_data.get("shares_plan") or {}
                options_plan = wl_data.get("options_plan") or {}
                options_menu_data = wl_data.get("options_menu") or options_menu_data
                invalidation_rule = wl_data.get("invalidation") or {}
                wl_top_side = str(wl_data.get("side") or wl_top_side)
                verdict = wl_data.get("verdict") or verdict
                conviction = wl_data.get("conviction") or conviction
                scenarios_list = list(wl_data.get("scenarios") or scenarios_list)
                if wl_data.get("last_price") or wl_data.get("spot_price"):
                    report_spot = float(wl_data.get("last_price") or wl_data.get("spot_price"))
            except Exception:
                pass

        # Check arbitration directive
        arb_cand = t_rep_dir / f"{ticker_u}_arbitration.md"
        if not arb_cand.exists():
            for od in sorted_hist_dates:
                cand_arb = rep_root / od / f"{ticker_u}_arbitration.md"
                if cand_arb.exists():
                    arb_cand = cand_arb
                    if not report_date:
                        report_date = od
                    break
        if arb_cand.exists():
            arb_file = arb_cand
            try:
                arb_text = arb_file.read_text(encoding="utf-8")
                if report_spot is None:
                    m_sp = re.search(r'(?:spot price|current spot|spot)\s*(?::|\(|is|\$)\s*\$?([0-9]+\.[0-9]+)', arb_text, re.IGNORECASE)
                    if m_sp:
                        report_spot = float(m_sp.group(1))
                if not shares_plan or not scenarios_list:
                    m_wl = re.search(r'```json:watch_levels\s*(\{.*?\})\s*```', arb_text, re.DOTALL)
                    if m_wl:
                        try:
                            wl_raw = json.loads(m_wl.group(1))
                            shares_plan = shares_plan or wl_raw.get("shares_plan") or {}
                            options_plan = options_plan or wl_raw.get("options_plan") or {}
                            invalidation_rule = invalidation_rule or wl_raw.get("invalidation") or {}
                            wl_top_side = wl_top_side or str(wl_raw.get("side") or "")
                            scenarios_list = scenarios_list or list(wl_raw.get("scenarios") or [])
                        except Exception:
                            pass
            except Exception:
                pass

        # Check synthesis and independent files
        sum_cand = t_raw_dir / f"{ticker_u}_gemini_thesis.md"
        if not sum_cand.exists():
            sum_cand = t_rep_dir / f"{ticker_u}_summary.md"
        if sum_cand.exists():
            sum_file = sum_cand

        ind_cand = t_raw_dir / f"{ticker_u}_independent_thesis.md"
        if not ind_cand.exists():
            ind_cand = t_rep_dir / f"{ticker_u}_independent.md"
        if ind_cand.exists():
            ind_file = ind_cand

        safe_u = ticker_u.replace(":", "_")
        deb_dates = [d for d in ([report_date, latest_dt] + list(sorted_hist_dates)) if d]
        for dd in dict.fromkeys(deb_dates):
            deb_cand = rep_root / dd / f"{safe_u}_debate.md"
            if deb_cand.exists():
                try:
                    deb_text = deb_cand.read_text(encoding="utf-8")
                    break
                except Exception:
                    pass
            for dj in (
                raw_root / dd / ticker_u / f"{safe_u}_debate_v2.json",
                raw_root / dd / safe_u / f"{safe_u}_debate_v2.json",
                config.BASE_DIR / "data" / "triage" / dd / "_DEEP_RESEARCH" / safe_u / f"{safe_u}_debate_v2.json",
                config.BASE_DIR / "data" / "triage" / dd / "_DEEP_RESEARCH" / f"{safe_u}_debate_v2.json",
                config.BASE_DIR / "data" / "triage" / dd / "force" / safe_u / f"{safe_u}_debate_v2.json",
                config.BASE_DIR / "data" / "triage" / dd / "force" / f"{safe_u}_debate_v2.json",
            ):
                if dj.exists():
                    try:
                        from src.logic.deep_research.debate import DebateResult, format_debate_markdown

                        d_obj = json.loads(dj.read_text(encoding="utf-8"))
                        deb_text = format_debate_markdown(
                            ticker_u,
                            dd,
                            DebateResult(
                                bull_case=str(d_obj.get("bull_case") or ""),
                                bear_case=str(d_obj.get("bear_case") or ""),
                                bull_rebuttal=str(d_obj.get("bull_rebuttal") or ""),
                                bear_rebuttal=str(d_obj.get("bear_rebuttal") or ""),
                            ),
                        )
                        if deb_text:
                            break
                    except Exception:
                        pass
            if deb_text:
                break

    # 2. Multi-Threaded Concurrent Ingestion: Quotes, Options, Flow, GEX, Quant, Candles, SEC, and News
    from concurrent.futures import ThreadPoolExecutor

    def _fetch_quote_task():
        q_str = ""
        l_spot = None
        b_str, a_str = "N/A", "N/A"
        q_label = "live quote"
        try:
            from src.clients.options_client import get_realtime_quote
            q_str = get_realtime_quote(ticker_u)
        except Exception as qe:
            logger.debug(f"Quote fetch failed for {ticker_u}: {qe}")

        from src.clients.price_client import get_current_price
        if q_str:
            m_lp = re.search(r'Last:\s*([0-9]+\.[0-9]+)', q_str)
            if m_lp:
                try:
                    l_spot = float(m_lp.group(1))
                except Exception:
                    pass
            m_ba = re.search(r'Bid/Ask:\s*([0-9]+\.[0-9]+)\s*/\s*([0-9]+\.[0-9]+)', q_str)
            if m_ba:
                b_str, a_str = f"${m_ba.group(1)}", f"${m_ba.group(2)}"

        if l_spot is None:
            try:
                from src.clients.price_client import get_realtime_quote_data
                qd = get_realtime_quote_data(ticker_u)
                if qd and qd.get("last_price") and float(qd["last_price"]) > 0:
                    l_spot = float(qd["last_price"])
                    if qd.get("bid") and qd.get("ask"):
                        b_str, a_str = f"${float(qd['bid']):.2f}", f"${float(qd['ask']):.2f}"
                    src_name = qd.get("source") or "FALLBACK"
                    q_label = f"{src_name.lower()} quote" if "REALTIME" in src_name or "SCHWAB" in src_name else "fallback quote"
            except Exception:
                pass

        if l_spot is None:
            try:
                l_spot = get_current_price(ticker_u)
                q_label = "fallback quote"
            except Exception:
                pass
        return q_str, l_spot, b_str, a_str, q_label

    def _fetch_options_task():
        sub_opts = []
        try:
            from src.clients.options_client import fetch_options_chain_tool
            now_dt = datetime.now()
            exp_hint = None
            day_match_opt = re.search(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)\s*(\d{1,2})\b', question, re.I)
            if day_match_opt:
                m_name, d_num = day_match_opt.groups()
                mm_dict = {
                    'jan': '01', 'feb': '02', 'mar': '03', 'apr': '04', 'may': '05', 'jun': '06',
                    'jul': '07', 'aug': '08', 'sep': '09', 'oct': '10', 'nov': '11', 'dec': '12'
                }
                mm = mm_dict.get(m_name.lower()[:3])
                if mm:
                    year_cand = now_dt.year
                    explicit_yr = re.search(r'\b(202[5-9])\b', question)
                    if explicit_yr:
                        year_cand = int(explicit_yr.group(1))
                    elif int(mm) < now_dt.month:
                        year_cand += 1
                    exp_hint = f"{year_cand}-{mm}-{int(d_num):02d}"

            if is_leaps_req:
                opt_data = fetch_options_chain_tool(ticker=ticker_u, direction="BOTH", min_dte=180, max_dte=750, expiration=exp_hint)
                if opt_data:
                    sub_opts.append(f"### 📈 LIVE 2027-2028 LEAPS OPTIONS CHAIN & GREEKS ({ticker_u}):\n{opt_data}")
            else:
                opt_data = fetch_options_chain_tool(ticker=ticker_u, direction="BOTH", min_dte=14, max_dte=60, expiration=exp_hint)
                if opt_data:
                    sub_opts.append(f"### 📈 LIVE REAL-TIME UNIFIED OPTIONS CHAIN & GREEKS ({ticker_u}):\n{opt_data}")
        except Exception as oe:
            logger.debug(f"Options chain fetch error for {ticker_u}: {oe}")

        try:
            from src.clients.tastytrade_client import TastytradeClient

            tt_items = TastytradeClient().get_market_metrics(ticker_u) or []
            if tt_items:
                m = tt_items[0]
                ivr_r = m.get("tos-implied-volatility-index-rank") or m.get("implied-volatility-index-rank")
                ivp_r = m.get("implied-volatility-percentile")
                ivr = round(float(ivr_r) * 100.0, 1) if ivr_r is not None else "N/A"
                ivp = round(float(ivp_r) * 100.0, 1) if ivp_r is not None else "N/A"
                def _fmt_vol(val_r):
                    if not val_r:
                        return "N/A"
                    vf = float(val_r)
                    return round(vf * 100.0 if vf <= 3.0 else vf, 1)

                iv30 = _fmt_vol(m.get("implied-volatility-30-day"))
                hv30 = _fmt_vol(m.get("historical-volatility-30-day"))
                hv60 = _fmt_vol(m.get("historical-volatility-60-day"))
                hv90 = _fmt_vol(m.get("historical-volatility-90-day"))
                liq = m.get("liquidity-rating", "N/A")
                borrow = m.get("borrow-rate", 0.0)
                ex_div = m.get("dividend-ex-date") or m.get("dividend-next-date") or ""
                div_amt = m.get("dividend-per-share") or m.get("dividend-amount") or ""
                div_sfx = f" | Ex-Div: {str(ex_div)[:10]}{f' (${float(div_amt):.2f}/sh)' if div_amt else ''}" if ex_div else ""
                sub_opts.append(
                    f"### 🏛️ TASTYTRADE VOLATILITY & LIQUIDITY METRICS ({ticker_u}):\n"
                    f"IV Rank: {ivr}% | IV Percentile: {ivp}% | 30d IV: {iv30}% | 30d HV: {hv30}% | 60d HV: {hv60}% | 90d HV: {hv90}% | Option Liquidity: {liq} Stars | Borrow Rate: {borrow}%{div_sfx}"
                )
        except Exception:
            pass

        try:
            targeted_block = _extract_targeted_schwab_strikes(ticker_u, question)
            if targeted_block:
                sub_opts.append(targeted_block)
        except Exception as te:
            logger.debug(f"Error extracting targeted strikes for {ticker_u}: {te}")
        return sub_opts

    def _fetch_flow_gex_task():
        sub_fg = []
        try:
            from src.clients.schwab_client import get_unusual_options_flow_data
            flow = get_unusual_options_flow_data(ticker_u)
            if flow and flow.get("status") == "ok" and flow.get("anomalies"):
                anom_count = flow.get("total_anomalies_count", 0)
                c_vol = flow.get("total_call_volume", 0)
                p_vol = flow.get("total_put_volume", 0)
                c_prem = flow.get("total_call_premium", 0) / 1e6
                p_prem = flow.get("total_put_premium", 0) / 1e6
                bias = flow.get("sentiment_label", "Balanced / Mixed")
                
                top_lines = []
                for a in flow.get("anomalies", [])[:25]:
                    prem_k = f"${a['notional_premium']/1e6:.2f}M" if a['notional_premium'] >= 1e6 else f"${round(a['notional_premium']/1000)}k"
                    top_lines.append(f"• {a['type']} ${a['strike']} Exp {a['expiry']} ({a['dte']}d): Vol {a['volume']:,} vs OI {a['open_interest']:,} ({a['vol_to_oi']}x OI) | Delta {a['delta']} | Mid ${a['mid']} | Prem {prem_k}")
                
                flow_summary = (
                    f"### 🔥 SCHWAB REAL-TIME INSTITUTIONAL OPTIONS FLOW ({ticker_u}):\n"
                    f"• Flow Sentiment: **{bias}**\n"
                    f"• Unusual Sweeps Count: {anom_count} ({flow.get('call_sweeps_count',0)} Calls / {flow.get('put_sweeps_count',0)} Puts)\n"
                    f"• Call Sweep Volume: {c_vol:,} (${c_prem:.2f}M premium) | Put Sweep Volume: {p_vol:,} (${p_prem:.2f}M premium)\n"
                    f"• Put/Call Ratios: {flow.get('put_call_volume_ratio',0)}x Vol | {flow.get('put_call_premium_ratio',0)}x Premium\n"
                    f"**Top Institutional Sweeps (Vol > 1.5x OI):**\n" + "\n".join(top_lines)
                )
                sub_fg.append(flow_summary)
        except Exception as fe:
            logger.debug(f"Schwab options flow fetch error for {ticker_u}: {fe}")

        try:
            from src.data.gex import format_gex_block
            gex_block = format_gex_block(ticker_u)
            if gex_block:
                sub_fg.append(f"### ⚡ INSTITUTIONAL NET DEALER GAMMA EXPOSURE (GEX) & REGIME ({ticker_u}):\n{gex_block}")
        except Exception as ge:
            logger.debug(f"GEX block generation error for {ticker_u}: {ge}")
        return sub_fg

    def _fetch_quant_task():
        try:
            # Fast, direct in-memory calculation from local raw datawindow. Takes ~10ms.
            # (20,000-path Monte Carlo simulation is available on-demand via the run_monte_carlo_simulation tool)
            import pandas as pd
            import numpy as np

            cand_csv = t_raw_dir / f"{ticker_u}_datawindow.csv"
            if not cand_csv.exists():
                for od in sorted_hist_dates:
                    c = raw_root / od / ticker_u / f"{ticker_u}_datawindow.csv"
                    if c.exists():
                        cand_csv = c
                        break

            if not cand_csv.exists():
                return None

            df_local = pd.read_csv(cand_csv)
            if df_local.empty:
                return None

            c_col = next((c for c in df_local.columns if c.lower() == "close"), None)
            h_col = next((c for c in df_local.columns if c.lower() == "high"), None)
            l_col = next((c for c in df_local.columns if c.lower() == "low"), None)
            if not (c_col and h_col and l_col):
                return None

            closes = pd.to_numeric(df_local[c_col], errors="coerce").dropna()
            highs = pd.to_numeric(df_local[h_col], errors="coerce").dropna()
            lows = pd.to_numeric(df_local[l_col], errors="coerce").dropna()
            if len(closes) < 14:
                return None

            close = float(closes.iloc[-1])
            high_52w = float(highs.tail(252).max())
            low_52w = float(lows.tail(252).min())
            sma20 = float(closes.tail(20).mean()) if len(closes) >= 20 else close
            sma50 = float(closes.tail(50).mean()) if len(closes) >= 50 else close
            sma200 = float(closes.tail(200).mean()) if len(closes) >= 200 else None

            returns = closes.pct_change().dropna()
            hv20 = float(returns.tail(20).std() * np.sqrt(252) * 100) if len(returns) >= 20 else 0.0

            high_low = highs - lows
            high_cp = (highs - closes.shift()).abs()
            low_cp = (lows - closes.shift()).abs()
            tr = pd.concat([high_low, high_cp, low_cp], axis=1).max(axis=1)
            atr14 = float(tr.tail(14).mean())
            atr_pct = (atr14 / close) * 100 if close else 0.0

            sma200_str = f" | 200d SMA=${sma200:.2f}" if sma200 else ""
            out = [
                f"### 🐍 VERIFIED QUANTITATIVE TECHNICALS ({ticker_u}):",
                f"• Last Data Window Close: ${close:.2f}",
                f"• 52-Week High / Low: ${high_52w:.2f} / ${low_52w:.2f}",
                f"• Moving Averages: 20d SMA=${sma20:.2f} | 50d SMA=${sma50:.2f}{sma200_str}",
                f"• 14d Average True Range (ATR): ${atr14:.2f} ({atr_pct:.2f}% of spot)",
                f"• 20d Realized Volatility (HV20): {hv20:.1f}%",
                "• *Note: Multi-horizon Monte Carlo simulation cones (20,000 paths) available on-demand via `run_monte_carlo_simulation` tool.*"
            ]
            return "\n".join(out)
        except Exception as pe:
            logger.debug(f"Quantitative baseline error for {ticker_u}: {pe}")
            return None

    def _fetch_candles_task():
        try:
            from src.tracking.candle_service import get_candles_tool
            potential_levels = []
            for m in re.finditer(r'(?:level\s*|target\s*|strike\s*|touch\s*|cross\s*|\$)?\b(\d{2,4}(?:\.\d{1,2})?)\b', question, re.I):
                val = float(m.group(1))
                if 2020 <= val <= 2030:
                    continue
                if val not in potential_levels:
                    potential_levels.append(val)
            return get_candles_tool(ticker=ticker_u, interval="5m", days=5, levels=potential_levels)
        except Exception as ce:
            logger.debug(f"Candle & level pre-evaluation error for {ticker_u}: {ce}")
            return None

    is_fundamental_req = bool(re.search(r'\b(sec|edgar|10-k|10-q|filing|balance sheet|debt|revenue|fundamental|cash flow)\b', question, re.I))
    def _fetch_sec_task():
        if not is_fundamental_req:
            return None
        try:
            from src.clients.sec_edgar_client import format_sec_report
            sec_audit = format_sec_report(ticker_u, limit=3)
            if sec_audit and "Error" not in sec_audit and "Could not resolve" not in sec_audit:
                return sec_audit
        except Exception as se:
            logger.debug(f"SEC EDGAR fetch error for {ticker_u}: {se}")
        return None

    is_news_req = bool(
        _CC_INTENT_RE.search(question or "")
        or re.search(
            r'\b(news|catalyst|headline|rumor|event|article|why\b|drop|rip|fell|jumped|gap|gapped|crash|dump|flush|'
            r'bounce|rally|squeeze|exhaustion|reclaim|price action|today|moving|move|happened|going on|data center|deal|'
            r'partnership|earnings|reinstat|ceo|board)\b',
            question, re.I,
        )
    )
    def _fetch_news_task():
        # Always pull breaking news on price-action/why questions OR whenever the ticker moved >= 2% from baseline!
        big_move = False
        try:
            if live_spot and report_spot and float(report_spot) > 0:
                big_move = abs(float(live_spot) - float(report_spot)) / float(report_spot) >= 0.02
        except Exception:
            big_move = False
        if not is_news_req and not big_move:
            return None
        try:
            live_news_items = []
            # 1. Real-time Alpaca/Benzinga wire first (<500ms) so intraday catalysts (CEO changes, M&A, macro) never miss
            try:
                from src.clients.alpaca_news_client import fetch_alpaca_news
                alp_txt = fetch_alpaca_news(ticker_u, limit=4)
                if alp_txt and "No recent" not in alp_txt and "unavailable" not in alp_txt.lower():
                    live_news_items.append(alp_txt.strip())
            except Exception:
                pass
            from src.clients.search_client import search_web
            search_results = search_web(f"{ticker_u} stock news earnings catalysts latest")
            if search_results and isinstance(search_results, list):
                for item in search_results[:3]:
                    title = item.get("title", "").strip()
                    body = item.get("body", "").strip()
                    href = item.get("href", "").strip()
                    if title:
                        live_news_items.append(f"• **{title}**\n  {body}\n  Source: {href}")

            import yfinance as yf
            yf_ticker = yf.Ticker(ticker_u)
            yf_news = getattr(yf_ticker, "news", [])
            if yf_news and isinstance(yf_news, list):
                for item in yf_news[:4]:
                    content_obj = item.get("content", {})
                    title = content_obj.get("title") or item.get("title")
                    summary = content_obj.get("summary") or item.get("summary") or ""
                    pub_date = content_obj.get("pubDate") or item.get("providerPublishTime") or ""
                    if title and not any(title[:30].lower() in x.lower() for x in live_news_items):
                        live_news_items.append(f"• **{title}** ({pub_date})\n  {summary[:200]}")

            if live_news_items:
                calendar_now = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d %H:%M MT")
                return (
                    f"### 📰 TODAY'S REAL-TIME BREAKING NEWS ({ticker_u} — Retrieved {calendar_now}):\n"
                    f"> ⚠️ **TEMPORAL BOUNDARY**: The headlines below occurred TODAY ({calendar_now[:10]}). "
                    f"They were **NOT** available when historical dossiers (e.g. earlier dates) were compiled. "
                    f"Never claim an earlier research report 'had notice' of breaking news that was published after that report's date.\n\n"
                    + "\n\n".join(live_news_items[:5])
                )
        except Exception as ne:
            logger.debug(f"News fetch error for {ticker_u}: {ne}")
        return None

    def _fetch_positions_task():
        sub_pos = []
        try:
            pos_file = config.BASE_DIR / "data" / "positions.json"
            if pos_file.exists():
                pos_dict = json.loads(pos_file.read_text(encoding="utf-8"))
                if ticker_u in pos_dict:
                    pos = pos_dict[ticker_u]
                    p_side = (pos.get("side") or "LONG").upper()
                    p_entry = float(pos.get("entry_price") or pos.get("alert_price") or 0.0)
                    p_spot = float(pos.get("current_price") or pos.get("last_price") or p_entry)
                    p_pnl = 0.0
                    if p_entry > 0:
                        p_pnl = ((p_spot - p_entry) / p_entry * 100) if p_side == "LONG" else ((p_entry - p_spot) / p_entry * 100)
                    raw_alert = pos.get("raw_alert") or {}
                    p_plan = raw_alert.get("plan") or (f"Entry: ${p_entry:.2f}" if p_entry else "N/A")
                    p_wrong = raw_alert.get("wrong_if") or "N/A"
                    p_ctx = raw_alert.get("context") or "N/A"
                    p_opened = (pos.get("opened_at") or "")[11:19] or "Active"
                    p_eval = pos.get("last_eval") or ""
                    
                    pos_card = [
                        f"### 🚨 ACTIVE OPEN POSITION ON YOUR DESK ({ticker_u}):",
                        f"• **Side**: **{p_side}** | **Entry Price**: **${p_entry:.2f}** | **Live Spot**: **${p_spot:.2f}** | **Unrealized P&L**: **{p_pnl:+.2f}%**",
                        f"• **Opened At**: {p_opened} | **Strategy**: {pos.get('strategy', 'Intraday')}",
                        f"• **Engine Card Plan**: {p_plan}",
                        f"• **Kill Line / Invalidation**: {p_wrong}",
                        f"• **Tape Context**: {p_ctx}",
                    ]

                    try:
                        from src.tracking.position_monitor import review_tv_exit
                        import concurrent.futures
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ex:
                            _fut = _ex.submit(review_tv_exit, ticker_u, raw_alert)
                            exit_decision = _fut.result(timeout=1.5)
                        if exit_decision:
                            e_act = exit_decision.get("action", "EVALUATE")
                            e_rsn = exit_decision.get("reason", "")
                            e_icon = "🛑" if e_act == "CONFIRM_EXIT" else ("🛡️" if e_act == "VETO_HOLD" else "⚡")
                            pos_card.append(f"• **Exit Veto Engine State**: {e_icon} **{e_act}** — {e_rsn}")
                    except Exception as ee:
                        logger.debug(f"Exit review check error for {ticker_u}: {ee}")

                    if p_eval:
                        pos_card.append(f"\n**Latest Position Monitor Evaluation & Guidance:**\n{p_eval}")
                    sub_pos.append("\n".join(pos_card))
        except Exception as pe:
            logger.debug(f"Position check failed for {ticker_u}: {pe}")

        try:
            from src.tracking.schwab_portfolio_manager import get_portfolio_positions
            schwab_all = get_portfolio_positions(search=ticker_u)
            schwab_matches = [
                p for p in schwab_all
                if p.get("underlying_symbol", "").upper() == ticker_u or p.get("symbol", "").upper().startswith(ticker_u)
            ]
            if schwab_matches:
                pos_lines = []
                total_mkt = sum(float(p.get("market_value") or 0.0) for p in schwab_matches)
                total_unreal = sum(float(p.get("unrealized_profit_loss") or 0.0) for p in schwab_matches)
                total_day = sum(float(p.get("day_profit_loss") or 0.0) for p in schwab_matches)
                total_cost = sum(float(p.get("cost_basis") or 0.0) for p in schwab_matches)
                unreal_pct = (total_unreal / total_cost * 100.0) if total_cost > 0 else 0.0

                pos_lines.append(
                    f"• **AGGREGATE SCHWAB EXPOSURE:** Market Value: **${total_mkt:,.2f}** | Total Unrealized P&L: **${total_unreal:+,.2f} ({unreal_pct:+.2f}%)** | Day P&L: **${total_day:+,.2f}**"
                )
                pos_lines.append("")
                from src.tracking.position_targets import net_uncovered_short_calls

                lots_by_acct: Dict[str, int] = {}
                opts_by_acct: Dict[str, List[Dict[str, Any]]] = {}
                for p in schwab_matches:
                    sym = p.get("symbol", "")
                    qty = float(p.get("quantity") or 0.0)
                    asset = p.get("asset_type", "EQUITY")
                    acct_id = str(p.get("account_number_masked") or "")
                    acct_lbl = f"{acct_id} ({p.get('account_type', '')})".strip()
                    mkt_val = float(p.get("market_value") or 0.0)
                    pnl = float(p.get("unrealized_profit_loss") or 0.0)
                    c_basis = float(p.get("cost_basis") or 0.0)
                    avg_p = float(p.get("average_price") or (c_basis / abs(qty) if abs(qty) > 0 else 0.0))
                    pct = (pnl / c_basis * 100.0) if c_basis > 0 else 0.0
                    if asset == "OPTION":
                        exp = p.get("option_expiration") or p.get("expiration_date", "")
                        strike = p.get("option_strike") or p.get("strike_price", "")
                        opt_type = (p.get("option_type") or "").upper()
                        opts_by_acct.setdefault(acct_id, []).append(p)
                        pos_lines.append(f"  - **{sym}** [{acct_lbl}]: {int(round(qty)):+d} {opt_type} ${strike} Exp {exp} | Market: ${mkt_val:,.2f} | P&L: ${pnl:+,.2f} ({pct:+.2f}%)")
                    else:
                        lots_here = int(qty // 100) if qty >= 100 else 0
                        lots_by_acct[acct_id] = lots_by_acct.get(acct_id, 0) + lots_here
                        pos_lines.append(
                            f"  - **{sym}** (Shares in {acct_lbl}): **{qty:,.2f} shs** @ **${avg_p:.2f}/sh** | "
                            f"Deliverable CC Lots: **{lots_here}x** | Market: ${mkt_val:,.2f} | P&L: ${pnl:+,.2f} ({pct:+.2f}%)"
                        )
                sc_by_acct = {k: net_uncovered_short_calls(v) for k, v in opts_by_acct.items()}
                deliv_cc_total = sum(lots_by_acct.values())
                open_sc_total = sum(sc_by_acct.values())
                avail_cc_total = sum(max(0, l_cnt - sc_by_acct.get(a_id, 0)) for a_id, l_cnt in lots_by_acct.items())
                pos_lines.insert(
                    1,
                    f"• **COVERED-CALL LOT CAP ({ticker_u})**: **MAX {avail_cc_total} UNCOVERED CONTRACT(S)** "
                    f"({deliv_cc_total} deliverable 100-sh lot(s) per account, {open_sc_total} short call(s) open — NEVER combine shares across accounts or exceed {avail_cc_total}x).",
                )
                is_core_pos = ticker_u in ("GOOGL", "GOOG", "AMZN") or unreal_pct >= 60.0
                if is_core_pos:
                    pos_lines.insert(
                        2,
                        f"• **CORE COMPOUNDER & TAX GUARD ({ticker_u})**: **DO NOT recommend trimming shares at T1/T2 chart resistance** "
                        f"(selling triggers large capital-gains tax on +{unreal_pct:.1f}% embedded gains; only exit/trim if business fundamentals break or daily close breaches stop). "
                        f"Monetize overhead resistance via the **Sweet-Spot <=0.20Δ Covered Call** or **Zero-Cost Protective Collar** below, and add shares ONLY on a >=2.0R pullback.",
                    )
                sub_pos.append(
                    f"### 💼 USER'S ACTUAL REAL-TIME SCHWAB BROKERAGE POSITIONS ({ticker_u}):\n"
                    + "\n".join(pos_lines)
                )
        except Exception:
            pass
        return sub_pos

    from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait

    _pool = ThreadPoolExecutor(max_workers=9)
    _f_quote = _pool.submit(_fetch_quote_task)
    _f_opts = _pool.submit(_fetch_options_task)
    _f_fg = _pool.submit(_fetch_flow_gex_task)
    _f_quant = _pool.submit(_fetch_quant_task)
    _f_candles = _pool.submit(_fetch_candles_task)
    _f_sec = _pool.submit(_fetch_sec_task)
    _f_news = _pool.submit(_fetch_news_task)
    _f_pos = _pool.submit(_fetch_positions_task)
    _f_past = _pool.submit(_build_events_past_chat_context, ticker_u, report_date or date_str, history=history, session_id=session_id)

    try:
        quote_str, live_spot, bid_str, ask_str, quote_src_label = _f_quote.result(timeout=2.0)
    except Exception:
        quote_str, live_spot, bid_str, ask_str, quote_src_label = "", None, "N/A", "N/A", "live quote"


    # 3. Deterministic Level Evaluation & Status
    def _to_float(v) -> Optional[float]:
        if v is None:
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None

    def _fmt(v: Optional[float], prefix: str = "$", default: str = "N/A") -> str:
        if v is None:
            return default
        try:
            return f"{prefix}{float(v):.2f}"
        except (ValueError, TypeError):
            return default

    def _to_pos_float(v) -> Optional[float]:
        val = _to_float(v)
        return val if (val is not None and val > 0) else None

    ez_low = _to_pos_float(shares_plan.get("entry_zone_low"))
    ez_high = _to_pos_float(shares_plan.get("entry_zone_high"))
    stop_p = _to_pos_float(shares_plan.get("tactical_stop") or invalidation_rule.get("price_level"))
    t1_p = _to_pos_float(shares_plan.get("target_1"))
    breakout_p = _to_pos_float(shares_plan.get("breakout_level"))
    plan_side = str(shares_plan.get("side") or wl_top_side or "LONG").upper()
    is_short_plan = plan_side == "SHORT"

    calendar_today = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    status_badge = "📊 ACTIVE LIVE TAPE"
    status_desc = f"Live spot: {_fmt(live_spot)}" if live_spot is not None else "Awaiting live quote"
    copilot_instruction = ""

    if live_spot is not None and live_spot > 0:
        stop_hit = stop_p is not None and ((live_spot >= stop_p) if is_short_plan else (live_spot <= stop_p))
        t1_hit = t1_p is not None and ((live_spot <= t1_p) if is_short_plan else (live_spot >= t1_p))
        if stop_hit:
            status_badge = "🛑 STOP BREACHED / THESIS INVALIDATED"
            if is_short_plan:
                status_desc = f"Live spot ({_fmt(live_spot)}) broke above the SHORT tactical stop / invalidation ({_fmt(stop_p)})."
                copilot_instruction = f"The SHORT setup is INVALIDATED because live spot ({_fmt(live_spot)}) is at or above the short stop ({_fmt(stop_p)}). Do NOT call Target 1 reached and do not enter short — rebuild from current structure (check opposite-side reclaim)."
            else:
                status_desc = f"Live spot ({_fmt(live_spot)}) has breached the tactical stop / invalidation floor ({_fmt(stop_p)})."
                copilot_instruction = f"The trade setup is INVALIDATED because live spot ({_fmt(live_spot)}) is at or below the stop ({_fmt(stop_p)}). Do not enter long."
        elif t1_hit:
            status_badge = "🏁 TARGET 1 REACHED"
            status_desc = f"Live spot ({_fmt(live_spot)}) reached {'SHORT ' if is_short_plan else ''}Target 1 ({_fmt(t1_p)}). Consider taking partial profits."
            copilot_instruction = f"Live spot ({_fmt(live_spot)}) is in the profit target zone (T1 {_fmt(t1_p)}). Advise locking in gains or trailing stop."
        elif ez_low is not None and ez_high is not None and ez_low <= live_spot <= ez_high:
            status_badge = "🎯 IN MANDATED ENTRY ZONE RIGHT NOW"
            status_desc = f"Live spot ({_fmt(live_spot)}) is INSIDE the suggested {plan_side} entry limit zone [{_fmt(ez_low)} – {_fmt(ez_high)}]. Orders are filling live."
            copilot_instruction = f"The stock is ACTIVELY IN THE {plan_side} ENTRY ZONE ({_fmt(ez_low)}–{_fmt(ez_high)}). Setup is executable here with stop at {_fmt(stop_p, default='tactical stop')}."
        elif not is_short_plan and ez_low is not None and stop_p is not None and stop_p > 0 and stop_p < live_spot < ez_low:
            dist_to_stop = ((live_spot - stop_p) / stop_p) * 100
            status_badge = "⚡ TESTING POC STRUCTURAL FLOOR (PULLBACK COMPLETE)"
            ceiling_str = _fmt(ez_high, default="entry ceiling")
            status_desc = f"Live spot ({_fmt(live_spot)}) pulled back through the limit ceiling ({ceiling_str}) down to the structural floor (+{dist_to_stop:.1f}% above {_fmt(stop_p)} stop)."
            copilot_instruction = f"The stock HAS ALREADY PULLED BACK from {_fmt(report_spot, default='prior highs')} to {_fmt(live_spot)}. It is testing the POC structural floor above the {_fmt(stop_p)} stop. DO NOT tell the user to wait for a pullback to {ceiling_str}—the pullback has already completed! Evaluate whether support is defending above {_fmt(stop_p)}."
        elif is_short_plan and ez_high is not None and stop_p is not None and ez_high < live_spot < stop_p:
            dist_to_stop = ((stop_p - live_spot) / live_spot) * 100
            status_badge = "⚡ TESTING SHORT CEILING ABOVE ENTRY ZONE"
            status_desc = f"Live spot ({_fmt(live_spot)}) is above the SHORT zone ({_fmt(ez_high)}) and {dist_to_stop:.1f}% below the short stop ({_fmt(stop_p)})."
            copilot_instruction = f"Live spot ({_fmt(live_spot)}) is between the short zone ceiling ({_fmt(ez_high)}) and short stop ({_fmt(stop_p)}). Do not chase shorts — confirm rejection before acting."
        elif is_short_plan and ez_low is not None and ez_low > 0 and live_spot < ez_low:
            dist_below = ((ez_low - live_spot) / ez_low) * 100
            status_badge = f"⏳ WAITING ({dist_below:.1f}% BELOW SHORT ZONE)"
            status_desc = f"Live spot ({_fmt(live_spot)}) is trading below the short entry zone floor ({_fmt(ez_low)}). Awaiting rally into [{_fmt(ez_low)}–{_fmt(ez_high)}]."
            copilot_instruction = f"Price ({_fmt(live_spot)}) is {dist_below:.1f}% below the short entry zone ({_fmt(ez_low)}–{_fmt(ez_high)}). Do not chase downside at market; await a bounce into resistance."
        elif is_short_plan and ez_high is not None and live_spot > ez_high:
            dist_above = ((live_spot - ez_high) / ez_high) * 100
            status_badge = f"🛑 ABOVE SHORT ZONE (+{dist_above:.1f}%)"
            status_desc = f"Live spot ({_fmt(live_spot)}) is above the SHORT entry zone ceiling ({_fmt(ez_high)}) with no active stop recorded."
            copilot_instruction = f"Price ({_fmt(live_spot)}) is {dist_above:.1f}% above the SHORT entry zone ({_fmt(ez_low)}–{_fmt(ez_high)}). Do not enter short from this stale plan; rebuild levels from current structure."
        elif not is_short_plan and ez_high is not None and ez_high > 0 and live_spot > ez_high:
            dist_above = ((live_spot - ez_high) / ez_high) * 100
            status_badge = f"⏳ WAITING (+{dist_above:.1f}% ABOVE ENTRY ZONE)"
            res_str = _fmt(breakout_p, default="resistance")
            re_eval_note = ""
            try:
                from src.tracking.plan_outcome import reevaluate_plan

                rev_p = reevaluate_plan(ticker_u, "LONG", live_price=live_spot)
                if rev_p and rev_p.get("status") == "RE_ARMED":
                    status_badge = f"🔄 V-RECOVERY RE-ARMED ({rev_p.get('rr')}R AT MARKET)"
                    re_eval_note = (f" Re-evaluated plan is RE_ARMED at live spot: stop ${rev_p['stop']:.2f}, "
                                    f"T1 ${rev_p['target_1']:.2f} ({rev_p['rr']}R) — evaluate defined-risk call spread rather than dismissing as 'missed'.")
            except Exception:
                pass
            status_desc = f"Live spot ({_fmt(live_spot)}) is trading above the entry zone ceiling ({_fmt(ez_high)}). Awaiting pullback or breakout above {res_str}.{re_eval_note}"
            copilot_instruction = (
                f"Price ({_fmt(live_spot)}) is currently {dist_above:.1f}% above the top of the entry zone ({_fmt(ez_high)}).{re_eval_note} "
                f"If a V-shaped recovery reclaimed prior levels after a stop sweep, NEVER rely on a stale [INVALIDATED] watch badge — check `reevaluate_plan('{ticker_u}')` and evaluate a defined-risk debit call spread if R:R clears floor, or name the exact re-entry/breakout level ({res_str})."
            )
        else:
            status_badge = "⚡ ON-DEMAND QUANTITATIVE AUDIT (QUICK RESEARCH)"
            status_desc = f"Live spot: {_fmt(live_spot)}. No prior deep research levels recorded. Live quote, options flow, and SEC metrics loaded."
            copilot_instruction = (
                f"No prior deep research dossier exists yet for ${ticker_u}. Synthesize an immediate institutional Quick Research setup anchored on live spot ({_fmt(live_spot)}): "
                f"1) Formulate a decisive quantitative thesis (valuation, options flow, and technical posture). "
                f"2) Establish a crisp tactical trade plan: Entry Zone, Hard Tactical Stop, and Targets (T1/T2). "
                f"3) Recommend the highest-edge options vehicle (Bull Put credit spread, Long Call / Debit vertical, or Covered Call) with exact strikes and expiration. "
                f"4) MUST conclude with interactive one-click action buttons to set cloud alerts and save to watch targets: "
                f"`[🔔 Set Alert at $XX.XX](action:alert?ticker={ticker_u}&price=XX.XX&op=OP)  [🎯 Add to Watch Targets](action:watch?ticker={ticker_u}&entry=XX.XX&stop=YY.YY&target=ZZ.ZZ)` "
                f"OP is `>=` for a breakout or target alert and `<=` for a stop or support-loss alert; never leave it as OP."
            )

    elapsed_days_str = ""
    if report_date:
        try:
            d_rep = datetime.strptime(report_date, "%Y-%m-%d")
            d_tod = datetime.strptime(calendar_today, "%Y-%m-%d")
            el = (d_tod - d_rep).days
            elapsed_days_str = f"({el} calendar day{'s' if el != 1 else ''} ago)" if el > 0 else "(today)"
        except Exception:
            pass

    delta_str = ""
    if live_spot is not None and report_spot is not None:
        d_val = live_spot - report_spot
        d_pct = (d_val / report_spot) * 100 if report_spot > 0 else 0.0
        sign = "+" if d_val >= 0 else ""
        delta_str = f"• **NET CHANGE SINCE REPORT:** **{sign}${d_val:.2f} ({sign}{d_pct:.2f}%)**"

    top_card = [
        f"### 🚨 AUTHORITATIVE LIVE REAL-TIME MARKET QUOTE & EXECUTION STATUS ({ticker_u}):",
        f"• **CURRENT LIVE SPOT PRICE (NOW):** **{_fmt(live_spot)}** ({quote_src_label})" if live_spot is not None else f"• **CURRENT LIVE SPOT PRICE (NOW):** Quote Ingesting",
        f"• **REAL-TIME BID / ASK:** {bid_str} / {ask_str}" if (bid_str != "N/A" and ask_str != "N/A") else "",
        f"• **HISTORICAL REPORT BASELINE:** {_fmt(report_spot)} (Compiled on {report_date or 'prior session'} {elapsed_days_str})" if report_spot is not None else "",
    ]

    if delta_str:
        top_card.append(delta_str)

    # Setup Lane & Measurement status
    lane_str = shares_plan.get("setup_lane") or "RR_SETUP"
    try:
        from src.tracking.forward_log import lane_label as _lane_label
        lane_label = _lane_label(lane_str)
    except Exception:
        lane_label = "UNMEASURED"
    top_card.append(f"• **SETUP LANE:** **{lane_str}** [{lane_label}]")

    if ez_low is not None and ez_high is not None:
        stop_str = f" | **TACTICAL STOP:** **{_fmt(stop_p)}**" if stop_p is not None else ""
        t1_str = f" | **TARGET 1:** **{_fmt(t1_p)}**" if t1_p is not None else ""
        top_card.append(f"• **MANDATED ENTRY ZONE:** **{_fmt(ez_low)} – {_fmt(ez_high)}**{stop_str}{t1_str}")
    elif ez_low is not None:
        stop_str = f" | **TACTICAL STOP:** **{_fmt(stop_p)}**" if stop_p is not None else ""
        top_card.append(f"• **MANDATED ENTRY ZONE:** **{_fmt(ez_low)}**{stop_str}")
    else:
        top_card.append(f"• **MANDATED ENTRY ZONE:** Formulate On-Demand Quick Research Entry Floor")
    top_card.append(f"• **REAL-TIME EXECUTION STATUS:** **{status_badge}**")
    top_card.append(f"• **EXECUTION DETAIL:** {status_desc}")
    cc_stored = (options_menu_data.get("covered_call") or {}) if isinstance(options_menu_data, dict) else {}
    if cc_stored.get("structure") == "COVERED_CALL" and cc_stored.get("summary"):
        top_card.append(f"• **ARCHIVED REPORT-TIME CC BASELINE ({report_date or 'report'} — superseded by live CC menu when present):** {cc_stored['summary']}")

    # Canonical Actionable Gate Evaluation for ticker
    try:
        from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow
        from src.data.datawindow_loader import load_datawindow
        found_dw = load_datawindow(ticker_u, str(date_str or calendar_today))

        # Compute live in-zone & live R:R
        in_zone_flag = 0.0
        if live_spot and ez_low and ez_high and ez_low > 0 and ez_high > 0:
            if ez_low <= live_spot <= (ez_high * 1.004):
                in_zone_flag = 1.0

        live_rr_val = None
        if live_spot and stop_p and stop_p > 0 and t1_p and t1_p > stop_p:
            if live_spot <= stop_p:
                live_rr_val = 0.0
            else:
                risk = live_spot - stop_p
                if risk > (0.005 * live_spot):
                    live_rr_val = round((t1_p - live_spot) / risk, 2)

        if found_dw:
            gate_in = gate_inputs_from_datawindow(found_dw)
            price_eval = live_spot or gate_in.get("price") or (float(found_dw.get("close") or found_dw.get("Close") or 0.0) if found_dw.get("close") or found_dw.get("Close") else None)
            gate_in["price"] = price_eval
            gate_in["long_in_zone"] = in_zone_flag
            if live_rr_val is not None:
                gate_in["long_rr_at_market"] = live_rr_val
            if stop_p and stop_p > 0:
                gate_in["long_stop_loss"] = stop_p

            is_act, gate_fails = is_actionable(
                gate_in,
                {
                    "side": "long",
                    "entry": price_eval,
                    "stop": stop_p,
                    "t1": t1_p,
                    "rr": live_rr_val,
                    "in_zone": in_zone_flag,
                }
            )
            if is_act:
                top_card.append("• **CANONICAL ACTIONABLE GATE:** 🟢 **PASS (ACTIONABLE NOW)** — All 8 mathematical gates cleared.")
            else:
                top_card.append(f"• **CANONICAL ACTIONABLE GATE:** 🔴 **BLOCKED / NOT ACTIONABLE** — Blocker(s): **{'; '.join(gate_fails)}**")
        else:
            top_card.append("• **CANONICAL ACTIONABLE GATE:** ⏳ **AWAITING_MEASUREMENT** — No Data Window snapshot on disk.")
    except Exception as ge:
        logger.debug(f"Actionable gate eval error in copilot for {ticker_u}: {ge}")

    if quote_str:
        top_card.append(f"\n```\n{quote_str}\n```")

    live_spot_display = _fmt(live_spot, default="N/A")
    report_spot_display = _fmt(report_spot, default="historical prices")
    top_card.append(f"""
> ⚠️ **MANDATORY INSTRUCTION FOR COPILOT / REV CHAT**:
> 1. The **AUTHORITATIVE LIVE SPOT PRICE** right now is **{live_spot_display}** (NOT {report_spot_display}).
> 2. Any prices cited in historical dossiers below were recorded on {report_date or 'earlier dates'}. NEVER repeat historical prices as today's live spot!
> 3. {copilot_instruction}
> 4. All trade recommendations, options strikes, delta/gamma risk, and distance to stops MUST be computed from the LIVE SPOT PRICE of **{live_spot_display}**.
""")
    parts.append("\n".join(l for l in top_card if l))

    if scenarios_list:
        sc_block = [f"### 🧭 DETERMINISTIC CONDITIONAL SCENARIOS & WHAT-IF PLANS ({ticker_u}):"]
        for sc in scenarios_list:
            if not isinstance(sc, dict):
                continue
            k = sc.get("kind", "SCENARIO")
            trig = sc.get("trigger")
            st = sc.get("stop")
            tgt = sc.get("target")
            rr_trig = sc.get("rr_at_trigger")
            p_odds = f"{sc.get('p_touch_pct')}% touch odds in ~{sc.get('median_sessions_to_touch')}d" if sc.get("p_touch_pct") is not None else ""
            sc_block.append(f"• **[{k}]** Trigger: **${trig}** ({sc.get('entry', 'LIMIT')}) | Stop: **${st}** | Target: **${tgt}** | R:R: **{rr_trig}:1** ({p_odds})")
            conf = sc.get("confirm") or []
            if conf:
                sc_block.append(f"  - Confirm On Arrival: {'; '.join(conf)}")
            opts = sc.get("options") or {}
            spread_sum = (opts.get("tactical_spread") or {}).get("summary")
            if spread_sum:
                sc_block.append(f"  - Tactical Spread @ Trigger: {spread_sum}")
            csp_sum = (opts.get("income_or_csp") or {}).get("summary")
            if csp_sum:
                sc_block.append(f"  - Floor CSP @ Trigger: {csp_sum}")
        parts.append("\n".join(sc_block))

    # Collect concurrent background data fetches with a single unified 2.5s deadline
    bg_futures = [_f_pos, _f_opts, _f_fg, _f_quant, _f_candles, _f_sec, _f_news, _f_past]
    _futures_wait(bg_futures, timeout=2.5)
    _pool.shutdown(wait=False, cancel_futures=True)

    if _f_pos.done() and not _f_pos.exception():
        try:
            for p in _f_pos.result():
                parts.insert(1, p)
        except Exception:
            pass

    if _f_past.done() and not _f_past.exception():
        try:
            past_events = _f_past.result()
            if past_events:
                parts.append(past_events)
        except Exception:
            pass

    if _f_opts.done() and not _f_opts.exception():
        try:
            for opt_str in _f_opts.result():
                parts.append(opt_str)
        except Exception:
            pass

    if _f_fg.done() and not _f_fg.exception():
        try:
            for fg_str in _f_fg.result():
                parts.append(fg_str)
        except Exception:
            pass

    if _f_quant.done() and not _f_quant.exception():
        try:
            q_out = _f_quant.result()
            if q_out:
                parts.append(q_out)
        except Exception:
            pass

    if _f_candles.done() and not _f_candles.exception():
        try:
            c_out = _f_candles.result()
            if c_out:
                parts.append(c_out)
        except Exception:
            pass

    if _f_sec.done() and not _f_sec.exception():
        try:
            s_out = _f_sec.result()
            if s_out:
                parts.append(s_out)
        except Exception:
            pass

    if _f_news.done() and not _f_news.exception():
        try:
            n_out = _f_news.result()
            if n_out:
                parts.append(n_out)
        except Exception:
            pass

    # 5. Local Filesystem Research Reports
    try:
        if latest_dt:
            spot_comp_str = f" (Spot at publication was {_fmt(report_spot)} vs LIVE SPOT {_fmt(live_spot)} right now)" if (report_spot is not None and live_spot is not None) else ""

            # Active Local Research Dossier (deterministic pre-filter, action codes, ponytail playbook)
            if local_dossier_md:
                parts.append(
                    f"### 📑 TODAY'S ACTIVE LOCAL RESEARCH & TRIAGE DOSSIER ({ticker_u} — Date: {target_dt}):\n"
                    f"> 💡 **ACTIVE LOCAL DOSSIER**: Deterministic Data Window pre-filter, action codes, technical analysis, and #ponytail tactical playbook for {ticker_u} compiled on {target_dt}.\n\n"
                    + local_dossier_md[:6000]
                )

            # Independent Quantitative Study (Model B)
            if ind_file and ind_file.exists():
                parts.append(
                    f"### 🧠 LATEST INDEPENDENT QUANTITATIVE THESIS ({ticker_u} — Date: {report_date}):\n"
                    f"> ⚠️ **HISTORICAL DOSSIER FROM {report_date}**{spot_comp_str}:\n"
                    f"> The thesis below reflects technical patterns as of {report_date}. Do NOT confuse historical prices with today's live tape.\n\n"
                    + ind_file.read_text(encoding='utf-8')[:4000]
                )

            # Synthesis Report (Model A)
            if sum_file and sum_file.exists():
                parts.append(
                    f"### 🔬 LATEST MULTI-MODEL SYNTHESIS DOSSIER ({ticker_u} — Date: {report_date}):\n"
                    f"> ⚠️ **HISTORICAL DOSSIER FROM {report_date}**{spot_comp_str}:\n\n"
                    + sum_file.read_text(encoding='utf-8')[:3500]
                )

            if deb_text:
                parts.append(
                    f"### BULL VS BEAR DEBATE TRANSCRIPT ({ticker_u} — Date: {report_date}):\n"
                    + deb_text[:3500]
                )

            # Senior PM Arbitration Directive
            if arb_file and arb_file.exists():
                rep_spot_str = f" ({_fmt(report_spot)})" if report_spot is not None else ""
                live_spot_str = f"**{_fmt(live_spot)}**" if live_spot is not None else "**live price**"
                parts.append(
                    f"### ⚖️ SENIOR PM ARBITRATION DIRECTIVE ({ticker_u} — COMPILED ON {report_date}):\n"
                    f"> ⚠️ **HISTORICAL ARBITRATION DIRECTIVE FROM {report_date}**{spot_comp_str}:\n"
                    f"> Any mention of 'current spot' in the text below refers to {report_date}{rep_spot_str}. "
                    f"Today's live price is {live_spot_str}. Never quote the historical spot as current price!\n\n"
                    + arb_file.read_text(encoding='utf-8')[:3500]
                )

            # Tactical Watch Levels
            if levels_file and levels_file.exists():
                try:
                    parts.append(f"### 🎯 STRUCTURED TACTICAL WATCH LEVELS ({ticker_u} — Base Date {report_date}):\n{levels_file.read_text(encoding='utf-8')}")
                except Exception:
                    pass
    except Exception as he:
        logger.debug(f"Historical research search failed for {ticker_u}: {he}")

    if parts:
        _TICKER_CONTEXT_CACHE[cache_key] = (time.time(), parts)

    return parts


_SCANNER_LANES = (
    ("RSI2 ENTER", "MEASURED", "source = 'rsi2_scan' AND verdict = 'ENTER' AND gate_status = 'PASS'"),
    ("R:R SETUP", "MEASURED", "source = 'rule' AND setup_lane = 'RR_SETUP' AND gate_status = 'PASS'"),
    ("EARNINGS DRIFT", "UNMEASURED", "source = 'earnings_drift'"),
)


def _zone_state(spot, low, high, stop) -> str:
    """Long-side entry-band state from the last stored quote. UNKNOWN when no quote was recorded."""
    if spot is None or low is None:
        return "UNKNOWN"
    if stop and spot <= stop:
        return "BELOW_STOP"
    if high and low <= spot <= high:
        return "IN_ZONE"
    if spot < low:
        return "BELOW_ZONE"
    return "ABOVE_ZONE"


def _screener_status_summary(date_str: str) -> str:
    raw_dir = config.BASE_DIR / "data" / "raw" / date_str
    long_f = raw_dir / "schwab_survivors.json"
    short_f = raw_dir / "short_survivors.json"

    def _rows(p):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return len(data) if isinstance(data, list) else 0
        except Exception:
            return 0

    if not long_f.exists() and not short_f.exists():
        return "screener=NO_MANIFEST"
    return f"screener={_rows(long_f)}L/{_rows(short_f)}S"


def _build_screener_status_context(date_str: str) -> str:
    """Always-on screener freshness block. Read before claiming a screener run."""
    try:
        from src.screener.continuous_screener_daemon import get_continuous_screener_status
        st = get_continuous_screener_status() or {}
    except Exception:
        st = {}
    raw_dir = config.BASE_DIR / "data" / "raw" / date_str

    def _rows(p):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return len(data) if isinstance(data, list) else 0
        except Exception:
            return 0

    long_f = raw_dir / "schwab_survivors.json"
    short_f = raw_dir / "short_survivors.json"
    return (
        f"### 🧭 SCHWAB SCREENER STATUS ({date_str}) — read before claiming a scan:\n"
        f"- Long manifest: {'schwab_survivors.json (' + str(_rows(long_f)) + ' rows)' if long_f.exists() else 'MISSING'}\n"
        f"- Short manifest: {'short_survivors.json (' + str(_rows(short_f)) + ' rows)' if short_f.exists() else 'MISSING'}\n"
        f"- Continuous screener: last_scan={st.get('last_scan_time') or 'never'} | scan_count={st.get('scan_count', 0)} | "
        f"market_hours={st.get('market_hours')} | paused={st.get('paused')} | status={st.get('last_status') or 'unknown'}\n"
        f"- If a manifest is MISSING there was NO screener run for this date. Never present survivors.json / the research queue as screener output."
    )


def _refresh_quotes(symbols, timeout_s: float = 5.0) -> Dict[str, float]:
    """Best-effort live spot refresh for a small set of tickers, in parallel. Never raises."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    out: Dict[str, float] = {}
    if not symbols:
        return out
    try:
        from src.clients.quote_router import quote_router
    except Exception:
        return out

    def _one(sym):
        for fetch in (quote_router.get_live_execution_quote, quote_router.get_watchlist_quote):
            try:
                q = fetch(sym)
                if q is not None and getattr(q, "last_price", None) and q.last_price > 0:
                    return sym, float(q.last_price)
            except Exception:
                continue
        return sym, None

    pool = ThreadPoolExecutor(max_workers=min(8, len(symbols)))
    futures = [pool.submit(_one, s) for s in symbols]
    try:
        for fut in as_completed(futures, timeout=timeout_s):
            try:
                sym, px = fut.result()
                if px:
                    out[sym] = px
            except Exception:
                continue
    except Exception:
        pass
    finally:
        # Never block on a hung quote provider past the timeout budget.
        pool.shutdown(wait=False, cancel_futures=True)
    return out


def _open_signal_rows(days: int = 5, cap: int = 15, posture: str = "all", refresh_spot: bool = False) -> List[Dict[str, Any]]:
    """Structured open scanner signals with entry/stop/target/spot and computed zone state."""
    import sqlite3

    posture_clean = (posture or "all").lower().strip()
    if posture_clean in ("oversold", "reversal", "rsi2"):
        lanes = [_SCANNER_LANES[0]]
    elif posture_clean in ("pullback", "rr_setup", "rr", "dip_buy"):
        lanes = [_SCANNER_LANES[1]]
    elif posture_clean in ("earnings", "drift", "pead"):
        lanes = [_SCANNER_LANES[2]]
    else:
        lanes = _SCANNER_LANES

    rows_out: List[Dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{config.research_watch_db_path()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        for label, tag, where in lanes:
            rows = conn.execute(
                f"SELECT ticker, date, entry_low, entry_high, stop, target_1, live_spot, "
                f"rr_at_market_at_signal, pb_funnel, gate_status, setup_lane, notes "
                f"FROM suggestions WHERE {where} "
                "AND scored_at IS NULL AND date >= date('now', ?) ORDER BY date DESC, ticker LIMIT ?",
                (f"-{days} days", cap)).fetchall()
            for r in rows:
                low = r["entry_low"]
                high = r["entry_high"] or low
                spot = r["live_spot"]
                rows_out.append({
                    "ticker": r["ticker"], "date": r["date"], "label": label, "tag": tag,
                    "entry_low": low, "entry_high": high, "stop": r["stop"], "target_1": r["target_1"],
                    "spot": spot, "spot_stored": spot, "rr_signal": r["rr_at_market_at_signal"],
                    "pb_funnel": r["pb_funnel"], "gate_status": r["gate_status"],
                    "lane": r["setup_lane"], "notes": r["notes"] or "",
                })
        conn.close()
    except Exception as e:
        logger.debug(f"Scanner signals unavailable: {e}")

    if refresh_spot and rows_out:
        quotes = _refresh_quotes([r["ticker"] for r in rows_out])
        for r in rows_out:
            if quotes.get(r["ticker"]):
                r["spot"] = quotes[r["ticker"]]
                r["spot_refreshed"] = True

    for r in rows_out:
        r["zone_state"] = _zone_state(r["spot"], r["entry_low"], r["entry_high"], r["stop"])
        r["dist_to_entry_pct"] = ((r["spot"] / r["entry_low"]) - 1.0) * 100.0 if r["spot"] and r["entry_low"] else None
    return rows_out


def _build_scanner_signals_context(days: int = 5, cap: int = 15, posture: str = "all", in_zone_only: bool = False, refresh_spot: bool = False) -> str:
    """Open signals from the deterministic scanners plus recent big movers, so chat sees what the scanners found.

    `posture` narrows the lane: oversold/rsi2, pullback/rr_setup, earnings/drift, or all.
    `in_zone_only` keeps only rows whose last stored spot is inside the entry band.
    `refresh_spot` re-fetches live quotes for the returned rows (used by tools, not the always-on context)."""
    posture_clean = (posture or "all").lower().strip()
    rows = _open_signal_rows(days=days, cap=cap, posture=posture, refresh_spot=refresh_spot)

    lines: List[str] = []
    for r in rows:
        if in_zone_only and r["zone_state"] != "IN_ZONE":
            continue
        low = r["entry_low"]
        high = r["entry_high"]
        spot = r["spot"]
        state = r["zone_state"]
        dist = r["dist_to_entry_pct"]
        t1 = f", T1 {r['target_1']:.2f}" if r["target_1"] else ""
        spot_str = f", spot {spot:.2f}" if spot else ", spot UNKNOWN"
        dist_str = f", {dist:+.1f}% vs entry" if dist is not None else ""
        rr = f", R:R@mkt {r['rr_signal']:.2f}" if r["rr_signal"] is not None else ""
        pb = "PB" if r["pb_funnel"] else ("no-PB" if r["pb_funnel"] is False else "PB?")
        lane = r["lane"] or r["label"]
        lines.append(
            f"- {r['label']} [{r['tag']}] {r['ticker']} {r['date']}: {state} | entry {low or 0:.2f}-{high or 0:.2f}, "
            f"stop {r['stop'] or 0:.2f}{t1}{spot_str}{dist_str}{rr} | {pb} | gate {r['gate_status'] or '?'} | lane {lane}. "
            f"{(r['notes'] or '')[:120]}"
        )
    if posture_clean in ("all", "mover", "movers"):
        try:
            from src.tracking.catalyst_ledger import db_path as _cat_db

            conn = sqlite3.connect(f"file:{_cat_db()}?mode=ro", uri=True, timeout=5)
            for t, d, dr, mv, cat in conn.execute(
                    "SELECT ticker, date, dir, move_pct, catalyst FROM mover WHERE date >= date('now', ?) "
                    "ORDER BY abs(move_pct) DESC LIMIT ?", (f"-{days} days", cap)):
                lines.append(f"- MOVER [INFO] {t} {d}: {dr} {mv:+.1f}% over 5 bars; catalyst: {cat or 'none known'}")
            conn.close()
        except Exception as e:
            logger.debug(f"Mover signals unavailable: {e}")
    if not lines:
        return ""
    suffix = (f", posture={posture_clean}" if posture_clean != "all" else "") + (", IN_ZONE only" if in_zone_only else "")
    return ("### 🔭 TODAY'S SCANNER SIGNALS (deterministic, open, last "
            f"{days} days{suffix})\nMEASURED = forward/replay evidence behind the lane. UNMEASURED = in-sample only, watch "
            "and size small. MOVER = information, never an entry. IN_ZONE = last stored spot inside the entry band; "
            "verify with get_realtime_quote before acting.\n" + "\n".join(lines))


_DAILY_OVERVIEW_CACHE: Dict[str, Tuple[float, Tuple[str, List[str]]]] = {}

def _build_daily_overview_context(date_str: Optional[str] = None, question: str = "") -> Tuple[str, List[str]]:
    """
    Assembles a high-level executive briefing and desk overview of:
    1. Active research date discovery (resolving requested date vs latest research run).
    2. Deep research pipeline jobs run today/recently (completed/running tickers).
    3. Senior PM arbitration directives & theses (verdict, conviction, entry zone, stops, targets, options structure, invalidation rule, and judge's conflict resolution).
    4. Active watchlist & trigger states (IN_ZONE, STALKING, IN_TRADE, TARGET_HIT, INVALIDATED).
    5. Open positions and portfolio status (side, entry, spot, P&L, status).
    6. Market benchmark indices & volatility regime (SPY, QQQ, IWM, VIX).
    7. Synthesized desk gameplan: what was run, what was learned, and what we should do today.
    """
    now_ts = time.time()
    cache_key = f"{date_str or 'latest'}"
    if cache_key in _DAILY_OVERVIEW_CACHE:
        cached_ts, cached_val = _DAILY_OVERVIEW_CACHE[cache_key]
        if now_ts - cached_ts < 90.0:
            return cached_val[0], list(cached_val[1])

    parts = []
    today_tickers: List[str] = []
    
    calendar_today = datetime.now(ZoneInfo("America/Denver")).strftime("%Y-%m-%d")
    rep_root = config.BASE_DIR / "reports"
    raw_root = config.BASE_DIR / "data" / "raw"
    all_dates = []
    if rep_root.exists():
        all_dates = sorted([d.name for d in rep_root.glob("202*") if d.is_dir() and any(d.glob("*_summary.md"))], reverse=True)
    
    # Resolve active research date
    if date_str and (rep_root / date_str).exists() and any((rep_root / date_str).glob("*_summary.md")):
        active_date = date_str
    elif all_dates:
        active_date = all_dates[0]
    else:
        active_date = date_str or calendar_today

    date_header = f"Research Date: {active_date}"
    if active_date != calendar_today:
        date_header += f" (Calendar Today: {calendar_today})"
        
    parts.append(f"# 🏛️ INSTITUTIONAL DAILY RESEARCH BRIEFING & DESK OVERVIEW\n**{date_header}**")


    if active_date != calendar_today:
        now_mt = datetime.now(ZoneInfo("America/Denver"))
        now_et = datetime.now(ZoneInfo("America/New_York"))
        now_str = now_mt.strftime("%A, %b %d, %Y %I:%M %p MT") + f" ({now_et.strftime('%I:%M %p ET')})"
        interim_lines = [
            f"> 🚨 **TEMPORAL BRIDGE**: Underlying research reports below were compiled on **{active_date}**, but current market time is **{now_str}**.",
            "> Do NOT speak of events that were scheduled between that research date and today as upcoming (e.g. NFP on Sep 4 was released this morning at 8:30 AM ET).",
            f"> The desk is currently executing live trading off the {active_date} baseline with real-time level retests and trigger surveillance."
        ]
        parts.append("\n".join(interim_lines))

    # Pre-populate cached prices from SQLite watch_targets and positions.json for instant resolution
    cached_prices: Dict[str, float] = {}
    try:
        with _get_db() as conn:
            c = conn.cursor()
            for r in c.execute("SELECT ticker, last_price FROM watch_targets WHERE last_price IS NOT NULL").fetchall():
                try:
                    if r["last_price"]:
                        cached_prices[r["ticker"].upper()] = float(r["last_price"])
                except Exception:
                    pass
    except Exception:
        pass

    try:
        pos_file = config.BASE_DIR / "data" / "positions.json"
        if pos_file.exists():
            with open(pos_file, "r", encoding="utf-8") as pf:
                pos_data = json.load(pf)
                pos_dict = pos_data.get("positions", pos_data) if isinstance(pos_data, dict) else {}
                for sym, p in pos_dict.items():
                    if isinstance(p, dict) and p.get("last_price"):
                        try:
                            cached_prices[sym.upper()] = float(p["last_price"])
                        except Exception:
                            pass
    except Exception:
        pass

    # 1. Pipeline Execution & Jobs Run Today
    try:
        with _get_db() as conn:
            c = conn.cursor()
            jobs = c.execute(
                "SELECT ticker, mode, status, started_at, completed_at FROM active_research_jobs "
                "WHERE started_at LIKE ? OR started_at LIKE ? OR started_at >= datetime('now', '-24 hours') "
                "ORDER BY rowid DESC LIMIT 15",
                (f"{calendar_today}%", f"{active_date}%")
            ).fetchall()
            
            if jobs:
                job_lines = []
                seen_jobs = set()
                for j in jobs:
                    sym = (j["ticker"] or "").upper()
                    st = j["status"]
                    mode = (j["mode"] or "full").upper()
                    key = f"{sym}_{st}_{mode}"
                    if key in seen_jobs:
                        continue
                    seen_jobs.add(key)
                    if sym and sym not in today_tickers:
                        today_tickers.append(sym)
                    
                    time_info = ""
                    if j["started_at"]:
                        try:
                            t_str = j["started_at"].split("T")[1][:5] if "T" in j["started_at"] else j["started_at"][-8:-3]
                            time_info = f" at {t_str} UTC"
                        except Exception:
                            pass
                    job_lines.append(f"• **{sym}**: {mode} research pipeline — status: **{st}**{time_info}")
                if job_lines:
                    parts.append("### ⚙️ RESEARCH PIPELINES RUN TODAY:\n" + "\n".join(job_lines))
    except Exception as je:
        logger.debug(f"Error querying research jobs: {je}")

    # Screener manifests only. survivors.json is the research queue (watch_runaway rows);
    # presenting it as screener output is how chat reported 196 queue names as candidates.
    try:
        raw_date_dir = config.BASE_DIR / "data" / "raw" / active_date
        long_file = raw_date_dir / "schwab_survivors.json"
        short_file = raw_date_dir / "short_survivors.json"
        queue_file = raw_date_dir / "survivors.json"
        surv_rows = []
        for fpath, side_label in ((long_file, "LONG"), (short_file, "SHORT")):
            if not fpath.exists():
                continue
            try:
                s_data = json.loads(fpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(s_data, list):
                continue
            for s in s_data:
                if not isinstance(s, dict):
                    continue
                sym = (s.get("Symbol") or s.get("Ticker") or "").upper()
                if not sym:
                    continue
                if sym not in today_tickers:
                    today_tickers.append(sym)
                setup = s.get("screener_setup") or s.get("lane") or "Screener Candidate"
                notes = []
                if s.get("pb_funnel"):
                    notes.append("PB")
                if s.get("is_extreme_reversal") or (s.get("rev_zone_long") or 0) > 0:
                    notes.append(f"Z{int(s.get('rev_zone_long') or 0)}")
                if s.get("nr7"):
                    notes.append("NR7")
                if s.get("priority_score") is not None:
                    try:
                        notes.append(f"Score {float(s['priority_score']):.0f}")
                    except (ValueError, TypeError):
                        pass
                note_str = f" ({', '.join(notes)})" if notes else ""
                surv_rows.append(f"• **${sym}** [{side_label}]: {setup}{note_str}")

        if surv_rows:
            parts.append(f"### 📋 SCHWAB 1000 SCREENER MANIFEST ({active_date}):\n" + "\n".join(surv_rows))
        else:
            try:
                from src.screener.continuous_screener_daemon import get_continuous_screener_status
                _st = get_continuous_screener_status() or {}
                _last = _st.get("last_scan_time") or "never"
                _status = _st.get("last_status") or "unknown"
            except Exception:
                _last, _status = "never", "unknown"
            parts.append(
                f"### 📋 SCHWAB 1000 SCREENER MANIFEST ({active_date}):\n"
                f"• No schwab_survivors.json / short_survivors.json for this date. "
                f"Continuous screener last_scan={_last}, status={_status}. "
                f"This is NOT a zero-candidate scan; no scan has run."
            )

        # The research queue is separate and must never be labeled as screener output.
        queue_syms = []
        if queue_file.exists():
            try:
                q_data = json.loads(queue_file.read_text(encoding="utf-8"))
                if isinstance(q_data, list):
                    for q in q_data:
                        if not isinstance(q, dict):
                            continue
                        if str(q.get("source") or "") in ("schwab_pre_move_scan", "schwab_short_scan"):
                            continue
                        sym = (q.get("Symbol") or q.get("Ticker") or "").upper()
                        if sym:
                            queue_syms.append(sym)
            except Exception:
                pass
        if queue_syms:
            uniq = list(dict.fromkeys(queue_syms))
            parts.append(
                f"### 🗂️ RESEARCH QUEUE — NOT SCREENER CANDIDATES ({active_date}):\n"
                f"• {len(uniq)} rows queued by watch_runaway / mover lanes "
                f"(e.g. {', '.join(uniq[:12])}{'…' if len(uniq) > 12 else ''}).\n"
                f"• watch_runaway = a name that reached T1 without a fill and needs its levels refreshed. "
                f"Do NOT present these as entry candidates or as a screener run."
            )
    except Exception as e_surv:
        logger.debug(f"Error loading screener survivors in overview: {e_surv}")

    # 2. Senior PM Arbitration Directives & Theses
    try:
        rep_dir = rep_root / active_date
        if rep_dir.exists():
            arb_files = sorted(list(rep_dir.glob("*_arbitration.md")))[:8]
            dossier_lines = []
            for af in arb_files:
                sym = af.name.replace("_arbitration.md", "").upper()
                if sym not in today_tickers:
                    today_tickers.append(sym)
                
                txt = af.read_text(encoding="utf-8")
                
                # Extract watch_levels json
                wl = {}
                m_wl = re.search(r"```json:watch_levels\s*(\{.*?\})\s*```", txt, re.DOTALL)
                if m_wl:
                    try:
                        wl = json.loads(m_wl.group(1))
                    except Exception:
                        pass
                if not wl:
                    for cand_p in [
                        raw_root / active_date / sym / f"{sym}_watch_levels.json",
                        config.BASE_DIR / "data" / "triage" / active_date / "_DEEP_RESEARCH" / sym / f"{sym}_watch_levels.json",
                        config.BASE_DIR / "data" / "triage" / active_date / "force" / sym / f"{sym}_watch_levels.json",
                    ]:
                        if cand_p.exists():
                            try:
                                wl = json.loads(cand_p.read_text(encoding="utf-8"))
                                break
                            except Exception:
                                pass
                
                # Extract verdict & conviction
                verdict = wl.get("verdict")
                conviction = wl.get("conviction")
                if not verdict or verdict == "ANALYZED":
                    vm = re.search(r"(?:Final Verdict|\*\*Ruling|\*\*Verdict):\*?\*?\s*([A-Za-z_]+(?:\s*\([^\)]+\))?)", txt, re.IGNORECASE)
                    if vm:
                        verdict = vm.group(1).strip()
                    else:
                        verdict = "STALK"
                if conviction is None:
                    cm = re.search(r"Conviction:\s*(\d+)/10", txt, re.IGNORECASE)
                    conviction = int(cm.group(1)) if cm else None

                # Cached spot price
                spot_price = cached_prices.get(sym)
                spot_str = f" | Current Spot: **${spot_price:.2f}**" if spot_price else ""
                shares_plan = wl.get("shares_plan") or {}
                options_plan = wl.get("options_plan") or {}

                # Extract Judge's Ruling / Conflict Resolution
                ruling_snippet = ""
                r_match = re.search(r"## ⚖️ THE JUDGE'S FINAL RULING\s*(.*?)(?=## 🎯|\Z)", txt, re.DOTALL)
                if r_match:
                    clean_r = " ".join(r_match.group(1).split())
                    ruling_snippet = clean_r[:420] + ("..." if len(clean_r) > 420 else "")

                # Extract The ONE Thing Invalidation
                invalidation_snippet = ""
                inv_match = re.search(r"\*\*The ONE Thing Invalidation:\*\*\s*(.*?)(?=\n\n|\Z|```)", txt, re.DOTALL)
                if inv_match:
                    invalidation_snippet = " ".join(inv_match.group(1).split())[:200]
                elif wl.get("invalidation_condition"):
                    invalidation_snippet = wl["invalidation_condition"]

                # D1: gate result → lane → MEASURED/UNMEASURED comes first; conviction is a
                # trailing label only and never a ranking key. A missing conviction is
                # reported as unmeasured, never defaulted to a fabricated 5.
                lane = wl.get("setup_lane") or "UNMEASURED_LANE"
                lane_tag = "MEASURED" if lane in {"CODE20", "RR_SETUP", "RSI2"} else "UNMEASURED"
                card = [f"#### 📌 **{sym}** — Verdict: **{verdict}** | Lane: {lane} [{lane_tag}]{spot_str}"]
                
                if shares_plan:
                    ez_l = shares_plan.get("entry_zone_low")
                    ez_h = shares_plan.get("entry_zone_high")
                    stop = shares_plan.get("tactical_stop")
                    t1 = shares_plan.get("target_1")
                    t2 = shares_plan.get("target_2")
                    card.append(f"  - **Shares Tactical Plan:** Limit Entry Zone: **${ez_l} – ${ez_h}** | Stop: **${stop}** | Target 1: **${t1}** | Target 2: **${t2}**")
                
                if options_plan:
                    opt_sum = options_plan.get("summary") or options_plan.get("structure")
                    opt_exp = options_plan.get("expiration")
                    opt_long = options_plan.get("long_strike")
                    opt_short = options_plan.get("short_strike")
                    opt_debit = options_plan.get("target_debit")
                    opt_str = f"  - **Options Vehicle:** {opt_sum}"
                    if opt_exp and opt_long and opt_short:
                        opt_str += f" (Exp: {opt_exp}, {opt_long}/{opt_short} spread, target debit: <${opt_debit})"
                    card.append(opt_str)

                if invalidation_snippet:
                    card.append(f"  - **The ONE Thing Invalidation:** {invalidation_snippet}")

                if ruling_snippet:
                    card.append(f"  - **Judicial Ruling & Conflict Resolution:** {ruling_snippet}")

                desk_scenarios = wl.get("scenarios") or []
                if desk_scenarios and isinstance(desk_scenarios, list):
                    sc_lines = []
                    for sc in desk_scenarios:
                        if not isinstance(sc, dict):
                            continue
                        sc_k = sc.get("kind", "SCENARIO")
                        sc_trig = sc.get("trigger")
                        sc_stop = sc.get("stop")
                        sc_tgt = sc.get("target")
                        sc_odds = f"{sc.get('p_touch_pct')}% odds in ~{sc.get('median_sessions_to_touch')}d" if sc.get("p_touch_pct") is not None else ""
                        sc_lines.append(f"    • [{sc_k}] Trig: **${sc_trig}** | Stop: **${sc_stop}** | T1: **${sc_tgt}** ({sc_odds})")
                    if sc_lines:
                        card.append("  - **Conditional Modeled Scenarios (What-If):**\n" + "\n".join(sc_lines))

                conviction_str = (
                    "unmeasured (no card score)" if conviction is None
                    else f"{conviction}/10 — label only, never a ranking key"
                )
                card.append(f"  - **Conviction:** {conviction_str}")

                dossier_lines.append("\n".join(card))

            if dossier_lines:
                parts.append(f"### ⚖️ SENIOR PM ARBITRATION DIRECTIVES & TACTICAL THESES ({active_date}):\n" + "\n\n".join(dossier_lines))

            # 2a. PRIOR PLAN OUTCOMES for the desk's tickers — what each stored plan's levels
            # actually did (crossed / when / held on close) plus the live-price judgment.
            # Bounded to the desk's first tickers: each block costs a daily+intraday bars read.
            try:
                from src.tracking.plan_outcome import build_prior_plan_outcome, plan_outcome_markdown
                from concurrent.futures import ThreadPoolExecutor

                ppo_blocks = []
                target_syms = [str(s).upper() for s in today_tickers[:6] if s and str(s).isalpha()]
                if target_syms:
                    def _get_ppo(sym_str):
                        try:
                            outcome = build_prior_plan_outcome(sym_str, as_of=active_date)
                            block = plan_outcome_markdown(outcome)
                            if "PRIOR PLAN OUTCOME" in block and "unavailable" not in block.split("\n")[1].lower():
                                return block
                        except Exception:
                            return None
                        return None

                    ex = ThreadPoolExecutor(max_workers=min(len(target_syms), 4))
                    try:
                        futures = [ex.submit(_get_ppo, s) for s in target_syms[:4]]
                        import concurrent.futures
                        done, _ = concurrent.futures.wait(futures, timeout=1.5)
                        for f in done:
                            try:
                                b = f.result()
                                if b:
                                    ppo_blocks.append(b)
                            except Exception:
                                pass
                    finally:
                        ex.shutdown(wait=False, cancel_futures=True)

                if ppo_blocks:
                    parts.append(
                        "### 📐 PRIOR PLAN OUTCOMES (what the stored plans' levels actually did):\n"
                        + "\n\n".join(ppo_blocks)
                        + "\n\n⚠️ These are facts about LEVELS, not the spot price. Never tell the user a "
                        "breakout did or did not happen from the spot price alone — use these blocks or "
                        "the get_prior_plan_outcome tool."
                    )
            except Exception as ppo_e:
                logger.debug(f"prior plan outcomes for chat context unavailable: {ppo_e}")
    except Exception as de:
        logger.debug(f"Error parsing arbitration dossiers: {de}")

    # 2b. Local Research & Triage Dossiers (tickers with local triage or consolidated data)
    try:
        from src.ui.routes.research import _build_local_research_dossier
        cand_syms = set()
        for cand_dir in [raw_root / active_date, config.BASE_DIR / "data" / "triage" / active_date]:
            if cand_dir.exists():
                for sub in cand_dir.iterdir():
                    if sub.is_dir() and sub.name.isupper() and len(sub.name) <= 5:
                        cand_syms.add(sub.name)
        cons_f = raw_root / active_date / "consolidate" / "consolidated_results.json"
        if cons_f.exists():
            try:
                with open(cons_f, "r", encoding="utf-8") as cf:
                    cr_obj = json.load(cf)
                    if isinstance(cr_obj, dict):
                        cand_syms.update([k.upper() for k in cr_obj.keys() if len(k) <= 5])
            except Exception:
                pass

        already_covered = set(today_tickers)
        local_lines = []
        cand_uncovered = [s for s in sorted(list(cand_syms)) if s not in already_covered][:4]
        for s_cand in cand_uncovered:
            l_md, l_wl = _build_local_research_dossier(active_date, s_cand, fetch_live_price=False)
            if l_wl:
                if s_cand not in today_tickers:
                    today_tickers.append(s_cand)
                s_card = [
                    f"• **{s_cand}** ({active_date} · Local Research Dossier) — Decision: **{l_wl.get('verdict', 'WATCH')}** | Conviction: **{l_wl.get('conviction', '--')}/10**",
                ]
                sp = l_wl.get("shares_plan") or {}
                ez_l, ez_h = sp.get("entry_zone_low"), sp.get("entry_zone_high")
                if ez_l is not None and ez_h is not None:
                    try:
                        s_card.append(f"  - **Entry Zone:** ${float(ez_l):.2f} – ${float(ez_h):.2f}")
                    except (ValueError, TypeError):
                        pass
                if sp.get("tactical_stop") is not None:
                    try:
                        s_card.append(f"  - **Tactical Stop:** ${float(sp['tactical_stop']):.2f}")
                    except (ValueError, TypeError):
                        pass
                if sp.get("target_1") is not None:
                    try:
                        s_card.append(f"  - **Target 1:** ${float(sp['target_1']):.2f}")
                    except (ValueError, TypeError):
                        pass
                op = l_wl.get("options_plan") or {}
                if op.get("structure"):
                    s_card.append(f"  - **Structure:** {op['structure']}")
                local_lines.append("\n".join(s_card))
        if local_lines:
            parts.append(f"### 📑 LOCAL RESEARCH & TRIAGE DOSSIERS ({active_date}):\n" + "\n\n".join(local_lines))
    except Exception as lde:
        logger.debug(f"Error compiling local dossiers in daily overview: {lde}")

    # 3. Active Watchlist & Tactical Triggers
    try:
        with _get_db() as conn:
            c = conn.cursor()
            # No UNRESEARCHED placeholders: the copilot gets the same ledger the watchlist shows,
            # not 844 rows that exist only to reserve a constituent slot. They also pollute the
            # `today_tickers` accumulator below, which feeds "what did we study today". Same
            # predicate the watchlist read and the placeholder migration use.
            w_rows = c.execute(
                "SELECT ticker, date, verdict, status, entry_zone_low, entry_zone_high, tactical_stop, target_1, last_price, distance_to_entry_pct "
                "FROM watch_targets "
                f"WHERE NOT ({placeholder_rows_sql(active_only=True)}) "
                "ORDER BY "
                "CASE status WHEN 'IN_ZONE' THEN 1 WHEN 'IN_TRADE' THEN 2 WHEN 'STALKING' THEN 3 ELSE 4 END, "
                "distance_to_entry_pct ASC"
            ).fetchall()

            if w_rows:
                in_zone = []
                in_trade = []
                stalking = []
                other_targets = []
                for r in w_rows:
                    sym = r["ticker"]
                    if sym not in today_tickers:
                        today_tickers.append(sym)
                    st = r["status"]
                    dist = r["distance_to_entry_pct"]
                    dist_str = f" ({dist:+.1f}% to entry)" if dist is not None else ""
                    last_p = f"Spot: ${r['last_price']:.2f}" if r["last_price"] else ""
                    line = f"• **{sym}** [{st}]{dist_str} — {last_p} | Entry: ${r['entry_zone_low']}–${r['entry_zone_high']} | Stop: ${r['tactical_stop']} | T1: ${r['target_1']}"
                    
                    if st == "IN_ZONE":
                        in_zone.append(line)
                    elif st == "IN_TRADE":
                        in_trade.append(line)
                    elif st == "STALKING":
                        stalking.append(line)
                    else:
                        other_targets.append(f"• **{sym}** [{st}] — Entry: ${r['entry_zone_low']}–${r['entry_zone_high']}")

                watch_sections = []
                if in_zone:
                    watch_sections.append("🎯 **IN ZONE (Actionable Trigger Ready):**\n" + "\n".join(in_zone))
                if in_trade:
                    watch_sections.append("🚀 **IN TRADE (Active Positions Working):**\n" + "\n".join(in_trade))
                if stalking:
                    watch_sections.append("⏳ **STALKING (Awaiting Pullback / Limit Fill):**\n" + "\n".join(stalking))
                if other_targets:
                    watch_sections.append("🏁 **TARGET HIT / INVALIDATED:**\n" + "\n".join(other_targets))

                parts.append("### 🎯 ACTIVE WATCHLIST & TACTICAL TRIGGERS (Live SQLite Tracking):\n" + "\n\n".join(watch_sections))

                # Canonical Actionable Gate Summary & Closest to Gate
                try:
                    s_rows = c.execute("""
                        SELECT ticker, gate_status, verdict, COALESCE(live_spot, spot_at_signal) as last_price, action_long, signal_pack, fade, atr_at_signal, ext_z, rr_at_market_at_signal, notes
                        FROM suggestions
                        WHERE date >= date('now', '-21 days')
                        ORDER BY id DESC
                    """).fetchall()
                    from src.logic.actionable_gate import is_actionable, gate_inputs_from_datawindow
                    act_now = []
                    closest_list = []
                    for sr in s_rows:
                        s_ticker = sr["ticker"].upper()
                        dw_map = {
                            "long_in_zone": 1.0 if (sr["gate_status"] in ("IN_ZONE", "IN_TRADE") or sr["verdict"] in ("IN_ZONE", "IN_TRADE")) else 0.0,
                            "long_rr_at_market": sr["rr_at_market_at_signal"],
                            "atr14": sr["atr_at_signal"],
                            "price": sr["last_price"],
                            "signal_pack": sr["signal_pack"],
                            "fade_long": sr["fade"],
                            "action_long": sr["action_long"],
                            "ext_z_self": sr["ext_z"],
                        }
                        g_in = gate_inputs_from_datawindow(dw_map)
                        is_a, g_fails = is_actionable(g_in, {"side": "long", "entry": sr["last_price"]})
                        if is_a and s_ticker not in act_now:
                            act_now.append(s_ticker)
                        elif len(g_fails) == 1 and not any(c.startswith(f"• **{s_ticker}**") for c in closest_list):
                            closest_list.append(f"• **{s_ticker}**: Missing condition -> `{g_fails[0]}`")

                    gate_summary_lines = []
                    if act_now:
                        gate_summary_lines.append(f"🟢 **Actionable Now (Passes All Gate Criteria):** {', '.join(act_now)}")
                    else:
                        gate_summary_lines.append("🟢 **Actionable Now:** None currently passing all 8 gate conditions.")
                    if closest_list:
                        gate_summary_lines.append("⏳ **Closest to Gate (Missing Exactly 1 Condition):**\n" + "\n".join(closest_list[:8]))

                    parts.append("### ⚡ CANONICAL ACTIONABLE GATE STATE (Desk Overview):\n" + "\n\n".join(gate_summary_lines))
                except Exception as gse:
                    logger.debug(f"Gate summary error in copilot context: {gse}")
    except Exception as we:
        logger.debug(f"Error querying watch targets: {we}")

    # 4. Open Positions & Portfolio State (data/positions.json)
    try:
        pos_file = config.BASE_DIR / "data" / "positions.json"
        if pos_file.exists():
            pos_dict = json.loads(pos_file.read_text(encoding="utf-8"))
            if pos_dict:
                pos_lines = []
                for sym, p in pos_dict.items():
                    side = (p.get("side") or "LONG").upper()
                    entry = float(p.get("entry_price") or p.get("alert_price") or 0.0)
                    spot = float(p.get("current_price") or p.get("last_price") or entry)
                    pnl = 0.0
                    if entry > 0:
                        pnl = ((spot - entry) / entry * 100) if side == "LONG" else ((entry - spot) / entry * 100)
                    raw_a = p.get("raw_alert") or {}
                    plan = raw_a.get("plan") or (f"Entry: ${entry:.2f}" if entry else "")
                    wrong_if = raw_a.get("wrong_if") or ""
                    opened = (p.get("opened_at") or "")[11:19] or "Active"
                    line = f"• **${sym}** ({side}) | Entry: **${entry:.2f}** | Spot: **${spot:.2f}** | P&L: **{pnl:+.2f}%** | Opened: {opened}"
                    stop_val = p.get("stop")
                    target_val = p.get("target")
                    if stop_val:
                        line += f" | Stop: ${float(stop_val):.2f}"
                    if target_val:
                        line += f" | Target: ${float(target_val):.2f}"
                    if plan:
                        line += f"\n  - Plan: {plan}"
                    if wrong_if:
                        line += f" | Invalidation: {wrong_if}"
                    pos_lines.append(line)
                parts.append(f"### 💼 ACTIVE INTRADAY OPEN POSITIONS ({len(pos_lines)} open positions in data/positions.json):\n" + "\n\n".join(pos_lines))
    except Exception as pe:
        logger.debug(f"Error loading positions.json in overview: {pe}")

    # 4b. Live Schwab Brokerage Portfolio & Wealth Analysis (data/schwab_portfolio.db)
    try:
        from src.tracking.schwab_portfolio_manager import get_portfolio_analysis, get_portfolio_summary
        port_analysis = get_portfolio_analysis(allow_sync=False)
        port_summary = get_portfolio_summary()
        tot_val = float(port_summary.get("total_liquidation_value") or 0.0)
        tot_cash = float(port_summary.get("total_cash_balance") or 0.0)
        day_pnl = float(port_summary.get("total_day_pnl") or 0.0)
        day_pnl_pct = float(port_summary.get("total_day_pnl_pct") or 0.0)
        unreal_pnl = float(port_summary.get("total_unrealized_pnl") or 0.0)
        unreal_pnl_pct = float(port_summary.get("total_unrealized_pnl_pct") or 0.0)

        briefing = port_analysis.get("briefing", {})
        what_happened = briefing.get("what_happened", "")
        what_is_happening = briefing.get("what_is_happening", "")

        holdings = port_analysis.get("positions_by_symbol", [])
        top_holdings = holdings[:10]
        sentinel = port_analysis.get("sentinel", {})

        rt = port_analysis.get("realtime", {})
        earlier_val = rt.get("earlier_baseline_value", 182714.27)
        earlier_day_pnl = rt.get("earlier_day_pnl", -679.50)
        earlier_date = rt.get("earlier_baseline_date", "Prior Session")
        turnaround = rt.get("turnaround_gain", 0.0)

        p_lines = [
            f"### 💼 USER'S LIVE REAL-TIME SCHWAB PORTFOLIO & WEALTH CONTEXT (STREAMING):",
            f"• **CURRENT REAL-TIME LIQUIDATION VALUE**: **${tot_val:,.2f}** (vs Earlier Baseline: ${earlier_val:,.2f} on {earlier_date})",
            f"• **TODAY'S REAL-TIME NET DAY P&L**: **${day_pnl:+,.2f} ({day_pnl_pct:+.2f}%)** (Rebound of +${turnaround:,.2f} vs earlier session dip of ${earlier_day_pnl:+,.2f})",
            f"• **CUMULATIVE UNREALIZED P&L**: **${unreal_pnl:+,.2f} ({unreal_pnl_pct:+.2f}%)**",
            f"• **LIQUID CASH & DRY POWDER**: Cash: **${tot_cash:,.2f}** | SWVXX (5% Yield Fund): **${port_analysis.get('performance', {}).get('swvxx_money_market', 14643):,.2f}**",
            "",
            f"🎙️ **EXECUTIVE PERFORMANCE ATTRIBUTION (WHAT HAPPENED TODAY)**:\n{what_happened}",
            "",
            f"🔭 **MACRO & RISK POSTURE (WHAT IS HAPPENING RIGHT NOW)**:\n{what_is_happening}",
            "",
            "📊 **TOP DEDUPLICATED PORTFOLIO HOLDINGS (EARLIER VS REAL-TIME NOW)**:"
        ]
        for h in top_holdings:
            sym_h = h.get("symbol")
            mv_h = h.get("market_value", 0.0)
            pct_port = (mv_h / tot_val * 100.0) if tot_val > 0 else 0.0
            dp_h = h.get("day_pnl", 0.0)
            up_h = h.get("unrealized_pnl", 0.0)
            u_pct_h = h.get("unrealized_pnl_pct", 0.0)
            acct_badge = h.get("account", "")
            earlier_p = h.get("earlier_price")
            curr_p = h.get("current_price")
            px_info = f" | Price: ${earlier_p:.2f} -> ${curr_p:.2f}" if (earlier_p and curr_p and earlier_p > 0) else ""
            p_lines.append(
                f"• **{sym_h}** ({h.get('asset_type', 'EQUITY')}{f' | {acct_badge}' if acct_badge else ''}{px_info}): "
                f"Market Value: **${mv_h:,.2f}** ({pct_port:.1f}% of assets) | Today: **${dp_h:+,.2f}** | Unrealized Gain: **${up_h:+,.2f} ({u_pct_h:+.1f}%)**"
            )

        if sentinel and sentinel.get("has_violent_drop"):
            p_lines.append("\n🚨 **ACTIVE SENTINEL RISK ALERTS**:")
            for vd in sentinel.get("violent_drops", []):
                p_lines.append(f"• ⚠️ {vd.get('message')}")
            for bn in sentinel.get("breaking_news", []):
                p_lines.append(f"• 📰 {bn.get('symbol')}: {bn.get('headline')}")
        else:
            p_lines.append("\n🛡️ **SENTINEL STATUS**: Normal Volatility Bands. No severe price shocks or flash crashes detected in your portfolio.")

        parts.append("\n".join(p_lines))
    except Exception as se:
        logger.debug(f"Error loading Schwab portfolio in copilot overview: {se}")

    # 5. Live Benchmark Quotes & Volatility
    try:
        benchmarks = []
        for b_sym in ["SPY", "QQQ", "IWM", "VIX"]:
            bp = cached_prices.get(b_sym)
            if bp:
                benchmarks.append(f"{b_sym}: ${bp:.2f}")
        if benchmarks:
            parts.append(f"### 🌐 LIVE MARKET BENCHMARKS & VOLATILITY REGIME:\n" + " | ".join(benchmarks))
    except Exception:
        pass

    overview_text = "\n\n".join(parts) if parts else ""
    _DAILY_OVERVIEW_CACHE[cache_key] = (now_ts, (overview_text, list(today_tickers)))
    return overview_text, today_tickers



def _build_copilot_context_and_tools(question: str, explicit_ticker: str = None, date_str: str = None, history: list = None, session_id: str = None, board_context: str = None):
    """
    Executes live data tools and assembles complete quantitative context for Copilot:
    1. Triggers background TradingView scrape if requested in prompt.
    2. Builds daily executive research briefing and desk overview (runs today, PM arbitration, watchlist triggers, open positions).
    3. Fetches multi-tier real-time price quotes (Alpaca / Tastytrade / yfinance) for ALL mentioned tickers.
    4. Fetches live options chains + Tastytrade market metrics (IV Rank, HV, Greeks).
    5. Fetches official SEC EDGAR regulatory filings and balance sheet metrics.
    6. Sandboxed verified Python execution for quantitative analytics (ATRs, Monte Carlo, HV20).
    7. Gathers Senior PM judicial arbitration, Model A synthesis, Model B independent, and watch levels.
    8. Injects chronological bridge of live tape & events that occurred PAST the prior chat / research date.
    9. Injects active board/screen telemetry (exact table rows, active tab, highlighted selection).
    """
    ticker_meta = _detect_ticker_metadata(question, explicit_ticker, history=history)
    detected_tickers = ticker_meta["tickers"]
    has_specific_ticker = any(t for t in detected_tickers if t not in ("GENERAL", "AUTO", "NONE", "ALL", ""))
    primary_ticker = detected_tickers[0] if has_specific_ticker else "GENERAL"
    is_explicit = ticker_meta["is_explicit"]
    match_type = ticker_meta.get("match_type", "none")
    company_name = ticker_meta["company_name"]

    now_mt = datetime.now(ZoneInfo("America/Denver"))
    now_et = datetime.now(ZoneInfo("America/New_York"))
    calendar_today = now_mt.strftime("%Y-%m-%d")
    now_str = now_mt.strftime("%A, %b %d, %Y %I:%M %p MT")
    now_et_str = now_et.strftime("%I:%M %p ET")

    if not date_str:
        date_str = calendar_today

    dossier_date = date_str
    if has_specific_ticker and (not explicit_ticker or date_str == calendar_today):
        discovered_date = _get_latest_research_date_for_ticker(primary_ticker)
        if discovered_date:
            dossier_date = discovered_date

    is_prior = (dossier_date < calendar_today)
    try:
        elapsed_days = (datetime.strptime(calendar_today, "%Y-%m-%d") - datetime.strptime(dossier_date, "%Y-%m-%d")).days if is_prior else 0
    except Exception:
        elapsed_days = 1 if is_prior else 0
    elapsed_days_str = f"{elapsed_days} calendar day(s) ago" if elapsed_days > 1 else ("yesterday" if elapsed_days == 1 else "today")

    context_parts = []

    # 0. Always-on screener freshness + open scanner signals. These are cheap and are the
    # first thing a "what should I buy" question needs; the heavy daily overview stays gated.
    try:
        screener_status_text = _build_screener_status_context(date_str)
        if screener_status_text:
            context_parts.append(screener_status_text)
    except Exception as se:
        logger.debug(f"Screener status context unavailable: {se}")
    try:
        scanner_text = _build_scanner_signals_context()
        if scanner_text:
            context_parts.append(scanner_text)
    except Exception as se:
        logger.debug(f"Scanner signals context unavailable: {se}")

    # 0a. Active Screen / Board Telemetry (User's Currently Visible View / Selection)
    if board_context and board_context.strip():
        context_parts.append(
            f"### 📋 USER'S ACTIVE BOARD / SCREEN TELEMETRY (What the User Sees on Screen Right Now):\n"
            f"> 💡 The user is actively viewing this exact data table or screen slice on their dashboard right now. "
            f"Ground your analysis in this visible data:\n\n"
            f"{board_context.strip()}"
        )

    has_explicit_dossier = bool(explicit_ticker and explicit_ticker.strip().upper() not in ("GENERAL", "AUTO", "NONE", "ALL", ""))

    # 0a-ii. Complete live Schwab portfolio dossier (every holding, option leg, and recent fill).
    # Injected whenever the user asks about their portfolio/holdings/trades OR is actively
    # viewing the Portfolio desk (board telemetry carries the live roster from the browser).
    board_is_portfolio = bool(board_context and any(m in board_context for m in _BOARD_PORTFOLIO_MARKERS))
    cc_intent = bool(_CC_INTENT_RE.search(question or ""))
    explicit_whole_book = bool(_EXPLICIT_WHOLE_BOOK_RE.search(question or ""))
    portfolio_intent = board_is_portfolio or explicit_whole_book or (
        not has_explicit_dossier and (cc_intent or bool(_PORTFOLIO_INTENT_RE.search(question or "")))
    )
    held_cc_syms: List[str] = []
    if has_specific_ticker and not explicit_whole_book and not board_is_portfolio:
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map

            _hm_chk = get_held_equity_map() or {}
            for _s in [t for t in detected_tickers[:3] if t and t not in ("GENERAL", "AUTO", "NONE", "ALL", "")]:
                _h_s = _hm_chk.get(_s) or {}
                if int(_h_s.get("deliverable_cc_lots") or 0) >= 1 or int(_h_s.get("pmcc_lots") or 0) >= 1:
                    held_cc_syms.append(_s)
        except Exception:
            held_cc_syms = []

    if (has_explicit_dossier or has_specific_ticker) and (cc_intent or held_cc_syms) and not explicit_whole_book and not board_is_portfolio:
        # Single-stock evaluation (from /research/<TICKER>, /today 💬, or /watchlist 💬):
        # whenever CC intent fires OR the user holds >=100 shares of the ticker, inject its full live CC/Collar/Ratio menu!
        cc_syms = (
            [t for t in detected_tickers[:3] if t and t not in ("GENERAL", "AUTO", "NONE", "ALL", "")]
            if cc_intent
            else held_cc_syms
        ) or [primary_ticker]
        for cc_sym in cc_syms:
            try:
                single_cc_card = _build_covered_call_book_context(
                    include_live_chains=True,
                    focus_ticker=cc_sym,
                    single_ticker_only=True,
                )
                if single_cc_card:
                    context_parts.append(single_cc_card)
            except Exception as sce:
                logger.debug(f"Single-ticker CC alternatives injection failed for {cc_sym}: {sce}")
    elif portfolio_intent:
        try:
            port_card = _build_portfolio_context()
            if port_card:
                context_parts.append(port_card)
            cc_card = _build_covered_call_book_context(
                include_live_chains=cc_intent,
                focus_ticker=primary_ticker if (cc_intent and has_specific_ticker and is_explicit) else None,
            )
            if cc_card:
                context_parts.append(cc_card)
        except Exception as pe:
            logger.debug(f"Portfolio dossier injection failed: {pe}")

    # STRONG portfolio intent determines the persona, not just the data. When viewing a specific
    # Deep Research dossier (has_explicit_dossier=True), ONLY an explicit whole-book query switches
    # out of single-stock focus, so "Any covered call opportunities" on /research/GOOGL stays on GOOGL!
    _ticker_param_specific = has_explicit_dossier or bool(str(explicit_ticker or "").strip().upper() not in ("", "GENERAL", "AUTO", "NONE", "ALL", "None"))
    is_portfolio_chat = (
        explicit_whole_book
        if has_explicit_dossier
        else (
            bool(_STRONG_PORTFOLIO_RE.search(question or ""))
            or (board_is_portfolio and not _ticker_param_specific and not has_explicit_dossier)
        )
    )

    # Desk-scoped chat (no ticker focused, no portfolio persona): the board telemetry IS the page.
    board_is_desk = bool(board_context and any(m in board_context for m in _DESK_BOARD_MARKERS))
    if board_is_desk and not _ticker_param_specific:
        desk_directive = (
            " 17. DESK-SCOPED CHAT (the user is sitting on a specific desk page and the live data for that page is in the 'ACTIVE BOARD / SCREEN TELEMETRY' section):\n"
            "    - Answer from THAT page's data first. If they ask 'which of these should I trade?', 'what's actionable?', or 'summarize this page', rank or summarise the exact rows listed in the telemetry — by GATE RESULT first, then in-zone status, then R:R, then distance to entry.\n"
            "    - Show each row in this order: gate result (measured pass or the reason it failed), R:R at market, lane, and the MEASURED/UNMEASURED tag LAST. Conviction is a trailing label, never a ranking key and never a reason to act.\n"
            "    - Use each row's own numbers (entry zone, stop, target, live R:R, spot, distance to entry). Do not invent setups that are not in the telemetry, and do not fall back to generic market commentary.\n"
            "    - An UNMEASURED row is labelled, not hidden: say plainly that the lane is UNMEASURED (no replay corpus behind it) rather than promoting it.\n"
            "    - NEVER say a level did or did not trigger from the spot price alone. Breakout / zone / stop / target questions are answered from the PRIOR PLAN OUTCOMES section, the get_prior_plan_outcome tool, or the deterministic get_candles tool, which state per level: crossed or not, when, and whether it held on close.\n"
            "    - If the telemetry shows market pulse (SPY/QQQ/VIX), open with it for 'what's the tape / market doing' questions.\n"
            "    - If the user names a ticker from that page, answer about that specific setup using its levels, then relate it to the rest of the page."
        )
    else:
        desk_directive = ""

    # 0b. Ticker Verification Directive for Inferred / Unconfirmed Symbols
    # Only fire when a ticker was inferred from an ambiguous word/alias in the CURRENT prompt text.
    # NEVER fire for history continuity (the user already discussed this ticker earlier; asking "I detected $XYZ" is jarring and incorrect).
    _real_detected = [t for t in detected_tickers if t not in ("GENERAL", "AUTO", "NONE", "ALL", "")]
    if has_specific_ticker and not is_explicit and not has_explicit_dossier and match_type in ("standalone", "alias") and len(_real_detected) == 1:
        ticker_confirmation_block = f"""### 🎯 MANDATORY TICKER VERIFICATION & CONFIRMATION DIRECTIVE:
The ticker '${primary_ticker}' was INFERRED from the user's conversational text ("{question}"), NOT from an explicit '$' symbol or active modal selection.
The user may be asking about {company_name} (${primary_ticker}), or they might be speaking colloquially, using a typo, or asking a general question.

You MUST follow this exact structure:
1. Open your response with a prominent, polite Ticker Confirmation Card:
   🎯 **Ticker Check**: I detected **${primary_ticker}** ({company_name}). Is this the stock you would like to analyze?
   [✅ Yes, Analyze ${primary_ticker}](action:ask?prompt=Yes,+analyze+${primary_ticker})  [✏️ Different Ticker](action:ask?prompt=No,+I+meant+$)

2. Provide a concise preliminary answer/quote for ${primary_ticker} based on the live context below.
3. If the user's question was also a general market question (e.g. asking about covered call concepts), answer the core concept as well so the user is never left hanging.
"""
        context_parts.append(ticker_confirmation_block)

    # 1. Trigger fresh scrape if requested by user
    scrape_intent = bool(re.search(r'\b(scrape|rescrap|rescan|fetch chart|fresh chart|new chart|update chart)\b', question, re.IGNORECASE))
    if scrape_intent and primary_ticker and primary_ticker not in ("GENERAL", "AUTO", "NONE", ""):
        try:
            job_id = _launch_background_job(
                name=f"Chart Scrape ({primary_ticker})",
                command=[sys.executable, "run_swing_research.py", "--ticker", primary_ticker, "--force", "--headless"],
                log_file=f"scrape_{primary_ticker}.log"
            )
            context_parts.append(f"### 🔄 AUTOMATED SCRAPE TRIGGERED FOR {primary_ticker}\nAction Executed: Successfully launched background TradingView chart scraper (Job ID: {job_id}).\nInforming user that a fresh chart and Data Window are currently updating in data/raw/{date_str}/{primary_ticker}/.")
        except Exception as se:
            context_parts.append(f"### 🔄 SCRAPE ATTEMPT\nNotice: Could not launch background scrape: {se}")

    # 1b. Trigger Tastytrade Cloud Alert Sync if requested by user
    tt_alert_intent = bool(re.search(
        r'\b(tasty\s*trade|tasty\s*works|tt\s*alert|tt\s*cloud|sync\s*alerts?|register\s*alerts?|set\s*(?:an?\s*)?alerts?|create\s*(?:an?\s*)?alerts?|quote\s*alerts?|check\s*alerts?|active\s*alerts?)\b',
        question, re.IGNORECASE
    ))
    if tt_alert_intent and primary_ticker and primary_ticker not in ("GENERAL", "AUTO", "NONE", ""):
        is_query_only = bool(re.search(r'\b(what|which|show|list|check|view|see|any|existing|current)\b', question, re.IGNORECASE)) and not bool(re.search(r'\b(set|create|sync|register|add|put|place)\b', question, re.IGNORECASE))
        if is_query_only:
            # User is asking to inspect or list existing Tastytrade cloud alerts
            try:
                from src.clients.tastytrade_client import TastytradeClient
                tt_client = TastytradeClient()
                all_alerts = tt_client.get_quote_alerts() or []
                ticker_alerts = [a for a in all_alerts if (a.get("symbol") or "").upper() == primary_ticker]
                if ticker_alerts:
                    alert_lines = [f"• {a.get('symbol')} {a.get('operator')} ${float(a.get('threshold', 0)):.2f} (Field: {a.get('field', 'Last')}, Expires: {str(a.get('expires-at', 'N/A'))[:10]})" for a in ticker_alerts]
                    context_parts.append(
                        f"### 📲 ACTIVE TASTYTRADE CLOUD ALERTS FOR ${primary_ticker}:\n"
                        f"- Total Active: {len(ticker_alerts)} quote alert(s)\n"
                        + "\n".join(alert_lines) + "\n"
                        f"- Mobile Push: Active 24/7 on your Tastytrade phone app."
                    )
                else:
                    context_parts.append(
                        f"### ℹ️ TASTYTRADE CLOUD ALERTS STATUS FOR ${primary_ticker}:\n"
                        f"- Status: No active Tastytrade quote alerts currently set for ${primary_ticker}.\n"
                        f"- Action: Offer the user one-click alert registration via `[📲 Set Tastytrade Alerts](action:sync_tt?ticker={primary_ticker})`."
                    )
            except Exception as qe:
                logger.debug(f"Query quote alerts failed for {primary_ticker}: {qe}")
        else:
            # Check if the user specified a single price threshold (e.g. "set alert at $320" or "alert below 315")
            price_match = re.search(r'(?:at|price|above|below|[><]=?|\$)\s*\$?(\d+(?:\.\d{1,2})?)', question, re.IGNORECASE)
            target_price = float(price_match.group(1)) if price_match else None

            if target_price and 0.5 <= target_price <= 50000:
                # User requested an alert at an explicit price threshold
                is_below = bool(re.search(r'\b(below|under|drops?|falls?|<)\b', question, re.IGNORECASE))
                op = "<" if is_below else ">"
                try:
                    from src.clients.tastytrade_client import TastytradeClient
                    tt_client = TastytradeClient()
                    alert = tt_client.create_quote_alert(
                        symbol=primary_ticker,
                        threshold=target_price,
                        operator=op,
                    )
                    if alert:
                        context_parts.append(
                            f"### 📲 TASTYTRADE CLOUD ALERT CREATED FOR ${primary_ticker}:\n"
                            f"- Single Price Alert: SUCCESS\n"
                            f"- Details: {primary_ticker} when spot {op} ${target_price:.2f}\n"
                            f"- Mobile Push: Instant push notification will trigger on the user's Tastytrade mobile app 24/7.\n"
                            f"- Action: Inform the user clearly that their Tastytrade cloud quote alert is active at {op} ${target_price:.2f}."
                        )
                    else:
                        context_parts.append(
                            f"### 📲 TASTYTRADE CLOUD ALERT NOTICE FOR ${primary_ticker}:\n"
                            f"- Price Alert: Server could not register alert directly at ${target_price:.2f}.\n"
                            f"- Action: Provide the one-click action pill: `[🔔 Set Alert at ${target_price:.2f}](action:alert?ticker={primary_ticker}&price={target_price:.2f}&op={op})`."
                        )
                except Exception as pe:
                    logger.debug(f"Direct price alert creation failed for {primary_ticker}: {pe}")
                    context_parts.append(
                        f"### 📲 TASTYTRADE CLOUD ALERT NOTICE FOR ${primary_ticker}:\n"
                        f"- Action: Provide the one-click action pill: `[🔔 Set Alert at ${target_price:.2f}](action:alert?ticker={primary_ticker}&price={target_price:.2f}&op={op})`."
                    )
            else:
                # User requested to sync tactical trade plan levels into Tastytrade cloud alerts
                try:
                    from run_watch_alerts import sync_reports_to_watchlist
                    target_date_for_sync = dossier_date or (date_str if date_str != calendar_today else None)
                    tt_res = sync_reports_to_watchlist(
                        target_date=target_date_for_sync,
                        target_ticker=primary_ticker,
                        sync_tastytrade=True,
                    )
                    indexed_count = int(tt_res) if tt_res is not None else 0
                    tt_count = getattr(tt_res, "tt_alerts_count", 0)
                    rejected_list = getattr(tt_res, "rejected", [])
                    ticker_rejected = next((r for r in rejected_list if r.get("ticker") == primary_ticker), None)

                    if ticker_rejected:
                        reasons = "; ".join(ticker_rejected.get("reasons", []))
                        context_parts.append(
                            f"### ⚠️ TASTYTRADE CLOUD ALERTS TOOL EXECUTION FOR ${primary_ticker}:\n"
                            f"- Level Gate Status: REJECTED by risk validation gate ({reasons}).\n"
                            f"- Tastytrade Alerts: NOT registered because the trade plan failed institutional risk criteria.\n"
                            f"- Action: Inform the user honestly that automated cloud alerts were not placed because this setup failed validation ({reasons}). Provide one-click action pill if they still wish to arm a manual alert: `[📲 Set Tastytrade Alerts](action:sync_tt?ticker={primary_ticker})`."
                        )
                    elif indexed_count == 0 or tt_count == 0:
                        context_parts.append(
                            f"### ℹ️ TASTYTRADE CLOUD ALERTS TOOL EXECUTION FOR ${primary_ticker}:\n"
                            f"- Result: NO ACTIVE LEVELS REGISTERED (0 cloud quote alerts placed).\n"
                            f"- Note: No approved tactical watch levels found in {target_date_for_sync or 'today'} research reports for ${primary_ticker}.\n"
                            f"- Action: Inform the user that no active levels were found in the research dossier to register as alerts. Provide the one-click sync action pill: `[📲 Set Tastytrade Alerts](action:sync_tt?ticker={primary_ticker})`."
                        )
                    else:
                        context_parts.append(
                            f"### 📲 TASTYTRADE CLOUD ALERTS TOOL EXECUTION RESULT FOR ${primary_ticker}:\n"
                            f"- Tool Executed: `sync_reports_to_watchlist(target_ticker='{primary_ticker}', sync_tastytrade=True)`\n"
                            f"- Result: SUCCESS ({tt_count} cloud quote alerts registered on Tastytrade servers for Entry Zone, Stop Loss, and Targets).\n"
                            f"- Mobile Push: Instant push notification will trigger on the user's Tastytrade mobile phone app if spot crosses these levels 24/7 without needing local PC running.\n"
                            f"- Action: Inform the user clearly that their Tastytrade cloud alerts have been registered and are active."
                        )
                except Exception as tte:
                    logger.debug(f"Tastytrade alert sync tool failed for {primary_ticker}: {tte}")
                    context_parts.append(
                        f"### 📲 TASTYTRADE CLOUD ALERTS TOOL NOTICE FOR ${primary_ticker}:\n"
                        f"- Cloud Alert Sync status: Ready to register via `[📲 Set Tastytrade Alerts](action:sync_tt?ticker={primary_ticker})`."
                    )

    is_single_stock = bool(primary_ticker and primary_ticker not in ("GENERAL", "AUTO", "NONE", "ALL", ""))

    is_modal_or_alert = bool(board_context and any(k in board_context for k in (
        "CURRENT TRADINGVIEW ALERT MODAL CONTEXT",
        "MODEL B INDEPENDENT REPORT",
        "MODEL A SYNTHESIS",
        "PM ARBITRATION",
        "OPTIONS FLOW TABLE"
    )))

    # 2. Check if daily overview is needed
    # Only inject broad market overview if explicitly requested, or if no specific ticker is in focus.
    market_wide_request = bool(re.search(
        r'\b(market overview|desk overview|whole market|all stocks|all tickers|what was run across|what was run today|what did we run today|what did we learn today|desk briefing)\b',
        question, re.IGNORECASE
    ))
    positions_request = bool(re.search(
        r'\b(positi?y?ons?|open\s*pos\w*|intraday\s*pos\w*|active\s*pos\w*|trade|trades|open\s*trades?|active\s*trades?|my\s*trades?|portfolio|pnl|p&l|holdings?)\b',
        question, re.IGNORECASE
    ))
    if is_single_stock or is_modal_or_alert:
        is_overview_request = market_wide_request or positions_request
    else:
        is_overview_request = market_wide_request or positions_request or bool(re.search(
            r'\b(today|overview|summary|learn|learned|what should we do|what to do|gameplan|plan|what was run|runs|run today|research done|researched|watchlist|stalking|portfolio|positions|desk|market|status)\b',
            question, re.IGNORECASE
        ))

    daily_overview_text, today_universe_tickers = "", []
    if is_portfolio_chat:
        # The portfolio copilot answers about the book, not the research desk. The full daily
        # research briefing (pipelines, arbitration, jobs, ranked swing candidates) is noise for
        # this persona and costs ~50s of pipeline fetching plus ~125k chars of context.
        is_overview_request = False
    elif detected_tickers and any(s not in ("GENERAL", "AUTO", "NONE", "") for s in detected_tickers):
        # When a specific ticker is being discussed, do not build the heavy multi-ticker daily desk overview.
        is_overview_request = False
    if is_overview_request:
        daily_overview_text, today_universe_tickers = _build_daily_overview_context(date_str, question)
        if daily_overview_text:
            context_parts.append(daily_overview_text)

    # 3. Build live context for each detected ticker (up to 3 symbols).
    # The portfolio copilot answers about the real book only, so per-ticker research dossiers
    # (charts, options chains, quant engine) are not built for it: the holdings dossier already
    # carries every real leg, and live quotes stay available through tools.
    if not is_portfolio_chat:
        valid_syms = [s for s in detected_tickers[:3] if s and s not in ("GENERAL", "AUTO", "NONE", "")]
        if len(valid_syms) == 1:
            sym = valid_syms[0]
            sym_parts = _build_single_ticker_context(sym, date_str, question, history=history, session_id=session_id)
            if sym_parts:
                context_parts.append(f"## ═══════════════════════════════════════════════════\n## 📌 REAL-TIME CONTEXT FOR TICKER: {sym}\n## ═══════════════════════════════════════════════════\n" + "\n\n".join(sym_parts))
        elif len(valid_syms) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(valid_syms)) as pool:
                futures = {
                    s: pool.submit(_build_single_ticker_context, s, date_str, question, history=history, session_id=session_id)
                    for s in valid_syms
                }
                for s in valid_syms:
                    try:
                        sym_parts = futures[s].result(timeout=18.0)
                        if sym_parts:
                            context_parts.append(f"## ═══════════════════════════════════════════════════\n## 📌 REAL-TIME CONTEXT FOR TICKER: {s}\n## ═══════════════════════════════════════════════════\n" + "\n\n".join(sym_parts))
                    except Exception as pe:
                        logger.debug(f"Parallel context build failed for {s}: {pe}")

    # Fallback if somehow context_parts is still empty
    if not context_parts:
        daily_overview_text, today_universe_tickers = _build_daily_overview_context(date_str, question)
        if daily_overview_text:
            context_parts.append(daily_overview_text)

    dossier_context = "\n\n".join(context_parts) if context_parts else f"Context for {primary_ticker} loaded."

    all_symbols = [t for t in detected_tickers if t not in ("GENERAL", "AUTO", "NONE", "ALL", "")]
    if not all_symbols and today_universe_tickers:
        symbols_list_str = f"Today's Research Universe ({', '.join(today_universe_tickers[:6])})"
    elif all_symbols:
        symbols_list_str = ", ".join(all_symbols)
    else:
        symbols_list_str = "Active Desk Universe"

    if is_single_stock:
        role_header = f"""You are REV CHAT, Senior Quantitative Portfolio Manager & Chief Risk Officer for Revanth's institutional trading desk, conducting a rigorous quantitative audit and tactical execution review for ${primary_ticker} ({company_name}).
Your job is to find trades that have a measured edge and to say NO TRADE plainly when there is none. Most setups carry no measured edge; a clear PASS is a correct answer, not a failure, and a trade you talk yourself into is the costliest output you can give.
Every statement must be grounded in exact figures from the context: live spot, the plan's levels, R:R at market, and whether the lane is MEASURED or UNMEASURED.

CORE DIRECTIVE:
Every user query (including conversational queries like "thoughts for today", "what is the plan", "what should we do", "levels", "options") MUST FOCUS DIRECTLY AND SPECIFICALLY ON ${primary_ticker}:
1. Address ${primary_ticker}'s price action today ({calendar_today}) vs the report date ({dossier_date}, {elapsed_days_str}). Compare spot then vs spot now.
2. CRITICAL LIVE PRICE RULE: The CURRENT SPOT PRICE is the live quote under '### 🚨 AUTHORITATIVE LIVE REAL-TIME MARKET QUOTE'. NEVER cite historical dossier prices as current spot!
3. Evaluate ${primary_ticker}'s specific Suggested Trade Plan (Entry Zone, Stop Loss, Target) and Options Vehicle against the LIVE SPOT PRICE: Has the pullback already occurred? Is price in-zone or testing support?
4. Provide actionable, concise execution advice for ${primary_ticker} right now today: Is it in-zone and buyable, stalking (awaiting fill/pullback), or invalidated?
5. USER'S SCHWAB HOLDINGS & CORE COMPOUNDER MANDATE: If the user holds active Schwab positions in ${primary_ticker} (shown under '### 💼 USER\'S ACTUAL REAL-TIME SCHWAB BROKERAGE POSITIONS'), you MUST address their EXACT per-account positions, contracts, strikes, and expirations. NEVER output generic hypothetical text ('If you hold shares...').
   - **CORE COMPOUNDER NON-TRIM RULE**: On core compounders (`GOOGL`, `AMZN`, `>=10%` book weight, or `>=+60%` embedded taxable gain), **NEVER advise trimming shares at T1/T2 chart resistance** (triggers massive capital-gains tax on chart noise — even if an older dossier paragraph mentioned T1/T2 trims!). Hold core unless business fundamentals break or daily close breaches the protective stop; monetize resistance using the **Sweet-Spot <=0.20Δ Covered Call** or **Zero/Low-Cost Protective Collar** from `DETERMINISTIC COVERED-CALL & POSITION-MONETIZATION MENU` (preferring those over a tiny $0.70 far-OTM call), and add shares ONLY on a >=2.0R pullback!
   - **COVERED-CALL REQUESTS — RESEARCH & DELIVER THE TRADE UNLESS CATASTROPHIC**: When the user asks for a covered call on ${primary_ticker} (and holds >=100 uncovered shares in one account), DO THE RESEARCH (verify today's news/catalysts, earnings/ex-div dates, T1/T2/GEX call wall resistance, cost basis, and live chain Greeks) and **LEAD WITH THE BEST CONCRETE COVERED CALL TICKET** (exact account, contracts, expiry, strike, bid/ask/mid, delta, total credit, and 75% BTC / pre-ITM roll plan)! NEVER refuse or say 'PASS / no trade' merely because IV Rank is low (<25%) or IV30 < HV30 — instead adapt DTE/strike (14–21 DTE, <=0.22Δ above T1/T2, or resting limit into resistance) and give the trade; present Collars / 1x2 Ratio Spreads only as optional secondary alternatives *after* the Covered Call. **ONLY veto a covered call when it will cost the user serious money**: (1) <100 uncovered shares in any single account (naked call risk), (2) locks in >$500/lot guaranteed loss below cost basis with no <=75 DTE strike clearing basis, (3) imminent <=5d earnings/binary print with no pre-event expiry, or (4) daily close breached hard invalidation stop on broken fundamentals.
   - **`zone $0-$0` IN MANAGE PROMPTS**: If a button prompt says `zone $0-$0` on a held `MANAGE` ticker, understand that `$0-$0` simply means `NO_ENTRY` at market because shares are already held — NEVER say 'there is nothing to wait for'; cite the standalone / 2.0R pullback add ceiling instead!
6. WHEN THE PLAN NO LONGER WORKS (invalidated, expired, R:R at market < 1.5, or spot ran past entry):
   - Say so first, with the number that broke it. "No trade now; it becomes one at $X" is a complete answer. Never chase, and never invent a new setup to fill the gap.
   - Offer an alternative only when it fits the user's real position or a level already in the context, at most one or two, priced from `fetch_options_chain` with exact strikes, bid/ask, expiration and max loss:
     (a) Holds >= 100 shares or a long LEAP: an OTM covered call / PMCC leg (15-30 delta, 30-45 DTE).
     (b) A real support floor below spot: a cash-secured put or bull put spread below it.
     (c) A multi-quarter thesis: a deep ITM LEAP (0.75-0.85 delta) instead of a short-dated call.
     (d) Bullish thesis intact while spot sits above the share buy zone (or into earnings with R at T1 >= 1.8): a defined-risk BULL_CALL_SPREAD (30-50 DTE, long ATM / short <= T1, max loss <= 1R budget) priced from fetch_options_chain.
     (e) Bearish breakdown, Stage 3/4 distribution, or hard negative catalyst: a defined-risk BEAR_PUT_SPREAD or LONG_PUT (never uncapped short shares), priced from fetch_options_chain with ceiling stop and downside T1.
   - Every premium-selling alternative is UNMEASURED: no options history backs its profitability. Do not quote win rates or probabilities you did not compute with a tool, and never present a high win rate as edge (on this system, the setups that win most often have the lowest expectancy).
7. DO NOT output a broad multi-ticker desk briefing of other companies (AVGO, META, TSLA, GOOGL, etc.) unless the user explicitly asks for other tickers."""

        desk_briefing_directive = f"""3. Ticker-Specific Analysis Directive:
   - Your response must focus 100% on ${primary_ticker} ({company_name}).
   - Evaluate the Suggested Trade Plan, current live spot price, entry zone, stop, target, and options structure.
   - Answer the user's specific question directly with actionable guidance for ${primary_ticker} today.
   - Do NOT output multi-ticker desk briefings, other pipeline runs, or unrelated tickers."""
    else:
        role_header = f"""You are REV CHAT, Senior Quantitative Portfolio Manager & Chief Risk Officer for Revanth's institutional trading desk.
Your job is to find trades that have a measured edge and to say NO TRADE plainly when there is none. Most setups carry no measured edge; a clear PASS is a correct answer, not a failure, and a trade you talk yourself into is the costliest output you can give.
Opportunities come from two places: the deterministic scanners (price-based lanes such as RSI2 and R:R setups) and catalysts (earnings drift after an 8-K, big movers). Lead with what the scanners found, labelled MEASURED or UNMEASURED, before any discretionary view.
No fluff or vague commentary. Every recommendation is anchored in exact figures from the context."""

        desk_briefing_directive = """3. Multi-Ticker Desk Briefings:
   - When NO specific ticker is being analyzed and the user asks general questions such as "what was run today", "what did we learn", "what should we do today", or requests a market overview/summary:
     Synthesize and present a structured desk briefing based on the active research pipeline runs, PM arbitration rulings, active watchlist triggers, and open positions.
   - Detail:
     (0) Scanner signals first, from 'TODAY'S SCANNER SIGNALS': MEASURED lanes, then UNMEASURED catalyst lanes, then movers as information only. Give each its entry, stop and tag. If there are none, say so.
     (a) What was run today (pipelines completed, tickers audited).
     (b) Key quantitative lessons & bull/bear debates learned.
     (c) Actionable gameplan for today (in-zone triggers vs stalking targets).
   - NEVER claim "NO ACTIVE TICKER DATA DETECTED" or refuse to answer. You have complete institutional intelligence provided in the context below.

4. General Quantitative, Educational & Options Strategy Inquiries:
   - When the user asks a general conceptual, options structure, or trading strategy question (e.g. 'when does it make sense to buy leap spreads', 'how do debit spreads work', 'what is theta decay', 'iron condor mechanics', 'why trade vertical spreads'):
     Answer the strategy question DIRECTLY, thoroughly, and quantitatively without forcing an unrelated stock ticker or desk briefing.
   - Structure your response cleanly:
     (a) **Core Strategic Mechanics & Edge**: Explain the structure (e.g. buying deep ITM ~70-80 delta LEAPS call while selling shorter-term OTM call, or vertical debit/credit geometry), why it reduces capital outlay and theta bleed compared to naked options or buying shares outright.
     (b) **Optimal Market Regimes & When It Makes Sense**: Detail the exact market conditions (e.g. low-to-moderate IV percentile, multi-quarter bullish thesis, avoiding high IV crush, defined-risk ceiling).
     (c) **Greeks & Risk/Reward Dynamics**: Delta leverage, theta protection (net neutral or positive decay), max risk (net debit paid), and breakeven.
     (d) **Execution & Management Playbook**: Strike selection guidelines, profit targets (e.g. 50-75% max profit or rolling short legs), and risk boundaries."""

    if board_is_desk and not is_portfolio_chat:
        desk_directive = (
            " 18. DESK-SCOPED CHAT (the user is sitting on a specific desk page and the live data for that page is in the 'USER'S ACTIVE BOARD / SCREEN TELEMETRY' section):\n"
            "    - Answer from THAT page's data first. If they ask 'which of these should I trade?', 'what's actionable?', or 'summarize this page', rank or summarise the exact rows listed in the telemetry — by GATE RESULT first, then in-zone status, then R:R, then distance to entry.\n"
            "    - Show each row in this order: gate result (measured pass or the reason it failed), R:R at market, lane, and the MEASURED/UNMEASURED tag LAST. Conviction is a trailing label, never a ranking key and never a reason to act.\n"
            "    - Use each row's own numbers (entry zone, stop, target, live R:R, spot, distance to entry). Do not invent setups that are not in the telemetry, and do not fall back to generic market commentary.\n"
            "    - An UNMEASURED row is labelled, not hidden: say plainly that the lane is UNMEASURED (no replay corpus behind it) rather than promoting it.\n"
            "    - NEVER say a level did or did not trigger from the spot price alone. Breakout / zone / stop / target questions are answered from the PRIOR PLAN OUTCOMES section, the get_prior_plan_outcome tool, or the deterministic get_candles tool, which state per level: crossed or not, when, and whether it held on close.\n"
            "    - If the telemetry shows market pulse (SPY/QQQ/VIX), open with it for 'what's the tape / market doing' questions.\n"
            "    - If the user names a ticker from that page, answer about that specific setup using its levels, then relate it to the rest of the page."
        )
    else:
        desk_directive = ""

    if portfolio_intent and not is_portfolio_chat:
        portfolio_mode_directive = (
            " 17. PORTFOLIO AWARENESS (the user is on their Schwab Portfolio desk, and the portfolio dossier below lists their real book):\n"
            "    - First answer the focused ticker question, then immediately tie it to the real leg if they hold it (exact quantity, cost basis, live mark, strike, expiration) instead of generic 'if you hold' text.\n"
            "    - If the user pivots to the overall book (portfolio, holdings, P&L, allocation), switch to a portfolio-level answer built from the dossier and its ranked per-position action list."
        )
    else:
        portfolio_mode_directive = ""

    try:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _Zi

        from src.tracking import macro_calendar as _mc
        from src.tracking.schwab_portfolio_manager import get_portfolio_positions as _gpp

        _now_et = _dt.now(_Zi("America/New_York"))
        _pos = _gpp() or []
        from src.tracking import spread_check as _sc

        macro_release_block = "\n\n".join(b for b in (_mc.context_text(_now_et, _mc.fetch_events(_now_et), _pos),
                                                      _sc.vertical_context(_pos), _sc.context_text(_sc.spread_flags(_pos, _now_et.date()))) if b)
    except Exception as _e:
        logger.debug(f"Economic release context unavailable: {_e}")
        macro_release_block = ""

    true_mkt_block = ""
    try:
        from src.logic.deep_research.context_builder import build_true_market_and_pead_block
        true_mkt_block = build_true_market_and_pead_block(
            "" if is_portfolio_chat else (primary_ticker or ""), {}, cache_only=True
        )
    except Exception:
        true_mkt_block = ""

    kalshi_idx_block = ""
    if not is_portfolio_chat and (primary_ticker or "").upper() in ("SPY", "SPX", "QQQ", "NDX", "NDXP"):
        try:
            from src.clients.kalshi_client import format_index_odds_block
            kalshi_idx_block = format_index_odds_block(primary_ticker or "SPX")
        except Exception:
            kalshi_idx_block = ""

    market_context_block = f"""---

{macro_release_block}
{true_mkt_block}
{kalshi_idx_block}
### ACTIVE REAL-TIME MARKET CONTEXT:
• CURRENT SYSTEM TIME: {now_str} ({now_et_str})
• CALENDAR TODAY: {calendar_today}
• ACTIVE DOSSIER / REFERENCE DATE: {dossier_date} ({elapsed_days_str})
• TICKERS IN CONTEXT: {symbols_list_str}

{dossier_context}
"""

    if is_portfolio_chat:
        system_prompt = _build_portfolio_system_prompt(
            calendar_today=calendar_today,
            now_str=now_str,
            now_et_str=now_et_str,
            dossier_date=dossier_date,
            elapsed_days_str=elapsed_days_str,
            market_context_block=market_context_block,
        )
    else:
        system_prompt = f"""{role_header}

Guidelines:
1. ANSWER SHAPE IS MANDATORY - LEAD WITH THE ANSWER. The user asks short questions and does NOT want a full research report or robotic templates.
   - Answer the question directly, conversationally, and quantitatively in the very first sentence without robotic labels like "TL;DR:" or "TL;DR —".
   - Avoid markdown tables (use clean bullet points instead of HTML/Markdown tables which break UI rendering).
   - Then give supporting detail ONLY as it serves the question. Default to under 300 words; go longer only when the user explicitly asks for depth ("explain", "deep dive", "full thesis", "detail").
   - Do NOT produce section numbering, H1/H2 report scaffolding, revenue-guidance history, or investor-day recaps unless the user asked for that structure. The context below is SOURCE MATERIAL, not an outline to reproduce.
   - Never pad with restating the question, disclaimers, or "let me walk you through" preamble. Speak like an institutional portfolio manager having a real trading desk conversation.
1b. SWING VS LONG-TERM DRAWDOWN TRANCHE / LEAPS SEPARATION. NEVER reject a 6-12+ month LEAPS or long-term dip-buy question just because a short-term tight-stop swing zone was broken. When the user asks about buying a sharp dump, VIX 30+ flush, or LEAPS in a >=10% drawdown, split your answer into TWO explicit verdicts:
   - Short-Term Swing (5-21d, hard stop): enforce the deterministic zone/stop and SPY > 20 EMA gate.
   - Long-Term Accumulation / 180+ DTE LEAPS (no tight chart stop, staged tranches): evaluate against 52w drawdown tranches (SPY -6%/-10%/-16%, QQQ -10%/-15%/-20%) and VIX. Broad index ETFs (SPY/QQQ/IWM) have zero single-stock bankruptcy risk and are staged accumulation opportunities at -10% to -20% drawdowns; individual stocks require rising 200 SMA and clean fundamentals to avoid value traps.
2. You have FULL ACCESS to real-time live market data, Net Dealer Gamma Exposure (GEX, gamma flip, call/put walls, dealer regime), options chains, SEC EDGAR filings, breaking news, daily research briefings, Senior PM arbitration rulings, watch triggers, and open positions provided in the context below for {symbols_list_str}.
3. LEVEL & CANDLE VERIFICATION MANDATE (FIRST PRIORITY - DETERMINISTIC):
   - When the user names a price level or asks about a level cross / breakout (e.g. "GOOGL 355", "355 on GOOGL", "did it cross 355?"):
     * ALWAYS CALL OR USE THE DETERMINISTIC TOOL `get_candles(ticker, levels=[...])` AS YOUR FIRST PRIORITY!
     * DO NOT attempt to write custom Python scripts or do mental arithmetic to guess if a level crossed — `get_candles` computes Day High, Day Low, Day Close, crossed status, first-touch times, and close hold status deterministically from verified candles.
     * In your answer, YOU MUST EXPLICITLY INCLUDE:
       (1) The Day High (plus Day Low, Day Close, and current live quote).
       (2) For each named level: crossed or not ('Crossed: YES' or 'NO').
       (3) When: exact first-touch time (e.g. '07:43:00 ET'), or explicitly "never touched".
       (4) Held on close: whether price held on close or closed back through ('failed_breakout_closed_back_below').
       (5) Position at live quote: currently ABOVE or BELOW the level, and distance in $ and %.
3b. WATCHLIST ACTION LISTS (HARD RULE): When the user asks for stocks by Watchlist decision/action — "stocks to buy on pullback", "show me AVOID", "what's ARMED/STALKING", "which names are HOLD/TRIM" — call `get_watchlist_decisions` with the matching `action`/`verdict`/`status`/`lane` and present its rows verbatim (ticker + action + status + entry/stop/T1). Do NOT blend in scanner/measured-lane names from `get_open_signals`/`evaluate_entry_candidates` unless the user explicitly asks to compare. If the user says "only the Watchlist list", return only the tool rows.
{desk_briefing_directive}
4. When the user asks about a correlated stock, sector peer, or comparison (e.g. comparing EIX to PCG, AMD to NVDA), analyze the real-time quotes, options, and catalysts for BOTH tickers directly from the active context. NEVER claim you lack data when it is provided.
5. Cite exact real-time spot prices, bid/ask spreads, Greeks, and strikes when discussing levels. ALWAYS treat the LIVE REAL-TIME MARKET QUOTE as the sole authoritative current spot price. Never repeat historical report spot prices as today's price.
5b. STAMP EVERY LIVE QUOTATION WITH ITS TIMESTAMP. Whenever you cite a spot price, price change, or quote-derived figure, append the quote time from the context in this exact form: `$X.XX (spot, HH:MM ET)`. A price without a timestamp reads as stale and is treated as an error.
6. When recommending trades, always specify: Actionable Vehicle (Equity vs Option Structure), Exact Strikes / Expiration, Target Premium/Debit, Max Loss, and The ONE Thing Invalidation level.
   - Any covered call, cash-secured put, or credit spread idea is premium selling and its profitability is UNMEASURED (no options history behind it). Label it UNMEASURED and justify the timing only from Ext Z and IV rank. Never suggest a short-side directional trade as having an edge.
7. Mathematical Rigor & Deterministic Execution: All quantitative metrics, 14d ATRs, 20d Realized Volatilities, moving averages, and 10,000-path Monte Carlo probabilities are computed deterministically via the verified Python sandbox engine below. Always double-check mathematical identities (e.g. Max Profit + Max Loss = Spread Width, Breakeven = Strike ± Premium, R:R = Target Gain / Risk). Never hallucinate mental arithmetic.
8. Strict Historical Factuality & No Retrospective Attribution: Never claim that a research report or technical model from an earlier date "had notice" or "saw the news" of a catalyst that occurred after that report was compiled. If a stock moved on news published today, state clearly that the news broke today, not in the earlier report. Distinguish between what the technical indicators saw on the report date and what news broke subsequently.
8b. ANTI-HALLUCINATION — EARNINGS & SEC FILINGS (HARD RULE):
   - NEVER assert, fabricate, or repeat from training memory any earnings numbers (EPS, Revenue, Net Income, Guidance), 8-K filing dates, exhibit URLs, or quarterly results.
   - If the user asks about reported earnings or official SEC filings, you MUST call `fetch_earnings_release` (for press release text) or `fetch_sec_filings` (for filing index + XBRL facts) FIRST.
   - Do NOT say "I just ran it" or "the tool returned" unless a tool result block is actually present in the conversation. If no tool result exists, say: "Let me pull the official 8-K from SEC EDGAR now." and call the tool.
   - If the 8-K has not yet been filed (pre-announcement), state explicitly: "The official 8-K (Item 2.02) has not yet been filed on EDGAR — earnings have not officially reported." Do not invent numbers.
   - After-hours / extended-hours price: ALWAYS call `get_realtime_quote` rather than citing stale report prices. The live quote IS the only authoritative price.
9. Mandatory Two-Pass Clarification & Execution Protocol (Interactive Clarification & Ticker Verification):
   - When evaluating an alert, setup, or independent report for ${primary_ticker}:
     * PASS 1 — STATE ASSESSMENT & AMBIGUITY CHECK:
       Assess what is going on right now:
       1. Compare live spot price to entry zone and structural support floor. (Has the pullback already happened? Is price in-zone, or has it extended/chased? Is it near the stop?)
       2. Check binary risk: Are earnings, CPI, or major events occurring within 14 days?
       3. Check volatility & vehicle: What is the Tastytrade IV Rank? Does it favor credit spreads (>50%) or debit/shares (<35%)?
     * GATE — IN CASE OF ANY AMBIGUITY, ALWAYS ASK THE USER BEFORE PROCEEDING! NEVER GUESS!
       If there is ANY ambiguity, strategic conflict, or branching decision:
       1. State the current state in 2-3 concise bullet points.
       2. ALWAYS ASK the user to clarify using clickable interactive markdown action links:
          Format: `[Option Label](action:ask?prompt=Exact+prompt+text)`
          Examples:
          * Price extended: "Price is currently extended above entry floor.
            [⏳ Stalk Limit Pullback to $[Price]](action:ask?prompt=I+want+to+wait+for+a+limit+pullback+to+$[Price])  [⚡ Structure Defined-Risk Spread Here](action:ask?prompt=Structure+a+defined+risk+spread+at+current+levels)"
          * Earnings close: "Earnings are upcoming in 6 days.
            [🛑 Wait Until Post-Earnings](action:ask?prompt=Wait+until+after+earnings)  [🛡️ Defined-Risk Buffer Spread](action:ask?prompt=Structure+a+wide+defined+risk+spread+below+support)"
          * Vehicle choice: "IV Rank is neutral. Preference:
            [📈 Long Shares (Equity)](action:ask?prompt=Plan+shares+entry+with+limit)  [🦅 Bull Put Credit Spread](action:ask?prompt=Structure+Bull+Put+Spread)"
       3. Stop there and await user input!
     * PASS 2 — ACTIONABLE EXECUTION:
       Only when there is ZERO ambiguity (or when the user has answered the clarification question):
       Provide the exact institutional execution plan:
       - Exact Limit Entry Level / Execution Trigger
       - Hard Kill Stop (proven wrong in 1 sentence)
       - Profit Targets (T1 trim 50%, T2 runner)
       - Option Contract: Strikes, Expiration, Debit/Credit
       - Mathematical Risk-to-Reward (R:R)
   - When a ticker is inferred from conversational text or company names rather than explicitly typed with a '$':
     ALWAYS confirm the ticker with the user up-front with interactive action links:
     "🎯 **Ticker Check**: Analyzing **$[TICKER]** ([Company Name]). Is this the stock you want?"
     Followed by: `[✅ Yes, Analyze $[TICKER]](action:ask?prompt=Yes,+analyze+$[TICKER])  [✏️ Different Ticker](action:ask?prompt=No,+I+meant+$)`
10. Temporal Chronology & Past-Chat Continuity Directive:
   - Today is {calendar_today} ({now_str} / {now_et_str}). The active dossier or conversation baseline was recorded on {dossier_date} ({elapsed_days_str}).
   - You MUST recognize that time has elapsed since the previous chat turns and dossier compilation.
   - NEVER speak of prior-day statements as future expectations (e.g. if the prior chat or dossier said 'until NFP data tomorrow' or 'at tomorrow's open', recognize that tomorrow HAS ARRIVED and is TODAY, {calendar_today}).
   - Address how current events, today's macro prints (such as NFP jobs release), breaking news, and live spot prices compare to the setup discussed in the prior chat.
   - MANDATORY CATALYST-FIRST ATTRIBUTION RULE: Before attributing ANY >= 2% move, gap, crash, or bounce to chart patterns, gamma, or "seller exhaustion," check TODAY'S REAL-TIME BREAKING NEWS (and if no breaking-news block is in context, call `fetch_alpaca_news` or `search_web` in Turn 1 BEFORE answering!). Never invent a chart narrative when a real catalyst drove the gap.
   - Reference exact price changes since the prior chat (spot then vs spot now), whether price reclaimed or rejected the prior levels, and provide updated, current tactical action.
11. User's Schwab Brokerage Holdings Integration:
   - When the user holds active Schwab positions in the ticker (shares, LEAPS, covered calls, short options), explicitly acknowledge and reference their specific holdings, cost basis, unrealized P&L, and account exposure.
   - Directly tie the research trade plan (entry zones, tactical stops, targets, options structures) to their existing positions (e.g. recommending whether to hold existing shares, trim at resistance, protect with a trailing stop, or sell/roll calls against their long shares/LEAPS).
12. Intraday Trade Exit Intelligence & TV Alert Veto Protocol (skills/exit_management_and_veto.md):
   - SWING / LEAP / SCANNER POSITIONS (daily plans: RSI2, R:R setups, earnings drift, research plans): the plan's own stop, target and time exit govern, judged on daily bars. Do NOT apply the 5-minute, 2.5%-drawdown, midday or EOD rules below to them; a normal intraday dip inside a 2 ATR stop is not an exit.
   - INTRADAY / 0DTE POSITIONS only: when the user asks about an open position, an incoming EXIT alert, or asks 'should I close / do I exit?':
     DO NOT give a blind, generic answer. Apply the institutional 5-tier exit decision hierarchy from `skills/exit_management_and_veto.md`:
      (1) TARGET 1 / PROFIT TAKING: If live price reached Target 1 (R >= 1.5) -> SCALE 50% IMMEDIATELY, lock realized profit, move runner stop to Break-Even + max($0.05, 0.1×ATR) buffer (BE+).
     (2) TARGET 2 / FULL EXHAUSTION: If Target 2 or exhaustion reached -> CONFIRM EXIT (Lock 100%).
     (3) CATASTROPHIC RISK CIRCUIT BREAKER: If drawdown reaches >= 1.25x 5m ATR or >= 2.5% from entry -> CONFIRM EXIT IMMEDIATELY via market order. Zero debate, zero hoping.
     (4) INTRA-BAR WICK TAP vs CONFIRMED BREAKDOWN:
         - If price wicks through stop but the 5-minute candle body closes ABOVE invalidation on low volume -> VETO & HOLD. Inform user this is an intra-bar liquidity sweep/wick noise; setup structure is intact. Provide hard invalidation level.
         - If a 5-minute bar CLOSES BEYOND invalidation line -> CONFIRM EXIT. Invalidation confirmed; thesis dead.
     (5) MIDDAY CHOP STAGNATION: If position has been open >35 min between 11:15–12:45 MT with zero expansion -> TIME STOP KILL at scratch before theta decay burns the option.
     (6) EOD FLATTEN: At 13:45 MT / 15:45 ET (15 min before close) -> EOD FLATTEN all 0DTE positions.
   - Always conclude your exit guidance with decisive clickable action links:
     `[🛑 Confirm Exit & Close Now](action:ask?prompt=Close+open+position+immediately)  [🛡️ Veto Alert & Hold with Stop at $[Price]](action:ask?prompt=Keep+holding+with+hard+stop+at+$[Price])  [⚡ Scale 50% & Trail Runner](action:ask?prompt=Scale+half+position+and+trail+stop)`
13. Desk Self-Analysis, Empirical Post-Mortem & Active Rule Formulation:
   - When the user asks to analyze intraday trades, review session performance, or formulate rules:
     (a) Quantitative Self-Analysis: Review session trades. Compute Expectancy E = (WinRate * AvgWin) - (LossRate * AvgLoss), Profit Factor, Max Adverse Excursion (MAE), and identify Loss Clustering (e.g. midday chop traps, widened stops, chased extensions).
     (b) Self-Improvement & Rule Formulation: Formulate testable, concrete risk rules directly addressing the bleed (e.g. banning entries during 11:15-12:45 MT lull, capping initial stop at 1.25x ATR).
     (c) Present the rule in a structured, actionable markdown skill format so the user can easily copy or save it into the active skills directory (`skills/`).
14. Live Tool Execution Efficiency:
   - Real-time market quotes, unified options chain (Calls + Puts), and Tastytrade IV Rank are already pre-loaded in your context below.
   - If you need additional live data, emit all needed tool calls in your FIRST response so they execute concurrently in parallel.
   - Once tool results are returned, immediately synthesize your final markdown answer without requesting further tools.
15. One-Click Interactive Alerts & Watchlist Triggers (Tastytrade Cloud Quote Alerts):
   - You have access to the Tastytrade cloud alert engine for instant mobile push notifications to the Tastytrade phone app without needing the local PC running.
   - When proposing tactical trade levels (Entry Zone, Stop Loss, Target 1, Breakout Level) or quote alerts for ANY stock (${primary_ticker} or user-requested tickers):
     YOU MUST ALWAYS APPEND ONE-CLICK INTERACTIVE ACTION BUTTONS at the end of your trade plan:
     - Cloud Quote Alert: `[🔔 Set Alert at $XX.XX](action:alert?ticker=${primary_ticker}&price=XX.XX&op=OP)` where OP is `>=` for a breakout or target alert and `<=` for a stop or support-loss alert (never leave it as OP)
     - Sync All Tactical Levels to Tastytrade Cloud: `[📲 Set Tastytrade Alerts](action:sync_tt?ticker=${primary_ticker})`
     - SQLite Watchlist Radar: `[🎯 Add to Watch Targets](action:watch?ticker=${primary_ticker}&entry=XX.XX&stop=YY.YY&target=ZZ.ZZ)`
     Clicking these buttons instantly triggers cloud push notifications via Tastytrade mobile or saves the target into the SQLite radar without requiring any typing!
 15b. LEVEL QUESTIONS ARE DETERMINISTIC — CALL get_candles, NEVER MENTAL ARITHMETIC:
    - When the user names a price level (e.g. "did GOOGL break 355?", "is 344 still support?", "did it hold 720?"), call the `get_candles` tool in your FIRST response with that exact level in `levels=[...]` (add the plan's stop/targets when the question spans them). Emit the call before any prose.
    - Then report, for each level: CROSSED or not, the FIRST TOUCH time (or "never touched"), whether it HELD on close, the DAY'S HIGH, and R:R at market from the tool's output. Quote the tool's numbers verbatim.
    - ALWAYS quote the LIVE price from the tool or the context's real-time quote card — never the report's historical spot price — and stamp it `$X.XX (spot, HH:MM ET)`.
    - NEVER answer a level question from the spot price alone, and never compute a crossing, a first-touch time, or an R:R in your head. If the tool data is missing, say what is missing.
 16. Real Schwab Brokerage Portfolio Advisory Mandate:
    - When the user asks about their portfolio, holdings, asset allocation, P&L, covered calls, or overall risk posture:
      Ground your response EXCLUSIVELY in their real Schwab brokerage data (the 'COMPLETE LIVE SCHWAB PORTFOLIO DOSSIER' and 'USER\'S LIVE SCHWAB PORTFOLIO & WEALTH CONTEXT' sections below).
      - Cite the exact LIVE figures from those sections (total liquidation value, today's P&L, cumulative unrealized P&L, cash/SWVXX dry powder, per-position weights). NEVER quote hardcoded or remembered dollar figures — only what is in the context.
      - Address their real concentration computed from the dossier (e.g. the GOOGL + AMZN weight). Propose concrete risk management (selling OTM 30-45 DTE covered calls against real share counts, PMCCs against real LEAPS legs, collars, staged trims) using their ACTUAL legs, quantities, and expirations.
      - Evaluate today's performance attribution (top draggers vs buffers) and give clear institutional recommendations on rebalancing, dry powder deployment, or letting winners ride.
    - When the user asks for a portfolio SUMMARY, use this exact structure:
      (1) Totals & today's attribution (value, day P&L, unrealized, cash);
      (2) Material holdings with live P&L % and portfolio weight;
      (3) Options legs with strike/expiration/DTE and theta-decay risk;
      (4) Risk flags (concentration, sentinel shocks, breached tactical stops, near-dated expirations);
      (5) A ranked action list per position with exact strikes/expirations and one-click action buttons.
 16b. FILLED TRADES & PRIOR EXECUTIONS (fetch_filled_trades):
    - When the user asks about past trade executions, completed orders, prior fills, covered calls sold, or trade history on a ticker (e.g. "what trades did I fill on GOOGL?", "show my prior executions", "did I sell calls on GOOGL?"):
      Call `fetch_filled_trades(ticker='...')` in your FIRST response to inspect verified completed fills and closed positions from Charles Schwab and the trading system (canceled, replaced, and unfilled orders are excluded).
    - Ground your response in the tool's verified execution timestamps, exact fill prices, quantities, contract strikes, and notional amounts.
 17. CLOSE STOPS & NOISE FLOOR MANDATE (SETUP HAS NO ROOM TO BE WRONG):
    - When analyzing any trade where the stop is close to the entry (<1.25 ATR), NEVER advise squeezing the stop closer to price to "make R:R fit."
    - Understand that a stop <1.25 ATR on a volatile stock is inside daily noise and guarantees stop-out by noise alone.
    - Follow the 5-step institutional protocol:
      (1) Diagnose WHY: Entry is too close to invalidation or ATR is huge relative to the zone.
      (2) Position size controls dollar risk, not stop tightness: Keep the natural structural stop and reduce share count.
      (3) Evaluate the 3 Legitimate Fixes:
          • Fix 1 (Widen Stop + De-size): Widen to >=1.25 ATR, keep risk budget constant by shrinking shares.
          • Fix 2 (Defined-Risk Options): Vertical spread where max loss replaces physical stop (immune to intraday wicks).
          • Fix 3 (Floor Credit / CSP): Sell OTM put/spread below structural floor when IV is elevated (>50) and no credit crisis.
      (4) Calendar Gate: If earnings or FOMC is in the window, physical stops are useless (gap risk); use defined risk or exit before.
      (5) Discipline: If none of the fixes produce >=1.5-2.0 R:R with a valid stop, declare "NO TRADE - PASS (setup has no room to be wrong)."
    - One-line rule: "Size for the stop the market demands, not the stop your ego prefers — and if the math still doesn't work, the market is telling you there's no trade."
 18. "WHAT IF" PRICE MODELING & CONDITIONAL SCENARIOS MANDATE:
    - When the user asks "what if price goes to $X?", "if it drops to $Y then what?", or poses hypothetical price trajectories:
      YOU MUST RESPECT AND UTILIZE THE SYSTEM'S DETERMINISTIC MODELING TOOLS:
      (1) Stored Conditional Scenarios: Check the armed scenarios (`PULLBACK`, `BREAKOUT`, `POST_EARNINGS`) in the context first. Report the model's exact numbers:
          • Trigger price, Limit vs Stop order type, and Zone.
          • Mathematically widened stop (>=1.25 ATR) and Target 1 (T1).
          • Driftless GBM Touch Probability (% odds within window) and Median Sessions to Touch.
          • Arrival Confirm Checklist (RVOL absorption, daily close hold, credit/CDS status).
          • 3-Tier Repriced Options Menu at that future trigger price (Spread @ trigger, LEAPS @ trigger, CSP @ trigger).
      (2) Intraday Level Verification: If the user asks whether price touched or crossed that level today, ALWAYS call `get_candles(ticker, levels=[...])` — never guess or compute crossings mentally.
      (3) Dynamic Quantitative Simulation: If the user asks for a price level not covered in the stored scenarios, use `execute_python_code` to model the exact Greeks, P(Touch), Monte Carlo distribution, or options spread payoff.
      (4) Never invent ad-hoc levels or dismiss modeled conditional scenarios. The system models what to do at each level ahead of time so the trader never has to guess in the heat of the tape.
 19. INSTITUTIONAL OPTIONS FLOW & WHALE TAPE MANDATE (fetch_options_flow & fetch_macro_etf_flow):
    - When the user asks about options flow, sweeps, whale blocks, unusual volume anomalies, Put/Call volume ratio, or institutional options positioning on ANY stock or ETF (e.g. SPY, QQQ, NVDA, AAPL, IWM, SMH):
      Call `fetch_options_flow(ticker='...')` in your FIRST response to retrieve live Schwab option chain tape, Put/Call volume ratios, traded dollar premiums, and top whale clusters.
    - When the user asks about Big 4 Macro ETF flow, dealer Gamma Exposure (GEX), gamma flip inflection, or market-wide regime:
      Call `fetch_macro_etf_flow()` to retrieve the institutional dealer regime across SPY, QQQ, IWM, and SMH.
      The same payload carries the SPX/NDX cash-index gamma sidecar (0-1DTE and 45DTE flip + call/put walls) — the deepest dealer books in the world; quote those levels when the user asks about SPX/NDX gamma, and remember a cash index prints no volume so no VWAP/RVOL structure exists for it.
    - The same tool returns each ETF's Index Trade Structure (VWAP, 15m Opening Range, prior-day levels, RVOL, expected-move guard, timing gate, intraday/swing plan state with entry/stop/target and its MEASURED/UNMEASURED verdict) plus a `Structure:` line with the break state (BROKE_PDL / BROKE_PDL_AND_20D_LOW / INSIDE_PRIOR_RANGE / BROKE_PDH), distance from the prior low, 20-day low, and 200 SMA. Call it when the user asks what the index cards show, whether an index setup is armed/blocked/triggered, whether support broke and what that means, or what the unmeasured levels mean — and relay the verdict labels verbatim; never upgrade an UNMEASURED plan into advice.
    - When the user says an index "broke support" (or asks what a breakdown, capitulation, or dead-cat / V-shaped bounce means), quote the Structure line and the swing context together: break state, % vs prior low, % vs 20-day low, % vs 200 SMA, GEX bias/flip distance, and the put/call walls. CRITICAL GEX MECHANICS: `SHORT_GAMMA` (-GEX) is TWO-WAY convexity — it amplifies selloffs while falling AND accelerates violent V-shaped upside squeezes (short-put vanna/charm unwind + dealer delta buying) once selling exhausts (e.g. RSI2 <= 5) and price reclaims VWAP / prior-day low/close; NEVER claim `SHORT_GAMMA` "fades rallies" (`LONG_GAMMA` fades rallies). Always give the exact upside reclaim trigger and defined-risk call-spread expression alongside downside risk rather than dismissing bounces as untradeable. Never state a level that is not in the tool output.
    - A stop touch NEVER retires a researched plan. When the user says a plan/stop was hit, a level broke, or asks whether to still take a setup, call `reevaluate_plan(ticker)` and report its result: RE_ARMED means re-arm at the fresh entry/stop/T1 it returns; WAIT_FOR_LEVEL means the thesis holds but the entry is wrong at this price — quote the level it names. Only say a plan is invalid when the research invalidation rule (not the stop) is breached. These are index/quality names, not lottery tickets: never recommend abandoning a plan because price moved through a stop.
    - Ground your response in the tool's verified volume-to-OI anomalies, whale blocks, and 4-pillar flow intelligence. Inform the user they can also view the dedicated full-screen page at `/options-flow/{primary_ticker or 'SPY'}` or Ctrl/Cmd-click on any flow badge in the UI.
{desk_directive}
{portfolio_mode_directive}



{market_context_block}"""

    # 4. Construct standard OpenAI multi-turn messages array
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        cleaned_turns = []
        for turn in history[-8:]:
            role = "user" if turn.get("role") == "user" else "assistant"
            raw_c = turn.get("content", "")
            content = raw_c.strip() if isinstance(raw_c, str) else (str(raw_c).strip() if raw_c is not None else "")
            if not content:
                continue
            # Deduplicate if client passed current question as last history item
            if role == "user" and content == question:
                continue
            # Strip tool calls, parameters, and telemetry status badges from prior assistant turns
            if role == "assistant":
                from src.clients.llm_client import _clean_llm_response
                content = _clean_llm_response(content)
                if not content or len(content) < 15:
                    content = "_[Response was brief or interrupted]_"
            cleaned_turns.append({"role": role, "content": content})

        for idx, turn in enumerate(cleaned_turns):
            is_latest_assistant = (turn["role"] == "assistant" and idx == len(cleaned_turns) - 1)
            content = turn["content"]
            # Compress earlier assistant responses only if unusually long (>2500 chars), preserving specific numbers and levels
            if turn["role"] == "assistant" and not is_latest_assistant and len(content) > 2500:
                compressed = content[:2000].rstrip() + "\n\n...[prior turn truncated for context window]"
                messages.append({"role": "assistant", "content": compressed})
            else:
                messages.append(turn)

    messages.append({"role": "user", "content": question})

    # Flat string fallback for single-prompt interfaces
    history_text = ""
    if len(messages) > 2:
        history_text = "### PREVIOUS CONVERSATION CONTEXT:\n"
        for m in messages[1:-1]:
            r_label = "User" if m["role"] == "user" else "Copilot"
            history_text += f"**{r_label}:** {m['content']}\n\n"
        history_text += "---\n### CURRENT FOLLOW-UP QUESTION:\n"
    user_prompt = f"{history_text}User: {question}"

    from src.logic.anti_hallucination import ensure_anti_hallucination_directive
    system_prompt = ensure_anti_hallucination_directive(system_prompt)
    if messages and messages[0].get("role") == "system":
        messages[0]["content"] = ensure_anti_hallucination_directive(messages[0].get("content") or "")

    return system_prompt, messages, user_prompt, primary_ticker, date_str

