from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from pal_screener.models import ScreenerError, Snapshot
from pal_screener.paths import app_root

DEFAULT_CACHE_PATH = app_root() / "cache" / "latest_snapshot.json"


def save_snapshot(snapshot: Snapshot, path: Optional[Path | str] = None) -> Path:
    dest = Path(path) if path else DEFAULT_CACHE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, dest)
    return dest


def load_snapshot(path: Optional[Path | str] = None) -> Snapshot:
    src = Path(path) if path else DEFAULT_CACHE_PATH
    if not src.exists():
        raise ScreenerError("CACHE_NOT_FOUND", f"未找到本地缓存快照: {src}")
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
        return Snapshot.from_dict(raw)
    except Exception as exc:
        raise ScreenerError("CACHE_CORRUPT", f"读取缓存快照失败: {exc}") from exc
