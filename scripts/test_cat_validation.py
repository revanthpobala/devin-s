import json, sys
sys.path.insert(0, ".")
from src.logic.deep_research.deterministic import _check_levels

with open("reports/2026-11-17/CAT_arbitration.md", encoding="utf-8") as f:
    text = f.read()

import re
m = re.search(r"```json:watch_levels\s*(\{.*?\})\s*```", text, re.DOTALL)
if m:
    data = json.loads(m.group(1))
    print("Loaded CAT watch_levels json.")
    sp = data.get("shares_plan", {})
    print("Plan:", sp)

    # Let's check deterministic validation on this plan with the bug fix
    from src.logic.deep_research.deterministic import _check_levels
    # Test checking levels
    obj = {
        "shares_plan": sp,
        "side": "LONG",
        "verdict": "ARMED",
    }
    L = {
        "target_1": {"level": "PINE_TARGET"},
        "stop": {"level": "ATR_FLOOR_STOP"},
    }
    # Load CAT datawindow
    from pathlib import Path
    dw_path = Path("data/raw/2026-11-17/CAT/CAT_datawindow.json")
    dw = json.loads(dw_path.read_text(encoding="utf-8")) if dw_path.exists() else {}
    
    rows, fails = _check_levels(obj, L, dw, atr=dw.get("ATR (14)"), close=dw.get("Close"), live=579.0, floor=2.0)
    print("Fails with bug fix:", fails)
