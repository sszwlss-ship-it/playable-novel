@echo off
chcp 65001 >nul
setlocal EnableExtensions
title 穿书 2.9.0 · 本地流媒体小说典藏馆

cd /d "%~dp0"
set "RUNTIME_ROOT=%~dp0..\runtime"
set "CHUANSHU_DATA_DIR=%RUNTIME_ROOT%\数据"
set "CHUANSHU_INPUT_DIR=%RUNTIME_ROOT%\输入"
if not exist "%CHUANSHU_DATA_DIR%" mkdir "%CHUANSHU_DATA_DIR%" >nul 2>nul
if not exist "%CHUANSHU_INPUT_DIR%" mkdir "%CHUANSHU_INPUT_DIR%" >nul 2>nul

REM === 第一步：目录可写自检（04 §9.5 & BUILD §五，防止在压缩包预览或 Program Files 只读目录直接双击） ===
if not exist "%CHUANSHU_DATA_DIR%" mkdir "%CHUANSHU_DATA_DIR%" 2>nul
set "WRITE_PROBE=%CHUANSHU_DATA_DIR%\.write_test"
echo ok > "%WRITE_PROBE%" 2>nul
if not exist "%WRITE_PROBE%" (
    mshta "javascript:alert('当前文件夹不可写入数据。\n\n请先把整个压缩包解压到 D 盘或桌面（不要在压缩软件里直接双击，也不要放在 C:\Program Files 下），然后再双击运行。');close();" >nul 2>nul
    echo [提示] 请把整个文件夹解压到 D 盘或桌面再双击运行。
    pause
    exit /b 1
)
del /f /q "%WRITE_PROBE%" >nul 2>nul

REM === 第二步：定位便携 Python 或系统 Python 3.11+（全程双引号包裹，兼容空格/括号/中文路径） ===
set "PYTHON_EXE=%~dp0runtime\python\python.exe"
if not exist "%PYTHON_EXE%" (
    where python.exe >nul 2>nul
    if errorlevel 1 (
        mshta "javascript:alert('未检测到 Python 3.11+ 运行环境。\n请先安装 Python 3.11（勾选 Add python.exe to PATH）或将便携 python 放入 runtime\python\ 目录。');close();" >nul 2>nul
        echo [未就绪] 未找到 Python 3.11+，请安装 Python 后重试。
        pause
        exit /b 1
    )
    set "PYTHON_EXE=python"
)

set "PYTHONPATH=%~dp0src"
echo ============================================================
echo   正在启动 穿书 2.9.0 本地流媒体小说典藏馆 ...
echo   服务地址: http://127.0.0.1:8766/
echo   保持本黑色窗口开启即可阅读与加工；关闭窗口即安全退出。
echo ============================================================
REM === %~dp0 末尾带反斜杠，直接拼在引号里会变成 \" 被当成转义引号，必须先去尾 ===
set "APP_ROOT=%~dp0"
if "%APP_ROOT:~-1%"=="\" set "APP_ROOT=%APP_ROOT:~0,-1%"

"%PYTHON_EXE%" -u -m chuanshu --root "%APP_ROOT%" --port 8766
if errorlevel 1 (
    echo.
    echo [提示] 服务异常退出，请查看上方提示或双击 一键环境自检.bat 排查。
    pause
)

