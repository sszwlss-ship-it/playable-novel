@echo off
chcp 65001 >nul
title 小说打标 · 自检
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
echo.
echo 正在抽样自检（不调用大模型、不写文件）...
echo 只验证：能不能读原文、切章抽样是否正常、词表能不能生成 Schema。
echo.
python src\tag_webnovel.py --dry-run
echo.
pause
