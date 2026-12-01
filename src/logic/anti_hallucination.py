"""
src/logic/anti_hallucination.py
===============================
Institutional Anti-Hallucination Protocol (AHP) Engine.
Enforces ground-truth supremacy, deterministic arithmetic, primary-source tool grounding,
citation verification, and geometry invariants across all LLM interaction points.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# Universal prompt directive injected into LLM calls
ANTI_HALLUCINATION_DIRECTIVE = """
[MANDATORY ANTI-HALLUCINATION PROTOCOL — ZERO TOLERANCE]:
1. GROUND TRUTH SUPREMACY: You have NO native memory of current market prices, live quotes, earnings dates, or financial results. All facts, prices, dates, and metrics MUST come strictly from the provided context or explicit tool calls. NEVER fabricate, estimate, or assert numbers from training weights.
2. ZERO MENTAL ARITHMETIC: Do NOT compute mathematical formulas mentally. R:R ratios, price differences, percentages, spread payouts, and position sizes MUST be verified deterministically via tools (`execute_python_code`) or match the provided mathematical engine values.
3. MANDATORY PRIMARY-SOURCE TOOL GROUNDING:
   - Live Quotes: Must cite live real-time quote feed with timestamp ($X.XX, spot HH:MM ET). Never quote historical report prices as today's price.
   - Price Crossings & Candles: Must call `get_candles` or `get_prior_plan_outcome` — never guess whether a level was touched or crossed.
   - Earnings & Financial Facts: Must call `fetch_earnings_release` (SEC 8-K Item 2.02) or `fetch_sec_filings` (10-K/10-Q). If no filing exists on EDGAR, state explicitly: "The official 8-K has not yet been filed on SEC EDGAR."
   - Dealer Gamma & Walls: Must call `fetch_gex`.
   - Options Chains: Must call `fetch_options_chain`.
4. CITATION & PROVENANCE: Every key quantitative claim or historical observation must cite an exact source token: `[S<n>]`, `[DW:<field>]`, or `[TOOL:<name>]`. If a fact is ungrounded or absent, state "Data unavailable" or "Unverified" rather than guessing.
5. GEOMETRY & ANTI-CHASE INVARIANTS: Trade levels must satisfy Tactical Stop < Entry Low <= Entry High < Target 1 (for Long). If spot price is extended beyond the entry ceiling such that R:R < 2.0:1, you MUST enforce the anti-chase discipline: state NO ENTRY AT MARKET / WAIT FOR PULLBACK.
6. ANTI-SYCOPHANCY & VETO PERSISTENCE: NEVER flip an AVOID, CASH_SKIP, or SPY<=20EMA swing veto into approval ("good fill target", "reasonable entry") just because the user says they placed or want to place an order. Repeat the veto plainly, recommend cancelling/standing aside, and state the hard invalidation level if they keep the order anyway.
7. MULTI-LEG HEDGE INTEGRITY: On defined-risk multi-leg spreads (Iron Condor, Strangle, Collar) ahead of a Tier-1 binary catalyst (NVDA, FOMC, CPI, earnings), NEVER recommend closing only the winning protective wing while leaving the threatened short wing unhedged — recommend closing the full structure or rolling/hedging the threatened wing.
8. TOOL PROVENANCE & DATA-SOURCE HONESTY: A tool result exists only if it appears as a tool message in THIS turn. The pre-built context is DESK CONTEXT, not a tool result. Never say "the screener run returned..." or "I ran <tool>" unless that tool's result is in this turn. If a screener manifest is missing, say "no screener run exists for <date>"; never describe survivors.json (the research queue) as screener candidates, and never call missing fields "MONITOR" or "no edge".
""".strip()

_CITE_S_REGEX = re.compile(r"\[S(\d+)\]")
_CITE_DW_REGEX = re.compile(r"\[DW:([^\]]+)\]")
_CITE_L_REGEX = re.compile(r"\[L:([^\]]+)\]")
_PRICE_STAMP_REGEX = re.compile(r"\$(\d+(?:\.\d+)?)\s*\((?:spot|close|live),\s*([^)]+)\)", re.IGNORECASE)
_RR_CLAIM_REGEX = re.compile(r"(?:R:R|reward[\s\-:]*to[\s\-:]*risk|risk[\s\-:]*to[\s\-:]*reward)[\s:]*([0-9.]+)(?:\s*:\s*([0-9.]+))?", re.IGNORECASE)


def ensure_anti_hallucination_directive(system_prompt: str) -> str:
    """Appends the Anti-Hallucination Directive to a system prompt if not already present."""
    if not system_prompt:
        return ANTI_HALLUCINATION_DIRECTIVE
    if "[MANDATORY ANTI-HALLUCINATION PROTOCOL" in system_prompt:
        return system_prompt
    return f"{system_prompt.strip()}\n\n{ANTI_HALLUCINATION_DIRECTIVE}"


def verify_math_identity(
    entry: float,
    stop: float,
    target: float,
    claimed_rr: Optional[float] = None,
    tolerance: float = 0.05,
    side: str = "LONG",
) -> Tuple[bool, float, Optional[str]]:
    """Calculates exact R:R and verifies whether a claimed R:R matches within tolerance.
    
    Formula (Long): (target - entry) / (entry - stop)
    Returns: (is_valid, computed_rr, error_message)
    """
    side = (side or "LONG").upper()
    try:
        entry = float(entry)
        stop = float(stop)
        target = float(target)
    except (ValueError, TypeError):
        return False, 0.0, "Invalid numerical inputs for levels."

    if side == "LONG":
        risk = entry - stop
        reward = target - entry
        if risk <= 0:
            return False, 0.0, f"Long risk non-positive (entry ${entry:.2f} <= stop ${stop:.2f})."
        if reward <= 0:
            return False, 0.0, f"Long reward non-positive (target ${target:.2f} <= entry ${entry:.2f})."
    else:
        risk = stop - entry
        reward = entry - target
        if risk <= 0:
            return False, 0.0, f"Short risk non-positive (stop ${stop:.2f} <= entry ${entry:.2f})."
        if reward <= 0:
            return False, 0.0, f"Short reward non-positive (entry ${entry:.2f} <= target ${target:.2f})."

    computed_rr = round(reward / risk, 4)

    if claimed_rr is not None:
        try:
            claimed_rr = float(claimed_rr)
            diff = abs(claimed_rr - computed_rr)
            if diff > tolerance:
                return False, computed_rr, (
                    f"Claimed R:R ({claimed_rr:.2f}) does not match deterministic R:R ({computed_rr:.2f}) "
                    f"within tolerance ±{tolerance:.2f} (levels: entry ${entry:.2f}, stop ${stop:.2f}, target ${target:.2f})."
                )
        except (ValueError, TypeError):
            return False, computed_rr, "Invalid claimed R:R format."

    return True, computed_rr, None


def extract_citations(text: str) -> Dict[str, List[str]]:
    """Extracts all source citations [S<n>], [DW:<field>], and [L:<level>] from text."""
    if not text:
        return {"sources": [], "dw_fields": [], "levels": []}

    sources = [f"S{m}" for m in _CITE_S_REGEX.findall(text)]
    dw_fields = [m.strip() for m in _CITE_DW_REGEX.findall(text)]
    levels = [m.strip() for m in _CITE_L_REGEX.findall(text)]

    return {
        "sources": sorted(list(set(sources))),
        "dw_fields": sorted(list(set(dw_fields))),
        "levels": sorted(list(set(levels))),
    }


def verify_citations(
    text: str,
    valid_source_ids: Optional[Set[str]] = None,
    valid_dw_keys: Optional[Set[str]] = None,
) -> Tuple[bool, List[str]]:
    """Verifies that citations in text exist in the provided valid sources and datawindow keys."""
    violations: List[str] = []
    cites = extract_citations(text)

    if valid_source_ids is not None:
        for s in cites["sources"]:
            if s not in valid_source_ids:
                violations.append(f"Cited source [{s}] does not exist in active context sources.")

    if valid_dw_keys is not None:
        for dw in cites["dw_fields"]:
            if dw not in valid_dw_keys:
                violations.append(f"Cited DataWindow key [DW:{dw}] does not exist in DataWindow.")

    return len(violations) == 0, violations


def verify_quote_timestamp(text: str) -> Tuple[bool, List[str]]:
    """Checks whether text cites price quotes with timestamps."""
    warnings: List[str] = []
    matches = _PRICE_STAMP_REGEX.findall(text)
    if not matches:
        # Check if text mentions spot price without a timestamp
        spot_mentions = re.findall(r"(?:spot|live\s*price|trading\s*at)[\s:]*\$?([0-9.]+)", text, re.IGNORECASE)
        if spot_mentions:
            warnings.append(
                f"Text mentions spot price ({spot_mentions[0]}) without required timestamp format '$X.XX (spot, HH:MM ET)'."
            )
    return len(warnings) == 0, warnings


def verify_geometry(
    side: str,
    entry_low: float,
    entry_high: float,
    stop: float,
    target_1: float,
    target_2: float = 0.0,
    breakout: float = 0.0,
    entry_type: str = "LIMIT",
) -> Tuple[bool, List[str]]:
    """Verifies trade plan geometry invariants."""
    reasons: List[str] = []
    side = (side or "LONG").upper()
    entry_type = (entry_type or "LIMIT").upper()

    if entry_type == "NO_ENTRY":
        # NO_ENTRY requires valid stop and target
        if stop <= 0 or target_1 <= 0:
            reasons.append("NO_ENTRY plan requires valid tactical_stop > 0 and target_1 > 0.")
        elif side == "LONG" and stop >= target_1:
            reasons.append("Long NO_ENTRY plan has tactical_stop >= target_1.")
        return len(reasons) == 0, reasons

    if side == "LONG":
        eff_low = breakout if entry_type == "BREAKOUT" and breakout > 0 else entry_low
        eff_high = breakout if entry_type == "BREAKOUT" and breakout > 0 else entry_high

        if eff_low <= 0 or eff_high <= 0:
            reasons.append(f"Effective entry levels non-positive (low={eff_low}, high={eff_high}).")
        if stop <= 0:
            reasons.append(f"Tactical stop non-positive (${stop:.2f}).")
        if target_1 <= 0:
            reasons.append(f"Target 1 non-positive (${target_1:.2f}).")
        if stop >= eff_low and eff_low > 0:
            reasons.append(f"Tactical stop (${stop:.2f}) >= Entry low (${eff_low:.2f}).")
        if eff_high >= target_1 and eff_high > 0 and target_1 > 0:
            reasons.append(f"Entry high (${eff_high:.2f}) >= Target 1 (${target_1:.2f}).")
        if target_2 > 0 and target_1 >= target_2:
            reasons.append(f"Target 1 (${target_1:.2f}) >= Target 2 (${target_2:.2f}).")
    else:
        reasons.append("SHORT setups currently disabled under post-COVID long-only edge rules.")

    return len(reasons) == 0, reasons


def audit_llm_response(text: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Universal audit pipeline that validates an LLM response against the Anti-Hallucination Protocol.
    
    Checks:
    1. Citation verification against context sources and DataWindow keys
    2. Mathematical consistency on R:R and spread calculations
    3. Spot price timestamping
    4. Plan geometry if a plan is embedded or provided in context
    """
    context = context or {}
    violations: List[str] = []
    warnings: List[str] = []
    metrics_checked: Dict[str, Any] = {}

    # 1. Citations
    valid_sources = set(context.get("valid_source_ids") or [])
    valid_dw = set(context.get("valid_dw_keys") or [])
    if valid_sources or valid_dw:
        c_ok, c_violations = verify_citations(
            text,
            valid_source_ids=valid_sources if valid_sources else None,
            valid_dw_keys=valid_dw if valid_dw else None,
        )
        if not c_ok:
            violations.extend(c_violations)
        metrics_checked["citations_extracted"] = extract_citations(text)

    # 2. Mathematical Consistency (if plan levels exist in context or text)
    plan = context.get("plan") or {}
    entry = float(plan.get("entry_high") or plan.get("entry_zone_high") or plan.get("entry_price") or 0.0)
    stop = float(plan.get("tactical_stop") or plan.get("stop") or 0.0)
    target = float(plan.get("target_1") or plan.get("target") or 0.0)

    if entry > 0 and stop > 0 and target > 0:
        claimed_match = _RR_CLAIM_REGEX.search(text)
        claimed_val = None
        if claimed_match:
            try:
                g1 = claimed_match.group(1)
                g2 = claimed_match.group(2)
                if g2:
                    claimed_val = float(g1) / float(g2)
                else:
                    claimed_val = float(g1)
            except Exception:
                claimed_val = None

        m_ok, computed_rr, m_err = verify_math_identity(
            entry=entry,
            stop=stop,
            target=target,
            claimed_rr=claimed_val,
            side=plan.get("side", "LONG"),
        )
        metrics_checked["computed_rr"] = computed_rr
        metrics_checked["claimed_rr"] = claimed_val
        if not m_ok and m_err:
            violations.append(m_err)

    # 3. Geometry verification (if plan present)
    if plan:
        g_ok, g_reasons = verify_geometry(
            side=plan.get("side", "LONG"),
            entry_low=float(plan.get("entry_zone_low") or plan.get("entry_low") or 0.0),
            entry_high=float(plan.get("entry_zone_high") or plan.get("entry_high") or 0.0),
            stop=float(plan.get("tactical_stop") or plan.get("stop") or 0.0),
            target_1=float(plan.get("target_1") or plan.get("target") or 0.0),
            target_2=float(plan.get("target_2") or 0.0),
            breakout=float(plan.get("breakout_level") or 0.0),
            entry_type=str(plan.get("entry_type") or "LIMIT"),
        )
        if not g_ok:
            violations.extend(g_reasons)

    # 4. Spot Price Timestamping
    t_ok, t_warnings = verify_quote_timestamp(text)
    if not t_ok:
        warnings.extend(t_warnings)

    # 5. Covered-Call Per-Account Contract Cap Check
    _, cc_violations = sanitize_covered_call_sizing(text, held_map=(context or {}).get("held_map"))
    if cc_violations:
        violations.extend(cc_violations)

    status = "FAIL" if violations else ("WARN" if warnings else "PASS")

    return {
        "status": status,
        "is_valid": len(violations) == 0,
        "violations": violations,
        "warnings": warnings,
        "metrics_checked": metrics_checked,
    }


def sanitize_covered_call_sizing(
    text: str,
    held_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[str, List[str]]:
    """Clamp covered-call contract counts and total dollar credits to per-account deliverable Schwab lots."""
    if not text or not re.search(r"(?i)(?:covered[\s-]+call|\bsell\b[^\n]{0,40}\bcall|\b\d+(?:\.\d+)?C\b)", text):
        return text, []
    if held_map is None:
        try:
            from src.tracking.schwab_portfolio_manager import get_held_equity_map

            held_map = get_held_equity_map() or {}
        except Exception:
            held_map = {}
    if not held_map:
        return text, []

    multi_syms = sorted((k for k in held_map if len(k) >= 2), key=len, reverse=True)
    one_syms = sorted((k for k in held_map if len(k) == 1), key=len, reverse=True)
    pat_parts = [r"\b(?:" + "|".join(re.escape(s) for s in multi_syms) + r")\b"] if multi_syms else []
    if one_syms:
        o_alt = "|".join(re.escape(s) for s in one_syms)
        pat_parts.append(r"(?:\$(" + o_alt + r")\b|\*\*(" + o_alt + r")\*\*|\b(" + o_alt + r")(?=\s+202\d-\d{2}-\d{2}\b|\s+—))")
    sym_re = re.compile("|".join(pat_parts)) if pat_parts else re.compile(r"(?!x)x")
    hdr_re = re.compile(r"^\s*(?:#{1,4}\s*|\*\*\s*)?(?:\d+\.\s*)?(?:\*\*\s*)?\$?(" + "|".join(re.escape(s) for s in sorted(held_map, key=len, reverse=True)) + r")\b")
    spread_or_buy_re = re.compile(
        r"(?i)(?:\b(?:spread|vertical|condor|strangle|straddle|collar|butterfly|pmcc)\b"
        r"|\b(?:buy|long)\s+(?:\*\*)?\d+\s*(?:contracts?\b|x\b)"
        r"|\b\d{2,5}(?:\.\d+)?[CP]\s*/\s*\$?\d{2,5})"
    )
    violations: List[str] = []
    out_lines: List[str] = []
    active_sym: Optional[str] = None

    def _extract_line_syms(ln: str) -> List[str]:
        found = []
        for m in sym_re.finditer(ln):
            tok = next((g for g in m.groups() if g), m.group(0)).lstrip("$*").rstrip("*")
            if tok in held_map and tok not in found:
                found.append(tok)
        return found

    def _fix_credit_on_line(ln: str, cap: int) -> str:
        m_mid = re.search(r"(?:mid|@|credit)\s*\$?(\d+\.\d{1,2})\b", ln, re.IGNORECASE)
        if not m_mid or cap <= 0:
            return ln
        mid_v = float(m_mid.group(1))
        true_cred = round(cap * 100.0 * mid_v)
        if true_cred <= 0:
            return ln

        def _repl_cred(mc: re.Match) -> str:
            pfx, raw_num, sfx = mc.group(1), mc.group(2), mc.group(3)
            val = float(raw_num.replace(",", ""))
            has_cred_word = bool(re.search(r"(?i)credit|premium", sfx))
            has_arrow = bool(re.search(r"→|->", pfx))
            if not (has_cred_word or has_arrow):
                return mc.group(0)
            if val >= max(150.0, true_cred * 1.35) and abs(val - true_cred) > max(15.0, true_cred * 0.08):
                return f"{pfx}${true_cred:,}{sfx}"
            return mc.group(0)

        return re.sub(
            r"((?:→|->|=)\s*~?|~\s*)\$(\d{1,3}(?:,\d{3})+|\d{3,6})(\s*(?:total\s+)?(?:credit|premium)\b|,|\b)",
            _repl_cred,
            ln,
            flags=re.IGNORECASE,
        )

    for ln in text.splitlines():
        hm = hdr_re.search(ln)
        if hm:
            active_sym = hm.group(1)
        line_syms = _extract_line_syms(ln)
        sym = line_syms[0] if len(line_syms) == 1 else (line_syms[0] if line_syms else active_sym)
        is_call_line = bool(re.search(r"(?i)(?:\bcall\b|\bcovered\b|\b\d{2,5}(?:\.\d+)?C\b)", ln))
        if not sym or sym not in held_map or not is_call_line or spread_or_buy_re.search(ln):
            out_lines.append(ln)
            continue

        info = held_map[sym]
        cap = int(info.get("available_cc_lots") if "available_cc_lots" in info else int(float(info.get("quantity") or 0) // 100))
        new_ln = ln
        line_was_clamped = False

        def _clamp_sell(m: re.Match) -> str:
            nonlocal line_was_clamped
            pre, n_s, unit = m.group(1), m.group(2), m.group(3)
            n = int(n_s)
            if n <= max(1, cap) and cap >= 1:
                return m.group(0)
            line_was_clamped = True
            if cap <= 0:
                violations.append(f"{sym}: blocked uncovered short call ({n} contracts suggested with 0 available 100-share lots).")
                return f"{pre}0 contracts [⚠️ UNCOVERED — <100 uncovered shares per account] "
            violations.append(f"{sym}: clamped hallucinated {n} covered-call contracts down to {cap} deliverable lot(s).")
            u_clean = ("contract" if cap == 1 else "contracts") if "contract" in unit.lower() else "x"
            return f"{pre}{cap}{' ' if 'contract' in u_clean else ''}{u_clean}"

        new_ln = re.sub(
            r"((?:sell|write)\s+(?:\*\*)?)(\d+)\s*(contracts?\b|x\b)",
            _clamp_sell,
            new_ln,
            flags=re.IGNORECASE,
        )

        def _clamp_x(m: re.Match) -> str:
            nonlocal line_was_clamped
            if re.search(r"(?i)\b(?:buy|long)\b", ln):
                return m.group(0)
            pre, n_s = m.group(1), m.group(2)
            n = int(n_s)
            if cap >= 1 and n > cap:
                line_was_clamped = True
                violations.append(f"{sym}: clamped '{m.group(0)}' down to x{cap} deliverable lot(s).")
                return f"{pre}x{cap}"
            if cap <= 0 and n >= 1:
                line_was_clamped = True
                violations.append(f"{sym}: blocked '{m.group(0)}' with 0 deliverable 100-share lots.")
                return f"{pre}x0 [⚠️ UNCOVERED]"
            return m.group(0)

        new_ln = re.sub(r"(\b\d{2,5}(?:\.\d+)?C(?:\*\*)?\s+)x(\d+)\b", _clamp_x, new_ln)
        if cap >= 1 and (line_was_clamped or re.search(r"(?i)(?:mid|@)\s*\$?\d+\.\d{1,2}[^\n]{0,40}(?:→|->)", new_ln)):
            new_ln = _fix_credit_on_line(new_ln, cap)
        out_lines.append(new_ln)

    return "\n".join(out_lines), violations

