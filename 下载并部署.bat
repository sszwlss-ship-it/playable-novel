@echo off
chcp 65001 >nul
title 穿书资源部署
cd /d "%~dp0"
set "PS=%~dp0发布\download_portable.ps1"
if not exist "%PS%" (
  echo [错误] 找不到发布\download_portable.ps1，请使用完整便携包。
  pause
  exit /b 1
)
echo 这一步会下载 Python 和 llama-server，也可以按模型档案下载文本模型。
echo.
set /p "MODEL_ID=模型档案（默认 gemma12b，可填 qwen35_9b）: "
if "%MODEL_ID%"=="" set "MODEL_ID=gemma12b"
set /p "URL=文本模型下载直链（可直接回车跳过）: "
if "%URL%"=="" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%PS%" -ModelId "%MODEL_ID%"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%PS%" -ModelId "%MODEL_ID%" -ModelUrl "%URL%"
)
echo.
pause
