@echo off
chcp 65001 >nul
title 小说解说
cd /d "%~dp0"
set "PYTHON=%~dp0runtime\python\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
set "PYTHONPATH=%~dp0src"
"%PYTHON%" src\main.py
if errorlevel 1 pause
