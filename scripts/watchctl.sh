#!/bin/bash
# Portable launcher for watch.py. Finds a usable Python (Windows `python` is often
# a WindowsApps stub that exits 49, so try `py -3` first).
SCRIPT="$(cd "$(dirname "$0")" && pwd)/watch.py"

can_run() { "$@" -c 'import sys' >/dev/null 2>&1; }
if [ -n "${AGENT_WATCH_PYTHON:-}" ] || [ -n "${TASK_WATCH_PYTHON:-}" ]; then
  PY=(${AGENT_WATCH_PYTHON:-$TASK_WATCH_PYTHON})
elif can_run py -3; then
  PY=(py -3)
elif can_run python3; then
  PY=(python3)
elif can_run python; then
  PY=(python)
else
  echo "no usable Python found; set AGENT_WATCH_PYTHON" >&2
  exit 2
fi
exec "${PY[@]}" "$SCRIPT" "$@"
