from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

import pal_screener.gui as gui_mod
from pal_screener.gui import PalScreenerApp


def _pump_until(app: PalScreenerApp, predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            app.update()
        except Exception:
            return bool(predicate())
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class TestPauseDialogAndThreadSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._patch_bell = mock.patch.object(gui_mod, "_ring_alert_bell")
        self._patch_bell.start()
        self.app = PalScreenerApp(auto_load=False)
        self.app.update_idletasks()

    def tearDown(self) -> None:
        try:
            if self.app.winfo_exists():
                self.app.destroy()
        except Exception:
            pass
        self._patch_bell.stop()

    def test_background_thread_pause_resume_and_topmost_reset(self) -> None:
        on_pause = self.app._make_pause_callback()
        outcome: dict[str, object] = {}

        def worker() -> None:
            outcome["resume"] = on_pause(
                {
                    "reason": "检测到手动移动鼠标（偏离 180px）",
                    "completed_count": 3,
                    "total_count": 10,
                    "current_pos_code": "B03-R02-C04",
                    "current_species": "空涡龙",
                    "clicks_done": 5,
                    "in_detail_screen": True,
                }
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        opened = _pump_until(self.app, lambda: self.app._active_pause_dialog is not None, timeout=3.0)
        self.assertTrue(opened, "Pause dialog did not open from background thread")

        dlg = self.app._active_pause_dialog
        assert dlg is not None
        self.assertTrue(dlg.winfo_exists())
        # Must NOT hold a modal grab and must NOT be transient-locked to owner
        self.assertIsNone(self.app.grab_current())
        self.assertEqual(str(dlg.wm_transient()), "")
        self.assertTrue(bool(self.app.pause_banner.winfo_ismapped()))

        # Trigger resume via inline banner helper
        self.app._resolve_active_pause(True)
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertIs(outcome.get("resume"), True)
        self.assertIsNone(self.app._active_pause_dialog)
        self.assertFalse(bool(self.app.pause_banner.winfo_ismapped()))
        self.assertFalse(bool(self.app.attributes("-topmost")))

    def test_escape_key_aborts_pause_immediately(self) -> None:
        on_pause = self.app._make_pause_callback()
        outcome: dict[str, object] = {}

        def worker() -> None:
            outcome["resume"] = on_pause(
                {
                    "reason": "检测到按住 F8",
                    "completed_count": 1,
                    "total_count": 4,
                    "clicks_done": 1,
                }
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        opened = _pump_until(self.app, lambda: self.app._active_pause_dialog is not None, timeout=3.0)
        self.assertTrue(opened)

        dlg = self.app._active_pause_dialog
        assert dlg is not None
        dlg.focus_force()
        self.app.update()
        dlg.event_generate("<Escape>")
        self.app.update()

        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertIs(outcome.get("resume"), False)
        self.assertIsNone(self.app._active_pause_dialog)
        self.assertFalse(bool(self.app.pause_banner.winfo_ismapped()))
        self.assertFalse(bool(self.app.attributes("-topmost")))

    def test_closing_main_window_while_paused_unblocks_worker_cleanly(self) -> None:
        on_pause = self.app._make_pause_callback()
        outcome: dict[str, object] = {}

        def worker() -> None:
            outcome["resume"] = on_pause(
                {
                    "reason": "检测到手动移动鼠标",
                    "completed_count": 0,
                    "total_count": 5,
                    "clicks_done": 0,
                }
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        opened = _pump_until(self.app, lambda: self.app._active_pause_dialog is not None, timeout=3.0)
        self.assertTrue(opened)

        # Simulate clicking main window 'X' close button while paused
        self.app._on_app_close()
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive(), "Worker thread remained blocked after main window closed!")
        self.assertIs(outcome.get("resume"), False)

    def test_topmost_notice_dialog_custom_non_blocking_and_clears_topmost(self) -> None:
        with mock.patch.object(gui_mod.messagebox, "showwarning") as mock_warn, \
             mock.patch.object(gui_mod.messagebox, "showinfo") as mock_info, \
             mock.patch.object(gui_mod.messagebox, "showerror") as mock_err:
            self.app._show_topmost_dialog("warning", "自动操作已中止", "测试通知内容", beep=False)
            self.app.update()

            mock_warn.assert_not_called()
            mock_info.assert_not_called()
            mock_err.assert_not_called()

            self.assertEqual(len(self.app._open_notice_dialogs), 1)
            dlg = self.app._open_notice_dialogs[0]
            self.assertTrue(dlg.winfo_exists())
            self.assertIsNone(self.app.grab_current())
            self.assertEqual(str(dlg.wm_transient()), "")

            dlg.focus_force()
            self.app.update()
            dlg.event_generate("<Escape>")
            self.app.update()

            self.assertEqual(len(self.app._open_notice_dialogs), 0)
            self.assertFalse(bool(self.app.attributes("-topmost")))


if __name__ == "__main__":
    unittest.main()
