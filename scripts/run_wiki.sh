#!/usr/bin/env bash
# Thin wrapper: run dwwm inside the project venv (or fall back to python3).
# Does NOT cd — --repo/--out are resolved relative to the caller's cwd.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/venv/bin/python"
if [[ ! -x "$PY" ]]; then
    PY="$(command -v python3)"
fi
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m dwwm "$@"
