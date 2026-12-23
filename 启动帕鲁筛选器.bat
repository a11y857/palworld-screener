@echo off
setlocal
cd /d "%~dp0"

if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" -m pal_screener gui
    exit /b 0
)

if exist "%~dp0venv\Scripts\pythonw.exe" (
    start "" "%~dp0venv\Scripts\pythonw.exe" -m pal_screener gui
    exit /b 0
)

where python >nul 2>nul
if errorlevel 1 goto :no_python

echo [1/2] Creating virtual environment venv ...
python -m venv "%~dp0venv"
if errorlevel 1 goto :venv_err

echo [2/2] Installing dependencies from requirements.txt ...
"%~dp0venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto :pip_err

start "" "%~dp0venv\Scripts\pythonw.exe" -m pal_screener gui
exit /b 0

:no_python
chcp 65001 >nul
echo ============================================================
echo [提示] 未检测到 Python 环境。
echo 普通玩家无需安装 Python，请前往 GitHub Releases 下载免安装压缩包，
echo 解压后直接双击「幻兽帕鲁筛选器.exe」即可运行！
echo ============================================================
if /I not "%~1"=="--no-pause" pause
exit /b 1

:venv_err
echo [ERROR] Failed to create Python virtual environment.
if /I not "%~1"=="--no-pause" pause
exit /b 1

:pip_err
echo [ERROR] Failed to install dependencies from requirements.txt.
if /I not "%~1"=="--no-pause" pause
exit /b 1
