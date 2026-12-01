#!/usr/bin/env bash
# VortexCode — one-click launcher (Linux / macOS).
# Delegates to the universal single-file bootstrapper, which creates/repairs
# .venv, installs dependencies and starts the app. Idempotent and safe to rerun.
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if command -v python3 >/dev/null 2>&1; then
    exec python3 "$SCRIPT_DIR/VortexCode.py" "$@"
elif command -v python >/dev/null 2>&1; then
    exec python "$SCRIPT_DIR/VortexCode.py" "$@"
else
    echo "[VortexCode] Python 3.10+ не найден. Установите Python и повторите." >&2
    exit 1
fi
