"""Big-drop post-mortem: why a name fell, from measured context plus the company's own filing text.

Labels use the study's rules (move_postmortem.py): EARNINGS when the drop day is an earnings reaction in the
ledger, else MARKET (SPY <= -3%), else INDUSTRY (same-industry peers mean <= -3%), else IDIOSYNCRATIC.
The market leg is SPY (not the full universe) and industry is the current profiles snapshot.
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from src import config

logger = logging.getLogger(__name__)

DROP = -0.10
RALLY = 0.10
WIDE = -0.03
MARKET = "SPY"
EXHIBIT_CHARS = 12000
SURPRISE_BAND = 2.0
SURPRISE_MATCH_DAYS = 4
PROFILES = config.BASE_DIR / "data" / "universe" / "profiles.json"
CIK_MAP = config.BASE_DIR / "data" / "sec_cik_map.json"
EPS_CACHE = config.BASE_DIR / "data" / "research" / "eps_surprise.json"
REPORTS = config.BASE_DIR / "reports"

# Material 8-K items: 1.01 material agreement, 1.02 termination, 2.01 asset disposition,
# 2.02 results, 2.05 exit costs, 2.06 impairments, 3.01 delisting, 4.02 non-reliance,
# 5.02 officer departure, 7.01 Reg FD, 8.01 other (probes, offerings, buybacks).
MATERIAL_8K_ITEMS = ("1.01", "1.02", "2.01", "2.02", "2.05", "2.06", "3.01", "4.02", "5.02", "7.01", "8.01")
MATERIAL_OTHER_FORMS = ("S-3", "S-3ASR", "424B5", "424B3", "SC 13D", "SC 13G")


def _safe_float(v: Any) -> Optional[float]:
    """NaN/Inf -> None so JSON never carries an invalid number."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def label_move(ticker_ret: float, spy_ret: Optional[float], peer_mean: Optional[float], on_earnings: bool) -> str:
    if on_earnings:
        return "EARNINGS"
    up = ticker_ret > 0
    if spy_ret is not None and ((up and spy_ret >= abs(WIDE)) or (not up and spy_ret <= WIDE)):
        return "MARKET"
    if peer_mean is not None and ((up and peer_mean >= abs(WIDE)) or (not up and peer_mean <= WIDE)):
        return "INDUSTRY"
    return "IDIOSYNCRATIC"


def surprise_bucket(pct: float) -> str:
    return "MISS" if pct < -SURPRISE_BAND else "BEAT" if pct > SURPRISE_BAND else "IN_LINE"


def select_8k(submissions: Dict[str, Any], day: date) -> Optional[Dict[str, str]]:
    """Back-compat wrapper: most material filing in [day - 1d, day + 1d] (see select_material_filings)."""
    hits = select_material_filings(submissions, day)
    return hits[0] if hits else None


def select_material_filings(submissions: Dict[str, Any], day: date) -> List[Dict[str, str]]:
    """Every material filing filed on the move session or the one before (after-close releases).

    Covers all material 8-K items (earnings 2.02, M&A 1.01/2.01, officer 5.02, guidance 7.01,
    probes/offerings/buybacks 8.01, non-reliance 4.02), S-3/424B5 offering prospectuses, and
    13D/13G activist stakes. Form 4 insider dumps are surfaced separately by _form4_cluster.
    """
    rec = (submissions.get("filings") or {}).get("recent") or {}
    lo, hi = (day - timedelta(days=1)).isoformat(), (day + timedelta(days=1)).isoformat()
    hits: List[Dict[str, str]] = []
    for form, fd, items, acc, doc in zip(rec.get("form", []), rec.get("filingDate", []), rec.get("items", []),
                                         rec.get("accessionNumber", []), rec.get("primaryDocument", [])):
        if not (lo <= str(fd or "") <= hi):
            continue
        form_s = str(form or "").strip()
        item_s = str(items or "").strip()
        matched = []
        if form_s == "8-K":
            matched = [i for i in MATERIAL_8K_ITEMS if i in [x.strip() for x in item_s.split(",")]]
        elif form_s.upper() in MATERIAL_OTHER_FORMS:
            matched = [form_s]
        if not matched:
            continue
        hits.append({"accession": acc, "primaryDocument": doc, "filingDate": str(fd), "form": form_s,
                     "items": item_s, "matched": ",".join(matched),
                     "kind": "earnings" if "2.02" in matched else "filing"})
    hits.sort(key=lambda h: (h["kind"] == "earnings", h["filingDate"]), reverse=True)
    return hits


def find_exhibit_url(index_html: str, base: str) -> Optional[str]:
    m = re.search(r'href="([^"]*ex-?99(?:\.|_|-)?0?1[^"]*)"', index_html, re.I) or re.search(r'href="([^"]*ex-?99[^"]*)"', index_html, re.I)
    if not m:
        return None
    href = m.group(1)
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        return "https://www.sec.gov" + href
    return base.rsplit("/", 1)[0] + "/" + href


def strip_html(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def _sec_get(url: str, host_json: bool = False) -> str:
    import requests

    from src.clients.sec_edgar_client import SEC_HEADERS

    headers = dict(SEC_HEADERS) if host_json else {"User-Agent": SEC_HEADERS["User-Agent"]}
    r = requests.get(url, headers=headers, timeout=(3, 15))
    r.raise_for_status()
    return r.text


def _form4_cluster(submissions: Dict[str, Any], day: date) -> Optional[str]:
    rec = (submissions.get("filings") or {}).get("recent") or {}
    lo, hi = (day - timedelta(days=2)).isoformat(), (day + timedelta(days=1)).isoformat()
    dates = [str(fd) for form, fd in zip(rec.get("form", []), rec.get("filingDate", []))
             if str(form or "").strip() in ("4", "4/A", "144") and lo <= str(fd or "") <= hi]
    return f"[Form 4/144 insider cluster: {len(dates)} filing(s) across {sorted(set(dates))}]" if len(dates) >= 2 else None


def fetch_filing_text(ticker: str, day: date) -> Optional[str]:
    cik = json.loads(CIK_MAP.read_text()).get(ticker) if CIK_MAP.is_file() else None
    if not cik:
        return None
    subs = json.loads(_sec_get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json", host_json=True))
    f4_note = _form4_cluster(subs, day)
    hits = select_material_filings(subs, day)
    if not hits:
        return f4_note
    hit = hits[0]
    acc_nodash = hit["accession"].replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{hit['accession']}-index.htm"
    index_html = _sec_get(base)
    url = find_exhibit_url(index_html, base) if hit["form"] == "8-K" else None
    if not url:
        doc = str(hit.get("primaryDocument") or "")
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{doc}" if doc else base
    try:
        text = strip_html(_sec_get(url))[:EXHIBIT_CHARS]
    except Exception as e:
        logger.debug("[%s] filing doc fetch failed: %s", ticker, e)
        return f4_note
    prefix = f"[{hit['form']} filed {hit['filingDate']} · items {hit['items'] or 'n/a'}]" + (f" {f4_note}" if f4_note else "")
    return f"{prefix}\n{text}" if text else f4_note


def _ledger_rows(day: date) -> List[Dict[str, Any]]:
    from src.logic import earnings_move

    rows = []
    if earnings_move.LEDGER.is_file():
        for line in earnings_move.LEDGER.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _eps_match(ticker: str, day: date, eps: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    best = None
    for q in (eps.get(ticker, {}) or {}).get("quarters") or []:
        try:
            rd = datetime.strptime(q["reportedDate"], "%Y-%m-%d").date()
            pct = float(q["surprisePercentage"])
        except (KeyError, TypeError, ValueError):
            continue
        gap = abs((rd - day).days)
        if gap <= SURPRISE_MATCH_DAYS and (best is None or gap < best["gap"]):
            best = {"reported": rd.isoformat(), "pct": pct, "bucket": surprise_bucket(pct), "gap": gap}
    return best


def _industry_peers(ticker: str, profiles: Dict[str, Any]) -> List[str]:
    ind = (profiles.get(ticker) or [None, {}])[1].get("industry") if profiles.get(ticker) else None
    if not ind:
        return []
    return sorted(t for t, v in profiles.items() if t != ticker and isinstance(v, list) and len(v) > 1 and v[1].get("industry") == ind)


def _load_profiles() -> Dict[str, Any]:
    return json.loads(PROFILES.read_text()) if PROFILES.is_file() else {}


def download_closes(tickers: Iterable[str], period: str = "2y"):
    """Daily closes from the local bars store first (Schwab/Alpaca), yfinance only as a last resort.

    The old live `yf.download()` path silently failed ('no bar on this date', NaN moves) for most
    names; the local store is the same bar source the scorecard already trusts.
    """
    import pandas as pd

    tk = sorted({str(t).upper() for t in tickers if t})
    if not tk:
        return pd.DataFrame()
    days = 730 if str(period).endswith("y") else 400
    frames = {}
    try:
        from src.tracking.bars_store import fetch_daily

        data = fetch_daily(tk, days=days) or {}
        for sym, bars in data.items():
            if not bars:
                continue
            frames[sym] = pd.Series(
                [b["close"] for b in bars],
                index=pd.to_datetime([str(b["date"])[:10] for b in bars]),
                dtype="float64",
            )
    except Exception as e:
        logger.debug(f"[postmortem] local bars store failed: {e}")
    missing = [t for t in tk if t not in frames]
    if missing:
        try:
            import yfinance as yf

            yf_l = logging.getLogger("yfinance")
            yf_l.setLevel(logging.CRITICAL)
            yf_l.propagate = False
            px = yf.download(missing, period=period, auto_adjust=True, progress=False, group_by="column")["Close"]
            if isinstance(px, pd.Series):
                px = px.to_frame(missing[0])
            for sym in px.columns:
                frames[sym] = px[sym].dropna()
        except Exception as e:
            logger.debug(f"[postmortem] yfinance fallback failed: {e}")
    if not frames:
        return pd.DataFrame()
    return pd.DataFrame(frames).dropna(how="all").sort_index()


def build_card(ticker: str, day: date, closes=None, profiles: Optional[Dict[str, Any]] = None,
               ledger: Optional[List[Dict[str, Any]]] = None, eps: Optional[Dict[str, Any]] = None,
               dw: Optional[Dict[str, Any]] = None, llm: bool = True, filing_fetch=None) -> Dict[str, Any]:
    import pandas as pd

    from src.logic import earnings_move

    ticker = ticker.upper()
    profiles = _load_profiles() if profiles is None else profiles
    peers = _industry_peers(ticker, profiles)
    if closes is None:
        closes = download_closes([ticker, MARKET, *peers])
    ledger = _ledger_rows(day) if ledger is None else ledger
    eps = (json.loads(EPS_CACHE.read_text()) if EPS_CACHE.is_file() else {}) if eps is None else eps

    idx = [pd.Timestamp(d).date() for d in closes.index]
    if day not in idx:
        return {"ticker": ticker, "date": day.isoformat(), "error": "no bar on this date"}
    i = idx.index(day)
    ret = closes.pct_change()
    move = float(ret[ticker].iat[i])
    spy = float(ret[MARKET].iat[i]) if MARKET in closes.columns and pd.notna(ret[MARKET].iat[i]) else None
    peer_cols = [t for t in peers if t in closes.columns and pd.notna(ret[t].iat[i])]
    peer_moves = {t: float(ret[t].iat[i]) for t in peer_cols}
    peer_mean = sum(peer_moves.values()) / len(peer_moves) if peer_moves else None
    ranked = sorted(peer_moves.items(), key=lambda kv: kv[1])
    react = [r for r in ledger if r.get("ticker") == ticker and r.get("report_date") in {day.isoformat(), (day - timedelta(days=1)).isoformat()}]
    label = label_move(move, spy, peer_mean, bool(react))
    fc = earnings_move.forecast(ticker) or {}
    run21 = float(closes[ticker].iat[i - 1] / closes[ticker].iat[i - 22] - 1) if i >= 22 else None
    card = {
        "ticker": ticker, "date": day.isoformat(), "label": label,
        "direction": "RALLY" if move > 0 else "DROP",
        "move_pct": None if _safe_float(move) is None else round(move * 100, 2),
        "market_spy_pct": None if _safe_float(spy) is None else round(spy * 100, 2),
        "industry_ex_self_pct": None if _safe_float(peer_mean) is None else round(peer_mean * 100, 2),
        "peers_worst": [[t, round(v * 100, 2)] for t, v in ranked[:5]],
        "peers_best": [[t, round(v * 100, 2)] for t, v in ranked[-3:]],
        "prior_close": {"run21_pct": None if run21 is None else round(run21 * 100, 2),
                        "ext_z": (dw or {}).get("Ext Z Self Relative"), "iv_rank": (dw or {}).get("Energy IV Rank Pct"),
                        "ext_pct_vs_ma200": (dw or {}).get("Ext Pct vs MA200")},
        "own_history": {"median_abs_pct": round(fc["median_abs"] * 100, 2) if fc else None,
                        "move_vs_median": round(abs(move) / fc["median_abs"], 2) if fc and fc.get("median_abs") else None},
        "ledger": ({k: react[-1].get(k) for k in ("report_date", "implied_move_pct", "own_median_pct", "own_p95_pct")}
                   if react else None),
        "surprise": _eps_match(ticker, day, eps),
    }
    if llm and (label in ("EARNINGS", "IDIOSYNCRATIC") or abs(move) >= 0.05):
        card["why"] = explain(ticker, day, label, filing_fetch or fetch_filing_text,
                              direction=card["direction"])
    return card


def explain(ticker: str, day: date, label: str, filing_fetch, direction: str = "DROP") -> Dict[str, Any]:
    """Why did it move? Date-bounded SEC filing text, then date-bounded headlines, then a local-GPU digest.

    Works symmetrically for rallies (direction='RALLY') and dumps (direction='DROP'); the headline
    window is [day - 1d, day + 1d] so an evaluation at Day 12 never reads today's news.
    """
    source, text = None, None
    try:
        text = filing_fetch(ticker, day)
        source = "SEC filing (8-K / S-3 / 424B / 13D)" if text else None
    except Exception as e:
        logger.debug("[%s] filing fetch failed: %s", ticker, e)
    headlines_meta: Dict[str, Any] = {}
    if not text:
        try:
            from src.clients.news_client import fetch_window_headlines

            win = fetch_window_headlines(ticker, day.isoformat(), pad_days=1)
            headlines_meta = {"source": win.get("source"), "start": win.get("start"), "end": win.get("end"),
                              "headlines": win.get("headlines") or []}
            if win.get("text"):
                text = win["text"]
                source = f"{win['source']} headlines {win['start']}..{win['end']}" if win.get("source") else None
        except Exception as e:
            logger.debug("[%s] headlines failed: %s", ticker, e)
    if not text:
        return {"source": None, "bullets": None, "note": "no filing or headline text", **headlines_meta}
    from src.clients.llm_client import query_local_llm

    verb = "rallied" if str(direction).upper() == "RALLY" else "dropped"
    system = (f"You explain why a stock {verb} on one session for a trader. Use only the text given. "
              "Output exactly 3 bullets: (1) results vs guidance or consensus, (2) guidance/event change: "
              "raised, cut, in-line or none, (3) the stated reason. Say 'not stated' where the text does not say.")
    out = None
    try:
        out = query_local_llm(system_prompt=system, user_prompt=text, max_tokens=600,
                              disable_thinking=True, use_openrouter=False)
    except Exception as e:
        logger.debug("[%s] local-GPU explain failed, deterministic fallback: %s", ticker, e)
    bullets = (out or "").strip() or None
    if not bullets:
        lines = [h for h in (headlines_meta.get("headlines") or [])][:3]
        bullets = "\n".join(f"- {h['headline']}" for h in lines) if lines else None
        source = (source or "") + " · deterministic headline list" if bullets else source
    return {"source": source, "bullets": bullets, **headlines_meta}


def render_markdown(card: Dict[str, Any]) -> str:
    if card.get("error"):
        return f"# {card['ticker']} post-mortem {card['date']}\n\n{card['error']}\n"
    lines = [
        f"# {card['ticker']} post-mortem {card['date']}: {card['move_pct']:+.1f}% ({card['label']})",
        "",
        f"- Market (SPY): {card['market_spy_pct']}% | industry ex-self: {card['industry_ex_self_pct']}%",
        f"- Worst peers: {', '.join(f'{t} {v:+.1f}%' for t, v in card['peers_worst'])}",
        f"- Prior close: 21-bar run {card['prior_close']['run21_pct']}%, Ext Z {card['prior_close']['ext_z']}, "
        f"IV rank {card['prior_close']['iv_rank']}",
    ]
    oh = card.get("own_history") or {}
    if oh.get("median_abs_pct") is not None:
        lines.append(f"- Own median earnings move {oh['median_abs_pct']}%: this move is {oh['move_vs_median']}x")
    if card.get("ledger"):
        lines.append(f"- Ledger: implied {card['ledger'].get('implied_move_pct')}% for report {card['ledger'].get('report_date')}")
    if card.get("surprise"):
        s = card["surprise"]
        lines.append(f"- EPS surprise {s['pct']:+.1f}% ({s['bucket']}, reported {s['reported']})")
    why = card.get("why") or {}
    if why:
        lines += ["", f"## Why ({why.get('source') or 'no source'})", why.get("bullets") or why.get("note") or ""]
    return "\n".join(lines) + "\n"

def write_card(card: Dict[str, Any]) -> Path:
    d = REPORTS / card["date"]
    d.mkdir(parents=True, exist_ok=True)
    md = d / f"{card['ticker']}_postmortem.md"
    md.write_text(render_markdown(card), encoding="utf-8")
    (d / f"{card['ticker']}_postmortem.json").write_text(json.dumps(card, indent=2, default=str), encoding="utf-8")
    return md


def notify_card(card: Dict[str, Any], notifier=None) -> bool:
    if notifier is None:
        from src.tracking.notify import notify as notifier
    title = f"POSTMORTEM {card['ticker']} {card['move_pct']:+.1f}% {card['label']}"
    body = f"{card['date']}: {card['label']}; SPY {card['market_spy_pct']}%, industry {card['industry_ex_self_pct']}%"
    return notifier("RISK", title, body, dedupe_key=f"POSTMORTEM:{card['ticker']}:{card['date']}")


def scan(day: Optional[date] = None, notifier=None, closes=None) -> Dict[str, Any]:
    """Nightly: held + watch names + profile universe; cards for -10% dumps OR +10% rallies,
    or 2x own median on an earnings day (symmetric, so winners are explained too)."""
    from src.logic import earnings_move

    profiles = _load_profiles()
    held = _names("schwab_portfolio.db", "select distinct symbol from schwab_positions")
    watch = _names("research_watch.db", "select ticker from watch_targets")
    universe = sorted(set(profiles) | set(held) | set(watch))
    closes = download_closes(universe, period="10d") if closes is None else closes
    if closes is None or closes.empty:
        return {"date": (day or date.today()).isoformat(), "hits": 0, "note": "no bars available"}
    last = closes.index[-1]
    day = day or (last.date() if hasattr(last, "date") else last)
    if day.isoformat() not in closes.index.strftime("%Y-%m-%d"):
        return {"date": day.isoformat(), "hits": 0, "note": "no bar on this date"}
    r = closes.pct_change(fill_method=None).loc[closes.index.strftime("%Y-%m-%d") == day.isoformat()].iloc[0]
    ledger = _ledger_rows(day)
    recent_report = {(x["ticker"]) for x in ledger if x.get("report_date") in {day.isoformat(), (day - timedelta(days=1)).isoformat()}}
    hits = []
    for t in closes.columns:
        v = r.get(t)
        if v is None or v != v:
            continue
        med = (earnings_move.forecast(t) or {}).get("median_abs")
        if v <= DROP or v >= RALLY or (t in recent_report and med and abs(v) >= 2 * med):
            hits.append(t)
    out = {"date": day.isoformat(), "hits": len(hits), "cards": []}
    mine = set(held) | set(watch)
    for t in hits:
        try:
            card = build_card(t, day, profiles=profiles, llm=True)
            write_card(card)
        except Exception as e:
            logger.warning("[%s] postmortem card failed: %s", t, e)
            continue
        # Notify only held/watch names: a market-wide selloff would otherwise send one message per universe name.
        if t in mine:
            notify_card(card, notifier)
        out["cards"].append({"ticker": t, "label": card.get("label"), "move_pct": card.get("move_pct"),
                             "direction": card.get("direction")})
    return out


def _names(db: str, sql: str) -> List[str]:
    import sqlite3

    p = config.BASE_DIR / "data" / db
    if not p.is_file():
        return []
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True, timeout=5)
        out = [str(r[0]).upper() for r in c.execute(sql) if r[0]]
        c.close()
        return out
    except sqlite3.Error:
        return []


def _whipsaw_same_side_block(ticker: str, today: date, lookback_days: int = 21, min_stops: int = 2) -> str:
    """Flag >= min_stops consecutive STOP_BREACHED outcomes on the same side in suggestions."""
    import sqlite3

    p = config.research_watch_db_path()
    if not p.is_file():
        return ""
    cutoff = (today - timedelta(days=lookback_days)).isoformat()
    alerts: List[str] = []
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
        try:
            for side in ("LONG", "SHORT"):
                rows = conn.execute(
                    "SELECT date, exit_reason FROM suggestions "
                    "WHERE UPPER(ticker) = ? AND UPPER(side) = ? AND date >= ? AND exit_reason IS NOT NULL "
                    "AND exit_reason NOT IN ('NOT_FILLED', 'MISSED_RUNAWAY', 'EXPIRED_CEILING') "
                    "ORDER BY date DESC, id DESC LIMIT 10",
                    (ticker.upper(), side, cutoff),
                ).fetchall()
                streak = 0
                latest_dt = ""
                for r_date, r_exit in rows:
                    if r_exit == "STOP_BREACHED":
                        streak += 1
                        latest_dt = latest_dt or str(r_date or "")
                    else:
                        break
                if streak >= min_stops:
                    opp = "LONG (reclaim/reversal)" if side == "SHORT" else "SHORT / stand aside"
                    alerts.append(
                        f"WHIPSAW_SAME_SIDE ({ticker.upper()}): {streak} consecutive {side} STOP_BREACHED outcomes "
                        f"(latest {latest_dt}). Do not repeat the same-side thesis blindly — evaluate {opp} "
                        f"and verify fundamental confirmation before arming another {side}."
                    )
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return "\n".join(alerts)


def recent_card_block(ticker: str, today: Optional[date] = None, days: int = 30, max_chars: int = 1500) -> str:
    """Latest post-mortem text + consecutive-stopout whipsaw warning for the judge's prior-plan context."""
    today = today or date.today()
    parts: List[str] = []
    whipsaw = _whipsaw_same_side_block(ticker, today=today)
    if whipsaw:
        parts.append(whipsaw)
    for back in range(days + 1):
        d = today - timedelta(days=back)
        md = REPORTS / d.isoformat() / f"{ticker.upper()}_postmortem.md"
        if md.is_file():
            parts.append("RECENT POST-MORTEM (measured context and filing text; not a veto):\n"
                         + md.read_text(encoding="utf-8")[:max_chars])
            break
    return "\n\n".join(parts)
