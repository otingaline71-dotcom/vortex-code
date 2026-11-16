#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONIOENCODING=utf-8

VENV_PY="$SCRIPT_DIR/../.venv/bin/python"
if [ ! -x "$VENV_PY" ]; then
    VENV_PY="/home/ronimakaroni/Загрузки/Telegram Desktop/таримнальный харнес агент/.venv/bin/python"
fi
if [ ! -x "$VENV_PY" ]; then
    VENV_PY="python3"
fi

echo "============================================================================"
echo "  VORTEXCODE — ЛОКАЛЬНЫЙ КОННЕКТОР GOOGLE COLAB (Порт: 8766 -> 8765)"
echo "============================================================================"
exec "$VENV_PY" "$SCRIPT_DIR/local_client_port_connector.py" "$@"
