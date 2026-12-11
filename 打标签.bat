@echo off
chcp 65001 >nul
title 小说打标
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
echo.
echo 用本机的 llama-server 给 输入\ 里所有书打标。
echo 需要推理服务已经在跑（开始.bat 菜单 [1] 会拉起，或 python src/main.py --start）。
echo 词表：配置\taxonomy.json（直接用记事本改，加词删词都不用改代码）
echo 结果：标签\打标结果明细.jsonl 与 标签\打标结果汇总.csv
echo 已打过的书会自动跳过，可以随时中断再跑。
echo.
python src\tag_webnovel.py --backend llama
echo.
pause
