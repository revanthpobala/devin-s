#!/usr/bin/env bash
# Reproducible test runner: pinned interpreter (>=3.10), per-test timeout, serial.
# usage: scripts/test.sh [pytest args]     e.g. scripts/test.sh tests/test_trade_state.py
#        STOCK_PYTHON=/path/to/python scripts/test.sh
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${STOCK_PYTHON:-}"
if [ -z "$PY" ]; then
  for c in "$HOME/.venvs/stock-mac/bin/python" .venv/bin/python .venv/Scripts/python.exe; do
    [ -x "$c" ] && PY="$c" && break
  done
fi
[ -n "$PY" ] || { echo "no interpreter: create one with  python3.12 -m venv ~/.venvs/stock-mac \&\& ~/.venvs/stock-mac/bin/pip install -r requirements.txt pytest pytest-timeout" >&2; exit 2; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "$PY is older than Python 3.10 (pyproject requires >=3.10)" >&2; exit 2; }
exec "$PY" -m pytest --timeout="${TEST_TIMEOUT:-120}" -p no:cacheprovider "$@"
