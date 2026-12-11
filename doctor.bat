@echo off
chcp 65001 >nul
title 穿书环境自检
cd /d "%~dp0"
set "PYTHON=%~dp0runtime\python\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
set "PYTHONPATH=%~dp0src"
"%PYTHON%" src\doctor.py
echo.
pause
