@echo off
chcp 65001 >nul
title Локальный Коннектор Портов (8766 / 8765) — Google Colab Huihui-Qwen-27B
cd /d "%~dp0"

set "VENV_PY=%~dp0..\.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    "%VENV_PY%" local_client_port_connector.py %*
    goto :done
)

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 local_client_port_connector.py %*
    goto :done
)

python local_client_port_connector.py %*

:done
pause
