@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
set "RUNTIME_ROOT=%~dp0..\runtime"
set "CHUANSHU_DATA_DIR=%RUNTIME_ROOT%\数据"
set "CHUANSHU_INPUT_DIR=%RUNTIME_ROOT%\输入"
if not exist "%CHUANSHU_DATA_DIR%" mkdir "%CHUANSHU_DATA_DIR%" >nul 2>nul
title 穿书 2.4 · 本地模型服务 (llama-server 18767)

REM ============================================================
REM  这个脚本通过 Python 宿主拉起模型，并用 Windows Job Object 绑定生命周期。
REM  关闭本窗口时，宿主退出，llama-server 会一起释放。
REM  换模型：在网页设置页切换，或修改 配置\models.json 的 active_local。
REM ============================================================

set "PYTHON_EXE=%~dp0runtime\python\python.exe"
if not exist "%PYTHON_EXE%" (
    where python.exe >nul 2>nul
    if errorlevel 1 (
        echo [未就绪] 未检测到 Python 3.11+。
        pause
        exit /b 1
    )
    set "PYTHON_EXE=python"
)

set "PYTHONPATH=%~dp0src"
set "APP_ROOT=%~dp0"
if "%APP_ROOT:~-1%"=="\" set "APP_ROOT=%APP_ROOT:~0,-1%"

echo ============================================================
echo   正在加载本地模型（首次约 10-30 秒）...
echo   服务地址: http://127.0.0.1:18767
echo   关闭本窗口会卸载模型并释放显存。
echo ============================================================

"%PYTHON_EXE%" -u -m chuanshu.llm.standalone --root "%APP_ROOT%" --port 18767

if errorlevel 1 (
    echo.
    echo [提示] 模型服务退出，请检查上方报错。
    pause
)

