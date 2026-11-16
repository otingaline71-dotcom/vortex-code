#!/usr/bin/env python3
"""
VortexCode — Центральный файл запуска (Root Entrypoint).

Запускает:
1. Интерактивную терминальную оболочку (TUI Shell) + фоновый Клиент-Порт (:8765)
2. Либо только сервер Клиент-Порта (`python main.py server --port 8765`)
3. Либо одиночный прогон задачи (`python main.py run -m cybersec -a <файл> -p "<задача>"`)
"""

import sys
from pathlib import Path

# Добавляем корневую директорию проекта в sys.path
ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from vortexcode.__main__ import main

if __name__ == "__main__":
    main()
