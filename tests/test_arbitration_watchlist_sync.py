"""Tests for Arbitration Binding Levels extraction and Watchlist Sync integrity.

Ensures that:
1. deterministic.py:render() always embeds a canonical ```json:watch_levels block into <ticker>_arbitration.md.
2. report_level_extractor.py never falls back to Model A's draft _summary.md when arbitration exists.
3. Arbitration binding levels (e.g. tactical_stop complying with 0.70xATR noise floor) are preserved
   and successfully indexed into the watchlist DB.
"""

import json
from pathlib import Path
import pytest

from src import config
from src.logic.deep_research import deterministic as det
from src.logic.report_level_extractor import extract_watch_levels_from_report


def test_deterministic_render_emits_json_watch_levels():
    lv = {
        "entry_low": {"level": "PINE_ZONE_LOW", "price": 147.40, "source": "Pine"},
        "entry_high": {"level": "RR_FLOOR_LIMIT", "price": 150.21, "source": "code"},
        "stop": {"level": "ATR_FLOOR_STOP", "price": 135.38, "source": "code"},
        "target_1": {"level": "PINE_TARGET", "price": 179.87, "source": "Pine"},
        "target_2": {"level": "AVWAP_RESISTANCE", "price": 205.31, "source": "Pine"},
    }
    facts = {
        "bar_date": "2026-11-13",
        "close": 155.0,
        "live": 155.34,
        "atr": 17.17,
        "forming": True,
        "earnings_date": "2026-12-01",
        "earnings_days": 11,
    }
    watch = {
        "verdict": "ARMED",
        "earnings_stance": "EXIT_BEFORE",
        "levels_source": "contract",
        "shares_plan": {
            "side": "LONG",
            "entry_type": "LIMIT",
            "entry_zone_low": 147.40,
            "entry_zone_high": 150.21,
            "tactical_stop": 135.38,
            "target_1": 179.87,
            "target_2": 205.31,
        },
    }

    md = det.render(
        "MRVL",
        "2026-11-13",
        "LONG",
        watch,
        {"levels": lv, "entry_kind": "LIMIT", "verdict": "ARMED", "stance": "EXIT_BEFORE"},
        [],
        "PASS",
        facts,
        {"thesis": ["deal accretive"], "earnings_rationale": "ATM straddle rich"},
    )

    # 1. Block must be present
    assert "```json:watch_levels" in md, "Arbitration markdown must embed ```json:watch_levels block"
    
    # 2. Extract and parse block
    start = md.index("```json:watch_levels") + len("```json:watch_levels")
    end = md.index("```", start)
    block_json = md[start:end].strip()
    data = json.loads(block_json)

    assert data["ticker"] == "MRVL"
    assert data["shares_plan"]["tactical_stop"] == 135.38
    assert data["earnings_stance"] == "EXIT_BEFORE"
    assert data["level_gate_rejected"] is False


def test_extract_prioritizes_arbitration_over_summary(tmp_path, monkeypatch):
    test_date = "2026-99-99"
    test_ticker = "TESTTICKER"
    
    rep_dir = tmp_path / "reports" / test_date
    raw_dir = tmp_path / "data" / "raw" / test_date / test_ticker
    rep_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)

    # Minimal DW data with stop at 140.0 so 140.0 passes level gate
    dw_payload = {
        "Close": 150.0,
        "ATR14": 10.0,
        "Long Entry Zone Bot": 145.0,
        "Long Entry Zone Top": 148.0,
        "Long Stop Loss": 140.0,
        "Long Target": 170.0,
    }
    (raw_dir / f"{test_ticker}_datawindow.json").write_text(json.dumps(dw_payload), encoding="utf-8")

    # Mock earnings lookup to avoid remote calls during unit test
    monkeypatch.setattr("src.logic.level_validation.earnings_days_for", lambda *a, **kw: 45)

    # Model A summary has invalid stop 147.0 (violates 0.70xATR noise floor: 148 - 7.0 = 141.0 max allowed stop)
    summary_md = f"""# {test_ticker} Lead Thesis
```json:watch_levels
{{
  "ticker": "{test_ticker}",
  "verdict": "ARMED",
  "side": "LONG",
  "shares_plan": {{
    "entry_zone_low": 145.0,
    "entry_zone_high": 148.0,
    "tactical_stop": 147.0,
    "target_1": 170.0
  }}
}}
```
"""
    (rep_dir / f"{test_ticker}_summary.md").write_text(summary_md, encoding="utf-8")

    # Binding Arbitration has valid stop 132.0 (<= 145 - 1.25*10 = 132.5 noise floor)
    arb_md = f"""# {test_ticker} | ⚖️ SENIOR PM ARBITRATION
```json:watch_levels
{{
  "ticker": "{test_ticker}",
  "verdict": "ARMED",
  "side": "LONG",
  "engine": "contract",
  "shares_plan": {{
    "entry_zone_low": 145.0,
    "entry_zone_high": 148.0,
    "tactical_stop": 132.0,
    "target_1": 175.0
  }},
  "level_gate_rejected": false,
  "gate_reasons": []
}}
```

## 🧭 DECISION: ARMED
"""
    (rep_dir / f"{test_ticker}_arbitration.md").write_text(arb_md, encoding="utf-8")

    # Extract with overwrite=True (forces parsing markdown)
    extracted = extract_watch_levels_from_report(test_ticker, test_date, overwrite=True)

    assert extracted is not None
    # Must use Arbitration's stop 132.0, NOT Model A's 147.0
    assert extracted["shares_plan"]["tactical_stop"] == 132.0
    assert extracted.get("level_gate_rejected") is False

