@echo off
chcp 65001 >nul
title 星图 - 关掉本窗口即停止
cd /d "%~dp0"

echo ========================================
echo   星图 正在启动...
echo ========================================
echo.

rem ---- 找一个能用的 Python（排除微软商店的占位符） ----
set "PY="
python -c "import sys" >nul 2>&1 && set "PY=python"
if defined PY goto :havepy
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if defined PY goto :havepy

echo   [×] 没找到 Python。
echo.
echo   请先安装 Python 3.9 或更高版本：https://www.python.org/downloads/
echo   安装时记得勾选 "Add python.exe to PATH"。
echo.
pause
exit /b 1

:havepy
echo   [√] 运行环境：%PY%
%PY% --version
echo.

if exist "config.json" goto :run
echo   [i] 第一次运行：先用自带的示例笔记（40 篇观鸟笔记）
echo       想换成你自己的笔记：关掉本窗口后，双击「选择笔记文件夹.bat」
echo.

:run
%PY% serve.py --port 8777 --open

echo.
echo   服务已停止。按任意键关闭窗口。
pause
