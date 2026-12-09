#!/usr/bin/env bash
# VortexCode full reset: caches, memory, models, generated projects, optional venv.
set -e
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
else
  PY="$(command -v python3 || command -v python)"
fi
exec "$PY" main.py clean "$@"
