@echo off
chcp 65001 >nul
title 穿书
cd /d "%~dp0"
set "PYTHON=%~dp0runtime\python\python.exe"
set "PYTHONPATH=%~dp0src"
if not exist "%PYTHON%" (
  where python.exe >nul 2>nul
  if errorlevel 1 (
    echo [错误] 请先运行 下载并部署.bat 安装 Python。
    pause
    exit /b 1
  )
  set "PYTHON=python"
)
start "Novel Library Server" cmd /k ""%PYTHON%" -u src\library_server.py"
timeout /t 3 >nul
start "" http://127.0.0.1:8766/
