@echo off
chcp 65001 >nul
title 星图 - 换笔记文件夹
cd /d "%~dp0"

set "PY="
python -c "import sys" >nul 2>&1 && set "PY=python"
if defined PY goto :havepy
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if defined PY goto :havepy
echo   [×] 没找到 Python，请先安装：https://www.python.org/downloads/
pause
exit /b 1

:havepy
echo 选一个文件夹，里面是 .md 笔记。
echo 选完下次启动就读这个文件夹了。
echo.

%PY% pick_root.py

echo.
pause
