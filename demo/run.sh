#!/usr/bin/env bash
# Install Playwright + Chromium into the repo venv (idempotent) and run the demo.
# Any extra args / env vars are passed straight through to the python script, e.g.
#   HEADED=1 DEMO_SPEED=1.3 ./demo/run.sh
#   DEMO_STOP_AFTER=login ./demo/run.sh      # safe smoke test (no account created)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"

PY="$REPO/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
echo "Using python: $PY"

"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet playwright
"$PY" -m playwright install chromium

exec "$PY" "$HERE/playwright_demo.py" "$@"
