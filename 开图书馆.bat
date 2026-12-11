@echo off
chcp 65001 >nul
title Novel Library
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 找不到 python，请先安装 Python 并加入 PATH。
  pause
  exit /b 1
)
start "Library Server" cmd /k "python -u src\library_server.py"
timeout /t 3 >nul
start "" http://127.0.0.1:8766/
