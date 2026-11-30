@echo off
chcp 65001 >nul
title VortexCode — Terminal Harness Agent (OpenCode + EnIGMA CyberSec + Colab Bridge)
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
echo ============================================================================
echo   VORTEXCODE — TERMINAL HARNESS AGENT (Client Port: http://127.0.0.1:8765)
echo ============================================================================
python -m vortexcode %*
pause
