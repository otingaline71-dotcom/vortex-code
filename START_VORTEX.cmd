@echo off
chcp 65001 >nul
title VortexCode — Terminal Harness Agent (OpenCode + EnIGMA CyberSec + Colab Bridge)
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0VortexCode.py" %*
    goto :done
)

where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0VortexCode.py" %*
    goto :done
)

echo [VortexCode] Python 3.10+ не найден. Установите Python с python.org и повторите.
:done
if errorlevel 1 pause
