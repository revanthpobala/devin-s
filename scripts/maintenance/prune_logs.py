#!/usr/bin/env python3
"""Convenience script launcher for Log Pruning & 10-day retention service."""
import sys
from pathlib import Path

# Ensure repo root is on sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.tracking.log_pruner import main

if __name__ == "__main__":
    main()

