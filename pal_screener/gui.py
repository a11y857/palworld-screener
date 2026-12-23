"""Standalone zero-LLM Windows desktop GUI for Palworld screening & Option 2 locker."""
from __future__ import annotations

import ctypes
from datetime import datetime
import json
import os
import queue
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional


def _ensure_tcl_tk_paths() -> None:
    """Fix Tcl/Tk library lookup when launched from a Python 3.13 venv on Windows."""
    if getattr(sys, "frozen", False):
        return
    if os.environ.get("TCL_LIBRARY") and os.environ.get("TK_LIBRARY"):
        return
    tcl_root = Path(sys.base_prefix) / "tcl"
    if not tcl_root.exists():
        return
    for d in sorted(tcl_root.glob("tcl8.*")):
        if (d / "init.tcl").exists():
            os.environ.setdefault("TCL_LIBRARY", str(d))
            break
    for d in sorted(tcl_root.glob("tk8.*")):
        if (d / "tk.tcl").exists():
            os.environ.setdefault("TK_LIBRARY", str(d))
            break


_ensure_tcl_tk_paths()

import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, simpledialog, ttk

from pal_screener.cli import parse_box_range
from pal_screener.data.dictionary import (
    canonicalize_species_query,
    normalize_trait_name,
    search_passives,
    search_species,
)
from pal_screener.engine.screener import resolve_trait_groups, screen_snapshot, validate_spec
from pal_screener.locker.plan import build_undo_plan
from pal_screener.models import FilterSpec, LockAction, PalRecord, ScreenerError, ScreeningResult, Snapshot
from pal_screener.paths import app_root, data_dir, ensure_profiles_dir, resolve_manual_path
from pal_screener.reports.exporter import LOCK_LABELS, TIER_LABELS, export_result
from pal_screener.sources.save_source import (
    SaveFileSource,
    discover_save_dirs,
    format_world_option_label,
    get_default_savegames_root,
    resolve_world_dir,
)
from pal_screener.storage.cache import DEFAULT_CACHE_PATH, load_snapshot, save_snapshot
from pal_screener.storage.lock_history import DEFAULT_HISTORY_PATH, LockBatchRecord, LockHistoryStore

PROJECT_ROOT = app_root()
DEFAULT_OUT_DIR = PROJECT_ROOT / "output" / "gui_latest"
PROFILES_DIR = ensure_profiles_dir()
MANUAL_PATH = resolve_manual_path()
ICON_PATH = data_dir() / "app_icon.ico"
WORLD_AUTO_LABEL = "自动（最新存档）"

SCORE_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("none", "不启用权重（按盒位顺序）"),
    ("sum", "纯看三维总和（满分300）"),
    ("weighted", "加权评分（偏好权重）"),
)
SCORE_MODE_CODE_TO_LABEL: dict[str, str] = dict(SCORE_MODE_OPTIONS)
SCORE_MODE_LABEL_TO_CODE: dict[str, str] = {label: code for code, label in SCORE_MODE_OPTIONS}

PRESET_TRAIT_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("replace", "替换词条"),
    ("keep", "保留当前词条"),
    ("append", "追加合并词条"),
)
PRESET_TRAIT_CODE_TO_LABEL: dict[str, str] = dict(PRESET_TRAIT_MODE_OPTIONS)
PRESET_TRAIT_LABEL_TO_CODE: dict[str, str] = {label: code for code, label in PRESET_TRAIT_MODE_OPTIONS}


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _split_list(text: str) -> list[str]:
    raw = text.replace("，", ",").replace("；", ",").replace(";", ",").replace("|", ",")
    return [x.strip() for x in raw.split(",") if x.strip()]


def _trait_dedup_key(trait: str) -> str:
    t = str(trait or "").strip()
    if not t:
        return ""
    try:
        return normalize_trait_name(t).strip().lower()
    except Exception:
        return t.lower()


def merge_trait_lists(
    existing: list[str],
    incoming: list[str],
    already_taken: Optional[list[str]] = None,
) -> list[str]:
    """Preserve existing traits in order and append non-duplicate incoming traits."""
    seen: set[str] = set()
    for item in (already_taken or []):
        key = _trait_dedup_key(item)
        if key:
            seen.add(key)
    merged: list[str] = []
    for item in existing:
        clean = str(item or "").strip()
        key = _trait_dedup_key(clean)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(clean)
    for item in incoming:
        clean = str(item or "").strip()
        key = _trait_dedup_key(clean)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(clean)
    return merged


def _format_boxes(boxes: Optional[list[int]]) -> str:
    if not boxes:
        return ""
    nums = sorted(set(boxes))
    parts: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            parts.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(parts)


def _format_save_age(iso_str: str) -> tuple[str, int]:
    """Return (human_age_text, age_seconds) for an ISO timestamp string."""
    if not iso_str:
        return "未知", 0
    try:
        dt = datetime.fromisoformat(iso_str)
        now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
        age_sec = max(0, int((now - dt).total_seconds()))
    except Exception:
        return "未知", 0
    if age_sec < 5:
        return "刚刚", age_sec
    if age_sec < 60:
        return f"{age_sec}秒前", age_sec
    if age_sec < 3600:
        return f"{age_sec // 60}分钟前", age_sec
    if age_sec < 86400:
        return f"{age_sec // 3600}小时前", age_sec
    return f"{age_sec // 86400}天前", age_sec


WEIGHT_PRESETS: dict[str, tuple[str, str, str]] = {
    "玻璃大炮（输出）": ("0.25", "0.50", "0.25"),
    "坦克抗伤（肉盾）": ("0.40", "0.20", "0.40"),
    "均衡全能": ("0.33", "0.34", "0.33"),
}
WEIGHT_PRESET_CUSTOM = "自定义"


def _detect_weight_preset(hp: str, atk: str, dfn: str) -> str:
    try:
        vals = (round(float(hp), 4), round(float(atk), 4), round(float(dfn), 4))
    except (ValueError, TypeError):
        return WEIGHT_PRESET_CUSTOM
    for name, (ph, pa, pd) in WEIGHT_PRESETS.items():
        if vals == (round(float(ph), 4), round(float(pa), 4), round(float(pd), 4)):
            return name
    return WEIGHT_PRESET_CUSTOM


IV_STAGE_PRESETS: dict[str, tuple[str, str, str]] = {
    "不限三维（打工/纯看词条）": ("0", "0", "0"),
    "过渡可用（70+）": ("70", "70", "70"),
    "中等培养（80+ 稳过日常）": ("80", "80", "80"),
    "高等培养（90+ 准毕业）": ("90", "90", "90"),
    "毕业三满（100 全满）": ("100", "100", "100"),
}
IV_STAGE_CUSTOM = "自定义"


def _parse_iv_triple(hp: str, atk: str, dfn: str) -> Optional[tuple[int, int, int]]:
    try:
        return (
            int(str(hp).strip() or "0"),
            int(str(atk).strip() or "0"),
            int(str(dfn).strip() or "0"),
        )
    except (ValueError, TypeError):
        return None


def _detect_iv_stage(hp: str, atk: str, dfn: str) -> str:
    triple = _parse_iv_triple(hp, atk, dfn)
    if triple is None:
        return IV_STAGE_CUSTOM
    for name, (ph, pa, pd) in IV_STAGE_PRESETS.items():
        if triple == (int(ph), int(pa), int(pd)):
            return name
    return IV_STAGE_CUSTOM


def _ring_alert_bell(widget: tk.Misc) -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_OK)
    except Exception:
        try:
            widget.bell()
        except Exception:
            pass


def _get_win32_root_hwnd(widget: tk.Misc) -> int:
    """Return the true Win32 top-level HWND for a Tk/Toplevel window."""
    try:
        hwnd = int(widget.winfo_id())
        if not hwnd:
            return 0
        ga_root = 2
        root_hwnd = int(ctypes.windll.user32.GetAncestor(hwnd, ga_root))
        return root_hwnd or hwnd
    except Exception:
        return 0


def _force_window_to_front(widget: tk.Misc, *, topmost: bool = True) -> None:
    """Restore, set topmost, and raise a Tk window above borderless/fullscreen games."""
    try:
        if not widget.winfo_exists():
            return
        widget.deiconify()
        widget.attributes("-topmost", bool(topmost))
        widget.lift()
        widget.update_idletasks()
    except Exception:
        return

    if os.name != "nt":
        try:
            widget.focus_force()
        except Exception:
            pass
        return

    hwnd = _get_win32_root_hwnd(widget)
    if not hwnd:
        return

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    sw_restore = 9
    sw_show = 5
    hwnd_topmost = ctypes.c_void_p(-1)
    hwnd_notopmost = ctypes.c_void_p(-2)
    swp_nomove = 0x0002
    swp_nosize = 0x0001
    swp_showwindow = 0x0040

    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, sw_restore)
        else:
            user32.ShowWindow(hwnd, sw_show)
    except Exception:
        pass

    try:
        user32.SetWindowPos(
            hwnd,
            hwnd_topmost if topmost else hwnd_notopmost,
            0,
            0,
            0,
            0,
            swp_nomove | swp_nosize | swp_showwindow,
        )
    except Exception:
        pass

    attached = False
    fg_tid = 0
    cur_tid = 0
    try:
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        if fg_hwnd and int(fg_hwnd) != hwnd:
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None)
            if fg_tid and fg_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
    except Exception:
        pass
    finally:
        if attached and fg_tid and cur_tid:
            try:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
            except Exception:
                pass

    try:
        widget.focus_force()
    except Exception:
        pass


def _clear_window_topmost(widget: tk.Misc) -> None:
    """Restore normal Z-order after a topmost alert or pause prompt closes."""
    try:
        if not widget.winfo_exists():
            return
        widget.attributes("-topmost", False)
    except Exception:
        return

    if os.name != "nt":
        return
    hwnd = _get_win32_root_hwnd(widget)
    if not hwnd:
        return
    try:
        hwnd_notopmost = ctypes.c_void_p(-2)
        swp_nomove = 0x0002
        swp_nosize = 0x0001
        swp_noactivate = 0x0010
        ctypes.windll.user32.SetWindowPos(
            hwnd,
            hwnd_notopmost,
            0,
            0,
            0,
            0,
            swp_nomove | swp_nosize | swp_noactivate,
        )
    except Exception:
        pass


_SEP_SPLIT_RE = re.compile(r"([,，;；|])")


class TraitAutocomplete:
    """Lightweight local fuzzy autocomplete popup attached to a comma-separated trait Entry."""

    def __init__(
        self,
        root: tk.Misc,
        entry: ttk.Entry,
        var: tk.StringVar,
        limit: int = 10,
        suppress_check: Optional[Callable[[], bool]] = None,
    ):
        self.root = root
        self.entry = entry
        self.var = var
        self.limit = limit
        self._suppress_check = suppress_check
        self._popup: Optional[tk.Toplevel] = None
        self._listbox: Optional[tk.Listbox] = None
        self._matches: list[dict[str, Any]] = []
        self._hide_job: Optional[str] = None
        self._suppress: bool = False

        self._trace_id = var.trace_add("write", self._on_var_write)
        entry.bind("<Down>", self._on_down, add="+")
        entry.bind("<Up>", self._on_up, add="+")
        entry.bind("<Return>", self._on_commit, add="+")
        entry.bind("<Tab>", self._on_commit, add="+")
        entry.bind("<Escape>", self._on_escape, add="+")
        entry.bind("<FocusOut>", self._on_focus_out, add="+")
        root.bind("<Configure>", self._on_root_move, add="+")
        root.bind("<Unmap>", self._on_root_move, add="+")

    def _current_token(self) -> tuple[list[str], str]:
        raw = self.var.get()
        parts = _SEP_SPLIT_RE.split(raw)
        if not parts:
            return [], ""
        if len(parts) == 1:
            return [], parts[0].strip()
        prefix_tokens = [parts[i].strip() for i in range(0, len(parts) - 1, 2) if parts[i].strip()]
        active = parts[-1].strip()
        return prefix_tokens, active

    def _ensure_popup(self) -> tuple[tk.Toplevel, tk.Listbox]:
        if self._popup is not None and self._popup.winfo_exists() and self._listbox is not None:
            return self._popup, self._listbox
        pop = tk.Toplevel(self.root)
        pop.withdraw()
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        frame = ttk.Frame(pop, borderwidth=1, relief=tk.SOLID)
        frame.pack(fill=tk.BOTH, expand=True)
        lb = tk.Listbox(
            frame,
            height=8,
            activestyle="dotbox",
            font=("Microsoft YaHei UI", 9),
            exportselection=False,
            selectbackground="#2563eb",
            selectforeground="#ffffff",
        )
        lb.pack(fill=tk.BOTH, expand=True)
        lb.bind("<ButtonPress-1>", self._on_listbox_click)
        self._popup = pop
        self._listbox = lb
        return pop, lb

    def is_visible(self) -> bool:
        return bool(self._popup is not None and self._popup.winfo_exists() and self._popup.winfo_viewable())

    def hide(self) -> None:
        if self._hide_job is not None:
            try:
                self.root.after_cancel(self._hide_job)
            except Exception:
                pass
            self._hide_job = None
        if self._popup is not None and self._popup.winfo_exists():
            self._popup.withdraw()

    def _on_var_write(self, *_args) -> None:
        if self._suppress:
            return
        if self._suppress_check is not None and self._suppress_check():
            return
        try:
            focused = self.root.focus_get()
        except Exception:
            return
        if focused is not self.entry:
            return
        self.update_suggestions()

    def _show_matches(self, lines: list[str], min_width: int = 280) -> None:
        pop, lb = self._ensure_popup()
        lb.delete(0, tk.END)
        for line in lines:
            lb.insert(tk.END, line)
        lb.selection_clear(0, tk.END)
        lb.selection_set(0)
        lb.activate(0)
        lb.configure(height=min(8, len(lines)))

        self.entry.update_idletasks()
        x = self.entry.winfo_rootx()
        y = self.entry.winfo_rooty() + self.entry.winfo_height()
        w = max(self.entry.winfo_width(), min_width)
        h = min(8, len(lines)) * 22 + 8
        pop.geometry(f"{w}x{h}+{x}+{y}")
        pop.deiconify()
        pop.lift()

    def update_suggestions(self) -> list[dict[str, Any]]:
        _prefix, token = self._current_token()
        if not token:
            self._matches = []
            self.hide()
            return []
        matches = search_passives(token, limit=self.limit)
        self._matches = matches
        if not matches:
            self.hide()
            return []
        lines: list[str] = []
        for m in matches:
            tier_tag = TIER_LABELS.get(m["tier"], "?")
            eff = m["effect_zh"]
            if len(eff) > 22:
                eff = eff[:22] + "…"
            lines.append(f"[{tier_tag}] {m['name_zh']}" + (f"  {eff}" if eff else ""))
        self._show_matches(lines, min_width=280)
        return matches

    def apply_selection(self, name_zh: str) -> None:
        prefix, _token = self._current_token()
        if name_zh not in prefix:
            prefix.append(name_zh)
        new_text = ", ".join(prefix) + ", "
        self._suppress = True
        try:
            self.var.set(new_text)
        finally:
            self._suppress = False
        self.hide()
        try:
            self.entry.focus_set()
            self.entry.icursor(tk.END)
        except Exception:
            pass

    def _commit_active(self) -> bool:
        if not self.is_visible() or self._listbox is None or not self._matches:
            return False
        sel = self._listbox.curselection()
        idx = sel[0] if sel else 0
        if 0 <= idx < len(self._matches):
            self.apply_selection(self._matches[idx]["name_zh"])
            return True
        return False

    def _on_listbox_click(self, event) -> str:
        if self._listbox is None or not self._matches:
            return "break"
        idx = self._listbox.nearest(event.y)
        if 0 <= idx < len(self._matches):
            self.apply_selection(self._matches[idx]["name_zh"])
        return "break"

    def _on_down(self, _event) -> Optional[str]:
        if not self.is_visible() or self._listbox is None or not self._matches:
            return None
        sel = self._listbox.curselection()
        nxt = min(len(self._matches) - 1, (sel[0] + 1) if sel else 0)
        self._listbox.selection_clear(0, tk.END)
        self._listbox.selection_set(nxt)
        self._listbox.activate(nxt)
        self._listbox.see(nxt)
        return "break"

    def _on_up(self, _event) -> Optional[str]:
        if not self.is_visible() or self._listbox is None or not self._matches:
            return None
        sel = self._listbox.curselection()
        prv = max(0, (sel[0] - 1) if sel else 0)
        self._listbox.selection_clear(0, tk.END)
        self._listbox.selection_set(prv)
        self._listbox.activate(prv)
        self._listbox.see(prv)
        return "break"

    def _on_commit(self, _event) -> Optional[str]:
        if self._commit_active():
            return "break"
        return None

    def _on_escape(self, _event) -> Optional[str]:
        if self.is_visible():
            self.hide()
            return "break"
        return None

    def _on_focus_out(self, _event) -> None:
        if self._hide_job is not None:
            try:
                self.root.after_cancel(self._hide_job)
            except Exception:
                pass
        def _delayed_hide() -> None:
            self._hide_job = None
            try:
                focused = self.root.focus_get()
                if focused is self._listbox or focused is self.entry:
                    return
            except Exception:
                pass
            self.hide()
        self._hide_job = self.root.after(120, _delayed_hide)

    def _on_root_move(self, _event) -> None:
        if self.is_visible():
            self.hide()


class SpeciesAutocomplete(TraitAutocomplete):
    """Fuzzy local autocomplete popup attached to the single-value species Combobox."""

    def __init__(
        self,
        root: tk.Misc,
        entry: ttk.Combobox,
        var: tk.StringVar,
        get_owned_counts: Callable[[], dict[str, int]],
        limit: int = 10,
        suppress_check: Optional[Callable[[], bool]] = None,
    ):
        self._get_owned_counts = get_owned_counts
        super().__init__(root, entry, var, limit=limit, suppress_check=suppress_check)
        entry.bind("<<ComboboxSelected>>", lambda _e: self.hide(), add="+")

    def update_suggestions(self) -> list[dict[str, Any]]:
        token = self.var.get().strip()
        if not token:
            self._matches = []
            self.hide()
            return []
        matches = search_species(token, owned_counts=self._get_owned_counts(), limit=self.limit)
        self._matches = matches
        if not matches:
            self.hide()
            return []
        lines = [
            (f"{m['name_zh']}  （当前存档 {m['owned']} 只）" if m["owned"] > 0 else f"{m['name_zh']}  （存档 0 只）")
            for m in matches
        ]
        self._show_matches(lines, min_width=240)
        return matches

    def apply_selection(self, name_zh: str) -> None:
        self._suppress = True
        try:
            self.var.set(name_zh)
        finally:
            self._suppress = False
        self.hide()
        try:
            self.entry.focus_set()
            self.entry.icursor(tk.END)
        except Exception:
            pass


class PalScreenerApp(tk.Tk):
    def __init__(self, auto_load: bool = True):
        _enable_dpi_awareness()
        super().__init__()
        self.title("《幻兽帕鲁》智能批量筛选器（只读存档 · 零大模型）")
        if ICON_PATH.exists():
            try:
                self.iconbitmap(default=str(ICON_PATH))
            except Exception:
                pass
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        try:
            dpi_scale = max(1.0, float(self.winfo_fpixels("1i")) / 96.0)
        except Exception:
            dpi_scale = 1.0
        target_w = int(round(1480 * dpi_scale))
        target_h = int(round(900 * dpi_scale))
        min_w = min(int(sw * 0.92), int(round(1120 * dpi_scale)))
        min_h = min(int(sh * 0.90), int(round(700 * dpi_scale)))
        win_w = min(int(sw * 0.88), max(min_w, target_w))
        win_h = min(int(sh * 0.86), max(min_h, target_h))
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(min(1060, sw), min(700, sh))

        self.app_mode: str = "search"  # "search" | "screen"
        self._adv_expanded: bool = False
        self._manual_win: Optional[tk.Toplevel] = None
        self.snapshot: Optional[Snapshot] = None
        self.last_result: Optional[ScreeningResult] = None
        self.last_outputs: dict[str, Path] = {}
        self.highlighted_cell: Optional[tuple[int, int, int]] = None  # (box, row, col)
        self._sort_state: dict[tuple[str, str], bool] = {}
        self._plan_dirty: bool = False
        self._loading_preset: bool = False
        self._syncing_weights: bool = False
        self._syncing_iv: bool = False
        self._busy: bool = False
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._closing_event = threading.Event()
        self._active_pause_resolver: Optional[Callable[[bool], None]] = None
        self._active_pause_dialog: Optional[tk.Toplevel] = None
        self._open_notice_dialogs: list[tk.Toplevel] = []
        self._pause_banner_text_var = tk.StringVar(value="")
        self._species_counts: dict[str, int] = {}
        self._autocompletes: list[TraitAutocomplete] = []
        self._hidden_spec_fields: dict[str, Any] = {
            "max_favorite_level": None,
            "reserve_cutoff": None,
            "flag_tiers": ["rainbow"],
        }

        self.history: LockHistoryStore = self._load_history_safe()
        self.selected_world_dir: Optional[Path] = None
        self._custom_world_dirs: list[Path] = []
        self._world_choice_map: dict[str, Optional[Path]] = {WORLD_AUTO_LABEL: None}
        self.world_choice_var = tk.StringVar(value=WORLD_AUTO_LABEL)
        self.status_var = tk.StringVar(
            value="就绪：搜索、筛选、盒位图与报告导出支持全分辨率（不开游戏也能用）；自动加锁功能当前仅适配 16:10 分辨率窗口，16:9 适配将在后续版本更新。"
        )
        self.meta_var = tk.StringVar(value="尚未加载存档")
        self.preset_var = tk.StringVar(value="")
        self.keep_species_on_preset_var = tk.BooleanVar(value=True)
        self.preset_trait_mode_var = tk.StringVar(value=PRESET_TRAIT_CODE_TO_LABEL["replace"])
        self._active_preset_name: str = ""
        self._preset_undo_snapshot: Optional[dict[str, Any]] = None
        self.sync_ledger_var = tk.BooleanVar(value=True)
        self.ledger_key_var = tk.StringVar(value="")
        self.ledger_info_var = tk.StringVar(value="台账未加载")
        self.adv_summary_var = tk.StringVar(value="")

        # Clean generic filter defaults (no hard-coded species, box 3-10, or 魔女)
        self.boxes_var = tk.StringVar(value="1-32")
        self.species_var = tk.StringVar(value="")
        self.iv_stage_var = tk.StringVar(value=_detect_iv_stage("0", "0", "0"))
        self.min_hp_var = tk.StringVar(value="0")
        self.min_atk_var = tk.StringVar(value="0")
        self.min_def_var = tk.StringVar(value="0")
        self.req_traits_var = tk.StringVar(value="")
        self.any_traits_var = tk.StringVar(value="")
        self.exc_traits_var = tk.StringVar(value="")
        self.except_rainbow_var = tk.StringVar(value="")
        self.limit_var = tk.StringVar(value="")
        self.main_count_var = tk.StringVar(value="")
        self.main_lock_var = tk.StringVar(value="2")
        self.reserve_lock_var = tk.StringVar(value="1")
        self.target_lock_var = tk.StringVar(value="")
        self.score_mode_var = tk.StringVar(value=SCORE_MODE_CODE_TO_LABEL["sum"])
        self.weight_preset_var = tk.StringVar(value="玻璃大炮（输出）")
        self.w_hp_var = tk.StringVar(value="0.25")
        self.w_atk_var = tk.StringVar(value="0.50")
        self.w_def_var = tk.StringVar(value="0.25")
        self.weight_hint_var = tk.StringVar(value="")
        self.alpha_only_var = tk.BooleanVar(value=False)
        self.alpha_priority_var = tk.BooleanVar(value=True)
        self.alpha_strict_var = tk.BooleanVar(value=False)
        self.exclude_fav_var = tk.BooleanVar(value=False)
        self.grid_box_var = tk.StringVar(value="1")
        self.cell_detail_var = tk.StringVar(value="点击格子（或在表格里双击某一行）查看帕鲁详情")

        self._setup_styles()
        self._build_ui()
        self._bind_invalidation_traces()
        self._refresh_world_choices()
        self._refresh_preset_list()
        self._set_mode("search")
        self._sync_weight_controls_state()
        self._update_adv_summary()
        self._sync_action_buttons()
        self.protocol("WM_DELETE_WINDOW", self._on_app_close)
        self._ui_queue_after_id: Optional[str] = self.after(20, self._poll_ui_queue)
        self._age_after_id: Optional[str] = self.after(10000, self._tick_save_age)

        if auto_load:
            self.after(150, self._try_load_cache_or_scan)

    def _post_ui(self, fn: Callable[..., Any], *args: Any) -> bool:
        """Thread-safe dispatch from any worker thread onto the main Tk UI thread."""
        if self._closing_event.is_set():
            return False
        self._ui_queue.put(lambda: fn(*args))
        if threading.current_thread() is threading.main_thread():
            try:
                self.after(0, self._drain_ui_queue)
            except Exception:
                pass
        return True

    def _drain_ui_queue(self) -> None:
        if self._closing_event.is_set():
            return
        while True:
            try:
                task = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if self._closing_event.is_set():
                break
            try:
                task()
            except Exception:
                pass

    def _poll_ui_queue(self) -> None:
        self._ui_queue_after_id = None
        if self._closing_event.is_set():
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        self._drain_ui_queue()
        if not self._closing_event.is_set():
            try:
                self._ui_queue_after_id = self.after(20, self._poll_ui_queue)
            except Exception:
                self._ui_queue_after_id = None

    def _on_app_close(self) -> None:
        """Cleanly cancel any active pause wait and close the app without ever hanging."""
        self._closing_event.set()
        resolver = self._active_pause_resolver
        if resolver is not None:
            try:
                resolver(False)
            except Exception:
                pass
        for dlg in list(self._open_notice_dialogs):
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except Exception:
                pass
        self._open_notice_dialogs.clear()
        self.destroy()

    def _get_score_mode_code(self) -> str:
        return SCORE_MODE_LABEL_TO_CODE.get(self.score_mode_var.get().strip(), "weighted")

    def _get_preset_trait_mode_code(self) -> str:
        raw = self.preset_trait_mode_var.get().strip()
        if raw in PRESET_TRAIT_CODE_TO_LABEL:
            return raw
        return PRESET_TRAIT_LABEL_TO_CODE.get(raw, "replace")

    def _hide_all_autocompletes(self) -> None:
        for ac in self._autocompletes:
            try:
                ac.hide()
            except Exception:
                pass

    def _bind_invalidation_traces(self) -> None:
        filter_vars = (
            self.boxes_var, self.species_var, self.min_hp_var, self.min_atk_var, self.min_def_var,
            self.req_traits_var, self.any_traits_var, self.exc_traits_var, self.except_rainbow_var,
            self.limit_var, self.main_count_var, self.main_lock_var, self.reserve_lock_var,
            self.target_lock_var, self.score_mode_var, self.w_hp_var, self.w_atk_var, self.w_def_var,
            self.alpha_only_var, self.alpha_priority_var, self.alpha_strict_var, self.exclude_fav_var,
            self.sync_ledger_var, self.ledger_key_var,
        )
        for v in filter_vars:
            v.trace_add("write", self._on_filter_changed)
        for wv in (self.w_hp_var, self.w_atk_var, self.w_def_var):
            wv.trace_add("write", self._on_weight_value_changed)
        for iv in (self.min_hp_var, self.min_atk_var, self.min_def_var):
            iv.trace_add("write", self._on_iv_value_changed)
        for av in (
            self.sync_ledger_var, self.ledger_key_var, self.except_rainbow_var,
            self.main_count_var, self.main_lock_var, self.reserve_lock_var,
            self.score_mode_var, self.weight_preset_var,
        ):
            av.trace_add("write", lambda *_a: self._update_adv_summary())
        self.grid_box_var.trace_add("write", self._on_grid_box_changed)

    def _on_weight_value_changed(self, *_args) -> None:
        if self._syncing_weights:
            return
        detected = _detect_weight_preset(
            self.w_hp_var.get().strip(),
            self.w_atk_var.get().strip(),
            self.w_def_var.get().strip(),
        )
        if self.weight_preset_var.get() != detected:
            self._syncing_weights = True
            try:
                self.weight_preset_var.set(detected)
            finally:
                self._syncing_weights = False

    def _on_score_mode_selected(self, *_args) -> None:
        self._sync_weight_controls_state()
        self._update_adv_summary()

    def _on_weight_preset_selected(self, *_args) -> None:
        if self._syncing_weights:
            return
        choice = self.weight_preset_var.get().strip()
        if choice == WEIGHT_PRESET_CUSTOM:
            if not self._adv_expanded and self.app_mode == "screen":
                self._set_adv_expanded(True)
            self._update_adv_summary()
            return
        vals = WEIGHT_PRESETS.get(choice)
        if vals is None:
            return
        self._syncing_weights = True
        try:
            hp_s, atk_s, def_s = vals
            self.w_hp_var.set(hp_s)
            self.w_atk_var.set(atk_s)
            self.w_def_var.set(def_s)
        finally:
            self._syncing_weights = False
        self._update_adv_summary()

    def _on_iv_stage_selected(self, *_args) -> None:
        if self._syncing_iv:
            return
        choice = self.iv_stage_var.get().strip()
        vals = IV_STAGE_PRESETS.get(choice)
        if vals is None:
            return
        self._syncing_iv = True
        try:
            hp_s, atk_s, def_s = vals
            self.min_hp_var.set(hp_s)
            self.min_atk_var.set(atk_s)
            self.min_def_var.set(def_s)
        finally:
            self._syncing_iv = False
        self._sync_weight_controls_state()

    def _on_iv_value_changed(self, *_args) -> None:
        if self._syncing_iv:
            return
        detected = _detect_iv_stage(
            self.min_hp_var.get(),
            self.min_atk_var.get(),
            self.min_def_var.get(),
        )
        if self.iv_stage_var.get() != detected:
            self._syncing_iv = True
            try:
                self.iv_stage_var.set(detected)
            finally:
                self._syncing_iv = False
        self._sync_weight_controls_state()

    def _sync_weight_controls_state(self) -> None:
        if not hasattr(self, "weight_preset_combo"):
            return
        mode_code = self._get_score_mode_code()
        if mode_code == "none":
            self.weight_preset_combo.configure(state="disabled")
            self.w_hp_entry.configure(state="disabled")
            self.w_atk_entry.configure(state="disabled")
            self.w_def_entry.configure(state="disabled")
            self.weight_hint_var.set("不启用权重：按盒位顺序排列（勾选首领优先时首领排前），评分列显示 -")
            self.weight_hint_label.configure(foreground="#64748b")
            return
        if mode_code == "sum":
            self.weight_preset_combo.configure(state="disabled")
            self.w_hp_entry.configure(state="disabled")
            self.w_atk_entry.configure(state="disabled")
            self.w_def_entry.configure(state="disabled")
            self.weight_hint_var.set("纯看三维总和：直接按 生命+攻击+防御（满分300）降序排名，无需设置权重")
            self.weight_hint_label.configure(foreground="#0f766e")
            return

        triple = _parse_iv_triple(
            self.min_hp_var.get(),
            self.min_atk_var.get(),
            self.min_def_var.get(),
        )
        if triple == (100, 100, 100):
            self.weight_preset_combo.configure(state="disabled")
            self.w_hp_entry.configure(state="disabled")
            self.w_atk_entry.configure(state="disabled")
            self.w_def_entry.configure(state="disabled")
            self.weight_hint_var.set("已选三满(100)：所有合格帕鲁三维同分，权重不生效（按首领与盒位顺序排）")
            self.weight_hint_label.configure(foreground="#b45309")
        elif triple == (0, 0, 0):
            self.weight_preset_combo.configure(state="readonly")
            self.w_hp_entry.configure(state="normal")
            self.w_atk_entry.configure(state="normal")
            self.w_def_entry.configure(state="normal")
            self.weight_hint_var.set("不限三维（打工/纯看词条）：合格多只时仍按此权重排先后；总和需等于 1")
            self.weight_hint_label.configure(foreground="#64748b")
        else:
            self.weight_preset_combo.configure(state="readonly")
            self.w_hp_entry.configure(state="normal")
            self.w_atk_entry.configure(state="normal")
            self.w_def_entry.configure(state="normal")
            self.weight_hint_var.set("加权评分生效中：按此比例给三维打分排名；权重总和需等于 1")
            self.weight_hint_label.configure(foreground="#0f766e")

    def _update_adv_summary(self) -> None:
        if not hasattr(self, "adv_summary_var"):
            return
        items: list[str] = []
        if self.sync_ledger_var.get():
            lk = self.ledger_key_var.get().strip()
            items.append(f"重排同步({lk})" if lk else "重排同步")
        exc_rb = self.except_rainbow_var.get().strip()
        if exc_rb:
            items.append(f"彩色例外: {exc_rb}")
        mc = self.main_count_var.get().strip()
        if mc:
            ml = self.main_lock_var.get().strip() or "-"
            rl = self.reserve_lock_var.get().strip() or "-"
            items.append(f"分档锁: 前{mc}名上{ml}锁/其余{rl}锁")
        if self._get_score_mode_code() == "weighted" and self.weight_preset_var.get() == WEIGHT_PRESET_CUSTOM:
            items.append(f"自定义权重: {self.w_hp_var.get()}/{self.w_atk_var.get()}/{self.w_def_var.get()}")
        self.adv_summary_var.set(("当前已启：" + " | ".join(items)) if items else "（未启用进阶项，点击可展开）")

    def _set_adv_expanded(self, expanded: bool) -> None:
        self._hide_all_autocompletes()
        self._adv_expanded = bool(expanded)
        if not hasattr(self, "adv_body"):
            return
        if self._adv_expanded:
            self.btn_adv_toggle.configure(text="▾ 收起进阶设置")
            self.adv_body.pack(fill=tk.X, pady=(6, 0))
        else:
            self.btn_adv_toggle.configure(text="▸ 进阶设置（重排同步 / 彩色例外 / 分档加锁 / 自定义权重）")
            self.adv_body.pack_forget()

    def _toggle_adv_panel(self) -> None:
        self._set_adv_expanded(not self._adv_expanded)

    def _on_filter_changed(self, *_args) -> None:
        if self._loading_preset:
            return
        action_name = "开始搜索" if self.app_mode == "search" else "开始筛选"
        self._invalidate_result(f"条件已修改，请重新点击「{action_name}」后再导出或定位/加锁。")

    def _on_grid_box_changed(self, *_args) -> None:
        self.highlighted_cell = None
        self.cell_detail_var.set("点击格子（或在表格里双击某一行）查看帕鲁详情")

    def _invalidate_result(self, status_msg: Optional[str] = None) -> None:
        self.last_result = None
        self._plan_dirty = True
        self._sync_action_buttons()
        if status_msg:
            self.status_var.set(status_msg)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        if not hasattr(self, "btn_lock"):
            return
        has_valid_res = (self.last_result is not None) and (not self._plan_dirty)
        has_anomalies = bool(self.snapshot and self.snapshot.meta.anomalies)
        has_plan = has_valid_res and bool(self.last_result.lock_plan) and (not has_anomalies)
        has_sel_results = has_valid_res and bool(self.last_result.selected) and (not has_anomalies)

        self.btn_mode_search.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        self.btn_mode_screen.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        if hasattr(self, "world_combo"):
            self.world_combo.configure(state="disabled" if self._busy else "readonly")
        if hasattr(self, "btn_choose_dir"):
            self.btn_choose_dir.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        self.btn_refresh.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        self.btn_run.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        if hasattr(self, "tools_menubtn"):
            self.tools_menubtn.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        if hasattr(self, "preset_combo"):
            self.preset_combo.configure(state="disabled" if self._busy else "readonly")
        if hasattr(self, "preset_trait_mode_combo"):
            self.preset_trait_mode_combo.configure(state="disabled" if self._busy else "readonly")
        if hasattr(self, "chk_keep_species"):
            self.chk_keep_species.configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        for btn_attr in ("btn_preset_load", "btn_preset_save", "btn_preset_del"):
            if hasattr(self, btn_attr):
                getattr(self, btn_attr).configure(state=tk.DISABLED if self._busy else tk.NORMAL)
        if hasattr(self, "btn_undo_preset"):
            can_undo_preset = (not self._busy) and (self._preset_undo_snapshot is not None)
            self.btn_undo_preset.configure(state=tk.NORMAL if can_undo_preset else tk.DISABLED)

        exp_state = tk.NORMAL if (not self._busy and has_valid_res) else tk.DISABLED
        self.btn_export.configure(state=exp_state)
        self.btn_html.configure(state=exp_state)
        if hasattr(self, "btn_search_export"):
            self.btn_search_export.configure(state=exp_state)
        if hasattr(self, "btn_search_html"):
            self.btn_search_html.configure(state=exp_state)
        if hasattr(self, "btn_search_locate"):
            self.btn_search_locate.configure(state=tk.NORMAL if (not self._busy and has_sel_results) else tk.DISABLED)

        self.btn_dry.configure(state=tk.NORMAL if (not self._busy and has_plan) else tk.DISABLED)
        self.btn_lock.configure(state=tk.NORMAL if (not self._busy and has_plan) else tk.DISABLED)
        has_undo = (not has_anomalies) and (self._get_latest_undoable_batch() is not None)
        if hasattr(self, "btn_undo"):
            self.btn_undo.configure(state=tk.NORMAL if (not self._busy and has_undo) else tk.DISABLED)

    def destroy(self) -> None:
        self._closing_event.set()
        resolver = getattr(self, "_active_pause_resolver", None)
        if resolver is not None:
            try:
                resolver(False)
            except Exception:
                pass
        for dlg in list(getattr(self, "_open_notice_dialogs", [])):
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except Exception:
                pass
        if hasattr(self, "_open_notice_dialogs"):
            self._open_notice_dialogs.clear()
        for attr in ("_age_after_id", "_ui_queue_after_id"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        super().destroy()

    def _update_meta_label(self) -> None:
        if self.snapshot is None:
            return
        m = self.snapshot.meta
        age_txt, age_sec = _format_save_age(m.save_mtime_iso)
        short_time = m.save_mtime_iso
        try:
            short_time = datetime.fromisoformat(m.save_mtime_iso).strftime("%m-%d %H:%M:%S")
        except Exception:
            pass
        world_part = f"{m.world_label} | " if m.world_label else ""
        anom_part = f" | ⚠ 异常 {len(m.anomalies)} 处" if m.anomalies else ""
        self.meta_var.set(
            f"{world_part}{short_time}（{age_txt}） | {m.occupied_count}只 | {m.parse_elapsed_sec:.2f}s{anom_part}"
        )
        self.meta_label.configure(foreground="#b91c1c" if m.anomalies else ("#b45309" if age_sec > 90 else "#475569"))

    def _tick_save_age(self) -> None:
        if not self.winfo_exists():
            return
        self._update_meta_label()
        self._age_after_id = self.after(10000, self._tick_save_age)

    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        self.option_add("*Font", ("Microsoft YaHei UI", 9))
        style.configure("Treeview", rowheight=25)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Accent.TButton", font=("Microsoft YaHei UI", 9, "bold"))

    def _build_ui(self) -> None:
        # Row 1: Top toolbar (dual mode toggle + refresh + run + tools menu + manual)
        top = ttk.Frame(self, padding=(12, 10, 12, 6))
        top.pack(fill=tk.X)

        mode_box = ttk.Frame(top)
        mode_box.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_mode_search = tk.Button(
            mode_box,
            text="快速搜索（只查不锁）",
            font=("Microsoft YaHei UI", 9, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
            command=lambda: self._set_mode("search"),
        )
        self.btn_mode_search.pack(side=tk.LEFT, padx=(0, 2))
        self.btn_mode_screen = tk.Button(
            mode_box,
            text="批量筛选与加锁",
            font=("Microsoft YaHei UI", 9, "bold"),
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
            command=lambda: self._set_mode("screen"),
        )
        self.btn_mode_screen.pack(side=tk.LEFT)

        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))

        ttk.Label(top, text="存档:").pack(side=tk.LEFT)
        self.world_combo = ttk.Combobox(top, textvariable=self.world_choice_var, width=22, state="readonly")
        self.world_combo.pack(side=tk.LEFT, padx=(4, 4))
        self.world_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_world_selected())

        self.btn_choose_dir = ttk.Button(top, text="选择目录...", command=self.on_choose_save_dir)
        self.btn_choose_dir.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_refresh = ttk.Button(top, text="刷新读取存档（只读）", style="Accent.TButton", command=self.on_refresh_save)
        self.btn_refresh.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_run = ttk.Button(top, text="开始搜索", style="Accent.TButton", command=self.on_run_screen)
        self.btn_run.pack(side=tk.LEFT, padx=(0, 6))

        self.tools_menubtn = ttk.Menubutton(top, text="工具与检测")
        self.tools_menu = tk.Menu(self.tools_menubtn, tearoff=0)
        self.tools_menu.add_command(label="校准检测（只读）", command=self.on_calibrate)
        self.tools_menu.add_command(label="1-32 盒自检（只读翻页）", command=self.on_box_sweep)
        self.tools_menu.add_separator()
        self.tools_menu.add_command(label="清理核验截图", command=self.on_clean_evidence)
        self.tools_menubtn["menu"] = self.tools_menu
        self.tools_menubtn.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_manual = ttk.Button(top, text="使用说明", command=self.on_open_manual)
        self.btn_manual.pack(side=tk.RIGHT)

        # Row 2: Presets + non-destructive switch options + save meta info
        bar_preset = ttk.Frame(self, padding=(12, 0, 12, 6))
        bar_preset.pack(fill=tk.X)

        ttk.Label(bar_preset, text="条件预设:").pack(side=tk.LEFT)
        self.preset_combo = ttk.Combobox(bar_preset, textvariable=self.preset_var, width=25, state="readonly")
        self.preset_combo.pack(side=tk.LEFT, padx=(4, 4))
        self.preset_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_load_preset())
        self.btn_preset_load = ttk.Button(bar_preset, text="加载", command=self.on_load_preset, width=5)
        self.btn_preset_load.pack(side=tk.LEFT, padx=(0, 3))
        self.btn_preset_save = ttk.Button(bar_preset, text="保存预设", command=self.on_save_preset, width=8)
        self.btn_preset_save.pack(side=tk.LEFT, padx=(0, 3))
        self.btn_preset_del = ttk.Button(bar_preset, text="删除", command=self.on_delete_preset, width=5)
        self.btn_preset_del.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Separator(bar_preset, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))

        self.chk_keep_species = ttk.Checkbutton(
            bar_preset,
            text="切换时保留物种",
            variable=self.keep_species_on_preset_var,
        )
        self.chk_keep_species.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Label(bar_preset, text="词条:").pack(side=tk.LEFT)
        self.preset_trait_mode_combo = ttk.Combobox(
            bar_preset,
            textvariable=self.preset_trait_mode_var,
            values=tuple(label for _code, label in PRESET_TRAIT_MODE_OPTIONS),
            width=11,
            state="readonly",
        )
        self.preset_trait_mode_combo.pack(side=tk.LEFT, padx=(3, 6))

        self.btn_undo_preset = ttk.Button(
            bar_preset,
            text="撤销上次预设切换",
            command=self.on_undo_preset_switch,
            state=tk.DISABLED,
        )
        self.btn_undo_preset.pack(side=tk.LEFT, padx=(0, 8))

        self.meta_label = ttk.Label(bar_preset, textvariable=self.meta_var, foreground="#475569")
        self.meta_label.pack(side=tk.RIGHT)

        # Inline pause banner (shown only while an auto-lock/locate task is paused)
        self.pause_banner = tk.Frame(
            self,
            bg="#fef3c7",
            highlightbackground="#f59e0b",
            highlightthickness=1,
            padx=12,
            pady=6,
        )
        tk.Label(
            self.pause_banner,
            textvariable=self._pause_banner_text_var,
            bg="#fef3c7",
            fg="#92400e",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            self.pause_banner,
            text="继续完成剩余（3秒）",
            style="Accent.TButton",
            command=lambda: self._resolve_active_pause(True),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            self.pause_banner,
            text="中止任务 (Esc)",
            command=lambda: self._resolve_active_pause(False),
        ).pack(side=tk.LEFT)

        # Dynamic mode host container (swaps search panel vs screen panel cleanly)
        self.mode_host = ttk.Frame(self)
        self.mode_host.pack(fill=tk.X, padx=12, pady=(0, 6))

        # --- Mode 1: Quick Search panel (clean, zero lock/weight clutter) ---
        self.search_panel = ttk.LabelFrame(
            self.mode_host,
            text="快速搜索（只查不锁 · 默认全终端 1-32 盒 · 按盒位顺序展示；双击结果行可直跳 5×6 盒位图）",
            padding=(12, 8),
        )
        s_row0 = ttk.Frame(self.search_panel)
        s_row0.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(s_row0, text="盒号范围:").pack(side=tk.LEFT)
        ttk.Entry(s_row0, textvariable=self.boxes_var, width=10).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(s_row0, text="物种:").pack(side=tk.LEFT)
        self.search_species_combo = ttk.Combobox(s_row0, textvariable=self.species_var, width=18)
        self.search_species_combo.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Checkbutton(s_row0, text="仅看首领", variable=self.alpha_only_var).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Separator(s_row0, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        ttk.Label(s_row0, text="可选三维下限  生命≥:").pack(side=tk.LEFT)
        ttk.Entry(s_row0, textvariable=self.min_hp_var, width=4).pack(side=tk.LEFT, padx=(3, 7))
        ttk.Label(s_row0, text="攻击≥:").pack(side=tk.LEFT)
        ttk.Entry(s_row0, textvariable=self.min_atk_var, width=4).pack(side=tk.LEFT, padx=(3, 7))
        ttk.Label(s_row0, text="防御≥:").pack(side=tk.LEFT)
        ttk.Entry(s_row0, textvariable=self.min_def_var, width=4).pack(side=tk.LEFT, padx=(3, 0))

        s_row1 = ttk.Frame(self.search_panel)
        s_row1.pack(fill=tk.X)
        ttk.Label(s_row1, text="必选词条:").pack(side=tk.LEFT)
        self.search_req_traits_entry = ttk.Entry(s_row1, textvariable=self.req_traits_var, width=20)
        self.search_req_traits_entry.pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(s_row1, text="任选词条:").pack(side=tk.LEFT)
        self.search_any_traits_entry = ttk.Entry(s_row1, textvariable=self.any_traits_var, width=20)
        self.search_any_traits_entry.pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(s_row1, text="排除词条:").pack(side=tk.LEFT)
        self.search_exc_traits_entry = ttk.Entry(s_row1, textvariable=self.exc_traits_var, width=18)
        self.search_exc_traits_entry.pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(s_row1, text="物种/词条框输关键字自动联想 · 必选+任选≤4", foreground="#64748b").pack(side=tk.LEFT)

        # --- Mode 2: Batch Screening & Locking panels ---
        self.screen_action_bar = ttk.Frame(self.mode_host, padding=(0, 0, 0, 6))
        self.btn_dry = ttk.Button(self.screen_action_bar, text="预演定位（不点锁）", command=lambda: self.on_lock(apply=False))
        self.btn_dry.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_lock = ttk.Button(self.screen_action_bar, text="自动同步/加锁", style="Accent.TButton", command=lambda: self.on_lock(apply=True))
        self.btn_lock.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_undo = ttk.Button(self.screen_action_bar, text="撤销上次操作", command=self.on_undo)
        self.btn_undo.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Separator(self.screen_action_bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        self.btn_export = ttk.Button(self.screen_action_bar, text="导出 CSV/报告", command=self.on_export)
        self.btn_export.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_html = ttk.Button(self.screen_action_bar, text="打开 HTML 报告", command=self.on_open_html)
        self.btn_html.pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(self.screen_action_bar, textvariable=self.ledger_info_var, foreground="#475569").pack(side=tk.LEFT)

        self.screen_panel = ttk.LabelFrame(
            self.mode_host,
            text="筛选条件（搜索、筛选、盒位图与报告导出支持全分辨率；自动加锁功能当前仅适配 16:10 分辨率窗口，16:9 适配将在后续版本更新）",
            padding=(12, 8),
        )
        row0 = ttk.Frame(self.screen_panel)
        row0.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(row0, text="盒号范围:").pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.boxes_var, width=10).pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(row0, text="物种:").pack(side=tk.LEFT)
        self.species_combo = ttk.Combobox(row0, textvariable=self.species_var, width=16)
        self.species_combo.pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(row0, text="培养阶段:").pack(side=tk.LEFT)
        self.iv_stage_combo = ttk.Combobox(
            row0,
            textvariable=self.iv_stage_var,
            values=(*IV_STAGE_PRESETS.keys(), IV_STAGE_CUSTOM),
            width=22,
            state="readonly",
        )
        self.iv_stage_combo.pack(side=tk.LEFT, padx=(4, 10))
        self.iv_stage_combo.bind("<<ComboboxSelected>>", self._on_iv_stage_selected)

        ttk.Label(row0, text="生命≥:").pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.min_hp_var, width=4).pack(side=tk.LEFT, padx=(3, 7))
        ttk.Label(row0, text="攻击≥:").pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.min_atk_var, width=4).pack(side=tk.LEFT, padx=(3, 7))
        ttk.Label(row0, text="防御≥:").pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.min_def_var, width=4).pack(side=tk.LEFT, padx=(3, 10))

        ttk.Label(row0, text="数量上限:").pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.limit_var, width=5).pack(side=tk.LEFT, padx=(3, 0))

        row1 = ttk.Frame(self.screen_panel)
        row1.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(row1, text="必选词条:").pack(side=tk.LEFT)
        self.req_traits_entry = ttk.Entry(row1, textvariable=self.req_traits_var, width=20)
        self.req_traits_entry.pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(row1, text="任选词条:").pack(side=tk.LEFT)
        self.any_traits_entry = ttk.Entry(row1, textvariable=self.any_traits_var, width=20)
        self.any_traits_entry.pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(row1, text="排除词条:").pack(side=tk.LEFT)
        self.exc_traits_entry = ttk.Entry(row1, textvariable=self.exc_traits_var, width=18)
        self.exc_traits_entry.pack(side=tk.LEFT, padx=(4, 10))

        ttk.Label(row1, text="必选=全部拥有 · 任选=至少其一（合计≤4）", foreground="#64748b").pack(side=tk.LEFT)

        chk_frame = ttk.Frame(self.screen_panel)
        chk_frame.pack(fill=tk.X, pady=(2, 0))
        ttk.Checkbutton(chk_frame, text="仅首领", variable=self.alpha_only_var).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(chk_frame, text="同分首领优先", variable=self.alpha_priority_var).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(chk_frame, text="首领严格置顶", variable=self.alpha_strict_var).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Checkbutton(chk_frame, text="排除已加锁", variable=self.exclude_fav_var).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Separator(chk_frame, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        ttk.Label(chk_frame, text="统一锁:").pack(side=tk.LEFT)
        ttk.Combobox(chk_frame, textvariable=self.target_lock_var, values=("", "1", "2", "3"), width=4, state="readonly").pack(side=tk.LEFT, padx=(2, 10))
        ttk.Separator(chk_frame, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        ttk.Label(chk_frame, text="评分模式:").pack(side=tk.LEFT)
        self.score_mode_combo = ttk.Combobox(
            chk_frame,
            textvariable=self.score_mode_var,
            values=tuple(label for _code, label in SCORE_MODE_OPTIONS),
            width=22,
            state="readonly",
        )
        self.score_mode_combo.pack(side=tk.LEFT, padx=(4, 10))
        self.score_mode_combo.bind("<<ComboboxSelected>>", self._on_score_mode_selected)
        ttk.Label(chk_frame, text="偏好:").pack(side=tk.LEFT)
        self.weight_preset_combo = ttk.Combobox(
            chk_frame,
            textvariable=self.weight_preset_var,
            values=(*WEIGHT_PRESETS.keys(), WEIGHT_PRESET_CUSTOM),
            width=15,
            state="readonly",
        )
        self.weight_preset_combo.pack(side=tk.LEFT, padx=(4, 0))
        self.weight_preset_combo.bind("<<ComboboxSelected>>", self._on_weight_preset_selected)

        # Collapsible Advanced Panel (collapsed by default)
        self.adv_panel = ttk.Frame(self.mode_host, padding=(0, 4, 0, 0))
        adv_header = ttk.Frame(self.adv_panel)
        adv_header.pack(fill=tk.X)
        self.btn_adv_toggle = ttk.Button(
            adv_header,
            text="▸ 进阶设置（重排同步 / 彩色例外 / 分档加锁 / 自定义权重）",
            command=self._toggle_adv_panel,
        )
        self.btn_adv_toggle.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(adv_header, textvariable=self.adv_summary_var, foreground="#64748b").pack(side=tk.LEFT)

        self.adv_body = ttk.LabelFrame(self.adv_panel, text="进阶设置", padding=(12, 8))

        adv_row1 = ttk.Frame(self.adv_body)
        adv_row1.pack(fill=tk.X, pady=(0, 5))
        ttk.Checkbutton(
            adv_row1,
            text="重排同步（退旧锁/改档，仅管本台账）",
            variable=self.sync_ledger_var,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(adv_row1, text="台账组:").pack(side=tk.LEFT)
        self.ledger_combo = ttk.Combobox(adv_row1, textvariable=self.ledger_key_var, width=22)
        self.ledger_combo.pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(adv_row1, text="彩色例外:").pack(side=tk.LEFT)
        self.except_rainbow_entry = ttk.Entry(adv_row1, textvariable=self.except_rainbow_var, width=18)
        self.except_rainbow_entry.pack(side=tk.LEFT, padx=(4, 6))
        ttk.Label(adv_row1, text="（忽略指定彩虹词条，如 魔女）", foreground="#64748b").pack(side=tk.LEFT)

        adv_row2 = ttk.Frame(self.adv_body)
        adv_row2.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(adv_row2, text="分档加锁（留空不用）:  前").pack(side=tk.LEFT)
        ttk.Entry(adv_row2, textvariable=self.main_count_var, width=4).pack(side=tk.LEFT, padx=(2, 2))
        ttk.Label(adv_row2, text="名主力上").pack(side=tk.LEFT)
        ttk.Combobox(adv_row2, textvariable=self.main_lock_var, values=("", "1", "2", "3"), width=3, state="readonly").pack(side=tk.LEFT, padx=(2, 2))
        ttk.Label(adv_row2, text="锁，其余上").pack(side=tk.LEFT)
        ttk.Combobox(adv_row2, textvariable=self.reserve_lock_var, values=("", "1", "2", "3"), width=3, state="readonly").pack(side=tk.LEFT, padx=(2, 2))
        ttk.Label(adv_row2, text="锁").pack(side=tk.LEFT)

        adv_row3 = ttk.Frame(self.adv_body)
        adv_row3.pack(fill=tk.X)
        ttk.Label(adv_row3, text="自定义权重 (生/攻/防):").pack(side=tk.LEFT)
        self.w_hp_entry = ttk.Entry(adv_row3, textvariable=self.w_hp_var, width=6)
        self.w_hp_entry.pack(side=tk.LEFT, padx=3)
        self.w_atk_entry = ttk.Entry(adv_row3, textvariable=self.w_atk_var, width=6)
        self.w_atk_entry.pack(side=tk.LEFT, padx=3)
        self.w_def_entry = ttk.Entry(adv_row3, textvariable=self.w_def_var, width=6)
        self.w_def_entry.pack(side=tk.LEFT, padx=3)
        self.weight_hint_label = ttk.Label(adv_row3, textvariable=self.weight_hint_var, foreground="#64748b")
        self.weight_hint_label.pack(side=tk.LEFT, padx=(10, 0))

        # Attach local fuzzy autocomplete to both Search and Screen entries
        self.species_autocomplete = SpeciesAutocomplete(
            self,
            self.species_combo,
            self.species_var,
            get_owned_counts=lambda: self._species_counts,
            suppress_check=lambda: self._loading_preset,
        )
        self.search_species_autocomplete = SpeciesAutocomplete(
            self,
            self.search_species_combo,
            self.species_var,
            get_owned_counts=lambda: self._species_counts,
            suppress_check=lambda: self._loading_preset,
        )
        self._autocompletes = [
            self.search_species_autocomplete,
            TraitAutocomplete(self, self.search_req_traits_entry, self.req_traits_var, suppress_check=lambda: self._loading_preset),
            TraitAutocomplete(self, self.search_any_traits_entry, self.any_traits_var, suppress_check=lambda: self._loading_preset),
            TraitAutocomplete(self, self.search_exc_traits_entry, self.exc_traits_var, suppress_check=lambda: self._loading_preset),
            self.species_autocomplete,
            TraitAutocomplete(self, self.req_traits_entry, self.req_traits_var, suppress_check=lambda: self._loading_preset),
            TraitAutocomplete(self, self.any_traits_entry, self.any_traits_var, suppress_check=lambda: self._loading_preset),
            TraitAutocomplete(self, self.exc_traits_entry, self.exc_traits_var, suppress_check=lambda: self._loading_preset),
            TraitAutocomplete(self, self.except_rainbow_entry, self.except_rainbow_var, suppress_check=lambda: self._loading_preset),
        ]

        # Notebook tabs
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=12, pady=(0, 4))

        self.tab_sel = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.tab_sel, text="筛选结果表 (0)")
        cols1 = ("rank", "group", "pos", "species", "alpha", "level", "iv", "score", "lock", "target_lock", "clicks", "passives", "special")
        headers1 = ("排名", "分组", "位置", "物种", "首领", "等级", "三维(生/攻/防)", "评分", "当前锁", "目标锁", "需点", "全部词条", "额外标记词条")
        widths1 = (50, 62, 118, 96, 56, 50, 126, 68, 66, 66, 54, 300, 160)
        self.tree_sel = self._make_treeview(self.tab_sel, "sel", cols1, headers1, widths1)
        self.tree_sel.bind("<Double-1>", lambda _e: self._jump_from_tree(self.tree_sel, pos_col_idx=2))

        self.tab_flag = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.tab_flag, text="特殊彩色词条核验 (0)")
        cols2 = ("pos", "species", "alpha", "iv", "lock", "special", "passives", "in_sel")
        headers2 = ("位置", "物种", "首领", "三维(生/攻/防)", "当前锁", "标记的彩色词条", "全部词条", "是否入选")
        widths2 = (105, 95, 55, 115, 65, 180, 360, 95)
        self.tree_flag = self._make_treeview(self.tab_flag, "flag", cols2, headers2, widths2)
        self.tree_flag.bind("<Double-1>", lambda _e: self._jump_from_tree(self.tree_flag, pos_col_idx=0))

        self.tab_grid = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_grid, text="5×6 盒位可视化图")
        ctrl3 = ttk.Frame(self.tab_grid)
        ctrl3.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(ctrl3, text="查看盒号:").pack(side=tk.LEFT)
        self.box_spin = ttk.Spinbox(ctrl3, from_=1, to=32, width=5, textvariable=self.grid_box_var, command=self._render_grid)
        self.box_spin.pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(ctrl3, text="刷新格子图", command=self._render_grid).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Label(ctrl3, text="图例：绿=命中/入选普通  橙=命中/入选首领  紫框=特殊彩色  青框=当前选中  深灰=其他", foreground="#475569").pack(side=tk.LEFT)

        body3 = ttk.Frame(self.tab_grid)
        body3.pack(fill=tk.BOTH, expand=True)
        self.canvas = tk.Canvas(body3, bg="#0f172a", highlightthickness=0)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._render_grid())

        detail_box = ttk.LabelFrame(body3, text="选中格子详情", padding=10, width=290)
        detail_box.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        detail_box.pack_propagate(False)
        ttk.Label(detail_box, textvariable=self.cell_detail_var, wraplength=265, justify=tk.LEFT).pack(anchor=tk.NW)

        self.tab_plan = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(self.tab_plan, text="加锁/退锁计划 (0)")
        cols4 = ("action", "rank", "group", "pos", "species", "iv", "cur_lock", "tgt_lock", "clicks", "note")
        headers4 = ("动作", "排名", "分组", "位置", "物种", "三维(生/攻/防)", "当前锁", "目标锁", "需点", "说明")
        widths4 = (92, 50, 74, 114, 92, 118, 66, 66, 54, 340)
        self.tree_plan = self._make_treeview(self.tab_plan, "plan", cols4, headers4, widths4)
        self.tree_plan.bind("<Double-1>", lambda _e: self._jump_from_tree(self.tree_plan, pos_col_idx=3))

        # Mode 1 bottom bar (only visible in Quick Search mode)
        self.search_bottom_bar = ttk.Frame(self, padding=(12, 2, 12, 4))
        self.btn_search_export = ttk.Button(self.search_bottom_bar, text="导出 CSV/报告", command=self.on_export)
        self.btn_search_export.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_search_html = ttk.Button(self.search_bottom_bar, text="打开 HTML 报告", command=self.on_open_html)
        self.btn_search_html.pack(side=tk.LEFT, padx=(0, 10))
        self.btn_search_locate = ttk.Button(
            self.search_bottom_bar,
            text="在游戏里翻页定位看一眼（只看不锁）",
            style="Accent.TButton",
            command=self.on_search_locate,
        )
        self.btn_search_locate.pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(
            self.search_bottom_bar,
            text="提示：搜索、盒位图与报告导出支持全分辨率（不开游戏也能用）；游戏内翻页定位与自动加锁当前仅适配 16:10 窗口（16:9 后续更新）",
            foreground="#64748b",
        ).pack(side=tk.LEFT)

        self.status_bar = ttk.Frame(self, padding=(12, 2, 12, 8))
        self.status_bar.pack(fill=tk.X)
        ttk.Label(self.status_bar, textvariable=self.status_var, foreground="#0f172a").pack(side=tk.LEFT)

    def _set_mode(self, mode: str) -> None:
        if mode not in ("search", "screen"):
            return
        self._hide_all_autocompletes()
        mode_changed = (mode != self.app_mode)
        self.app_mode = mode

        # Visual highlight for mode toggle buttons
        active_bg, active_fg = "#1d4ed8", "#ffffff"
        idle_bg, idle_fg = "#e2e8f0", "#1e293b"
        if mode == "search":
            self.btn_mode_search.configure(bg=active_bg, fg=active_fg, activebackground="#1e40af", activeforeground="#ffffff")
            self.btn_mode_screen.configure(bg=idle_bg, fg=idle_fg, activebackground="#cbd5e1", activeforeground="#0f172a")
            self.btn_run.configure(text="开始搜索")
            # Swap mode_host contents
            self.screen_action_bar.pack_forget()
            self.screen_panel.pack_forget()
            self.adv_panel.pack_forget()
            self.search_panel.pack(fill=tk.X)
            # Show bottom bar above status bar
            self.search_bottom_bar.pack(fill=tk.X, before=self.status_bar)
            # Show only results & box grid tabs
            for tab in (self.tab_flag, self.tab_plan):
                try:
                    self.notebook.hide(tab)
                except tk.TclError:
                    pass
            if self.notebook.select() in (str(self.tab_flag), str(self.tab_plan)):
                self.notebook.select(self.tab_sel)
            # Slim columns for quick search
            self.tree_sel.configure(displaycolumns=("rank", "pos", "species", "alpha", "level", "iv", "lock", "passives"))
            self.tree_sel.heading("rank", text="序号")
            self.notebook.tab(self.tab_sel, text=f"搜索结果表 ({len(self.last_result.selected) if self.last_result else 0})")
        else:
            self.btn_mode_search.configure(bg=idle_bg, fg=idle_fg, activebackground="#cbd5e1", activeforeground="#0f172a")
            self.btn_mode_screen.configure(bg=active_bg, fg=active_fg, activebackground="#1e40af", activeforeground="#ffffff")
            self.btn_run.configure(text="开始筛选")
            # Swap mode_host contents
            self.search_panel.pack_forget()
            self.search_bottom_bar.pack_forget()
            self.screen_action_bar.pack(fill=tk.X)
            self.screen_panel.pack(fill=tk.X)
            self.adv_panel.pack(fill=tk.X)
            self._set_adv_expanded(self._adv_expanded)
            # Restore all 4 tabs in canonical order and ensure hidden tabs become normal
            desired = (self.tab_sel, self.tab_flag, self.tab_grid, self.tab_plan)
            for idx, tab in enumerate(desired):
                self.notebook.insert(idx, tab)
                self.notebook.tab(tab, state="normal")
            self.tree_sel.configure(displaycolumns="#all")
            self.tree_sel.heading("rank", text="排名")
            self.notebook.tab(self.tab_sel, text=f"筛选结果表 ({len(self.last_result.selected) if self.last_result else 0})")
            self._sync_weight_controls_state()
            self._update_adv_summary()

        if mode_changed:
            action_name = "开始搜索" if mode == "search" else "开始筛选"
            self._invalidate_result(f"已切换至「{'快速搜索（只查不锁）' if mode == 'search' else '批量筛选与加锁'}」，点击「{action_name}」刷新结果。")
        self._sync_action_buttons()

    def _make_treeview(
        self,
        parent: ttk.Frame,
        table_id: str,
        cols: tuple[str, ...],
        headers: tuple[str, ...],
        widths: tuple[int, ...],
    ) -> ttk.Treeview:
        wrap = ttk.Frame(parent)
        wrap.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(wrap, columns=cols, show="headings")
        for c, h, w in zip(cols, headers, widths):
            tree.heading(c, text=h, command=lambda col=c, tr=tree, tid=table_id: self._sort_tree(tr, tid, col))
            tree.column(c, width=w, anchor=tk.W if c in ("passives", "special") else tk.CENTER)
        vsb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=tree.yview)
        hsb = ttk.Scrollbar(wrap, orient=tk.HORIZONTAL, command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky=tk.NSEW)
        vsb.grid(row=0, column=1, sticky=tk.NS)
        hsb.grid(row=1, column=0, sticky=tk.EW)
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        return tree

    def _sort_tree(self, tree: ttk.Treeview, table_id: str, col: str) -> None:
        key = (table_id, col)
        reverse = not self._sort_state.get(key, False)
        self._sort_state[key] = reverse

        def sort_val(val: str):
            v = str(val).strip()
            if col in ("rank", "level", "score", "clicks"):
                try:
                    return (0, float(v))
                except ValueError:
                    return (1, v)
            if col == "iv":
                nums = [int(x) for x in re.findall(r"\d+", v)]
                if len(nums) == 3:
                    return (0, -(sum(nums)), -nums[1], -nums[0])
            if col in ("lock", "target_lock", "cur_lock", "tgt_lock"):
                order = {"未锁": 0, "-": -1, "I": 1, "II": 2, "III": 3}
                return (0, order.get(v, -1))
            return (0, v)

        rows = [(sort_val(tree.set(item, col)), item) for item in tree.get_children("")]
        rows.sort(key=lambda x: x[0], reverse=reverse)
        for idx, (_sv, item) in enumerate(rows):
            tree.move(item, "", idx)

    def _jump_from_tree(self, tree: ttk.Treeview, pos_col_idx: int) -> None:
        sel = tree.selection()
        if not sel or self.snapshot is None:
            return
        vals = tree.item(sel[0], "values")
        pos = str(vals[pos_col_idx])
        m = re.match(r"B(\d+)-R(\d+)-C(\d+)", pos)
        if not m:
            return
        b, r, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
        self.grid_box_var.set(str(b))
        self.highlighted_cell = (b, r, c)
        self.notebook.select(self.tab_grid)
        self._render_grid()
        pal = next((p for p in self.snapshot.pals if (p.box, p.row, p.col) == (b, r, c)), None)
        if pal:
            sel_map = {x.pal.instance_id: x for x in (self.last_result.selected if self.last_result else [])}
            flag_map = {x.pal.instance_id: x for x in (self.last_result.special_flagged if self.last_result else [])}
            self._show_cell_detail(pal, sel_map.get(pal.instance_id), flag_map.get(pal.instance_id))

    # --- Strategy A Ledger & History ---
    def _load_history_safe(self) -> LockHistoryStore:
        try:
            return LockHistoryStore.load(DEFAULT_HISTORY_PATH)
        except Exception as exc:
            self.after(0, lambda m=f"操作台账加载失败：{exc}": self.status_var.set(m))
            return LockHistoryStore(path=DEFAULT_HISTORY_PATH)

    def _resolve_ledger_key(self) -> str:
        explicit = self.ledger_key_var.get().strip()
        if explicit:
            return explicit
        preset = self.preset_var.get().strip()
        if preset:
            return preset
        species = self.species_var.get().strip()
        if species:
            try:
                return canonicalize_species_query(species)
            except Exception:
                return species
        return "默认台账"

    def _get_latest_undoable_batch(self) -> Optional[LockBatchRecord]:
        if self.snapshot is None:
            return None
        return self.history.get_latest_undoable_batch(self.snapshot.meta.storage_container_id)

    def _refresh_ledger_ui(self) -> None:
        if not hasattr(self, "ledger_combo"):
            return
        if self.snapshot is None:
            self.ledger_combo["values"] = []
            self.ledger_info_var.set("台账未加载")
            return
        cid = self.snapshot.meta.storage_container_id
        ledgers = self.history.list_ledgers(cid)
        self.ledger_combo["values"] = [l.ledger_key for l in ledgers]
        cur_key = self._resolve_ledger_key()
        cur_ledger = self.history.get_ledger(cid, cur_key)
        cnt = len(cur_ledger.entries) if cur_ledger is not None else 0
        latest = self.history.get_latest_undoable_batch(cid)
        if latest is not None:
            changed = sum(1 for it in latest.items if it.clicks_done > 0 and it.after_lock != it.before_lock)
            undo_part = f" | 可撤销: {latest.created_at_iso[11:19]} {latest.ledger_key}（{changed}只）"
        else:
            undo_part = " | 暂无可撤销批次"
        self.ledger_info_var.set(f"当前台账「{cur_key}」托管 {cnt} 只{undo_part}")

    # --- Presets ---
    def _refresh_preset_list(self) -> None:
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        names = [p.stem for p in sorted(PROFILES_DIR.glob("*.json"))]
        self.preset_combo["values"] = names

    def _capture_form_snapshot(self) -> dict[str, Any]:
        return {
            "app_mode": self.app_mode,
            "adv_expanded": self._adv_expanded,
            "preset_name": self._active_preset_name,
            "hidden_spec_fields": {
                "max_favorite_level": self._hidden_spec_fields.get("max_favorite_level"),
                "reserve_cutoff": self._hidden_spec_fields.get("reserve_cutoff"),
                "flag_tiers": list(self._hidden_spec_fields.get("flag_tiers", ["rainbow"])),
            },
            "boxes": self.boxes_var.get(),
            "species": self.species_var.get(),
            "min_hp": self.min_hp_var.get(),
            "min_atk": self.min_atk_var.get(),
            "min_def": self.min_def_var.get(),
            "req_traits": self.req_traits_var.get(),
            "any_traits": self.any_traits_var.get(),
            "exc_traits": self.exc_traits_var.get(),
            "except_rainbow": self.except_rainbow_var.get(),
            "limit": self.limit_var.get(),
            "main_count": self.main_count_var.get(),
            "main_lock": self.main_lock_var.get(),
            "reserve_lock": self.reserve_lock_var.get(),
            "target_lock": self.target_lock_var.get(),
            "score_mode": self.score_mode_var.get(),
            "w_hp": self.w_hp_var.get(),
            "w_atk": self.w_atk_var.get(),
            "w_def": self.w_def_var.get(),
            "alpha_only": self.alpha_only_var.get(),
            "alpha_priority": self.alpha_priority_var.get(),
            "alpha_strict": self.alpha_strict_var.get(),
            "exclude_fav": self.exclude_fav_var.get(),
            "sync_ledger": self.sync_ledger_var.get(),
            "ledger_key": self.ledger_key_var.get(),
        }

    def _restore_form_snapshot(self, snap: dict[str, Any]) -> None:
        target_mode = str(snap.get("app_mode") or "search")
        if target_mode in ("search", "screen"):
            self._set_mode(target_mode)
        self._set_adv_expanded(bool(snap.get("adv_expanded", False)))

        self._loading_preset = True
        try:
            hidden = snap.get("hidden_spec_fields") or {}
            self._hidden_spec_fields = {
                "max_favorite_level": hidden.get("max_favorite_level"),
                "reserve_cutoff": hidden.get("reserve_cutoff"),
                "flag_tiers": list(hidden.get("flag_tiers", ["rainbow"])),
            }
            restored_preset = str(snap.get("preset_name") or "")
            self.preset_var.set(restored_preset)
            self._active_preset_name = restored_preset

            self.boxes_var.set(str(snap.get("boxes", "")))
            self.species_var.set(str(snap.get("species", "")))

            self._syncing_iv = True
            try:
                hp_iv = str(snap.get("min_hp", "0"))
                atk_iv = str(snap.get("min_atk", "0"))
                def_iv = str(snap.get("min_def", "0"))
                self.min_hp_var.set(hp_iv)
                self.min_atk_var.set(atk_iv)
                self.min_def_var.set(def_iv)
                self.iv_stage_var.set(_detect_iv_stage(hp_iv, atk_iv, def_iv))
            finally:
                self._syncing_iv = False

            self.req_traits_var.set(str(snap.get("req_traits", "")))
            self.any_traits_var.set(str(snap.get("any_traits", "")))
            self.exc_traits_var.set(str(snap.get("exc_traits", "")))
            self.except_rainbow_var.set(str(snap.get("except_rainbow", "")))

            self.limit_var.set(str(snap.get("limit", "")))
            self.main_count_var.set(str(snap.get("main_count", "")))
            self.main_lock_var.set(str(snap.get("main_lock", "")))
            self.reserve_lock_var.set(str(snap.get("reserve_lock", "")))
            self.target_lock_var.set(str(snap.get("target_lock", "")))
            self.score_mode_var.set(str(snap.get("score_mode", SCORE_MODE_CODE_TO_LABEL["sum"])))

            self._syncing_weights = True
            try:
                w_hp = str(snap.get("w_hp", "0.25"))
                w_atk = str(snap.get("w_atk", "0.50"))
                w_def = str(snap.get("w_def", "0.25"))
                self.w_hp_var.set(w_hp)
                self.w_atk_var.set(w_atk)
                self.w_def_var.set(w_def)
                self.weight_preset_var.set(_detect_weight_preset(w_hp, w_atk, w_def))
            finally:
                self._syncing_weights = False

            self.alpha_only_var.set(bool(snap.get("alpha_only", False)))
            self.alpha_priority_var.set(bool(snap.get("alpha_priority", True)))
            self.alpha_strict_var.set(bool(snap.get("alpha_strict", False)))
            self.exclude_fav_var.set(bool(snap.get("exclude_fav", False)))
            self.sync_ledger_var.set(bool(snap.get("sync_ledger", True)))
            self.ledger_key_var.set(str(snap.get("ledger_key", "")))
        finally:
            self._loading_preset = False

        self._sync_weight_controls_state()
        self._update_adv_summary()
        self._refresh_ledger_ui()
        self._invalidate_result()

    def on_undo_preset_switch(self) -> None:
        if self._busy or self._preset_undo_snapshot is None:
            return
        self._hide_all_autocompletes()
        snap = self._preset_undo_snapshot
        self._preset_undo_snapshot = None
        self.highlighted_cell = None
        self.cell_detail_var.set("点击格子（或在表格里双击某一行）查看帕鲁详情")
        self._restore_form_snapshot(snap)
        msg = "已撤销上次预设切换，表单内容已还原"
        if self.snapshot is not None:
            self._run_screen_internal(allow_error_dialog=False, status_prefix=msg)
        else:
            self.status_var.set(msg + "。")
        self._sync_action_buttons()

    def _apply_spec_to_ui(
        self,
        spec: FilterSpec,
        *,
        keep_species: bool = False,
        trait_mode: str = "replace",
    ) -> None:
        if trait_mode not in ("replace", "keep", "append"):
            trait_mode = "replace"
        prev_species = self.species_var.get().strip()
        preset_species = (spec.species or "").strip()
        if keep_species and prev_species:
            resolved_species = prev_species
        else:
            resolved_species = preset_species

        cur_req = _split_list(self.req_traits_var.get())
        cur_any = _split_list(self.any_traits_var.get())
        cur_exc = _split_list(self.exc_traits_var.get())
        cur_rb = _split_list(self.except_rainbow_var.get())

        self._loading_preset = True
        try:
            self._hidden_spec_fields = {
                "max_favorite_level": spec.max_favorite_level,
                "reserve_cutoff": spec.reserve_cutoff,
                "flag_tiers": list(spec.flag_tiers) if spec.flag_tiers else [],
            }
            self.boxes_var.set(_format_boxes(spec.boxes))
            self.species_var.set(resolved_species)
            self._syncing_iv = True
            try:
                self.min_hp_var.set(str(spec.min_hp))
                self.min_atk_var.set(str(spec.min_atk))
                self.min_def_var.set(str(spec.min_def))
                self.iv_stage_var.set(_detect_iv_stage(str(spec.min_hp), str(spec.min_atk), str(spec.min_def)))
            finally:
                self._syncing_iv = False

            req_list, any_list = resolve_trait_groups(spec)
            if trait_mode == "replace":
                self.req_traits_var.set(", ".join(req_list))
                self.any_traits_var.set(", ".join(any_list))
                self.exc_traits_var.set(", ".join(spec.excluded_traits))
                self.except_rainbow_var.set(", ".join(spec.flag_rainbow_except))
            elif trait_mode == "append":
                merged_req = merge_trait_lists(cur_req, req_list)
                merged_any = merge_trait_lists(cur_any, any_list, already_taken=merged_req)
                merged_exc = merge_trait_lists(cur_exc, list(spec.excluded_traits))
                merged_rb = merge_trait_lists(cur_rb, list(spec.flag_rainbow_except))
                self.req_traits_var.set(", ".join(merged_req))
                self.any_traits_var.set(", ".join(merged_any))
                self.exc_traits_var.set(", ".join(merged_exc))
                self.except_rainbow_var.set(", ".join(merged_rb))
            # trait_mode == "keep": leave all 4 user trait variables untouched

            self.limit_var.set("" if spec.limit is None else str(spec.limit))
            self.main_count_var.set("" if spec.main_count is None else str(spec.main_count))
            self.main_lock_var.set("" if spec.main_target_lock is None else str(spec.main_target_lock))
            self.reserve_lock_var.set("" if spec.reserve_target_lock is None else str(spec.reserve_target_lock))
            self.target_lock_var.set("" if spec.target_lock is None else str(spec.target_lock))
            mode_code = spec.score_mode if spec.score_mode in SCORE_MODE_CODE_TO_LABEL else "weighted"
            self.score_mode_var.set(SCORE_MODE_CODE_TO_LABEL[mode_code])
            hp_s = str(spec.weights.get("hp", 0.25))
            atk_s = str(spec.weights.get("atk", 0.50))
            def_s = str(spec.weights.get("def", 0.25))
            self._syncing_weights = True
            try:
                self.w_hp_var.set(hp_s)
                self.w_atk_var.set(atk_s)
                self.w_def_var.set(def_s)
                self.weight_preset_var.set(_detect_weight_preset(hp_s, atk_s, def_s))
            finally:
                self._syncing_weights = False
            self.alpha_only_var.set(spec.alpha_only)
            self.alpha_priority_var.set(spec.alpha_priority)
            self.alpha_strict_var.set(spec.alpha_strict_first)
            self.exclude_fav_var.set(spec.exclude_favorited)
        finally:
            self._loading_preset = False
        self._sync_weight_controls_state()
        self._update_adv_summary()
        self._invalidate_result()

    def on_load_preset(self) -> None:
        name = self.preset_var.get().strip()
        if not name:
            return
        path = PROFILES_DIR / f"{name}.json"
        if not path.exists():
            return
        spec = FilterSpec.from_dict(json.loads(path.read_text(encoding="utf-8-sig")))

        prev_species = self.species_var.get().strip()
        keep_sp = bool(self.keep_species_on_preset_var.get())
        trait_mode = self._get_preset_trait_mode_code()
        self._preset_undo_snapshot = self._capture_form_snapshot()

        has_lock = any(v is not None for v in (spec.target_lock, spec.main_target_lock, spec.reserve_target_lock))
        if name.startswith("搜索_"):
            self._set_mode("search")
        elif name.startswith("筛选_") or has_lock:
            self._set_mode("screen")
        self.highlighted_cell = None
        self.cell_detail_var.set("点击格子（或在表格里双击某一行）查看帕鲁详情")
        self._loading_preset = True
        try:
            self.ledger_key_var.set(name)
        finally:
            self._loading_preset = False
        self._apply_spec_to_ui(spec, keep_species=keep_sp, trait_mode=trait_mode)
        self._active_preset_name = name
        self._refresh_ledger_ui()

        notes: list[str] = []
        if keep_sp and prev_species:
            notes.append(f"已保留物种「{prev_species}」")
        if trait_mode != "replace":
            notes.append(PRESET_TRAIT_CODE_TO_LABEL.get(trait_mode, trait_mode))
        note_suffix = f"（{'，'.join(notes)}）" if notes else ""
        load_msg = f"已加载预设：{name}{note_suffix}"

        if self.snapshot is not None:
            self._run_screen_internal(allow_error_dialog=False, status_prefix=load_msg)
        else:
            self.status_var.set(load_msg)
        self._sync_action_buttons()

        if name == "搜索_全终端找指定帕鲁" and not self.species_var.get().strip():
            self.after(20, lambda: self.search_species_combo.focus_set())
        elif name == "搜索_全终端找词条种马" and not self.req_traits_var.get().strip():
            self.after(20, lambda: self.search_req_traits_entry.focus_set())

    def on_save_preset(self) -> None:
        try:
            spec = self._build_spec_from_ui()
            validate_spec(spec)
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc), parent=self)
            return
        name = simpledialog.askstring("保存预设", "请输入预设名称：", initialvalue=self.preset_var.get() or "自定义预设", parent=self)
        if not name or not name.strip():
            return
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", name.strip())
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)
        path = PROFILES_DIR / f"{safe_name}.json"
        if path.exists() and not messagebox.askyesno("确认覆盖", f"预设「{safe_name}」已存在，确定覆盖吗？", parent=self):
            return
        path.write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        self._refresh_preset_list()
        self.preset_var.set(safe_name)
        self._active_preset_name = safe_name
        self.status_var.set(f"已保存预设：{safe_name}")

    def on_delete_preset(self) -> None:
        name = self.preset_var.get().strip()
        if not name:
            return
        path = PROFILES_DIR / f"{name}.json"
        if path.exists() and messagebox.askyesno("确认删除", f"确定删除预设「{name}」吗？", parent=self):
            path.unlink()
            self.preset_var.set("")
            if self._active_preset_name == name:
                self._active_preset_name = ""
            self._refresh_preset_list()
            self.status_var.set(f"已删除预设：{name}")

    # --- Save Discovery, Switching & Screening ---
    def _refresh_world_choices(self) -> None:
        if not hasattr(self, "world_combo"):
            return
        choice_map: dict[str, Optional[Path]] = {WORLD_AUTO_LABEL: None}
        labels: list[str] = [WORLD_AUTO_LABEL]
        discovered = discover_save_dirs()
        discovered_set = {d.resolve() for d in discovered}

        def _add_choice(wdir: Path, is_custom: bool) -> str:
            base_lbl = format_world_option_label(wdir, is_custom=is_custom)
            lbl = base_lbl
            seq = 2
            while lbl in choice_map:
                lbl = f"{base_lbl} #{seq}"
                seq += 1
            choice_map[lbl] = wdir
            labels.append(lbl)
            return lbl

        selected_resolved = self.selected_world_dir.resolve() if self.selected_world_dir is not None else None
        matched_label = WORLD_AUTO_LABEL
        for d in discovered:
            lbl = _add_choice(d, is_custom=False)
            if selected_resolved is not None and d.resolve() == selected_resolved:
                matched_label = lbl
        for cd in self._custom_world_dirs:
            if cd.resolve() in discovered_set or not (cd / "Level.sav").exists():
                continue
            lbl = _add_choice(cd, is_custom=True)
            if selected_resolved is not None and cd.resolve() == selected_resolved:
                matched_label = lbl
        if selected_resolved is not None and matched_label == WORLD_AUTO_LABEL and (selected_resolved / "Level.sav").exists():
            matched_label = _add_choice(selected_resolved, is_custom=True)

        self._world_choice_map = choice_map
        self.world_combo["values"] = labels
        self.world_choice_var.set(matched_label)

    def on_world_selected(self) -> None:
        if self._busy:
            return
        chosen_lbl = self.world_choice_var.get()
        target_dir = self._world_choice_map.get(chosen_lbl)
        self.selected_world_dir = target_dir
        self.on_refresh_save()

    def on_choose_save_dir(self) -> None:
        if self._busy:
            return
        default_root = get_default_savegames_root()
        init_dir = (
            str(self.selected_world_dir)
            if self.selected_world_dir and self.selected_world_dir.exists()
            else (str(default_root) if default_root and default_root.exists() else str(Path.home()))
        )
        chosen = filedialog.askdirectory(
            initialdir=init_dir,
            title="选择包含 Level.sav 的《幻兽帕鲁》世界存档文件夹",
            parent=self,
        )
        if not chosen:
            return
        try:
            resolved = resolve_world_dir(chosen)
        except Exception as exc:
            messagebox.showerror("无效的存档目录", str(exc), parent=self)
            return
        if all(d.resolve() != resolved for d in self._custom_world_dirs):
            self._custom_world_dirs.append(resolved)
        self.selected_world_dir = resolved
        self._refresh_world_choices()
        self.on_refresh_save()

    def _try_load_cache_or_scan(self) -> None:
        if DEFAULT_CACHE_PATH.exists():
            try:
                snap = load_snapshot(DEFAULT_CACHE_PATH)
                self._apply_snapshot(snap)
                self.status_var.set("已加载本地缓存快照，可直接筛选，或点「刷新读取存档」获取最新位置。")
                return
            except Exception:
                pass
        self.on_refresh_save()

    def _apply_snapshot(self, snap: Snapshot) -> None:
        self.snapshot = snap
        m = snap.meta
        self._update_meta_label()
        counts: dict[str, int] = {}
        for p in snap.pals:
            counts[p.species_zh] = counts.get(p.species_zh, 0) + 1
        self._species_counts = counts
        species_list = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        self.species_combo["values"] = species_list
        if hasattr(self, "search_species_combo"):
            self.search_species_combo["values"] = species_list
        self.box_spin.configure(to=m.total_boxes)
        self._refresh_ledger_ui()
        self._sync_action_buttons()
        self._render_grid()

    def on_refresh_save(self) -> None:
        self._invalidate_result("正在后台只读复制并解析存档...")
        self.highlighted_cell = None
        self.cell_detail_var.set("点击格子（或在表格里双击某一行）查看帕鲁详情")
        self._set_busy(True)

        active_wdir = self.selected_world_dir

        def worker() -> None:
            try:
                src = SaveFileSource(world_dir=active_wdir)
                snap = src.load_snapshot(
                    on_progress=lambda c, t, msg: self._post_ui(self.status_var.set, f"[{c}/{t}] {msg}")
                )
                save_snapshot(snap, DEFAULT_CACHE_PATH)
                self._post_ui(self._on_refresh_done, snap, None)
            except Exception as exc:
                self._post_ui(self._on_refresh_done, None, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _on_refresh_done(self, snap: Optional[Snapshot], exc: Optional[Exception]) -> None:
        if self._closing_event.is_set():
            return
        self._set_busy(False)
        self._refresh_world_choices()
        if exc is not None:
            self.status_var.set(f"读取失败: {exc}")
            self._show_topmost_dialog("error", "读取存档失败", str(exc))
            return
        assert snap is not None
        self._apply_snapshot(snap)
        self.status_var.set(f"存档读取完成（耗时 {snap.meta.parse_elapsed_sec:.2f}s），共 {snap.meta.occupied_count} 只帕鲁。")
        self.on_run_screen()

    def _build_spec_from_ui(self) -> FilterSpec:
        boxes = parse_box_range(self.boxes_var.get()) if self.boxes_var.get().strip() else None
        if self.app_mode == "search":
            return FilterSpec(
                boxes=boxes,
                species=self.species_var.get().strip() or None,
                min_hp=int(self.min_hp_var.get().strip() or "0"),
                min_atk=int(self.min_atk_var.get().strip() or "0"),
                min_def=int(self.min_def_var.get().strip() or "0"),
                required_traits=_split_list(self.req_traits_var.get()),
                any_traits=_split_list(self.any_traits_var.get()),
                trait_match="all",
                excluded_traits=_split_list(self.exc_traits_var.get()),
                alpha_only=self.alpha_only_var.get(),
                alpha_priority=False,
                alpha_strict_first=False,
                attack_tiebreak=False,
                score_mode="none",
                exclude_favorited=False,
                limit=None,
                flag_tiers=[],
                flag_rainbow_except=[],
                target_lock=None,
                main_target_lock=None,
                reserve_target_lock=None,
            )

        limit_str = self.limit_var.get().strip()
        main_str = self.main_count_var.get().strip()
        main_lock_str = self.main_lock_var.get().strip()
        reserve_lock_str = self.reserve_lock_var.get().strip()
        lock_str = self.target_lock_var.get().strip()
        mode_code = self._get_score_mode_code()
        if mode_code == "weighted":
            weights = {
                "hp": float(self.w_hp_var.get().strip() or "0.25"),
                "atk": float(self.w_atk_var.get().strip() or "0.50"),
                "def": float(self.w_def_var.get().strip() or "0.25"),
            }
        else:
            try:
                weights = {
                    "hp": float(self.w_hp_var.get().strip() or "0.25"),
                    "atk": float(self.w_atk_var.get().strip() or "0.50"),
                    "def": float(self.w_def_var.get().strip() or "0.25"),
                }
            except ValueError:
                weights = {"hp": 0.25, "atk": 0.50, "def": 0.25}
        return FilterSpec(
            boxes=boxes,
            species=self.species_var.get().strip() or None,
            min_hp=int(self.min_hp_var.get().strip() or "0"),
            min_atk=int(self.min_atk_var.get().strip() or "0"),
            min_def=int(self.min_def_var.get().strip() or "0"),
            required_traits=_split_list(self.req_traits_var.get()),
            any_traits=_split_list(self.any_traits_var.get()),
            trait_match="all",
            excluded_traits=_split_list(self.exc_traits_var.get()),
            alpha_only=self.alpha_only_var.get(),
            alpha_priority=self.alpha_priority_var.get(),
            alpha_strict_first=self.alpha_strict_var.get(),
            exclude_favorited=self.exclude_fav_var.get(),
            max_favorite_level=self._hidden_spec_fields.get("max_favorite_level"),
            score_mode=mode_code,
            weights=weights,
            limit=int(limit_str) if limit_str else None,
            main_count=int(main_str) if main_str else None,
            reserve_cutoff=self._hidden_spec_fields.get("reserve_cutoff"),
            flag_tiers=list(self._hidden_spec_fields.get("flag_tiers", ["rainbow"])),
            flag_rainbow_except=_split_list(self.except_rainbow_var.get()),
            target_lock=int(lock_str) if lock_str else None,
            main_target_lock=int(main_lock_str) if main_lock_str else None,
            reserve_target_lock=int(reserve_lock_str) if reserve_lock_str else None,
        )

    def on_run_screen(self) -> None:
        self._run_screen_internal(allow_error_dialog=True, status_prefix=None)

    def _run_screen_internal(
        self,
        *,
        allow_error_dialog: bool = True,
        status_prefix: Optional[str] = None,
    ) -> None:
        if self.snapshot is None:
            if allow_error_dialog:
                messagebox.showinfo("提示", "请先点击「刷新读取存档」。", parent=self)
            return
        self._hide_all_autocompletes()
        is_search = (self.app_mode == "search")
        self.history = self._load_history_safe()
        ledger_key = self._resolve_ledger_key()
        sync_on = (not is_search) and self.sync_ledger_var.get()
        managed_ledger = (
            self.history.get_ledger(self.snapshot.meta.storage_container_id, ledger_key)
            if sync_on
            else None
        )
        try:
            spec = self._build_spec_from_ui()
            res = screen_snapshot(
                self.snapshot,
                spec,
                managed_ledger=managed_ledger,
                sync_ledger=sync_on,
            )
            res.ledger_key = ledger_key
        except Exception as exc:
            err_msg = f"参数待调整：{exc}" if not allow_error_dialog else f"参数错误：{exc}"
            if status_prefix:
                err_msg = f"{status_prefix} | {err_msg}"
            self._invalidate_result(err_msg)
            if allow_error_dialog:
                messagebox.showerror("参数错误", str(exc), parent=self)
            return

        self.last_result = res
        self._plan_dirty = False
        self._refresh_ledger_ui()
        self._sync_action_buttons()
        self._populate_tables(res)
        if spec.boxes:
            self.grid_box_var.set(str(spec.boxes[0]))
        self._render_grid()

        prefix = f"{status_prefix} | " if status_prefix else ""
        s = res.to_dict()["summary"]
        if is_search:
            anom_part = f" | ⚠ 存档异常 {len(self.snapshot.meta.anomalies)} 处" if self.snapshot.meta.anomalies else ""
            self.status_var.set(
                f"{prefix}搜索完成：范围 {s['scope_count']} 只 → 共找到 {s['selected_count']} 只"
                f"（首领 {s['selected_alpha_count']} 只） | 双击任意行可直跳 5×6 盒位图{anom_part}"
            )
            return
        fav_in_sel = sum(1 for x in res.selected if x.pal.favorite_level > 0)
        fav_part = f"（含已收藏 {fav_in_sel} 只）" if fav_in_sel else ""
        down_cnt = s.get("lock_actions_downgrade", 0)
        unl_cnt = s.get("lock_actions_unlock", 0)
        up_cnt = max(0, s["lock_actions_needing_clicks"] - down_cnt - unl_cnt)
        note_part = f" | 跳过提示 {len(res.sync_notes)} 条" if res.sync_notes else ""
        anom_part = f" | ⚠ 存档异常 {len(self.snapshot.meta.anomalies)} 处，已禁止自动加锁" if self.snapshot.meta.anomalies else ""
        self.status_var.set(
            f"{prefix}筛选完成：范围 {s['scope_count']} 只 → 合格 {s['qualified_count']} 只 → "
            f"入选 {s['selected_count']} 只{fav_part}（首领 {s['selected_alpha_count']} 只） | "
            f"彩色核验 {s['special_flagged_count']} 只 | 计划：加锁 {up_cnt} / 降档 {down_cnt} / 退锁 {unl_cnt}"
            f"（共 {s['total_clicks_needed']} 次点击）{note_part}{anom_part}"
        )

    def _populate_tables(self, res: ScreeningResult) -> None:
        self.tree_sel.delete(*self.tree_sel.get_children())
        for x in res.selected:
            p = x.pal
            tgt_txt = LOCK_LABELS.get(x.target_lock, "-") if x.target_lock is not None else "-"
            clk_txt = str(x.clicks_needed) if x.target_lock is not None else "-"
            self.tree_sel.insert("", tk.END, values=(
                x.rank, x.group, p.pos_code, p.species_zh,
                "首领" if p.is_alpha else "普通", p.level,
                f"{p.hp_iv}/{p.atk_iv}/{p.def_iv}", x.score,
                LOCK_LABELS.get(p.favorite_level, str(p.favorite_level)),
                tgt_txt, clk_txt,
                " | ".join(t.name_zh for t in p.passives),
                " | ".join(t.name_zh for t in x.special_traits),
            ))
        sel_tab_title = "搜索结果表" if self.app_mode == "search" else "筛选结果表"
        self.notebook.tab(self.tab_sel, text=f"{sel_tab_title} ({len(res.selected)})")

        self.tree_flag.delete(*self.tree_flag.get_children())
        for f in res.special_flagged:
            p = f.pal
            self.tree_flag.insert("", tk.END, values=(
                p.pos_code, p.species_zh, "首领" if p.is_alpha else "普通",
                f"{p.hp_iv}/{p.atk_iv}/{p.def_iv}",
                LOCK_LABELS.get(p.favorite_level, str(p.favorite_level)),
                " | ".join(t.name_zh for t in f.special_traits),
                " | ".join(t.name_zh for t in p.passives),
                f"已入选 #{f.selected_rank}" if f.in_selected else "未入选",
            ))
        self.notebook.tab(self.tab_flag, text=f"特殊彩色词条核验 ({len(res.special_flagged)})")

        if hasattr(self, "tree_plan"):
            self.tree_plan.delete(*self.tree_plan.get_children())
            status_labels = {
                "to_lock": "新加锁",
                "to_downgrade": "降级改档",
                "to_unlock": "落选退锁",
                "to_restore": "撤销恢复",
                "already_at_target": "已达标跳过",
                "already_higher": "更高锁跳过",
            }
            for a in res.lock_plan:
                self.tree_plan.insert("", tk.END, values=(
                    status_labels.get(a.status, a.status),
                    a.rank if a.rank > 0 else "-",
                    a.group,
                    a.pos_code,
                    a.species_zh,
                    f"{a.hp_iv}/{a.atk_iv}/{a.def_iv}",
                    LOCK_LABELS.get(a.current_lock, str(a.current_lock)),
                    LOCK_LABELS.get(a.target_lock, str(a.target_lock)),
                    a.clicks_needed,
                    a.note,
                ))
            for _idx_n, note in enumerate(res.sync_notes, start=1):
                self.tree_plan.insert("", tk.END, values=(
                    "跳过提示", "-", "台账保护", "-", "-", "-", "-", "-", 0, note
                ))
            need_cnt = sum(1 for a in res.lock_plan if a.clicks_needed > 0)
            self.notebook.tab(self.tab_plan, text=f"加锁/退锁计划 ({need_cnt})")

    def _render_grid(self) -> None:
        self.canvas.delete("all")
        if self.snapshot is None:
            return
        try:
            box = int(self.grid_box_var.get())
        except ValueError:
            return

        cw = max(self.canvas.winfo_width(), 640)
        ch = max(self.canvas.winfo_height(), 280)
        pad = 12
        gap = 6
        cell_w = (cw - pad * 2 - gap * 5) / 6
        cell_h = (ch - pad * 2 - gap * 4) / 5

        pals_in_box = {(p.row, p.col): p for p in self.snapshot.pals if p.box == box}
        sel_map = {x.pal.instance_id: x for x in (self.last_result.selected if self.last_result else [])}
        flag_map = {x.pal.instance_id: x for x in (self.last_result.special_flagged if self.last_result else [])}

        for r in range(1, 6):
            for c in range(1, 7):
                x0 = pad + (c - 1) * (cell_w + gap)
                y0 = pad + (r - 1) * (cell_h + gap)
                x1, y1 = x0 + cell_w, y0 + cell_h
                p = pals_in_box.get((r, c))

                fill = "#1e293b" if p else "#131c31"
                outline = "#334155"
                width = 1
                tag = ""
                if p:
                    sel = sel_map.get(p.instance_id)
                    flg = flag_map.get(p.instance_id)
                    if sel and sel.pal.is_alpha:
                        fill = "#b45309"
                        outline = "#fbbf24"
                        width = 2
                        tag = f"#{sel.rank} 首"
                    elif sel:
                        fill = "#166534"
                        outline = "#4ade80"
                        width = 2
                        tag = f"#{sel.rank}"
                    if flg:
                        outline = "#c084fc"
                        width = 3
                        tag = (tag + " 彩").strip() if tag else "彩★"
                if self.highlighted_cell == (box, r, c):
                    outline = "#38bdf8"
                    width = 4

                ctag = f"cell_{r}_{c}"
                self.canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline=outline, width=width, tags=(ctag,))
                self.canvas.create_text(x0 + 6, y0 + 12, text=f"R{r}C{c}", fill="#cbd5e1", anchor=tk.W, font=("Microsoft YaHei UI", 8), tags=(ctag,))
                if tag:
                    self.canvas.create_text(x1 - 6, y0 + 12, text=tag, fill="#fef08a", anchor=tk.E, font=("Microsoft YaHei UI", 8, "bold"), tags=(ctag,))
                if p:
                    self.canvas.create_text(x0 + 6, y0 + cell_h * 0.48, text=f"{p.hp_iv}/{p.atk_iv}/{p.def_iv}", fill="#f8fafc", anchor=tk.W, font=("Microsoft YaHei UI", 10, "bold"), tags=(ctag,))
                    lock_display = "未收藏" if p.favorite_level == 0 else f"锁{LOCK_LABELS.get(p.favorite_level, str(p.favorite_level))}"
                    self.canvas.create_text(x0 + 6, y1 - 13, text=f"{p.species_zh[:5]} · {lock_display}", fill="#e2e8f0", anchor=tk.W, font=("Microsoft YaHei UI", 8), tags=(ctag,))

                    def on_click(_e, pal=p, sel_item=sel_map.get(p.instance_id), flg_item=flag_map.get(p.instance_id), pos=(box, r, c)):
                        self.highlighted_cell = pos
                        self._show_cell_detail(pal, sel_item, flg_item)
                        self._render_grid()

                    self.canvas.tag_bind(ctag, "<Button-1>", on_click)

    def _show_cell_detail(self, p: PalRecord, sel_item, flg_item) -> None:
        passives_lines = [
            f"  - [{TIER_LABELS.get(t.tier, '?')}] {t.name_zh}" + (f" (未知ID:{t.id})" if t.tier == "unknown" else "")
            for t in p.passives
        ] or ["  （无）"]
        flags = " ".join(x for x in ("[首领]" if p.is_alpha else "", "[幸运]" if p.is_lucky else "") if x)
        lock_display = "未收藏" if p.favorite_level == 0 else LOCK_LABELS.get(p.favorite_level, str(p.favorite_level))
        if sel_item:
            prefix = "命中" if self.app_mode == "search" else "入选"
            if sel_item.score == "-":
                status_str = f"{prefix}第 {sel_item.rank} {'只' if self.app_mode == 'search' else '名'}"
            else:
                status_str = f"{prefix}第 {sel_item.rank} 名 (评分 {sel_item.score})"
        else:
            status_str = "未命中" if self.app_mode == "search" else "未入选"
        lines = [
            f"位置：第 {p.box} 盒 第 {p.row} 行 第 {p.col} 列",
            f"物种：{p.species_zh} {flags}".strip(),
            f"等级：Lv{p.level}  星级：★×{p.stars}  性别：{p.gender or '未知'}",
            f"三维：{p.hp_iv} / {p.atk_iv} / {p.def_iv}",
            f"当前锁：{lock_display}",
            f"状态：{status_str}",
        ]
        if flg_item:
            lines.append("特殊彩色：" + "、".join(t.name_zh for t in flg_item.special_traits))
        lines.append("被动词条：")
        lines.extend(passives_lines)
        self.cell_detail_var.set("\n".join(lines))

    # --- Option 2 Controls & Topmost Dialogs ---
    def _resolve_active_pause(self, resume: bool) -> None:
        resolver = self._active_pause_resolver
        if resolver is not None:
            resolver(bool(resume))

    def _show_topmost_dialog(self, kind: str, title: str, message: str, *, beep: bool = True) -> None:
        """Show a standalone non-blocking topmost Toplevel notice (never native messagebox)."""
        if self._closing_event.is_set():
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        if beep:
            _ring_alert_bell(self)

        accent_map = {
            "error": ("#dc2626", "错误"),
            "warning": ("#b45309", "提示"),
            "info": ("#1d4ed8", "通知"),
        }
        accent_fg, _label = accent_map.get(kind, ("#1d4ed8", "通知"))

        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.minsize(420, 170)
        dlg.resizable(True, True)
        self._open_notice_dialogs.append(dlg)

        closed = {"done": False}
        raise_job: dict[str, Optional[str]] = {"id": None}

        def close_dlg(_event=None) -> None:
            if closed["done"]:
                return
            closed["done"] = True
            if raise_job["id"] is not None:
                try:
                    self.after_cancel(raise_job["id"])
                except Exception:
                    pass
                raise_job["id"] = None
            if dlg in self._open_notice_dialogs:
                self._open_notice_dialogs.remove(dlg)
            try:
                if dlg.winfo_exists():
                    _clear_window_topmost(dlg)
                    dlg.destroy()
            except Exception:
                pass
            _clear_window_topmost(self)

        body = ttk.Frame(dlg, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=title, font=("Microsoft YaHei UI", 12, "bold"), foreground=accent_fg).pack(
            anchor=tk.W, pady=(0, 8)
        )

        msg_frame = ttk.Frame(body)
        msg_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 12))
        line_count = max(4, min(14, len(message.splitlines()) + len(message) // 52 + 1))
        txt = tk.Text(
            msg_frame,
            wrap=tk.WORD,
            height=line_count,
            width=56,
            relief=tk.FLAT,
            borderwidth=0,
            bg="#f8fafc",
            fg="#0f172a",
            font=("Microsoft YaHei UI", 9),
            padx=8,
            pady=6,
        )
        txt.insert("1.0", message)
        txt.configure(state=tk.DISABLED)
        if line_count >= 12:
            vsb = ttk.Scrollbar(msg_frame, orient=tk.VERTICAL, command=txt.yview)
            txt.configure(yscrollcommand=vsb.set)
            vsb.pack(side=tk.RIGHT, fill=tk.Y)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        btn_row = ttk.Frame(body)
        btn_row.pack(fill=tk.X)
        ok_btn = ttk.Button(btn_row, text="确定 (Esc)", style="Accent.TButton", command=close_dlg)
        ok_btn.pack(side=tk.RIGHT)

        dlg.protocol("WM_DELETE_WINDOW", close_dlg)
        dlg.bind("<Escape>", close_dlg)
        dlg.bind("<Return>", close_dlg)

        dlg.update_idletasks()
        dw = min(max(460, dlg.winfo_reqwidth()), max(460, dlg.winfo_screenwidth() - 80))
        dh = min(max(190, dlg.winfo_reqheight()), max(190, dlg.winfo_screenheight() - 120))
        sx = max(0, (dlg.winfo_screenwidth() - dw) // 2)
        sy = max(0, (dlg.winfo_screenheight() - dh) // 2)
        dlg.geometry(f"{dw}x{dh}+{sx}+{sy}")

        _force_window_to_front(self, topmost=False)
        _force_window_to_front(dlg, topmost=True)
        try:
            ok_btn.focus_set()
        except Exception:
            pass

        def _re_raise_notice() -> None:
            raise_job["id"] = None
            if closed["done"] or self._closing_event.is_set():
                return
            try:
                if dlg.winfo_exists():
                    _force_window_to_front(dlg, topmost=True)
            except Exception:
                pass

        raise_job["id"] = self.after(120, _re_raise_notice)

    def _open_pause_prompt(
        self,
        info: dict[str, Any],
        ev: threading.Event,
        box: dict[str, bool],
    ) -> None:
        """Open a non-deadlocking topmost pause Toplevel + inline banner (main thread only)."""
        if self._closing_event.is_set():
            box["resume"] = False
            ev.set()
            return
        try:
            if not self.winfo_exists():
                box["resume"] = False
                ev.set()
                return
        except Exception:
            box["resume"] = False
            ev.set()
            return

        # If a stale pause resolver somehow exists, cancel it cleanly first
        if self._active_pause_resolver is not None:
            try:
                self._active_pause_resolver(False)
            except Exception:
                pass

        _ring_alert_bell(self)
        completed = int(info.get("completed_count", 0))
        total = int(info.get("total_count", 0))
        clicks = int(info.get("clicks_done", 0))
        reason = str(info.get("reason", "检测到急停或鼠标移动"))
        pos = str(info.get("current_pos_code", ""))
        sp = str(info.get("current_species", ""))
        cur_line = f"当前停在：{pos}（{sp}）\n" if pos else ""

        self._pause_banner_text_var.set(
            f"已暂停：{completed}/{total} 只（已点 {clicks} 次）— {reason}"
        )
        try:
            self.pause_banner.pack(fill=tk.X, padx=12, pady=(0, 6), before=self.mode_host)
        except Exception:
            pass

        _force_window_to_front(self, topmost=True)

        # Standalone Toplevel: NO transient(self), NO grab_set(), NO wait_window()
        dlg = tk.Toplevel(self)
        dlg.title("⚠ 自动操作已暂停")
        dlg.resizable(False, False)

        done = {"flag": False}
        pause_raise_job: dict[str, Optional[str]] = {"id": None}
        try:
            prev_root_esc = self.bind("<Escape>")
        except Exception:
            prev_root_esc = ""

        def resolve(resume: bool) -> None:
            if done["flag"]:
                return
            done["flag"] = True
            if pause_raise_job["id"] is not None:
                try:
                    self.after_cancel(pause_raise_job["id"])
                except Exception:
                    pass
                pause_raise_job["id"] = None
            self._active_pause_resolver = None
            self._active_pause_dialog = None
            try:
                if prev_root_esc:
                    self.bind("<Escape>", prev_root_esc)
                else:
                    self.unbind("<Escape>")
            except Exception:
                pass
            try:
                self.pause_banner.pack_forget()
            except Exception:
                pass
            try:
                if dlg.winfo_exists():
                    _clear_window_topmost(dlg)
                    dlg.destroy()
            except Exception:
                pass
            _clear_window_topmost(self)
            box["resume"] = bool(resume)
            ev.set()

        self._active_pause_resolver = resolve
        self._active_pause_dialog = dlg

        body = ttk.Frame(dlg, padding=18)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            body,
            text="⚠ 自动操作已暂停",
            font=("Microsoft YaHei UI", 12, "bold"),
            foreground="#b45309",
        ).pack(anchor=tk.W, pady=(0, 8))
        ttk.Label(
            body,
            text=(
                f"原因：{reason}\n"
                f"当前进度：已完成 {completed} / 共 {total} 只（已点击 {clicks} 次）\n"
                f"{cur_line}\n"
                f"• 点「继续完成剩余」：给你 3 秒切回游戏并松手，程序会先\n"
                f"  实时读取当前锁等级再补齐剩余点击，绝不重复多点。\n"
                f"• 点「中止任务 / 彻底取消」：立即结束任务，此前已实际点击的\n"
                f"  记录仍会写入台账与撤销历史，随时可一键撤销。\n"
                f"• 快捷键：按 Esc 键立即中止任务；点窗口右上角 X 同样安全中止。"
            ),
            justify=tk.LEFT,
            wraplength=460,
        ).pack(anchor=tk.W, pady=(0, 14))

        btn_row = ttk.Frame(body)
        btn_row.pack(fill=tk.X)

        btn_resume = ttk.Button(
            btn_row,
            text="继续完成剩余（3秒倒计时）",
            style="Accent.TButton",
            command=lambda: resolve(True),
        )
        btn_resume.pack(side=tk.LEFT, padx=(0, 10))
        btn_cancel = ttk.Button(
            btn_row,
            text="中止任务 / 彻底取消 (Esc)",
            command=lambda: resolve(False),
        )
        btn_cancel.pack(side=tk.LEFT)

        dlg.protocol("WM_DELETE_WINDOW", lambda: resolve(False))
        dlg.bind("<Escape>", lambda _e: resolve(False))
        self.bind("<Escape>", lambda _e: resolve(False))

        dlg.update_idletasks()
        dw = max(480, dlg.winfo_reqwidth())
        dh = dlg.winfo_reqheight()
        sx = max(0, (dlg.winfo_screenwidth() - dw) // 2)
        sy = max(0, (dlg.winfo_screenheight() - dh) // 2)
        dlg.geometry(f"{dw}x{dh}+{sx}+{sy}")

        _force_window_to_front(dlg, topmost=True)
        try:
            btn_cancel.focus_set()
        except Exception:
            pass

        def _re_raise_pause() -> None:
            pause_raise_job["id"] = None
            if done["flag"] or self._closing_event.is_set():
                return
            try:
                if dlg.winfo_exists():
                    _force_window_to_front(dlg, topmost=True)
            except Exception:
                pass

        pause_raise_job["id"] = self.after(120, _re_raise_pause)

    def _make_pause_callback(self):
        def on_pause(info: dict[str, Any]) -> bool:
            if self._closing_event.is_set():
                return False
            ev = threading.Event()
            box = {"resume": False}
            if not self._post_ui(self._open_pause_prompt, info, ev, box):
                return False
            while not ev.wait(timeout=0.1):
                if self._closing_event.is_set():
                    return False
            return bool(box["resume"])

        return on_pause

    def _set_locker_buttons(self, enabled: bool) -> None:
        self._set_busy(not enabled)

    def on_calibrate(self) -> None:
        self._set_locker_buttons(False)
        self.status_var.set("正在只读检测《幻兽帕鲁》窗口与盒号模板...")

        def worker() -> None:
            try:
                from pal_screener.locker.vision import calibrate_live
                rep = calibrate_live(PROJECT_ROOT / "output" / "calibration_check.png")
                self._post_ui(self._on_calibrate_done, rep, None)
            except Exception as exc:
                self._post_ui(self._on_calibrate_done, None, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _on_calibrate_done(self, rep, exc: Optional[Exception]) -> None:
        if self._closing_event.is_set():
            return
        self._set_locker_buttons(True)
        if exc is not None:
            self.status_var.set(f"校准失败: {exc}")
            self._show_topmost_dialog("error", "校准失败", str(exc))
            return
        self.status_var.set(rep.note)
        self._show_topmost_dialog(
            "info",
            "校准检测结果（只读）",
            f"{rep.note}\n窗口尺寸：{rep.client_size[0]}×{rep.client_size[1]}\n预览图：{rep.preview_path}",
        )

    def on_box_sweep(self) -> None:
        if not messagebox.askokcancel(
            "确认 1～32 盒只读自检",
            "即将只读翻页检查 1～32 号盒的识别准确度：\n\n"
            "• 绝不按 F、绝不点击锁图标、绝不修改存档；\n"
            "• 建议先在游戏里停在 1 号盒，点确定后 3 秒内切回游戏并松开鼠标；\n"
            "• 途中按 F8 或移动鼠标可随时安全中止；\n"
            "• 结果与每盒小图将保存到 output/box_sweep/。\n\n是否开始？",
            parent=self,
        ):
            return
        self._set_locker_buttons(False)
        self.status_var.set("准备开始 1～32 盒只读翻页自检...")

        def worker() -> None:
            try:
                from pal_screener.locker.runner import run_box_sweep_check
                from pal_screener.locker.vision import LocalVisionDriver
                from pal_screener.locker.win_input import WinInputDriver

                rep = run_box_sweep_check(
                    input_driver=WinInputDriver(),
                    vision_driver=LocalVisionDriver(),
                    out_dir=PROJECT_ROOT / "output" / "box_sweep",
                    countdown_sec=3.0,
                    save_all_crops=True,
                    on_progress=lambda _c, _t, msg: self._post_ui(self.status_var.set, msg),
                )
                self._post_ui(self._on_box_sweep_done, rep, None)
            except Exception as exc:
                self._post_ui(self._on_box_sweep_done, None, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _on_box_sweep_done(self, rep: Optional[dict[str, Any]], exc: Optional[Exception]) -> None:
        if self._closing_event.is_set():
            return
        self._set_locker_buttons(True)
        if exc is not None:
            self.status_var.set(f"盒号自检异常：{exc}")
            self._show_topmost_dialog("error", "1～32 盒自检失败", str(exc))
            return
        assert rep is not None
        passed = rep.get("passed", 0)
        total = rep.get("total", 0)
        failed = rep.get("failed", 0)
        min_m = rep.get("min_margin", 0.0)
        min_b = rep.get("min_margin_box")
        if rep.get("status") == "complete" and failed == 0:
            msg = (
                f"全部通过！{passed}/{total} 个盒子 100% 识别准确。\n"
                f"最低分差：第 {min_b} 盒（margin={min_m:.4f}）\n"
                f"报告：{rep.get('report_path')}\n小图目录：{rep.get('crops_dir')}"
            )
            self.status_var.set(f"1～32 盒自检全部通过（{passed}/{total}，最低分差第 {min_b} 盒 {min_m:.4f}）。")
            self._show_topmost_dialog("info", "1～32 盒自检通过", msg)
        else:
            fail_lines = [
                f"  - 期望 {f['expected_box']} 盒 → 识别 {f['detected_box']} "
                f"(best={f['best_candidate']} score={f['best_score']} 2nd={f['second_candidate']}:{f['second_score']} "
                f"margin={f['margin']} 2digit={f['has_second_digit']})"
                for f in (rep.get("failures") or [])[:12]
            ]
            err_line = f"中止原因：{rep.get('error')}\n" if rep.get("error") else ""
            msg = (
                f"{err_line}"
                f"结果：通过 {passed}/{total}，异常 {failed} 个（最低分差：第 {min_b} 盒 margin={min_m:.4f}）。\n"
                + ("\n".join(fail_lines) + "\n" if fail_lines else "")
                + f"\n完整报告：{rep.get('report_path')}\n小图目录：{rep.get('crops_dir')}"
            )
            self.status_var.set(f"1～32 盒自检完成：通过 {passed}/{total}，异常 {failed} 个。")
            self._show_topmost_dialog("warning", "1～32 盒自检发现异常", msg)

    def on_clean_evidence(self) -> None:
        from pal_screener.locker.vision import scan_evidence_stats
        count, total_bytes, paths = scan_evidence_stats(PROJECT_ROOT / "output")
        if count == 0:
            messagebox.showinfo("清理截图", "当前没有需要清理的核验截图或校准预览图。", parent=self)
            return
        mb = total_bytes / (1024 * 1024)
        if not messagebox.askokcancel(
            "确认清理截图",
            f"发现 {count} 个截图/校准文件（共 {mb:.2f} MB）。\n\n仅删除 output 目录下的核验截图与校准预览图，不会影响存档、预设或筛选报告。\n\n确定清理吗？",
            parent=self,
        ):
            return
        removed = 0
        freed = 0
        for p in paths:
            try:
                sz = p.stat().st_size
                p.unlink()
                removed += 1
                freed += sz
            except OSError:
                pass
        freed_mb = freed / (1024 * 1024)
        msg = f"已清理 {removed} 个截图文件，释放 {freed_mb:.2f} MB 空间。"
        self.status_var.set(msg)
        messagebox.showinfo("清理完成", msg, parent=self)

    def on_lock(self, apply: bool) -> None:
        if self.last_result is None or self._plan_dirty or not self.last_result.lock_plan:
            messagebox.showinfo("提示", "请先设置「统一锁」或「分档加锁」等级 (1/2/3)，并点击「开始筛选」生成最新名单。", parent=self)
            return
        if self.snapshot and self.snapshot.meta.anomalies:
            messagebox.showwarning("已禁用自动加锁", f"当前存档存在 {len(self.snapshot.meta.anomalies)} 处异常，已禁止自动加锁。", parent=self)
            return
        plan = self.last_result.lock_plan
        sync_notes = list(self.last_result.sync_notes)
        ledger_key = self.last_result.ledger_key or self._resolve_ledger_key()
        batch_type = "sync" if self.sync_ledger_var.get() else "apply"
        expected_storage_id = self.last_result.meta.storage_container_id or ""
        world_label = self.last_result.meta.world_label or ""
        species_zh = self.last_result.spec.species or ""
        snapshot_pals_by_id = (
            {p.instance_id: p for p in self.snapshot.pals} if self.snapshot is not None else None
        )
        up_list = [a for a in plan if a.clicks_needed > 0 and a.action_kind == "lock"]
        down_list = [a for a in plan if a.clicks_needed > 0 and a.action_kind == "downgrade"]
        unl_list = [a for a in plan if a.clicks_needed > 0 and a.action_kind == "unlock"]
        skipped = sum(1 for a in plan if a.clicks_needed == 0)
        clicks = sum(a.clicks_needed for a in plan)

        if apply:
            bd_lines = [
                f"• 新加锁/升级：{len(up_list)} 只（点 {sum(a.clicks_needed for a in up_list)} 下）",
                f"• 降级改档：{len(down_list)} 只（点 {sum(a.clicks_needed for a in down_list)} 下）",
                f"• 落选退锁：{len(unl_list)} 只（点 {sum(a.clicks_needed for a in unl_list)} 下）",
                f"• 已达标/手动高锁跳过：{skipped} 只（0次点击）",
                f"• 合计总点击：{clicks} 次（台账组：{ledger_key}）",
            ]
            bd_text = "\n".join(bd_lines) + "\n"
            notes_text = ""
            if sync_notes:
                shown = sync_notes[:6]
                extra = f"\n  …其余 {len(sync_notes) - 6} 条详见「加锁/退锁计划」标签页" if len(sync_notes) > 6 else ""
                notes_text = "\n跳过提示：\n" + "\n".join(f"  - {n}" for n in shown) + extra + "\n"
            save_info = ""
            if self.snapshot is not None:
                age_txt, _age_sec = _format_save_age(self.snapshot.meta.save_mtime_iso)
                save_info = f"当前快照：{self.snapshot.meta.world_label} | {self.snapshot.meta.save_mtime_iso}（{age_txt}）\n"
            msg = (
                f"即将对游戏执行【{'重排同步加锁/退锁' if batch_type == 'sync' else '自动加最爱锁'}】：\n\n"
                f"{save_info}"
                f"{bd_text}"
                f"{notes_text}\n"
                f"说明：表格排序仅影响显示，不改变实际名单与顺序。执行后会自动记账，支持「撤销上次操作」。\n"
                f"流程：严格比对实例ID与词条 → 悬停稳定 → 按 F 打开详情 → 锚点确认与逐级循环校验 → 按 Tab 返回\n"
                f"（正常成功仅保存精简局部卡片，出错时保存完整画面；结束后等待覆盖末次操作的新存档回读验真）\n\n"
                f"请确认：\n"
                f"1. 如刚才在游戏内搬动过帕鲁，请确认游戏已完成一次自动保存并点过「刷新读取存档」；\n"
                f"2. 游戏已打开帕鲁终端界面（自动加锁当前仅适配 16:10 分辨率窗口，16:9 将在后续版本更新）；\n"
                f"3. 点「确定」后有 3 秒倒计时，请切到游戏前台并松开鼠标；\n"
                f"4. 过程中若误碰鼠标或按住 F8，会【暂停并置顶弹窗】，可选择继续或取消。\n\n"
                f"是否继续？"
            )
            if not messagebox.askokcancel("确认自动同步/加锁", msg, parent=self):
                return
        else:
            if not messagebox.askokcancel(
                "确认预演定位",
                "即将进行【预演定位（不按 F、不点锁）】，3 秒倒计时后将切到游戏依次悬停检查（当前仅适配 16:10 分辨率窗口）。\n过程中若误碰鼠标或按住 F8，会【暂停并置顶弹窗】，可选择继续或取消。\n\n是否继续？",
                parent=self,
            ):
                return

        active_wdir = self.selected_world_dir
        self._set_busy(True)

        def worker() -> None:
            from pal_screener.locker.runner import LockRunner
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            runner = LockRunner(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                save_loader=lambda: SaveFileSource(world_dir=active_wdir).load_snapshot(),
            )
            rep = None
            err: Optional[Exception] = None
            try:
                rep = runner.run(
                    plan,
                    out_dir=PROJECT_ROOT / "output" / ("lock_apply" if apply else "lock_dryrun"),
                    apply=apply,
                    countdown_sec=3.0,
                    on_progress=lambda c, t, m: self._post_ui(self.status_var.set, m),
                    post_verify_wait_sec=38.0 if apply else 0.0,
                    expected_storage_id=expected_storage_id or None,
                    on_pause=self._make_pause_callback(),
                    resume_countdown_sec=3.0,
                )
            except Exception as exc:
                err = exc
            finally:
                if apply and runner.last_report is not None and (
                    runner.last_report.clicks_done > 0
                    or (batch_type == "sync" and err is None)
                ):
                    try:
                        store = LockHistoryStore.load(DEFAULT_HISTORY_PATH)
                        pals_map = (
                            {p.instance_id: p for p in runner.last_verified_snapshot.pals}
                            if runner.last_verified_snapshot is not None
                            else snapshot_pals_by_id
                        )
                        store.record_forward_run(
                            storage_container_id=expected_storage_id,
                            world_label=world_label,
                            ledger_key=ledger_key,
                            ledger_label=ledger_key,
                            batch_type=batch_type,
                            report=runner.last_report,
                            actions=runner.last_verified_actions,
                            species_zh=species_zh or None,
                            snapshot_pals_by_id=pals_map,
                        )
                        store.save()
                    except Exception:
                        pass
            self._post_ui(self._on_lock_done, rep, runner.last_verified_snapshot, err)

        threading.Thread(target=worker, daemon=True).start()

    def on_undo(self) -> None:
        if self._busy:
            return
        if self.snapshot is None:
            messagebox.showinfo("提示", "请先点击「刷新读取存档」。", parent=self)
            return
        batch = self._get_latest_undoable_batch()
        if batch is None:
            messagebox.showinfo("提示", "当前存档暂无可撤销的操作批次。", parent=self)
            return
        active_wdir = self.selected_world_dir
        self._set_busy(True)
        self.status_var.set("正在重新读取最新存档并生成撤销恢复计划...")

        def prep_worker() -> None:
            try:
                fresh_snap = SaveFileSource(world_dir=active_wdir).load_snapshot()
                actions, notes = build_undo_plan(batch, fresh_snap)
                self._post_ui(self._on_undo_plan_ready, batch, fresh_snap, actions, notes, None)
            except Exception as exc:
                self._post_ui(self._on_undo_plan_ready, batch, None, [], [], exc)

        threading.Thread(target=prep_worker, daemon=True).start()

    def _on_undo_plan_ready(
        self,
        batch: LockBatchRecord,
        fresh_snap: Optional[Snapshot],
        actions: list[LockAction],
        notes: list[str],
        exc: Optional[Exception],
    ) -> None:
        if self._closing_event.is_set():
            return
        if exc is not None:
            self._set_busy(False)
            self.status_var.set(f"撤销准备失败：{exc}")
            self._show_topmost_dialog("error", "无法撤销", str(exc))
            return
        if fresh_snap is not None:
            try:
                save_snapshot(fresh_snap, DEFAULT_CACHE_PATH)
            except Exception:
                pass
            self._apply_snapshot(fresh_snap)
        if not actions:
            self._set_busy(False)
            detail = "\n".join(f"- {n}" for n in notes[:10]) or "所有帕鲁已处于操作前状态，或尚未检测到新存档。"
            self._show_topmost_dialog("info", "无需或暂不能撤销", f"批次 {batch.batch_id} 当前没有可执行的撤销项：\n\n{detail}")
            return

        total_clicks = sum(a.clicks_needed for a in actions)
        pair_counts: dict[tuple[int, int], tuple[int, int]] = {}
        for a in actions:
            key = (a.current_lock, a.target_lock)
            cnt, clk = pair_counts.get(key, (0, 0))
            pair_counts[key] = (cnt + 1, clk + a.clicks_needed)
        lines = [
            f"• {LOCK_LABELS.get(src, src)} → {LOCK_LABELS.get(dst, dst)}：{cnt} 只（点 {clk} 下）"
            for (src, dst), (cnt, clk) in sorted(pair_counts.items())
        ]
        notes_part = ""
        if notes:
            shown = notes[:6]
            extra = f"\n  …其余 {len(notes) - 6} 条" if len(notes) > 6 else ""
            notes_part = "\n跳过说明：\n" + "\n".join(f"  - {n}" for n in shown) + extra + "\n"
        msg = (
            f"即将执行【撤销上次操作】（反操作恢复）：\n\n"
            f"目标批次：{batch.created_at_iso} | 台账组：{batch.ledger_key}\n"
            f"即将恢复：{len(actions)} 只，共点击 {total_clicks} 次\n"
            + "\n".join(lines)
            + "\n"
            + notes_part
            + "\n请确认游戏已打开帕鲁终端（16:10），点确定后 3 秒倒计时开始。\n"
            "过程中若误碰鼠标或按住 F8，会【暂停并置顶弹窗】，可选择继续或取消。\n\n是否继续？"
        )
        if not messagebox.askokcancel("确认撤销操作", msg, parent=self):
            self._set_busy(False)
            self.status_var.set("已取消撤销操作。")
            return

        active_wdir = self.selected_world_dir

        def undo_worker() -> None:
            from pal_screener.locker.runner import LockRunner
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            runner = LockRunner(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                save_loader=lambda: SaveFileSource(world_dir=active_wdir).load_snapshot(),
            )
            rep = None
            err: Optional[Exception] = None
            try:
                rep = runner.run(
                    actions,
                    out_dir=PROJECT_ROOT / "output" / "lock_undo",
                    apply=True,
                    countdown_sec=3.0,
                    on_progress=lambda c, t, m: self._post_ui(self.status_var.set, m),
                    post_verify_wait_sec=38.0,
                    expected_storage_id=batch.storage_container_id or None,
                    on_pause=self._make_pause_callback(),
                    resume_countdown_sec=3.0,
                )
            except Exception as run_exc:
                err = run_exc
            finally:
                if runner.last_report is not None and runner.last_report.clicks_done > 0:
                    try:
                        store = LockHistoryStore.load(DEFAULT_HISTORY_PATH)
                        store.record_undo_run(
                            batch,
                            runner.last_report,
                            runner.last_verified_actions,
                        )
                        store.save()
                    except Exception:
                        pass
            self._post_ui(self._on_lock_done, rep, runner.last_verified_snapshot, err)

        threading.Thread(target=undo_worker, daemon=True).start()

    def _on_lock_done(self, rep, verified_snap: Optional[Snapshot], exc: Optional[Exception]) -> None:
        if self._closing_event.is_set():
            return
        self.history = self._load_history_safe()
        self._set_busy(False)
        self._refresh_ledger_ui()
        self._sync_action_buttons()
        if exc is not None:
            self.status_var.set(f"已中止: {exc}")
            self._show_topmost_dialog(
                "warning",
                "自动操作已中止",
                f"{exc}\n\n（若中途已实际点击过帕鲁，已记入历史台账，可在游戏自动保存后点击「撤销上次操作」恢复。）",
            )
            return
        if verified_snap is not None and (
            self.snapshot is None or verified_snap.meta.save_mtime_iso != self.snapshot.meta.save_mtime_iso
        ):
            try:
                save_snapshot(verified_snap, DEFAULT_CACHE_PATH)
            except Exception:
                pass
            self._apply_snapshot(verified_snap)
            self.on_run_screen()
        verify_msg = ""
        if rep.post_save_verification and rep.post_save_verification.get("message"):
            verify_msg = f"\n\n回读验真：{rep.post_save_verification['message']}"
        msg = f"状态：{rep.status}\n模式：{rep.mode}\n处理只数：{len(rep.results)}\n总点击数：{rep.clicks_done}{verify_msg}"
        if rep.status in ("mismatch", "pending_save"):
            self.status_var.set(f"自动操作结束（需复核）：{msg.replace(chr(10), ' | ')}")
            self._show_topmost_dialog("warning", "需要核查", msg)
        else:
            self.status_var.set(f"自动操作完成：{msg.replace(chr(10), ' | ')}")
            self._show_topmost_dialog("info", "操作完成", msg)

    def _build_search_locate_actions(self) -> list[LockAction]:
        if self.last_result is None or self._plan_dirty:
            return []
        selected_rows = self.tree_sel.selection()
        if selected_rows:
            chosen_pos = {str(self.tree_sel.item(item, "values")[2]) for item in selected_rows}
            targets = [x for x in self.last_result.selected if x.pal.pos_code in chosen_pos]
        else:
            targets = list(self.last_result.selected)
        actions: list[LockAction] = []
        for x in targets:
            p = x.pal
            actions.append(
                LockAction(
                    rank=x.rank,
                    group="定位查看",
                    box=p.box,
                    row=p.row,
                    col=p.col,
                    pos_code=p.pos_code,
                    instance_id=p.instance_id,
                    species_zh=p.species_zh,
                    is_alpha=p.is_alpha,
                    hp_iv=p.hp_iv,
                    atk_iv=p.atk_iv,
                    def_iv=p.def_iv,
                    current_lock=int(p.favorite_level),
                    target_lock=0,
                    clicks_needed=0,
                    status="already_at_target",
                    passive_ids=[ps.id for ps in p.passives],
                    exact_target=False,
                    action_kind="lock",
                    note="只读翻页定位查看（不按 F、不点锁）",
                )
            )
        actions.sort(key=lambda a: (a.box, a.row, a.col))
        return actions

    def on_search_locate(self) -> None:
        if self.last_result is None or self._plan_dirty or not self.last_result.selected:
            messagebox.showinfo("提示", "请先点击「开始搜索」并找到结果后再定位。", parent=self)
            return
        if self.snapshot and self.snapshot.meta.anomalies:
            messagebox.showwarning("已禁用自动定位", f"当前存档存在 {len(self.snapshot.meta.anomalies)} 处异常，已禁止自动翻页定位。", parent=self)
            return
        actions = self._build_search_locate_actions()
        if not actions:
            messagebox.showinfo("提示", "没有可定位的帕鲁。", parent=self)
            return
        has_sel = bool(self.tree_sel.selection())
        scope_desc = f"选中的 {len(actions)} 只" if has_sel else f"全部 {len(actions)} 只"
        extra_tip = "\n\n（提示：数量较多，你也可以取消后先在表格里选中想看的几行再点定位。）" if (not has_sel and len(actions) > 15) else ""
        if not messagebox.askokcancel(
            "确认只读翻页定位",
            f"即将在游戏里依次翻页并悬停查看：{scope_desc}帕鲁。\n\n"
            "• 绝不按 F 打开详情、绝不点击锁图标、绝不修改存档；\n"
            "• 点确定后 3 秒内切回游戏帕鲁终端（16:10）并松开鼠标；\n"
            "• 过程中误碰鼠标或按住 F8 会暂停弹窗，可随时继续或取消。"
            f"{extra_tip}\n\n是否开始？",
            parent=self,
        ):
            return
        expected_storage_id = self.last_result.meta.storage_container_id or ""
        active_wdir = self.selected_world_dir
        self._set_busy(True)

        def worker() -> None:
            from pal_screener.locker.runner import LockRunner
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            runner = LockRunner(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                save_loader=lambda: SaveFileSource(world_dir=active_wdir).load_snapshot(),
            )
            rep = None
            err: Optional[Exception] = None
            try:
                rep = runner.run(
                    actions,
                    out_dir=PROJECT_ROOT / "output" / "search_locate",
                    apply=False,
                    countdown_sec=3.0,
                    on_progress=lambda _c, _t, m: self._post_ui(self.status_var.set, m),
                    post_verify_wait_sec=0.0,
                    expected_storage_id=expected_storage_id or None,
                    on_pause=self._make_pause_callback(),
                    resume_countdown_sec=3.0,
                )
            except Exception as exc:
                err = exc
            self._post_ui(self._on_lock_done, rep, None, err)

        threading.Thread(target=worker, daemon=True).start()

    def on_open_manual(self) -> None:
        if self._manual_win is not None and self._manual_win.winfo_exists():
            self._manual_win.deiconify()
            self._manual_win.lift()
            self._manual_win.focus_force()
            return
        if not MANUAL_PATH.exists():
            messagebox.showwarning("未找到使用手册", f"找不到文件：{MANUAL_PATH}", parent=self)
            return
        text_content = MANUAL_PATH.read_text(encoding="utf-8")

        win = tk.Toplevel(self)
        win.title("使用说明 — 《幻兽帕鲁》智能批量筛选器")
        win.geometry("760x660")
        win.minsize(600, 460)
        win.transient(self)
        self._manual_win = win

        body = ttk.Frame(win, padding=10)
        body.pack(fill=tk.BOTH, expand=True)

        txt = tk.Text(
            body,
            wrap=tk.WORD,
            padx=18,
            pady=14,
            bg="#ffffff",
            fg="#1e293b",
            relief=tk.FLAT,
            borderwidth=1,
            font=("Microsoft YaHei UI", 10),
            spacing1=2,
            spacing2=4,
            spacing3=4,
        )
        vsb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=vsb.set)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        txt.tag_configure("h1", font=("Microsoft YaHei UI", 16, "bold"), foreground="#0f172a", spacing1=6, spacing3=8)
        txt.tag_configure("h2", font=("Microsoft YaHei UI", 12, "bold"), foreground="#1d4ed8", spacing1=12, spacing3=4)
        txt.tag_configure("h3", font=("Microsoft YaHei UI", 10, "bold"), foreground="#0f172a", spacing1=8, spacing3=2)
        txt.tag_configure("bold", font=("Microsoft YaHei UI", 10, "bold"), foreground="#0f172a")
        txt.tag_configure("code", font=("Consolas", 9), background="#f1f5f9", foreground="#0f172a")
        txt.tag_configure("quote", foreground="#475569", lmargin1=16, lmargin2=16, background="#f8fafc")
        txt.tag_configure("bullet", lmargin1=14, lmargin2=26)
        txt.tag_configure("hr", foreground="#cbd5e1", spacing1=4, spacing3=4)

        def insert_inline(line: str, base_tag: Optional[str] = None) -> None:
            pattern = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`)")
            pos = 0
            for m in pattern.finditer(line):
                if m.start() > pos:
                    txt.insert(tk.END, line[pos:m.start()], (base_tag,) if base_tag else ())
                tok = m.group(0)
                if tok.startswith("**"):
                    tags = ("bold", base_tag) if base_tag else ("bold",)
                    txt.insert(tk.END, tok[2:-2], tags)
                else:
                    tags = ("code", base_tag) if base_tag else ("code",)
                    txt.insert(tk.END, tok[1:-1], tags)
                pos = m.end()
            if pos < len(line):
                txt.insert(tk.END, line[pos:], (base_tag,) if base_tag else ())

        for raw_line in text_content.splitlines():
            s = raw_line.strip()
            if not s:
                txt.insert(tk.END, "\n")
            elif s == "---":
                txt.insert(tk.END, "─" * 58 + "\n", ("hr",))
            elif s.startswith("# "):
                insert_inline(s[2:] + "\n", "h1")
            elif s.startswith("## "):
                insert_inline(s[3:] + "\n", "h2")
            elif s.startswith("### "):
                insert_inline(s[4:] + "\n", "h3")
            elif s.startswith("> "):
                insert_inline(s[2:] + "\n", "quote")
            elif s.startswith("- "):
                insert_inline("• " + s[2:] + "\n", "bullet")
            elif re.match(r"^\d+\.\s+", s):
                insert_inline(s + "\n", "bullet")
            else:
                insert_inline(raw_line.lstrip() + "\n")

        txt.configure(state=tk.DISABLED)

        bottom = ttk.Frame(win, padding=(10, 0, 10, 10))
        bottom.pack(fill=tk.X)
        def on_close() -> None:
            self._manual_win = None
            win.destroy()

        ttk.Button(bottom, text="用系统默认程序打开原文件", command=lambda: webbrowser.open(MANUAL_PATH.as_uri())).pack(side=tk.LEFT)
        ttk.Button(bottom, text="关闭", command=on_close).pack(side=tk.RIGHT)

        win.protocol("WM_DELETE_WINDOW", on_close)

    def on_export(self) -> None:
        if self.last_result is None or self._plan_dirty:
            messagebox.showinfo("提示", "筛选条件已变化或尚未筛选，请先点击「开始筛选」。", parent=self)
            return
        out = filedialog.askdirectory(initialdir=str(DEFAULT_OUT_DIR.parent), title="选择报告导出文件夹", parent=self)
        if not out:
            return
        paths = export_result(self.last_result, out)
        self.last_outputs = paths
        self.status_var.set(f"已导出报告至: {out}")
        messagebox.showinfo("导出成功", f"已导出 CSV、JSON、预演加锁计划与 HTML 报告：\n{out}", parent=self)

    def on_open_html(self) -> None:
        if self.last_result is None or self._plan_dirty:
            messagebox.showinfo("提示", "筛选条件已变化或尚未筛选，请先点击「开始筛选」。", parent=self)
            return
        paths = export_result(self.last_result, DEFAULT_OUT_DIR)
        self.last_outputs = paths
        webbrowser.open(paths["html"].as_uri())
        self.status_var.set(f"已在浏览器打开报告: {paths['html']}")


def run_gui() -> None:
    app = PalScreenerApp(auto_load=True)
    app.mainloop()


if __name__ == "__main__":
    run_gui()
