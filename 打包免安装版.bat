@echo off
setlocal
cd /d "%~dp0"

set "PY_EXE="
if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not defined PY_EXE if exist "%~dp0venv\Scripts\python.exe" set "PY_EXE=%~dp0venv\Scripts\python.exe"
if not defined PY_EXE set "PY_EXE=python"

echo [1/3] Checking PyInstaller ...
"%PY_EXE%" -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo Installing PyInstaller ...
    "%PY_EXE%" -m pip install pyinstaller
    if errorlevel 1 goto :build_err
)

echo [2/3] Building standalone green folder (--onedir --windowed) ...
set "PYINSTALLER_CONFIG_DIR=%~dp0build\pyi_cache"
"%PY_EXE%" -m PyInstaller --noconfirm --clean "%~dp0palworld_screener.spec"
if errorlevel 1 goto :build_err

echo [3/3] Assembling clean release folder and GitHub Releases .zip ...
"%PY_EXE%" -c "import shutil, zipfile; from pathlib import Path; root=Path.cwd(); dist=root/'dist'/'\u5e7b\u517d\u5e15\u9c81\u7b5b\u9009\u5668'; [shutil.rmtree(dist/sub, ignore_errors=True) for sub in ('cache','output')]; (dist/'profiles').mkdir(parents=True, exist_ok=True); [shutil.copy2(p, dist/'profiles'/p.name) for p in (root/'profiles').glob('*.json')]; [shutil.copy2(root/fn, dist/fn) for fn in ('\u4f7f\u7528\u624b\u518c.md','README.md','LICENSE','THIRD_PARTY_NOTICES.md')]; zpath=root/'dist'/'\u5e7b\u517d\u5e15\u9c81\u7b5b\u9009\u5668-Windows-\u514d\u5b89\u88c5\u7248.zip'; zf=zipfile.ZipFile(zpath,'w',zipfile.ZIP_DEFLATED,compresslevel=6); [zf.write(p, str(Path('\u5e7b\u517d\u5e15\u9c81\u7b5b\u9009\u5668')/p.relative_to(dist))) for p in sorted(dist.rglob('*')) if p.is_file()]; zf.close(); print('Built EXE:', dist/'\u5e7b\u517d\u5e15\u9c81\u7b5b\u9009\u5668.exe'); print('Built ZIP:', zpath, round(zpath.stat().st_size/1048576, 2), 'MB')"
if errorlevel 1 goto :build_err

echo ============================================================
echo [DONE] Release package updated successfully in dist\
echo ============================================================
if /I not "%~1"=="--no-pause" pause
exit /b 0

:build_err
echo [ERROR] Build failed. Please check the error output above.
if /I not "%~1"=="--no-pause" pause
exit /b 1
