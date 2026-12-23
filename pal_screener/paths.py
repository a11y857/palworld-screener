"""Portable runtime path helpers supporting both source execution and PyInstaller builds."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a frozen PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """Return root directory containing bundled read-only assets."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def app_root() -> Path:
    """Return writable application directory (next to .exe when frozen, repo root otherwise)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """Return read-only data directory (bundled inside pal_screener/data when frozen)."""
    bundled = bundle_root() / "pal_screener" / "data"
    if bundled.exists():
        return bundled
    return Path(__file__).resolve().parent / "data"


def ensure_profiles_dir() -> Path:
    """Return writable profiles directory, seeding built-in presets on first frozen run."""
    target = app_root() / "profiles"
    target.mkdir(parents=True, exist_ok=True)
    if is_frozen() and not any(target.glob("*.json")):
        bundled = bundle_root() / "profiles"
        if bundled.exists() and bundled.is_dir():
            for src in bundled.glob("*.json"):
                dst = target / src.name
                if not dst.exists():
                    try:
                        shutil.copy2(src, dst)
                    except OSError:
                        pass
    return target


def resolve_manual_path() -> Path:
    """Locate 使用手册.md either next to the executable or inside the frozen bundle."""
    external = app_root() / "使用手册.md"
    if external.exists():
        return external
    return bundle_root() / "使用手册.md"
