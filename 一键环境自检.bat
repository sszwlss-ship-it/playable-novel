@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHON_EXE=%~dp0runtime\python\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
set "PYTHONPATH=%~dp0src"
REM === %~dp0 末尾带反斜杠，直接拼在引号里会变成 \" 被当成转义引号，必须先去尾 ===
set "APP_ROOT=%~dp0"
if "%APP_ROOT:~-1%"=="\" set "APP_ROOT=%APP_ROOT:~0,-1%"

"%PYTHON_EXE%" -u -m chuanshu --root "%APP_ROOT%" --doctor-only
echo.
pause
