#!/usr/bin/env bash
# VortexCode — локальный коннектор Google Colab (порт 8766 -> 8765).
# Портативный запуск для Linux / macOS без жёстких абсолютных путей.
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
export PYTHONIOENCODING=utf-8

VENV_PY="$SCRIPT_DIR/../.venv/bin/python"
if [ ! -x "$VENV_PY" ]; then
    VENV_PY="$(command -v python3 || command -v python || true)"
fi
if [ -z "$VENV_PY" ]; then
    echo "[VortexCode] Python 3 не найден. Установите Python и повторите." >&2
    exit 1
fi

echo "============================================================================"
echo "  VORTEXCODE — ЛОКАЛЬНЫЙ КОННЕКТОР GOOGLE COLAB (Порт: 8766 -> 8765)"
echo "============================================================================"
exec "$VENV_PY" "$SCRIPT_DIR/local_client_port_connector.py" "$@"
