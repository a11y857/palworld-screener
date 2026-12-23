from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image, ImageDraw

from pal_screener.locker.calibration import CalibrationConfig
from pal_screener.locker.runner import (
    LockRunner,
    compute_shortest_box_move,
    verify_lock_results_against_save,
)
from pal_screener.locker.vision import (
    _load_templates,
    clear_evidence_dir,
    detect_detail_lock_level,
    recognize_box,
    scan_evidence_stats,
)
from pal_screener.locker.win_input import EmergencyStopError, WindowInfo
from pal_screener.models import LockAction, PalRecord, PassiveInfo, ScreenerError, Snapshot, SnapshotMeta


class FakeGame:
    """Deterministic in-memory Palworld simulator for LockRunner."""

    def __init__(
        self,
        current_box: int = 1,
        total_boxes: int = 32,
        drop_e_count: int = 0,
        stuck_lock: bool = False,
        hover_hash_only: bool = False,
        initial_live_lock_level: int = 0,
        emergency_on_press: Optional[int] = None,
    ):
        self.win = WindowInfo(
            hwnd=12345,
            title="Pal  ",
            client_left=0,
            client_top=0,
            client_w=2560,
            client_h=1600,
            is_minimized=False,
            is_foreground=True,
        )
        self.box = current_box
        self.total_boxes = total_boxes
        self.drop_e_count = drop_e_count
        self.stuck_lock = stuck_lock
        self.hover_hash_only = hover_hash_only
        self.emergency_on_press = emergency_on_press
        self.press_log: list[tuple[str, int]] = []
        self.click_log: list[tuple[int, int]] = []
        self.move_log: list[tuple[int, int]] = []
        self.compact_evidence_log: list[Path] = []
        self.full_screenshot_log: list[Path] = []
        self.initial_live_lock_level = initial_live_lock_level
        self.cell_locks: dict[tuple[int, int, int], int] = {}
        self._hash_seq = 0
        self.hover_cell: Optional[tuple[int, int]] = None
        self.in_detail = False

    def _cur_lock_key(self) -> Optional[tuple[int, int, int]]:
        if self.hover_cell is None:
            return None
        return (self.box, self.hover_cell[0], self.hover_cell[1])

    def _cur_lock_level(self) -> int:
        key = self._cur_lock_key()
        if key is None:
            return self.initial_live_lock_level
        return self.cell_locks.get(key, self.initial_live_lock_level)

    def get_window(self) -> Optional[WindowInfo]:
        return self.win

    def ensure_foreground(self, hwnd: int) -> None:
        if not self.win.is_foreground:
            raise ScreenerError("FOREGROUND_REQUIRED", "not foreground")

    def check_emergency_stop(self, expected_cursor_pos=None) -> None:
        if self.emergency_on_press is not None and len(self.press_log) >= self.emergency_on_press:
            raise EmergencyStopError("F8 pressed")

    def press_key(self, key: str, hold_ms: int = 55, settle_ms: int = 220) -> None:
        self.press_log.append((key, hold_ms))
        if key == "e":
            if self.drop_e_count > 0:
                self.drop_e_count -= 1
                return
            self.box = (self.box % self.total_boxes) + 1
        elif key == "q":
            self.box = ((self.box - 2) % self.total_boxes) + 1
        elif key == "f":
            self.in_detail = True
        elif key == "tab":
            self.in_detail = False

    def move_mouse(self, sx: int, sy: int) -> None:
        self.move_log.append((sx, sy))
        cfg = CalibrationConfig()
        nx, ny = cfg.client_to_norm(sx, sy, 0, 0, 2560, 1600)
        best = None
        for r in range(1, 6):
            for c in range(1, 7):
                cx, cy = cfg.cell_center_norm(r, c)
                if abs(nx - cx) < 15 and abs(ny - cy) < 15:
                    best = (r, c)
        self.hover_cell = best

    def click_left(self, sx: int, sy: int, hold_ms: int = 45, settle_ms: int = 260) -> None:
        self.click_log.append((sx, sy))
        if self.in_detail:
            if self.hover_hash_only:
                # Simulates visual hover/glow change WITHOUT actually changing the lock level
                self._hash_seq += 1
                return
            if not self.stuck_lock:
                key = self._cur_lock_key()
                if key is not None:
                    self.cell_locks[key] = (self._cur_lock_level() + 1) % 4

    def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
        hover_ok = expected_cell is not None and self.hover_cell == expected_cell
        fp = f"fp-{self.box}-{self.hover_cell}" if self.hover_cell else "blank"
        return {
            "box": self.box,
            "details_visible": self.hover_cell is not None,
            "detail_fingerprint": fp,
            "hover_ring": hover_ok,
        }

    def probe_detail_lock(self, win: WindowInfo) -> dict[str, Any]:
        lv = self._cur_lock_level()
        return {
            "in_detail_screen": self.in_detail,
            "lock_level": lv if self.in_detail else -1,
            "yellow_pixels": 120 * lv if self.in_detail else 0,
            "grey_pixels": 250 if (self.in_detail and lv == 0) else 0,
            "dark_bars": lv if lv > 0 else 0,
            "is_yellow": self.in_detail and lv > 0,
            "lock_hash": f"lock-hash-{lv}-{self._hash_seq}",
        }

    def save_screenshot(self, win: WindowInfo, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-full-png")
        self.full_screenshot_log.append(dest)
        return dest

    def save_evidence_compact(self, win: WindowInfo, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-compact-jpg")
        self.compact_evidence_log.append(dest)
        return dest


def _action(
    box: int,
    row: int,
    col: int,
    cur_lock: int = 0,
    target_lock: int = 2,
    rank: int = 1,
    instance_id: Optional[str] = None,
    passive_ids: Optional[list[str]] = None,
) -> LockAction:
    return LockAction(
        rank=rank,
        group="入选",
        box=box,
        row=row,
        col=col,
        pos_code=f"B{box:02d}-R{row:02d}-C{col:02d}",
        instance_id=instance_id or f"id-{box}-{row}-{col}",
        species_zh="贝菈露洁",
        is_alpha=False,
        hp_iv=100,
        atk_iv=100,
        def_iv=100,
        current_lock=cur_lock,
        target_lock=target_lock,
        clicks_needed=max(0, target_lock - cur_lock),
        status="to_lock" if cur_lock < target_lock else ("already_at_target" if cur_lock == target_lock else "already_higher"),
        passive_ids=list(passive_ids or []),
    )


def _snapshot_for(entries: list[tuple], save_mtime_iso: str = "2026-12-20T18:00:00+08:00") -> Snapshot:
    pals = []
    for entry in entries:
        b, r, c, sp, hp, atk, dfn, fav = entry[:8]
        inst_id = entry[8] if len(entry) >= 9 else f"id-{b}-{r}-{c}"
        p_ids = entry[9] if len(entry) >= 10 else []
        pals.append(
            PalRecord(
                instance_id=inst_id,
                slot_index=(b - 1) * 30 + (r - 1) * 6 + (c - 1),
                box=b, row=r, col=c,
                species_id="NightLady_Dark", base_species_id="NightLady_Dark", species_zh=sp,
                is_alpha=False, is_lucky=False, level=1, condense_rank=1,
                hp_iv=hp, atk_iv=atk, def_iv=dfn,
                passives=[PassiveInfo(id=pid, name_zh=pid, tier="white") for pid in p_ids],
                favorite_level=fav,
            )
        )
    meta = SnapshotMeta(
        source_type="save", save_path="test.sav", save_mtime_iso=save_mtime_iso,
        save_size_bytes=100, parsed_at_iso=save_mtime_iso,
        parse_elapsed_sec=0.1, total_boxes=32, total_slots=960, occupied_count=len(pals),
    )
    return Snapshot(meta=meta, pals=pals)


class TestLocker(unittest.TestCase):
    def test_calibration_scaling_2560x1600(self):
        cfg = CalibrationConfig()
        sx, sy = cfg.cell_center_screen(1, 1, 0, 0, 2560, 1600)
        nx, ny = cfg.client_to_norm(sx, sy, 0, 0, 2560, 1600)
        ox, oy = cfg.cell_center_norm(1, 1)
        self.assertAlmostEqual(nx, ox, delta=1.0)
        self.assertAlmostEqual(ny, oy, delta=1.0)
        self.assertEqual(compute_shortest_box_move(1, 32, 32), ("q", 1))
        self.assertEqual(compute_shortest_box_move(32, 1, 32), ("e", 1))
        self.assertEqual(compute_shortest_box_move(3, 5, 32), ("e", 2))

    def test_dropped_key_retry_succeeds(self):
        game = FakeGame(current_box=3, drop_e_count=1)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run([_action(4, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.clicks_done, 2)
        # First 'e' (55ms) was dropped, second 'e' (90ms) succeeded!
        e_holds = [h for k, h in game.press_log if k == "e"]
        self.assertEqual(e_holds, [55, 90])

    def test_persistent_page_turn_failure_aborts_zero_clicks(self):
        game = FakeGame(current_box=3, drop_e_count=10)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(4, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "BOX_MISMATCH")
        self.assertEqual(len(game.click_log), 0)

    def test_already_locked_and_higher_skipped_zero_clicks(self):
        game = FakeGame(current_box=3)
        snap = _snapshot_for([
            (3, 1, 1, "贝菈露洁", 100, 100, 100, 2),
            (3, 1, 2, "贝菈露洁", 100, 100, 100, 3),
        ])
        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run([_action(3, 1, 1, 0, 2, 1), _action(3, 1, 2, 0, 2, 2)], td, apply=True)
        self.assertEqual(rep.clicks_done, 0)
        self.assertEqual([r.status for r in rep.results], ["already_at_target", "already_higher"])

    def test_save_drift_aborts_zero_clicks(self):
        game = FakeGame(current_box=3)
        # Live save shows a DIFFERENT species at B03-R01-C01!
        snap = _snapshot_for([(3, 1, 1, "辉月伊", 50, 60, 70, 0)])
        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "SAVE_DRIFT")
        self.assertEqual(len(game.click_log), 0)

    def test_emergency_stop_aborts(self):
        game = FakeGame(current_box=3, emergency_on_press=1)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(EmergencyStopError):
                runner.run([_action(5, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(len(game.click_log), 0)

    def test_stuck_lock_aborts_immediately(self):
        game = FakeGame(current_box=3, stuck_lock=True)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2, 1), _action(3, 1, 2, 0, 2, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "LOCK_VERIFY_FAILED")
        # Stopped after the very first failed click, never moved on to the 2nd Pal
        self.assertEqual(len(game.click_log), 1)

    def test_mixed_tiered_lock_runner(self):
        game = FakeGame(current_box=3)
        snap = _snapshot_for([
            (3, 1, 1, "贝菈露洁", 100, 100, 100, 0),  # target II -> 2 clicks
            (3, 1, 2, "贝菈露洁", 100, 100, 100, 0),  # target I  -> 1 click
            (3, 1, 3, "贝菈露洁", 100, 100, 100, 2),  # target I  -> 0 clicks (already_higher)
        ])
        actions = [
            _action(3, 1, 1, 0, 2, 1),
            _action(3, 1, 2, 0, 1, 2),
            _action(3, 1, 3, 2, 1, 3),
        ]
        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run(actions, td, apply=True)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.clicks_done, 3)
        self.assertEqual([r.clicks_done for r in rep.results], [2, 1, 0])
        self.assertEqual([r.status for r in rep.results], ["locked", "locked", "already_higher"])
        f_presses = [k for k, _ in game.press_log if k == "f"]
        tab_presses = [k for k, _ in game.press_log if k == "tab"]
        self.assertEqual(len(f_presses), 2)
        self.assertEqual(len(tab_presses), 2)

    def test_dry_run_never_presses_f_or_clicks(self):
        game = FakeGame(current_box=3)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run([_action(3, 1, 1, 0, 2)], td, apply=False)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.clicks_done, 0)
        self.assertNotIn("f", [k for k, _ in game.press_log])
        self.assertEqual(len(game.click_log), 0)

    def test_swapped_identical_stats_aborts_by_instance_id(self):
        game = FakeGame(current_box=1)
        # Two 100/100/100 Bellanoirs swapped positions (B01-R02-C03 now holds Pal B instead of Pal A!)
        plan_a = _action(1, 2, 3, cur_lock=2, target_lock=2, rank=1, instance_id="uuid-bell-A", passive_ids=["witch", "ferocious"])
        swapped_snap = _snapshot_for([
            (1, 2, 3, "贝菈露洁", 100, 100, 100, 0, "uuid-bell-B", ["musclehead", "ferocious"]),
            (1, 3, 6, "贝菈露洁", 100, 100, 100, 2, "uuid-bell-A", ["witch", "ferocious"]),
        ])
        runner = LockRunner(game, game, save_loader=lambda: swapped_snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([plan_a], td, apply=True)
        self.assertEqual(ctx.exception.code, "SAVE_DRIFT")
        self.assertIn("实例ID不一致", ctx.exception.message)
        self.assertEqual(len(game.click_log), 0)

    def test_hover_hash_change_without_level_change_aborts(self):
        game = FakeGame(current_box=3, hover_hash_only=True, initial_live_lock_level=0)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "LOCK_VERIFY_FAILED")
        self.assertEqual(len(game.click_log), 1)
        self.assertEqual(len(game.full_screenshot_log), 1)

    def test_live_lock_level_mismatch_before_click_aborts_zero_clicks(self):
        game = FakeGame(current_box=3, initial_live_lock_level=1)
        snap = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0)])
        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "LOCK_STATE_MISMATCH")
        self.assertEqual(len(game.click_log), 0)
        self.assertEqual(len(game.full_screenshot_log), 1)

    def test_compact_evidence_on_success_and_full_on_error(self):
        # Success case: ONLY compact evidence, ZERO full screenshots
        game_ok = FakeGame(current_box=3)
        runner_ok = LockRunner(game_ok, game_ok, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner_ok.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(len(game_ok.compact_evidence_log), 3)  # before + after_1 + after_2
        self.assertEqual(len(game_ok.full_screenshot_log), 0)

        # Error case: saves full diagnostic screenshot
        game_err = FakeGame(current_box=3, stuck_lock=True)
        runner_err = LockRunner(game_err, game_err, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError):
                runner_err.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(len(game_err.full_screenshot_log), 1)

    def test_post_save_verification_verified_mismatch_and_pending(self):
        actions = [_action(3, 1, 1, cur_lock=0, target_lock=2, rank=1, instance_id="uuid-1")]

        # 1) verified
        snaps_ok = iter([
            _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0, "uuid-1")], save_mtime_iso="2026-12-20T18:00:00+08:00"),
            _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 2, "uuid-1")], save_mtime_iso="2026-12-20T18:00:30+08:00"),
        ])
        res_ok, snap_ok = verify_lock_results_against_save(
            actions, save_loader=lambda: next(snaps_ok),
            pre_lock_mtime_iso="2026-12-20T18:00:00+08:00", wait_timeout_sec=10.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(res_ok["status"], "verified")
        self.assertEqual(res_ok["matched"], 1)
        self.assertIsNotNone(snap_ok)

        # 2) mismatch
        snap_bad = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 1, "uuid-1")], save_mtime_iso="2026-12-20T18:00:30+08:00")
        res_bad, _ = verify_lock_results_against_save(
            actions, save_loader=lambda: snap_bad,
            pre_lock_mtime_iso="2026-12-20T18:00:00+08:00", wait_timeout_sec=0.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(res_bad["status"], "mismatch")
        self.assertEqual(len(res_bad["mismatches"]), 1)

        # 3) pending_save
        snap_old = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0, "uuid-1")], save_mtime_iso="2026-12-20T18:00:00+08:00")
        res_pend, _ = verify_lock_results_against_save(
            actions, save_loader=lambda: snap_old,
            pre_lock_mtime_iso="2026-12-20T18:00:00+08:00", wait_timeout_sec=6.0, poll_interval_sec=3.0, sleep_fn=lambda _s: None,
        )
        self.assertEqual(res_pend["status"], "pending_save")
        self.assertEqual(res_pend["checked"], 0)

    def test_synthetic_lock_level_detector_0_1_2_3(self):
        cfg = CalibrationConfig()
        x0, y0, _x1, _y1 = cfg.lock_detail_zone
        for expected in (0, 1, 2, 3):
            img = Image.new("RGB", (cfg.norm_width, cfg.norm_height), (25, 35, 42))
            draw = ImageDraw.Draw(img)
            # Draw independent PAL STATUS UI anchors (cyan IV icons + green HP bar)
            draw.rectangle((1045, 250, 1070, 315), fill=(80, 185, 230))
            draw.rectangle((1175, 225, 1420, 244), fill=(40, 190, 95))
            if expected == 0:
                draw.rectangle((x0 + 26, y0 + 28, x0 + 44, y0 + 48), fill=(100, 110, 118))
            else:
                draw.rectangle((x0 + 24, y0 + 26, x0 + 46, y0 + 49), fill=(235, 200, 20))
                if expected == 1:
                    bar_xs = [34]
                elif expected == 2:
                    bar_xs = [30, 38]
                else:
                    bar_xs = [28, 34, 40]
                for bx in bar_xs:
                    draw.rectangle((x0 + bx, y0 + 34, x0 + bx + 2, y0 + 46), fill=(40, 35, 15))
            res = detect_detail_lock_level(img, cfg)
            self.assertTrue(res["in_detail_screen"], f"expected in_detail_screen=True for level {expected}: {res}")
            self.assertEqual(res["lock_level"], expected, f"got {res} for expected level {expected}")

    def test_pure_grey_screen_rejected_as_not_detail(self):
        cfg = CalibrationConfig()
        for g in (100, 128):
            img = Image.new("RGB", (cfg.norm_width, cfg.norm_height), (g, g, g))
            res = detect_detail_lock_level(img, cfg)
            self.assertFalse(res["in_detail_screen"], f"pure grey {g} falsely treated as detail screen: {res}")
            self.assertEqual(res["lock_level"], -1)

    def test_real_evidence_lock_level_detector_if_present(self):
        ev_dir = Path(__file__).resolve().parent.parent / "output" / "lock_apply" / "evidence"
        if not ev_dir.exists():
            self.skipTest("No real evidence directory present")
        pngs = [
            p for p in sorted(ev_dir.glob("*.png"))
            if p.name.endswith(("_before.png", "_after_1.png", "_after_2.png"))
        ]
        if not pngs:
            self.skipTest("No historical PNG evidence files present")
        cfg = CalibrationConfig()
        for dy in (0, -8, 8):
            for p in pngs:
                exp = 0 if p.name.endswith("_before.png") else (1 if p.name.endswith("_after_1.png") else 2)
                im = Image.open(p).convert("RGB")
                if dy != 0:
                    arr = np.asarray(im)
                    shifted = np.zeros_like(arr)
                    if dy < 0:
                        shifted[:dy, :] = arr[-dy:, :]
                    else:
                        shifted[dy:, :] = arr[:-dy, :]
                    im = Image.fromarray(shifted)
                res = detect_detail_lock_level(im, cfg)
                self.assertTrue(res["in_detail_screen"], f"dy={dy} {p.name}: not detected as detail screen ({res})")
                self.assertEqual(res["lock_level"], exp, f"dy={dy} {p.name}: expected {exp}, got {res}")

    def test_recognize_box_all_32_templates_and_shift_reject(self):
        cfg = CalibrationConfig()
        x0, y0, _, y1 = cfg.box_title_zone
        tpls = _load_templates()
        for k, tpl in tpls.items():
            canvas = np.zeros((cfg.norm_height, cfg.norm_width, 3), dtype=np.uint8)
            w = tpl.shape[1]
            canvas[y0:y1, x0:x0 + w][tpl] = 255
            res = recognize_box(canvas, cfg)
            self.assertEqual(res["box"], k, f"template {k} got {res}")
        # Shifted +/-1px tolerances & narrow "1" kerning offsets
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            for k in (1, 2, 10, 16, 18, 20, 28, 29, 32):
                tpl = tpls[k]
                canvas = np.zeros((cfg.norm_height, cfg.norm_width, 3), dtype=np.uint8)
                canvas[y0 + dy:y1 + dy, x0 + dx:x0 + dx + tpl.shape[1]][tpl] = 255
                res = recognize_box(canvas, cfg)
                self.assertEqual(res["box"], k, f"shifted ({dx},{dy}) box {k} got {res}")
        for kd in (-1, 1):
            for k in (10, 16, 18, 19, 26, 28, 29):
                tpl = tpls[k]
                canvas = np.zeros((cfg.norm_height, cfg.norm_width, 3), dtype=np.uint8)
                canvas[y0:y1, x0:x0 + 7][tpl[:, :7]] = 255
                canvas[y0:y1, x0 + 8 + kd:x0 + 15 + kd][tpl[:, 8:15]] = 255
                res = recognize_box(canvas, cfg)
                self.assertEqual(res["box"], k, f"kerning {kd} box {k} got {res}")
        # Adversarial: 24 shifted right +1px must NEVER be accepted as 2
        canvas24 = np.zeros((cfg.norm_height, cfg.norm_width, 3), dtype=np.uint8)
        canvas24[y0:y1, x0 + 1:x0 + 16][tpls[24]] = 255
        res24 = recognize_box(canvas24, cfg)
        self.assertNotEqual(res24["box"], 2, f"shifted 24 misread as 2: {res24}")

    def test_box_unverified_saves_artifacts_and_diagnostics(self):
        class UnverifiedTurnGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.crop_log: list[Path] = []

            def save_box_crop(self, win: WindowInfo, dest: Path, zoom: int = 4) -> Path:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"fake-crop-png")
                self.crop_log.append(dest)
                return dest

            def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
                if self.box == 29:
                    return {
                        "box": None,
                        "best_candidate": 29,
                        "best_score": 0.91,
                        "second_candidate": 28,
                        "second_score": 0.89,
                        "margin": 0.02,
                        "has_second_digit": True,
                        "tens_score": 0.95,
                        "ones_score": 0.89,
                        "best_shift": [0, 0],
                        "source": "native",
                        "details_visible": False,
                        "detail_fingerprint": "blank",
                    }
                return super().probe_terminal(win, expected_cell=expected_cell)

        game = UnverifiedTurnGame(current_box=28)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(29, 1, 1, 0, 2)], td, apply=False)
            self.assertEqual(ctx.exception.code, "BOX_UNVERIFIED")
            msg = ctx.exception.message
            for token in (
                "best_candidate=29",
                "best_score=0.91",
                "second_score=0.89",
                "margin=0.02",
                "has_second_digit=True",
                "error_turn_to_29_box_unverified.png",
                "error_turn_to_29_box_crop.png",
            ):
                self.assertIn(token, msg)
            self.assertEqual([p.name for p in game.full_screenshot_log], ["error_turn_to_29_box_unverified.png"])
            self.assertEqual([p.name for p in game.crop_log], ["error_turn_to_29_box_crop.png"])

    def test_run_box_sweep_check_reports_pass_and_failure(self):
        from pal_screener.locker.runner import run_box_sweep_check

        class SweepGame(FakeGame):
            def __init__(self, fail_box: Optional[int] = None):
                super().__init__(current_box=1)
                self.fail_box = fail_box
                self.crop_log: list[Path] = []

            def save_box_crop(self, win: WindowInfo, dest: Path, zoom: int = 4) -> Path:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"crop")
                self.crop_log.append(dest)
                return dest

            def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
                if self.fail_box is not None and self.box == self.fail_box:
                    return {
                        "box": None,
                        "best_candidate": self.fail_box,
                        "best_score": 0.85,
                        "second_candidate": 18,
                        "second_score": 0.83,
                        "margin": 0.02,
                        "has_second_digit": True,
                        "source": "native",
                    }
                return {
                    "box": self.box,
                    "best_candidate": self.box,
                    "best_score": 0.96,
                    "second_candidate": 1,
                    "second_score": 0.82,
                    "margin": 0.14,
                    "has_second_digit": self.box >= 10,
                    "source": "native",
                }

        game_ok = SweepGame()
        with tempfile.TemporaryDirectory() as td:
            rep = run_box_sweep_check(game_ok, game_ok, td, countdown_sec=0.0, sleep_fn=lambda _s: None)
            self.assertEqual(rep["status"], "complete")
            self.assertEqual(rep["passed"], 32)
            self.assertEqual(rep["failed"], 0)
            self.assertEqual(len(game_ok.click_log), 0)
            self.assertNotIn("f", [k for k, _ in game_ok.press_log])
            self.assertEqual(len(game_ok.crop_log), 32)
            self.assertTrue((Path(td) / "box_sweep_report.json").exists())

        game_fail = SweepGame(fail_box=16)
        with tempfile.TemporaryDirectory() as td:
            rep2 = run_box_sweep_check(game_fail, game_fail, td, countdown_sec=0.0, sleep_fn=lambda _s: None)
            self.assertEqual(rep2["status"], "complete")
            self.assertEqual(rep2["passed"], 31)
            self.assertEqual(rep2["failed"], 1)
            self.assertEqual(rep2["failures"][0]["expected_box"], 16)
            self.assertEqual(len(game_fail.full_screenshot_log), 1)
            self.assertIn("error_sweep_exp16_box_unverified.png", game_fail.full_screenshot_log[0].name)

    def test_plan_expansion_and_empty_passives_drift_abort(self):
        game = FakeGame(current_box=3)
        # 1) Plan said already locked (2 -> 2, 0 clicks); refreshed save shows unlocked (0) -> PLAN_EXPANDED!
        plan_skipped = _action(3, 1, 1, cur_lock=2, target_lock=2, rank=1, instance_id="uuid-x", passive_ids=[])
        snap_unlocked = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0, "uuid-x", [])])
        runner1 = LockRunner(game, game, save_loader=lambda: snap_unlocked, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner1.run([plan_skipped], td, apply=True)
        self.assertEqual(ctx.exception.code, "PLAN_EXPANDED")
        self.assertEqual(len(game.click_log), 0)

        # 2) Explicit empty passive_ids=[] vs non-empty save passives -> SAVE_DRIFT!
        plan_empty_ps = _action(3, 1, 1, cur_lock=0, target_lock=2, rank=1, instance_id="uuid-y", passive_ids=[])
        snap_with_ps = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0, "uuid-y", ["Witch"])])
        runner2 = LockRunner(game, game, save_loader=lambda: snap_with_ps, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx2:
                runner2.run([plan_empty_ps], td, apply=True)
        self.assertEqual(ctx2.exception.code, "SAVE_DRIFT")
        self.assertEqual(len(game.click_log), 0)

    def test_hover_empty_fingerprint_rejected_even_on_retry(self):
        class EmptyFpGame(FakeGame):
            def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
                return {
                    "box": self.box,
                    "details_visible": True,
                    "detail_fingerprint": "",
                    "hover_ring": True,
                }

        game = EmptyFpGame(current_box=3)
        runner = LockRunner(game, game, hover_max_polls=3, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=True)
        self.assertEqual(ctx.exception.code, "HOVER_FAILED")
        self.assertEqual(len(game.click_log), 0)

    def test_screenshot_oserror_still_writes_aborted_log(self):
        class DiskFullGame(FakeGame):
            def save_evidence_compact(self, win: WindowInfo, dest: Path) -> Path:
                raise OSError("disk full")

        game = DiskFullGame(current_box=3)
        runner = LockRunner(game, game, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(OSError):
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=True)
            log_path = Path(td) / "lock_run_log.json"
            self.assertTrue(log_path.exists())
            import json
            log = json.loads(log_path.read_text(encoding="utf-8"))
            self.assertEqual(log["status"], "aborted")
            self.assertIn("disk full", log["error"])

    def test_evidence_cleanup_ignores_non_tool_files(self):
        with tempfile.TemporaryDirectory() as td:
            ev = Path(td) / "lock_apply" / "evidence"
            ev.mkdir(parents=True)
            note = ev / "note.txt"
            note.write_text("keep me", encoding="utf-8")
            ok_img = ev / "B01-R01-C01_after_1.jpg"
            ok_img.write_bytes(b"jpg")
            err_img = ev / "error_B01-R01-C01_step1.png"
            err_img.write_bytes(b"png")

            # clear_evidence_dir with keep_errors=True removes only ok_img
            removed, _ = clear_evidence_dir(ev, keep_errors=True)
            self.assertEqual(removed, 1)
            self.assertTrue(note.exists())
            self.assertFalse(ok_img.exists())
            self.assertTrue(err_img.exists())

            # scan_evidence_stats finds only err_img, never note.txt
            cnt, _bytes, paths = scan_evidence_stats(Path(td))
            self.assertEqual(cnt, 1)
            self.assertEqual([p.name for p in paths], ["error_B01-R01-C01_step1.png"])

    def test_check_right_panel_tolerates_micro_flicker(self):
        from pal_screener.locker.vision import check_right_panel
        cfg = CalibrationConfig()
        rx0, ry0, rx1, ry1 = cfg.right_detail_zone
        base = np.full((cfg.norm_height, cfg.norm_width, 3), 40, dtype=np.uint8)
        # Draw a bright panel block so details_visible is True
        base[ry0 + 40:ry0 + 200, rx0 + 30:rx0 + 200] = 200
        vis1, fp1, bright1 = check_right_panel(base, cfg)
        self.assertTrue(vis1)
        self.assertGreater(bright1, cfg.right_detail_bright_pixels_min)

        # Single-pixel / slight translucent background jitter (+/-4) must yield the SAME fingerprint
        noisy = base.copy()
        noisy[ry0 + 5:ry0 + 7, rx0 + 5:rx0 + 7] = 255  # 4 hot pixels
        noisy[ry0 + 40:ry0 + 200, rx0 + 30:rx0 + 200] = 204  # subtle glow shift
        vis2, fp2, _ = check_right_panel(noisy, cfg)
        self.assertTrue(vis2)
        self.assertEqual(fp1, fp2)

        # Actual content change (large block moved/changed) must yield a DIFFERENT fingerprint
        changed = base.copy()
        changed[ry0 + 260:ry0 + 460, rx0 + 40:rx0 + 280] = 210
        vis3, fp3, _ = check_right_panel(changed, cfg)
        self.assertTrue(vis3)
        self.assertNotEqual(fp1, fp3)

    def test_hover_failed_saves_screenshot_and_diagnostics(self):
        class FlickeringHoverGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._seq = 0

            def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
                self._seq += 1
                return {
                    "box": self.box,
                    "details_visible": True,
                    "detail_fingerprint": f"flicker-{self._seq}",
                    "detail_bright_pixels": 4567,
                    "hover_ring": True,
                    "cyan_pixels": 890,
                }

        game = FlickeringHoverGame(current_box=3)
        runner = LockRunner(game, game, hover_max_polls=3, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ScreenerError) as ctx:
                runner.run([_action(3, 1, 1, 0, 2)], td, apply=False)
            self.assertEqual(ctx.exception.code, "HOVER_FAILED")
            msg = ctx.exception.message
            self.assertIn("hover_ring=True", msg)
            self.assertIn("cyan_pixels=890", msg)
            self.assertIn("details_visible=True", msg)
            self.assertIn("detail_bright_pixels=4567", msg)
            self.assertIn("指纹一直在变化", msg)
            self.assertIn("error_B03-R01-C01_hover_failed.png", msg)
            saved_names = [p.name for p in game.full_screenshot_log]
            self.assertEqual(saved_names, ["error_B03-R01-C01_hover_failed.png"])

    def test_hover_thumb_diff_ratio_stabilizes_boundary_jitter(self):
        class BoundaryJitterGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._seq = 0

            def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]:
                self._seq += 1
                thumb = np.full((48, 32), 120, dtype=np.uint8)
                # Flip only 1 out of 1536 cells (< 2%) across threshold
                thumb[0, 0] = 140 if (self._seq % 2 == 0) else 100
                return {
                    "box": self.box,
                    "details_visible": True,
                    "detail_fingerprint": f"boundary-{self._seq}",
                    "detail_bright_pixels": 3000,
                    "detail_thumb": thumb,
                    "hover_ring": True,
                    "cyan_pixels": 700,
                }

        game = BoundaryJitterGame(current_box=3)
        runner = LockRunner(game, game, hover_max_polls=4, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run([_action(3, 1, 1, 0, 2)], td, apply=False)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.results[0].status, "preview_ok")

    def test_post_save_wait_disarms_mouse_drift_emergency(self):
        class DriftAfterFinishGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.reset_calls = 0

            def reset_emergency(self) -> None:
                self.reset_calls += 1

            def safe_sleep(self, seconds: float) -> None:
                # Simulate user moving mouse during post-save wait (after tab closed!)
                if len(self.click_log) >= 2 and not self.in_detail:
                    raise EmergencyStopError("mouse moved during post-save wait")

        from datetime import datetime, timedelta
        now_dt = datetime.now().astimezone()
        iso_before = (now_dt - timedelta(seconds=20)).isoformat(timespec="seconds")
        iso_after = (now_dt + timedelta(seconds=30)).isoformat(timespec="seconds")
        snap_before = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0)], save_mtime_iso=iso_before)
        snap_after = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 2)], save_mtime_iso=iso_after)
        snaps = iter([snap_before, snap_before, snap_after])
        game = DriftAfterFinishGame(current_box=3)
        progress_msgs: list[str] = []
        runner = LockRunner(game, game, save_loader=lambda: next(snaps), sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run(
                [_action(3, 1, 1, 0, 2)],
                td,
                apply=True,
                post_verify_wait_sec=10.0,
                on_progress=lambda _c, _t, m: progress_msgs.append(m),
            )
        self.assertEqual(rep.status, "verified")
        self.assertGreaterEqual(game.reset_calls, 2)  # start + post-click disarm
        self.assertTrue(any("可自由移动鼠标" in m for m in progress_msgs))

    def test_pause_and_resume_mid_pal_no_duplicate_clicks(self):
        class PauseAfterFirstClickGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._paused_once = False

            def check_emergency_stop(self, expected_cursor_pos=None) -> None:
                if len(self.click_log) == 1 and not self._paused_once:
                    self._paused_once = True
                    raise EmergencyStopError("accidental mouse bump")

        game = PauseAfterFirstClickGame(current_box=3)
        snap = _snapshot_for([
            (3, 1, 1, "贝菈露洁", 100, 100, 100, 0),
            (3, 1, 2, "贝菈露洁", 100, 100, 100, 0),
        ])
        pause_events: list[dict[str, Any]] = []

        def on_pause(info: dict[str, Any]) -> bool:
            pause_events.append(info)
            return True

        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run(
                [_action(3, 1, 1, 0, 2, 1), _action(3, 1, 2, 0, 2, 2)],
                td,
                apply=True,
                on_pause=on_pause,
                resume_countdown_sec=0.0,
            )
        self.assertEqual(len(pause_events), 1)
        self.assertEqual(pause_events[0]["completed_count"], 0)
        self.assertEqual(pause_events[0]["total_count"], 2)
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.clicks_done, 4)  # EXACTLY 2 + 2, zero duplicate clicks!
        self.assertEqual(len(game.click_log), 4)
        self.assertEqual(game.cell_locks[(3, 1, 1)], 2)
        self.assertEqual(game.cell_locks[(3, 1, 2)], 2)

    def test_pause_and_resume_after_exit_to_terminal(self):
        class PauseAfterFirstClickGame(FakeGame):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._paused_once = False

            def check_emergency_stop(self, expected_cursor_pos=None) -> None:
                if len(self.click_log) == 1 and not self._paused_once:
                    self._paused_once = True
                    raise EmergencyStopError("user pressed F8")

        game = PauseAfterFirstClickGame(current_box=3)
        snap = _snapshot_for([(3, 1, 1, "贝菈露洁", 100, 100, 100, 0)])

        def on_pause(_info: dict[str, Any]) -> bool:
            # Simulate user backing out of detail screen to Palbox during pause
            game.in_detail = False
            return True

        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            rep = runner.run(
                [_action(3, 1, 1, 0, 2, 1)],
                td,
                apply=True,
                on_pause=on_pause,
                resume_countdown_sec=0.0,
            )
        self.assertEqual(rep.status, "complete")
        self.assertEqual(rep.clicks_done, 2)
        self.assertEqual(len(game.click_log), 2)
        self.assertEqual(game.cell_locks[(3, 1, 1)], 2)

    def test_pause_and_cancel_records_partial_and_completed(self):
        class PauseOnPal2ClickGame(FakeGame):
            def check_emergency_stop(self, expected_cursor_pos=None) -> None:
                if len(self.click_log) >= 3:
                    raise EmergencyStopError("user cancelled")

        game = PauseOnPal2ClickGame(current_box=3)
        snap = _snapshot_for([
            (3, 1, 1, "贝菈露洁", 100, 100, 100, 0),
            (3, 1, 2, "贝菈露洁", 100, 100, 100, 0),
        ])
        runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(EmergencyStopError):
                runner.run(
                    [_action(3, 1, 1, 0, 2, 1), _action(3, 1, 2, 0, 2, 2)],
                    td,
                    apply=True,
                    on_pause=lambda _info: False,
                    resume_countdown_sec=0.0,
                )
        self.assertEqual(runner.last_report.status, "aborted")
        self.assertEqual(runner.last_report.clicks_done, 3)
        self.assertEqual([r.status for r in runner.last_report.results], ["locked", "partial_aborted"])
        self.assertEqual(runner.last_report.results[1].after_lock, 1)


if __name__ == "__main__":
    unittest.main()
