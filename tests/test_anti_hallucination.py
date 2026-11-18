"""
tests/test_anti_hallucination.py
================================
Unit tests for the Institutional Anti-Hallucination Protocol (AHP) Engine.
"""

import pytest
from src.logic.anti_hallucination import (
    ANTI_HALLUCINATION_DIRECTIVE,
    ensure_anti_hallucination_directive,
    verify_math_identity,
    extract_citations,
    verify_citations,
    verify_quote_timestamp,
    verify_geometry,
    audit_llm_response,
)


def test_directive_injection():
    # 1. Plain prompt gets directive appended
    base_prompt = "You are a senior quantitative risk manager."
    enriched = ensure_anti_hallucination_directive(base_prompt)
    assert base_prompt in enriched
    assert "[MANDATORY ANTI-HALLUCINATION PROTOCOL" in enriched

    # 2. Idempotent: already containing directive is not duplicated
    double_enriched = ensure_anti_hallucination_directive(enriched)
    assert double_enriched.count("[MANDATORY ANTI-HALLUCINATION PROTOCOL") == 1

    # 3. None or empty returns bare directive
    assert ensure_anti_hallucination_directive("") == ANTI_HALLUCINATION_DIRECTIVE
    assert ensure_anti_hallucination_directive(None) == ANTI_HALLUCINATION_DIRECTIVE


def test_verify_math_identity():
    # Valid Long R:R: (120 - 100) / (100 - 90) = 20 / 10 = 2.0
    ok, computed_rr, err = verify_math_identity(entry=100.0, stop=90.0, target=120.0, claimed_rr=2.0)
    assert ok is True
    assert computed_rr == 2.0
    assert err is None

    # Hallucinated mental math: claimed 3.5 when actual is 2.0
    ok, computed_rr, err = verify_math_identity(entry=100.0, stop=90.0, target=120.0, claimed_rr=3.5)
    assert ok is False
    assert computed_rr == 2.0
    assert "Claimed R:R (3.50) does not match deterministic R:R (2.00)" in err

    # Stop above entry (inverted risk)
    ok, computed_rr, err = verify_math_identity(entry=100.0, stop=105.0, target=120.0)
    assert ok is False
    assert "non-positive" in err.lower()


def test_extract_and_verify_citations():
    text = "Based on guidance in [S1] and margins in [S3], with excess return from [DW:Excess Return 20d]."
    cites = extract_citations(text)
    assert cites["sources"] == ["S1", "S3"]
    assert cites["dw_fields"] == ["Excess Return 20d"]

    # 1. Matching valid sets
    valid_sources = {"S1", "S2", "S3", "S4"}
    valid_dw = {"Excess Return 20d", "ATR14"}
    ok, violations = verify_citations(text, valid_source_ids=valid_sources, valid_dw_keys=valid_dw)
    assert ok is True
    assert len(violations) == 0

    # 2. Phantom source citation
    bad_sources = {"S1", "S2"}  # S3 missing
    ok, violations = verify_citations(text, valid_source_ids=bad_sources, valid_dw_keys=valid_dw)
    assert ok is False
    assert any("[S3]" in v for v in violations)

    # 3. Phantom DataWindow key
    bad_dw = {"ATR14"}  # Excess Return missing
    ok, violations = verify_citations(text, valid_source_ids=valid_sources, valid_dw_keys=bad_dw)
    assert ok is False
    assert any("[DW:Excess Return 20d]" in v for v in violations)


def test_verify_quote_timestamp():
    # Stamped quote passes
    text_stamped = "QQQ is currently trading at $657.00 (spot, 15:59 ET) with strong volume."
    ok, warnings = verify_quote_timestamp(text_stamped)
    assert ok is True
    assert len(warnings) == 0

    # Unstamped quote triggers warning
    text_unstamped = "QQQ is currently trading at $657.00 with strong volume."
    ok, warnings = verify_quote_timestamp(text_unstamped)
    assert ok is False
    assert any("without required timestamp" in w for w in warnings)


def test_verify_geometry():
    # Clean Long geometry
    ok, reasons = verify_geometry(
        side="LONG",
        entry_low=100.0,
        entry_high=105.0,
        stop=95.0,
        target_1=120.0,
        target_2=130.0,
    )
    assert ok is True
    assert len(reasons) == 0

    # Broken Long geometry: Stop >= Entry Low
    ok, reasons = verify_geometry(
        side="LONG",
        entry_low=100.0,
        entry_high=105.0,
        stop=102.0,
        target_1=120.0,
    )
    assert ok is False
    assert any("stop ($102.00) >= Entry low ($100.00)" in r for r in reasons)

    # NO_ENTRY plan with valid stop & target passes
    ok, reasons = verify_geometry(
        side="LONG",
        entry_low=0.0,
        entry_high=0.0,
        stop=95.0,
        target_1=120.0,
        entry_type="NO_ENTRY",
    )
    assert ok is True


def test_audit_llm_response_end_to_end():
    text = (
        "The setup offers an R:R of 2.0:1 [S1] based on [DW:Close]. "
        "Spot price sits at $105.00 (spot, 15:59 ET)."
    )
    context = {
        "valid_source_ids": ["S1", "S2"],
        "valid_dw_keys": ["Close", "ATR14"],
        "plan": {
            "side": "LONG",
            "entry_high": 105.0,
            "entry_zone_low": 100.0,
            "entry_zone_high": 105.0,
            "tactical_stop": 95.0,
            "target_1": 125.0,
        },
    }
    audit = audit_llm_response(text, context=context)
    assert audit["status"] == "PASS"
    assert audit["is_valid"] is True
    assert len(audit["violations"]) == 0
