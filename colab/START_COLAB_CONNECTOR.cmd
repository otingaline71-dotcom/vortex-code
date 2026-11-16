@echo off
chcp 65001 >nul
title Локальный Коннектор Портов (8766 / 8765) — Google Colab Huihui-Qwen-27B
cd /d "%~dp0"
python local_client_port_connector.py %*
pause
