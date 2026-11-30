#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONIOENCODING=utf-8
export PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

VENV_PY="$SCRIPT_DIR/.venv/bin/python"
if [ ! -x "$VENV_PY" ]; then
    echo "[!] Виртуальное окружение не найдено, создаю .venv..."
    /usr/bin/python3 -m venv "$SCRIPT_DIR/.venv"
    "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" prompt_toolkit
    "$SCRIPT_DIR/.venv/bin/pip" install --no-build-isolation --no-deps -e "$SCRIPT_DIR"
fi

echo "============================================================================"
echo "  VORTEXCODE — TERMINAL HARNESS AGENT (Client Port: http://127.0.0.1:8765)"
echo "============================================================================"
exec "$VENV_PY" -m vortexcode "$@"
