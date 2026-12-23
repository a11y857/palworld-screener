"""Windows-native DPI-aware SendInput driver with hardware ScanCodes & emergency abort."""
from __future__ import annotations

import ctypes
import math
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional

from pal_screener.models import ScreenerError


class EmergencyStopError(ScreenerError):
    """Raised immediately when F8 is pressed or user moves the mouse manually."""

    def __init__(self, reason: str):
        super().__init__("EMERGENCY_STOP", reason)


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    client_left: int
    client_top: int
    client_w: int
    client_h: int
    is_minimized: bool
    is_foreground: bool


# Virtual-Key & Hardware ScanCode constants (US layout)
VK_F8 = 0x77
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

SCAN_CODES: dict[str, int] = {
    "e": 0x12,
    "q": 0x10,
    "f": 0x21,
    "tab": 0x0F,
    "esc": 0x01,
    "escape": 0x01,
}


# ctypes structures for SendInput
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


def _set_dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_process_basename(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        buf_len = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value.replace("\\", "/").split("/")[-1]
        return ""
    finally:
        kernel32.CloseHandle(handle)


def get_window_by_hwnd(hwnd: int) -> Optional[WindowInfo]:
    """Read live window state for a specifically bound HWND."""
    _set_dpi_aware()
    user32 = ctypes.windll.user32
    if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return None
    n = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if n > 0:
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value
    cr = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(cr))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    fg = user32.GetForegroundWindow()
    return WindowInfo(
        hwnd=int(hwnd),
        title=title,
        client_left=int(pt.x),
        client_top=int(pt.y),
        client_w=int(cr.right - cr.left),
        client_h=int(cr.bottom - cr.top),
        is_minimized=bool(user32.IsIconic(hwnd)),
        is_foreground=(int(hwnd) == int(fg)),
    )


def find_palworld_window() -> Optional[WindowInfo]:
    """Find the visible Palworld window strictly by game process name (never matching our own GUI)."""
    _set_dpi_aware()
    user32 = ctypes.windll.user32
    own_pid = os.getpid()
    fg = user32.GetForegroundWindow()
    results: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def enum_cb(hwnd: int, _lp: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own_pid:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value
        stripped = title.strip().lower()
        proc_name = _get_process_basename(hwnd).lower()

        is_match = (
            proc_name in ("palworld-win64-shipping.exe", "palworld.exe")
            or (proc_name == "" and stripped in ("pal", "palworld"))
        )
        if not is_match:
            return True

        cr = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(cr))
        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        minimized = bool(user32.IsIconic(hwnd))
        results.append(
            WindowInfo(
                hwnd=int(hwnd),
                title=title,
                client_left=int(pt.x),
                client_top=int(pt.y),
                client_w=int(cr.right - cr.left),
                client_h=int(cr.bottom - cr.top),
                is_minimized=minimized,
                is_foreground=(int(hwnd) == int(fg)),
            )
        )
        return True

    user32.EnumWindows(enum_cb, 0)
    if not results:
        return None
    # Prefer non-minimized foreground window, then largest client area
    results.sort(key=lambda w: (int(not w.is_minimized), int(w.is_foreground), w.client_w * w.client_h), reverse=True)
    return results[0]


def get_cursor_pos() -> tuple[int, int]:
    _set_dpi_aware()
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def is_f8_pressed() -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_F8) & 0x8000)


class WinInputDriver:
    """Real Windows SendInput driver with fail-closed foreground & emergency checks."""

    def __init__(self, mouse_drift_tolerance_px: int = 90, click_precision_px: int = 8):
        _set_dpi_aware()
        self.mouse_drift_tolerance_px = mouse_drift_tolerance_px
        self.click_precision_px = click_precision_px
        self._last_expected_pos: Optional[tuple[int, int]] = None
        self._bound_win: Optional[WindowInfo] = None
        self._emergency_latched: bool = False

    def bind_window(self, win: WindowInfo) -> None:
        self._bound_win = win

    def reset_emergency(self) -> None:
        self._emergency_latched = False
        self._last_expected_pos = None

    def get_window(self) -> Optional[WindowInfo]:
        return find_palworld_window()

    def is_foreground(self, hwnd: int) -> bool:
        return int(ctypes.windll.user32.GetForegroundWindow()) == int(hwnd)

    def ensure_foreground(self, hwnd: int) -> None:
        if self._bound_win is not None and self._bound_win.hwnd == hwnd:
            self.verify_bound_window()
            return
        if not self.is_foreground(hwnd):
            raise ScreenerError("FOREGROUND_REQUIRED", "请先将《幻兽帕鲁》窗口切到前台再继续自动操作。")

    def verify_bound_window(self) -> None:
        if self._bound_win is None:
            return
        live = get_window_by_hwnd(self._bound_win.hwnd)
        if live is None:
            raise ScreenerError("WINDOW_CHANGED", "绑定的《幻兽帕鲁》窗口已关闭或不可见，已立即中止。")
        if live.is_minimized:
            raise ScreenerError("WINDOW_MINIMIZED", "《幻兽帕鲁》窗口已最小化，已立即中止。")
        if not live.is_foreground:
            raise ScreenerError("FOREGROUND_REQUIRED", "《幻兽帕鲁》已不在前台，已立即中止。")
        if (
            live.client_left != self._bound_win.client_left
            or live.client_top != self._bound_win.client_top
            or live.client_w != self._bound_win.client_w
            or live.client_h != self._bound_win.client_h
        ):
            raise ScreenerError("WINDOW_CHANGED", "《幻兽帕鲁》窗口位置或尺寸已变化，已立即中止。")

    def check_emergency_stop(self, expected_cursor_pos: Optional[tuple[int, int]] = None) -> None:
        if self._emergency_latched:
            raise EmergencyStopError("急停状态已触发，已阻止后续操作。")
        if is_f8_pressed():
            self._emergency_latched = True
            raise EmergencyStopError("检测到按住 F8 急停键，已立即中止自动操作。")
        exp = expected_cursor_pos if expected_cursor_pos is not None else self._last_expected_pos
        if exp is not None:
            cx, cy = get_cursor_pos()
            dist = math.hypot(cx - exp[0], cy - exp[1])
            if dist > self.mouse_drift_tolerance_px:
                self._emergency_latched = True
                raise EmergencyStopError(
                    f"检测到手动移动鼠标（偏离 {dist:.0f}px），已立即中止自动操作。"
                )

    def safe_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self.check_emergency_stop()
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.03, rem))

    def _send_input(self, inp: INPUT) -> None:
        sent = ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        if sent != 1:
            raise ScreenerError("SENDINPUT_FAILED", "SendInput 调用失败（可能权限不足或游戏窗口以管理员身份运行）。")

    def press_key(self, key: str, hold_ms: int = 55, settle_ms: int = 220) -> None:
        k = key.lower().strip()
        if k not in SCAN_CODES:
            raise ScreenerError("UNKNOWN_KEY", f"不支持的按键: {key}")
        scan = SCAN_CODES[k]
        self.verify_bound_window()
        self.check_emergency_stop()

        down = INPUT(type=INPUT_KEYBOARD)
        down.union.ki = KEYBDINPUT(wVk=0, wScan=scan, dwFlags=KEYEVENTF_SCANCODE, time=0, dwExtraInfo=0)
        up = INPUT(type=INPUT_KEYBOARD)
        up.union.ki = KEYBDINPUT(wVk=0, wScan=scan, dwFlags=KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        self._send_input(down)
        try:
            self.safe_sleep(max(0.015, hold_ms / 1000.0))
        finally:
            try:
                self._send_input(up)
            except Exception:
                pass
        if settle_ms > 0:
            self.safe_sleep(settle_ms / 1000.0)

    def _to_virtual_abs(self, sx: int, sy: int) -> tuple[int, int]:
        user32 = ctypes.windll.user32
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        ax = int(round((sx - vx) * 65535.0 / max(1, vw - 1)))
        ay = int(round((sy - vy) * 65535.0 / max(1, vh - 1)))
        return ax, ay

    def move_mouse(self, sx: int, sy: int) -> None:
        self.verify_bound_window()
        self.check_emergency_stop()
        ax, ay = self._to_virtual_abs(sx, sy)
        inp = INPUT(type=INPUT_MOUSE)
        inp.union.mi = MOUSEINPUT(
            dx=ax,
            dy=ay,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        )
        self._send_input(inp)
        self._last_expected_pos = (sx, sy)

    def click_left(self, sx: int, sy: int, hold_ms: int = 45, settle_ms: int = 260) -> None:
        self.move_mouse(sx, sy)
        self.safe_sleep(0.06)
        self.verify_bound_window()
        self.check_emergency_stop((sx, sy))
        cx, cy = get_cursor_pos()
        drift = math.hypot(cx - sx, cy - sy)
        if drift > self.click_precision_px:
            self._emergency_latched = True
            raise EmergencyStopError(
                f"点击前鼠标落点偏离目标 {drift:.0f}px（阈值 {self.click_precision_px}px），已中止点击。"
            )

        down = INPUT(type=INPUT_MOUSE)
        down.union.mi = MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTDOWN, time=0, dwExtraInfo=0)
        up = INPUT(type=INPUT_MOUSE)
        up.union.mi = MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTUP, time=0, dwExtraInfo=0)
        self._send_input(down)
        try:
            self.safe_sleep(max(0.02, hold_ms / 1000.0))
        finally:
            try:
                self._send_input(up)
            except Exception:
                pass
        if settle_ms > 0:
            self.safe_sleep(settle_ms / 1000.0)
