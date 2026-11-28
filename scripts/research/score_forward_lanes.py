"""Nightly Forward-Lane & GEX Ledger Replay Scorer.

Grades data/tracking/forward_log_ledger.json and data/gex_ledger.jsonl against
daily OHLC bars via Alpaca batch REST, writing data/research/forward_lane_scorecard.json.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from src.tracking.forward_log import score_forward_lanes


def main() -> int:
    res = score_forward_lanes(write_output=True)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
