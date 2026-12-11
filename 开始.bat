@echo off
chcp 65001 >nul
title Novel Narration
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
python src\main.py
if errorlevel 1 pause
