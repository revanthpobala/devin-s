"""Focused regression tests for chat-mining fixes (Steps 1-3)."""
from __future__ import annotations

import json


def test_parse_cached_flow_sentiment_maps_schwab_labels(tmp_path, monkeypatch):
    from src import config as cfg
    from src.tracking import regime_snapshot as rs

    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path)
    cases = [
        ("ALLE", "• **Chain-Wide Sentiment (90d):** Bullish Call Activity (P/C 0.00)", "BULLISH_SWEEPS"),
        ("BAD", "• **Analyst Query Intent:** Check bullish call activity\n• **Chain-Wide Sentiment (90d):** Heavy Put Activity (P/C 1.80)", "BEARISH_SWEEPS"),
        ("MIX", "• **Chain-Wide Sentiment (90d):** Balanced / Two-Way Chain (P/C 1.00)", "MIXED"),
        ("STE", "No unusual options flow detected for STE in the next 90 days.", "NEUTRAL"),
        ("NONE", "• **Analyst Query Intent:** Check bullish call activity only", None),
    ]
    for sym, body, want in cases:
        d = tmp_path / "data" / "raw" / "2026-12-20" / sym
        d.mkdir(parents=True)
        (d / f"{sym}_schwab_flow_abcd1234.json").write_text(json.dumps({"data": body}), encoding="utf-8")
        assert rs._parse_cached_flow_sentiment(sym, date_str="2026-12-20") == want
    assert rs._parse_cached_flow_sentiment("MISSING", date_str="2026-12-20") is None


def test_ticker_parser_ago_and_case_sensitive_collisions():
    from src.ui.services.copilot_context import _detect_ticker_metadata

    assert _detect_ticker_metadata("Will check tomorrow. But I genuinely feel like I missed buying that dip a couple of days ago")["tickers"] == ["GENERAL"]
    assert _detect_ticker_metadata("net revenue beat?")["tickers"] == ["GENERAL"]
    assert _detect_ticker_metadata("$AGO chart")["tickers"] == ["AGO"]
    assert _detect_ticker_metadata("AGO earnings")["tickers"] == ["AGO"]
    assert _detect_ticker_metadata("NET breakout")["tickers"] == ["NET"]
    assert _detect_ticker_metadata("why did amd drop")["tickers"] == ["AMD"]
    assert _detect_ticker_metadata("missed IREN, CBRS")["tickers"] == ["IREN", "CBRS"]


def test_should_force_live_tools_gate():
    from src.ui.routes.copilot import _should_force_live_tools

    assert _should_force_live_tools("what did u get wrrong", "AXON") is True
    assert _should_force_live_tools("did it cross my stop today?", "NVDA") is True
    assert _should_force_live_tools("what is a stop loss?", "NVDA") is False
    assert _should_force_live_tools("what happened today", "GENERAL") is False
    assert _should_force_live_tools("explain the business model", "MSFT") is False


def test_copilot_stream_guards_present():
    from pathlib import Path

    txt = Path(r"D:\My-Projects\Stock\src\ui\routes\copilot.py").read_text(encoding="utf-8")
    assert "_probe_local_is_glimmer()" in txt
    assert 'create_kwargs.get("tool_choice") == "required"' in txt
    assert "isinstance(_last_c, list)" in txt
    ctx_txt = Path(r"D:\My-Projects\Stock\src\ui\services\copilot_context.py").read_text(encoding="utf-8")
    assert "len(_real_detected) == 1" in ctx_txt
