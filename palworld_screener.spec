# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir --windowed packaging spec for 幻兽帕鲁筛选器.exe."""
import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

# Ensure Tcl/Tk libraries from base Python 3.13 are visible when building inside a venv on Windows
_tcl_root = Path(sys.base_prefix) / "tcl"
if _tcl_root.exists():
    for _d in sorted(_tcl_root.glob("tcl8.*")):
        if (_d / "init.tcl").exists():
            os.environ.setdefault("TCL_LIBRARY", str(_d))
            break
    for _d in sorted(_tcl_root.glob("tk8.*")):
        if (_d / "tk.tcl").exists():
            os.environ.setdefault("TK_LIBRARY", str(_d))
            break

ROOT = Path(SPECPATH)
ICON_FILE = ROOT / "pal_screener" / "data" / "app_icon.ico"

hiddenimports = [
    *collect_submodules("palworld_save_tools"),
    "ooz",
    "mss",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageGrab",
]

datas = [
    (str(ROOT / "pal_screener" / "data" / "*.json"), "pal_screener/data"),
    (str(ROOT / "pal_screener" / "data" / "app_icon.ico"), "pal_screener/data"),
    (str(ROOT / "profiles" / "*.json"), "profiles"),
    (str(ROOT / "使用手册.md"), "."),
    (str(ROOT / "LICENSE"), "."),
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "."),
]

a = Analysis(
    [str(ROOT / "pal_screener" / "gui.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "mypy", "pip", "setuptools", "wheel"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="幻兽帕鲁筛选器",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON_FILE) if ICON_FILE.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="幻兽帕鲁筛选器",
)
