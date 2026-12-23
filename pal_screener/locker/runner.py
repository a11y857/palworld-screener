"""Zero-LLM Option 2 auto-locker runner with safety guards & full testability."""
from __future__ import annotations

from datetime import datetime
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

import numpy as np

from pal_screener.locker.calibration import CalibrationConfig, load_calibration
from pal_screener.locker.vision import clear_evidence_dir, format_box_diag
from pal_screener.locker.win_input import EmergencyStopError, WindowInfo
from pal_screener.models import LockAction, ScreenerError, Snapshot

ProgressFn = Callable[[int, int, str], None]


class InputDriver(Protocol):
    def get_window(self) -> Optional[WindowInfo]: ...
    def ensure_foreground(self, hwnd: int) -> None: ...
    def check_emergency_stop(self, expected_cursor_pos: Optional[tuple[int, int]] = None) -> None: ...
    def press_key(self, key: str, hold_ms: int = 55, settle_ms: int = 220) -> None: ...
    def move_mouse(self, sx: int, sy: int) -> None: ...
    def click_left(self, sx: int, sy: int, hold_ms: int = 45, settle_ms: int = 260) -> None: ...


class VisionDriver(Protocol):
    def probe_terminal(self, win: WindowInfo, expected_cell: Optional[tuple[int, int]] = None) -> dict[str, Any]: ...
    def probe_detail_lock(self, win: WindowInfo) -> dict[str, Any]: ...
    def save_screenshot(self, win: WindowInfo, dest: Path) -> Path: ...
    def save_evidence_compact(self, win: WindowInfo, dest: Path) -> Path: ...


@dataclass
class LockActionResult:
    rank: int
    pos_code: str
    status: str  # "preview_ok" | "locked" | "downgraded" | "unlocked" | "restored" | "partial_aborted" | "already_at_target" | "already_higher"
    before_lock: int
    target_lock: int
    clicks_done: int
    note: str = ""
    instance_id: str = ""
    species_zh: str = ""
    after_lock: Optional[int] = None
    action_kind: str = "lock"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LockRunReport:
    mode: str  # "dry_run" | "apply"
    status: str  # "complete" | "aborted"
    total_actions: int
    clicks_done: int
    results: list[LockActionResult] = field(default_factory=list)
    error: str = ""
    post_save_verification: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "total_actions": self.total_actions,
            "clicks_done": self.clicks_done,
            "error": self.error,
            "post_save_verification": self.post_save_verification,
            "results": [r.to_dict() for r in self.results],
        }


def compute_shortest_box_move(current: int, target: int, total_boxes: int) -> tuple[str, int]:
    """Return ('e'|'q', steps) for shortest circular path between boxes."""
    if current == target:
        return "e", 0
    fwd = (target - current) % total_boxes
    bwd = (current - target) % total_boxes
    if fwd <= bwd:
        return "e", fwd
    return "q", bwd


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_lock_plan_actions(plan_path: Path | str) -> list[LockAction]:
    raw = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    items = raw.get("actions", [])
    valid = LockAction.__dataclass_fields__
    actions: list[LockAction] = []
    for idx, x in enumerate(items, start=1):
        a = LockAction(**{k: v for k, v in x.items() if k in valid})
        if a.target_lock not in (0, 1, 2, 3):
            raise ScreenerError("INVALID_PLAN", f"计划第 {idx} 项 target_lock 非法: {a.target_lock}")
        if a.box < 1 or not (1 <= a.row <= 5) or not (1 <= a.col <= 6):
            raise ScreenerError("INVALID_PLAN", f"计划第 {idx} 项位置非法: ({a.box},{a.row},{a.col})")
        if not (0 <= a.current_lock <= 3):
            raise ScreenerError("INVALID_PLAN", f"计划第 {idx} 项 current_lock 非法: {a.current_lock}")
        actions.append(a)
    return actions


def _is_save_fresh_enough(save_mtime_iso: str, pre_lock_mtime_iso: Optional[str], min_save_mtime_iso: Optional[str]) -> bool:
    if pre_lock_mtime_iso is not None and save_mtime_iso == pre_lock_mtime_iso:
        return False
    if min_save_mtime_iso is not None:
        try:
            dt_save = datetime.fromisoformat(save_mtime_iso)
            dt_min = datetime.fromisoformat(min_save_mtime_iso)
            if dt_save.tzinfo is not None and dt_min.tzinfo is None:
                dt_min = dt_min.replace(tzinfo=dt_save.tzinfo)
            elif dt_save.tzinfo is None and dt_min.tzinfo is not None:
                dt_save = dt_save.replace(tzinfo=dt_min.tzinfo)
            if (dt_save - dt_min).total_seconds() < -1.0:
                return False
        except Exception:
            pass
    return True


def verify_lock_results_against_save(
    actions: list[LockAction],
    save_loader: Callable[[], Snapshot],
    pre_lock_mtime_iso: Optional[str] = None,
    min_save_mtime_iso: Optional[str] = None,
    wait_timeout_sec: float = 0.0,
    poll_interval_sec: float = 3.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Optional[Callable[[str], None]] = None,
) -> tuple[dict[str, Any], Optional[Snapshot]]:
    """Re-read the save after locking to verify final FavoriteIndex values persisted for all actions."""
    modified = [a for a in actions if a.clicks_needed > 0]
    if not modified:
        return (
            {
                "status": "skipped",
                "checked": 0,
                "matched": 0,
                "mismatches": [],
                "message": "本次无点击操作，无需回读验真。",
            },
            None,
        )

    waited = 0.0
    if on_progress:
        on_progress("全部点击已完成，可自由移动鼠标，正在等待游戏自动存档复核...")
    snap = save_loader()
    while (
        not _is_save_fresh_enough(snap.meta.save_mtime_iso, pre_lock_mtime_iso, min_save_mtime_iso)
        and waited < wait_timeout_sec
    ):
        step = min(poll_interval_sec, wait_timeout_sec - waited)
        if on_progress:
            on_progress(f"全部点击已完成（可自由移动鼠标），等待覆盖本次操作的新存档中（已等 {int(waited)}s / {int(wait_timeout_sec)}s）...")
        sleep_fn(step)
        waited += step
        snap = save_loader()

    if not _is_save_fresh_enough(snap.meta.save_mtime_iso, pre_lock_mtime_iso, min_save_mtime_iso):
        return (
            {
                "status": "pending_save",
                "save_mtime_iso": snap.meta.save_mtime_iso,
                "checked": 0,
                "matched": 0,
                "mismatches": [],
                "message": "游戏尚未触发覆盖最后一次操作的新存档，稍后点击「刷新读取存档」即可复核。",
            },
            snap,
        )

    by_pos = {(p.box, p.row, p.col): p for p in snap.pals}
    matched = 0
    mismatches: list[dict[str, Any]] = []
    for a in actions:
        p = by_pos.get((a.box, a.row, a.col))
        if p is None:
            mismatches.append(
                {
                    "pos_code": a.pos_code,
                    "reason": "empty",
                    "expected_lock": a.target_lock,
                    "actual_lock": None,
                }
            )
        elif p.instance_id != a.instance_id:
            mismatches.append(
                {
                    "pos_code": a.pos_code,
                    "reason": "instance_id_mismatch",
                    "expected_id": a.instance_id,
                    "actual_id": p.instance_id,
                }
            )
        elif a.clicks_needed > 0 and int(p.favorite_level) != a.target_lock:
            mismatches.append(
                {
                    "pos_code": a.pos_code,
                    "reason": "lock_level_mismatch",
                    "expected_lock": a.target_lock,
                    "actual_lock": int(p.favorite_level),
                }
            )
        elif a.clicks_needed == 0 and (
            int(p.favorite_level) != a.target_lock
            if a.exact_target
            else int(p.favorite_level) < a.target_lock
        ):
            mismatches.append(
                {
                    "pos_code": a.pos_code,
                    "reason": "skipped_lock_mismatch" if a.exact_target else "skipped_lock_dropped",
                    "expected_lock" if a.exact_target else "expected_min_lock": a.target_lock,
                    "actual_lock": int(p.favorite_level),
                }
            )
        else:
            matched += 1

    if not mismatches:
        msg = f"存档回读验真通过：{matched}/{len(actions)} 只帕鲁（含本次加锁 {len(modified)} 只）全部核对一致。"
        status = "verified"
    else:
        msg = f"存档回读验真发现 {len(mismatches)} 处不一致（匹配 {matched}/{len(actions)}），请立即核查！"
        status = "mismatch"
    return (
        {
            "status": status,
            "save_mtime_iso": snap.meta.save_mtime_iso,
            "checked": len(actions),
            "matched": matched,
            "mismatches": mismatches,
            "message": msg,
        },
        snap,
    )


class LockRunner:
    """Safe state machine for Option 2 (targets ONLY selected Pals from save scan)."""

    def __init__(
        self,
        input_driver: InputDriver,
        vision_driver: VisionDriver,
        cfg: Optional[CalibrationConfig] = None,
        save_loader: Optional[Callable[[], Snapshot]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        hover_poll_ms: int = 80,
        hover_max_polls: int = 10,
        detail_settle_ms: int = 550,
        return_settle_ms: int = 450,
        click_settle_ms: int = 450,
    ):
        self.inp = input_driver
        self.vis = vision_driver
        self.cfg = cfg or load_calibration()
        self.save_loader = save_loader
        self.sleep = sleep_fn
        self.hover_poll_ms = hover_poll_ms
        self.hover_max_polls = hover_max_polls
        self.detail_settle_ms = detail_settle_ms
        self.return_settle_ms = return_settle_ms
        self.click_settle_ms = click_settle_ms
        self.last_verified_snapshot: Optional[Snapshot] = None
        self.last_report: Optional[LockRunReport] = None
        self.last_verified_actions: list[LockAction] = []

    def _safe_sleep(self, seconds: float) -> None:
        safe_fn = getattr(self.inp, "safe_sleep", None)
        if callable(safe_fn):
            safe_fn(seconds)
        else:
            self.sleep(seconds)

    def _verify_and_refresh_actions(
        self,
        actions: list[LockAction],
        expected_storage_id: Optional[str] = None,
    ) -> tuple[list[LockAction], Optional[str]]:
        if self.save_loader is None:
            return sorted(actions, key=lambda a: (a.box, a.row, a.col)), None
        snap = self.save_loader()
        if snap.meta.anomalies:
            raise ScreenerError(
                "SAVE_ANOMALY",
                f"存档存在 {len(snap.meta.anomalies)} 处数据异常，已禁止自动加锁（0次点击）。",
            )
        if expected_storage_id and snap.meta.storage_container_id and snap.meta.storage_container_id != expected_storage_id:
            raise ScreenerError(
                "WORLD_MISMATCH",
                "当前读取的存档世界/玩家容器与筛选时不一致，已安全中止（0次点击）。",
            )
        by_pos = {(p.box, p.row, p.col): p for p in snap.pals}
        verified: list[LockAction] = []
        for a in actions:
            p = by_pos.get((a.box, a.row, a.col))
            if p is None:
                raise ScreenerError("SAVE_DRIFT", f"{a.pos_code} 当前已为空，存档位置已变动，已安全中止（0次点击）。")
            if not a.instance_id or p.instance_id != a.instance_id:
                raise ScreenerError(
                    "SAVE_DRIFT",
                    f"{a.pos_code} 实例ID不一致（计划 {a.instance_id[:8]}，当前 {p.instance_id[:8]}），目标帕鲁可能已被调换或移动，已安全中止（0次点击）。",
                )
            if (
                p.species_zh != a.species_zh
                or p.is_alpha != a.is_alpha
                or p.hp_iv != a.hp_iv
                or p.atk_iv != a.atk_iv
                or p.def_iv != a.def_iv
            ):
                raise ScreenerError(
                    "SAVE_DRIFT",
                    f"{a.pos_code} 帕鲁属性与计划不一致（当前 {p.species_zh} {'首领' if p.is_alpha else '普通'} {p.hp_iv}/{p.atk_iv}/{p.def_iv}），已安全中止（0次点击）。",
                )
            cur_passive_ids = [ps.id for ps in p.passives]
            if a.passive_ids is not None and cur_passive_ids != a.passive_ids:
                raise ScreenerError(
                    "SAVE_DRIFT",
                    f"{a.pos_code} 帕鲁词条与计划不一致，已安全中止（0次点击）。",
                )
            cur = int(p.favorite_level)
            if a.exact_target:
                if a.action_kind == "undo" and cur != a.current_lock and cur != a.target_lock:
                    raise ScreenerError(
                        "SAVE_DRIFT",
                        f"{a.pos_code} 当前锁等级为 {cur}，与撤销计划预期 {a.current_lock} 不一致，已安全中止（0次点击）。",
                    )
                clicks = (a.target_lock - cur) % 4
                if clicks == 0:
                    status = "already_at_target"
                elif a.action_kind == "undo":
                    status = "to_restore"
                elif a.target_lock == 0:
                    status = "to_unlock"
                elif a.target_lock < cur:
                    status = "to_downgrade"
                else:
                    status = "to_lock"
            else:
                if cur == a.target_lock:
                    clicks, status = 0, "already_at_target"
                elif cur > a.target_lock:
                    clicks, status = 0, "already_higher"
                else:
                    clicks, status = a.target_lock - cur, "to_lock"
            if clicks > a.clicks_needed:
                raise ScreenerError(
                    "PLAN_EXPANDED",
                    f"{a.pos_code} 当前锁等级变为 {cur}（原计划 {a.current_lock}，所需点击从 {a.clicks_needed} 增至 {clicks}），超出已确认范围，请重新筛选并确认。",
                )
            verified.append(
                LockAction(
                    rank=a.rank,
                    group=a.group,
                    box=a.box,
                    row=a.row,
                    col=a.col,
                    pos_code=a.pos_code,
                    instance_id=p.instance_id,
                    species_zh=p.species_zh,
                    is_alpha=p.is_alpha,
                    hp_iv=p.hp_iv,
                    atk_iv=p.atk_iv,
                    def_iv=p.def_iv,
                    current_lock=cur,
                    target_lock=a.target_lock,
                    clicks_needed=clicks,
                    status=status,
                    passive_ids=cur_passive_ids,
                    exact_target=a.exact_target,
                    action_kind=a.action_kind,
                    note=a.note,
                )
            )
        verified.sort(key=lambda a: (a.box, a.row, a.col))
        return verified, snap.meta.save_mtime_iso

    def _save_box_unverified_artifacts(self, win: WindowInfo, evidence_dir: Optional[Path], tag: str) -> str:
        if evidence_dir is None:
            return ""
        saved: list[str] = []
        full_path = evidence_dir / f"error_{tag}_box_unverified.png"
        try:
            self.vis.save_screenshot(win, full_path)
            saved.append(full_path.name)
        except Exception:
            pass
        crop_fn = getattr(self.vis, "save_box_crop", None)
        if callable(crop_fn):
            crop_path = evidence_dir / f"error_{tag}_box_crop.png"
            try:
                crop_fn(win, crop_path)
                saved.append(crop_path.name)
            except Exception:
                pass
        return f"；已保存诊断图 {', '.join(saved)}" if saved else ""

    def _turn_to_box(
        self,
        win: WindowInfo,
        current_box: int,
        target_box: int,
        evidence_dir: Optional[Path] = None,
    ) -> int:
        if current_box == target_box:
            return current_box
        key, steps = compute_shortest_box_move(current_box, target_box, self.cfg.total_boxes)
        self.inp.ensure_foreground(win.hwnd)
        self.inp.check_emergency_stop()
        # Move pointer to neutral area before turning pages so hover animations cannot eat keypresses
        nx, ny = self.cfg.neutral_point_screen(win.client_left, win.client_top, win.client_w, win.client_h)
        self.inp.move_mouse(nx, ny)
        cur = current_box
        hold_schedule = (55, 90, 130)
        for _ in range(steps):
            expected = ((cur - 1 + (1 if key == "e" else -1)) % self.cfg.total_boxes) + 1
            verified = False
            last_seen = None
            last_obs: dict[str, Any] = {}
            for hold_ms in hold_schedule:
                self.inp.ensure_foreground(win.hwnd)
                self.inp.check_emergency_stop()
                self.inp.press_key(key, hold_ms=hold_ms, settle_ms=260)
                obs = self.vis.probe_terminal(win)
                last_obs = obs
                last_seen = obs.get("box")
                # Allow slow UI transitions to settle before deciding to retry or abort
                for _p in range(3):
                    if last_seen == expected or last_seen == cur:
                        break
                    self._safe_sleep(0.12)
                    obs = self.vis.probe_terminal(win)
                    last_obs = obs
                    last_seen = obs.get("box")
                if last_seen == expected:
                    cur = expected
                    verified = True
                    break
                if last_seen is None:
                    saved_note = self._save_box_unverified_artifacts(win, evidence_dir, f"turn_to_{expected:02d}")
                    raise ScreenerError(
                        "BOX_UNVERIFIED",
                        f"翻页后无法识别当前盒号（期望第 {expected} 盒；{format_box_diag(last_obs)}）{saved_note}，已立即停止避免继续翻页。",
                    )
                if last_seen == cur:
                    # Confirmed still on the exact previous box; safe to retry with longer hold
                    continue
                if last_seen != expected:
                    saved_note = self._save_box_unverified_artifacts(win, evidence_dir, f"mismatch_exp{expected:02d}_got{last_seen}")
                    raise ScreenerError(
                        "BOX_MISMATCH",
                        f"翻页错位：期望第 {expected} 盒，实际第 {last_seen} 盒（{format_box_diag(last_obs)}）{saved_note}，已立即停止。",
                    )
            if not verified:
                raise ScreenerError(
                    "BOX_MISMATCH",
                    f"连续重试翻页仍未到达第 {expected} 盒（实际识别 {last_seen}；{format_box_diag(last_obs)}），已立即停止。",
                )
        return cur

    def _poll_hover_stable(
        self,
        win: WindowInfo,
        action: LockAction,
        sx: int,
        sy: int,
        prev_fp: Optional[str],
    ) -> tuple[Optional[str], dict[str, Any]]:
        last_fp = ""
        last_thumb = None
        last_obs: dict[str, Any] = {}
        last_reason = "未收到有效画面"
        seen_fps: set[str] = set()
        stable = 0
        for _ in range(self.hover_max_polls):
            self._safe_sleep(self.hover_poll_ms / 1000.0)
            self.inp.check_emergency_stop((sx, sy))
            obs = self.vis.probe_terminal(win, expected_cell=(action.row, action.col))
            last_obs = obs
            if obs.get("box") != action.box:
                raise ScreenerError(
                    "BOX_MISMATCH",
                    f"悬停 {action.pos_code} 时实际盒号为 {obs.get('box')}，已停止。",
                )
            if not obs.get("hover_ring"):
                last_reason = "未检测到悬停蓝框"
                stable = 0
                last_thumb = None
                continue
            if not obs.get("details_visible"):
                last_reason = "未检测到右侧详情面板"
                stable = 0
                last_thumb = None
                continue
            fp = str(obs.get("detail_fingerprint") or "").strip()
            if not fp:
                last_reason = "右侧面板指纹为空"
                stable = 0
                last_thumb = None
                continue
            if prev_fp is not None and fp == prev_fp:
                last_reason = "右侧面板指纹与上一只相同（未刷新）"
                stable = 0
                last_thumb = None
                continue
            seen_fps.add(fp)
            cur_thumb = obs.get("detail_thumb")
            is_same = (fp == last_fp)
            if (
                not is_same
                and cur_thumb is not None
                and last_thumb is not None
                and getattr(cur_thumb, "shape", None) == getattr(last_thumb, "shape", None)
            ):
                diff_ratio = float((np.abs(cur_thumb.astype(int) - last_thumb.astype(int)) > 12).mean())
                if diff_ratio < 0.02:
                    is_same = True
            if is_same:
                stable += 1
                if stable >= 2:
                    return fp, {"obs": last_obs, "reason": "ok"}
            else:
                last_fp = fp
                last_thumb = cur_thumb
                stable = 1
                last_reason = f"右侧面板指纹一直在变化（共 {len(seen_fps)} 种指纹）"
        return None, {"obs": last_obs, "reason": last_reason, "unique_fps": len(seen_fps)}

    def _hover_and_wait_panel(
        self,
        win: WindowInfo,
        action: LockAction,
        prev_fp: Optional[str],
        evidence_dir: Optional[Path] = None,
    ) -> str:
        sx, sy = self.cfg.cell_center_screen(
            action.row, action.col, win.client_left, win.client_top, win.client_w, win.client_h
        )
        self.inp.ensure_foreground(win.hwnd)
        self.inp.move_mouse(sx, sy)
        fp, diag1 = self._poll_hover_stable(win, action, sx, sy, prev_fp)
        if fp is not None:
            return fp
        # Retry once via neutral reset, requiring the SAME strict multi-frame non-empty stability check
        self.inp.ensure_foreground(win.hwnd)
        nx, ny = self.cfg.neutral_point_screen(win.client_left, win.client_top, win.client_w, win.client_h)
        self.inp.move_mouse(nx, ny)
        self._safe_sleep(0.2)
        self.inp.ensure_foreground(win.hwnd)
        self.inp.move_mouse(sx, sy)
        fp_retry, diag2 = self._poll_hover_stable(win, action, sx, sy, prev_fp=None)
        if fp_retry is not None:
            return fp_retry
        if evidence_dir is not None:
            self.vis.save_screenshot(win, evidence_dir / f"error_{action.pos_code}_hover_failed.png")
        obs = diag2.get("obs") or diag1.get("obs") or {}
        reason = diag2.get("reason") or diag1.get("reason") or "未知原因"
        raise ScreenerError(
            "HOVER_FAILED",
            f"{action.pos_code} 悬停面板未刷新稳定（原因：{reason}；"
            f"hover_ring={obs.get('hover_ring')}, cyan_pixels={obs.get('cyan_pixels')}, "
            f"details_visible={obs.get('details_visible')}, detail_bright_pixels={obs.get('detail_bright_pixels')}），"
            f"已保存诊断截图 error_{action.pos_code}_hover_failed.png 并安全停止。",
        )

    def _handle_pause_and_resume(
        self,
        exc: EmergencyStopError,
        *,
        on_pause: Optional[Callable[[dict[str, Any]], bool]],
        completed_count: int,
        total_count: int,
        current_action: Optional[LockAction],
        clicks_done: int,
        in_detail: bool,
        resume_countdown_sec: float,
        emit: Callable[[int, int, str], None],
    ) -> Optional[WindowInfo]:
        """Ask caller whether to resume after EmergencyStopError; if yes, countdown without drift guard and rebind window."""
        if on_pause is None:
            raise exc
        reason = str(exc.message if hasattr(exc, "message") else exc)
        should_resume = bool(
            on_pause(
                {
                    "reason": reason,
                    "completed_count": completed_count,
                    "total_count": total_count,
                    "current_pos_code": current_action.pos_code if current_action else "",
                    "current_species": current_action.species_zh if current_action else "",
                    "clicks_done": clicks_done,
                    "in_detail_screen": in_detail,
                }
            )
        )
        if not should_resume:
            return None

        # Briefly wait if F8 is still physically held down
        try:
            from pal_screener.locker.win_input import is_f8_pressed

            waited = 0.0
            while is_f8_pressed() and waited < 2.0:
                self.sleep(0.05)
                waited += 0.05
        except Exception:
            pass

        if resume_countdown_sec > 0:
            emit(
                completed_count,
                total_count,
                f"将在 {resume_countdown_sec:.0f} 秒后继续：请将《幻兽帕鲁》切回前台并松开鼠标...",
            )
            # Use raw self.sleep so user can freely click the game window during countdown
            self.sleep(resume_countdown_sec)

        reset_fn = getattr(self.inp, "reset_emergency", None)
        if callable(reset_fn):
            reset_fn()

        win = self.inp.get_window()
        if win is None:
            raise ScreenerError("WINDOW_NOT_FOUND", "恢复执行时未找到《幻兽帕鲁》窗口。")
        if win.is_minimized:
            raise ScreenerError("WINDOW_MINIMIZED", "《幻兽帕鲁》窗口已最小化，请还原窗口后重试。")
        target_ratio = self.cfg.norm_width / self.cfg.norm_height
        cur_ratio = win.client_w / max(1, win.client_h)
        if abs(cur_ratio - target_ratio) >= 0.03:
            raise ScreenerError(
                "ASPECT_RATIO_MISMATCH",
                f"游戏窗口宽高比不匹配（{win.client_w}×{win.client_h}，期望约 16:10），已安全中止（0次点击）。"
                "说明：搜索、筛选、盒位图与报告导出支持全分辨率；自动加锁功能当前仅适配 16:10 分辨率窗口，16:9 适配将在后续版本更新。",
            )
        bind_fn = getattr(self.inp, "bind_window", None)
        if callable(bind_fn):
            bind_fn(win)
        self.inp.ensure_foreground(win.hwnd)
        self.inp.check_emergency_stop()
        return win

    def run(
        self,
        actions: list[LockAction],
        out_dir: Path | str,
        apply: bool = False,
        countdown_sec: float = 0.0,
        on_progress: Optional[ProgressFn] = None,
        clean_previous_evidence: bool = True,
        post_verify_wait_sec: float = 0.0,
        expected_storage_id: Optional[str] = None,
        on_pause: Optional[Callable[[dict[str, Any]], bool]] = None,
        resume_countdown_sec: float = 3.0,
    ) -> LockRunReport:
        mode = "apply" if apply else "dry_run"
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        evidence_dir = out / "evidence"
        log_path = out / "lock_run_log.json"
        self.last_verified_snapshot = None
        report = LockRunReport(mode=mode, status="running", total_actions=len(actions), clicks_done=0)
        self.last_report = report
        self.last_verified_actions = list(actions)

        def emit(cur: int, total: int, msg: str) -> None:
            if on_progress:
                on_progress(cur, total, msg)

        reset_fn = getattr(self.inp, "reset_emergency", None)
        if callable(reset_fn):
            reset_fn()

        try:
            if countdown_sec > 0:
                emit(0, len(actions), f"将在 {countdown_sec:.0f} 秒后开始（请保持帕鲁终端在前台，按住 F8 或动鼠标可暂停）...")
                try:
                    self._safe_sleep(countdown_sec)
                except EmergencyStopError as esc:
                    resumed_win = self._handle_pause_and_resume(
                        esc,
                        on_pause=on_pause,
                        completed_count=0,
                        total_count=len(actions),
                        current_action=None,
                        clicks_done=0,
                        in_detail=False,
                        resume_countdown_sec=resume_countdown_sec,
                        emit=emit,
                    )
                    if resumed_win is None:
                        raise

            win = self.inp.get_window()
            if win is None:
                raise ScreenerError("WINDOW_NOT_FOUND", "未找到《幻兽帕鲁》窗口。")
            if win.is_minimized:
                raise ScreenerError("WINDOW_MINIMIZED", "《幻兽帕鲁》窗口已最小化，请还原窗口后重试。")
            target_ratio = self.cfg.norm_width / self.cfg.norm_height
            cur_ratio = win.client_w / max(1, win.client_h)
            if abs(cur_ratio - target_ratio) >= 0.03:
                raise ScreenerError(
                    "ASPECT_RATIO_MISMATCH",
                    f"游戏窗口宽高比不匹配（{win.client_w}×{win.client_h}，期望约 16:10），已安全中止。",
                )
            bind_fn = getattr(self.inp, "bind_window", None)
            if callable(bind_fn):
                bind_fn(win)
            self.inp.ensure_foreground(win.hwnd)
            self.inp.check_emergency_stop()

            emit(0, len(actions), "正在执行加锁前存档复核（严格比对实例ID、词条与锁级）...")
            verified_actions, save_mtime_iso = self._verify_and_refresh_actions(
                actions, expected_storage_id=expected_storage_id
            )
            self.last_verified_actions = verified_actions
            report.total_actions = len(verified_actions)

            if apply and clean_previous_evidence:
                clear_evidence_dir(evidence_dir, keep_errors=True)

            probe0 = self.vis.probe_terminal(win)
            cur_box = probe0.get("box")
            if not isinstance(cur_box, int):
                saved_note = self._save_box_unverified_artifacts(win, evidence_dir, "init")
                raise ScreenerError(
                    "BOX_UNVERIFIED",
                    f"无法从当前画面识别帕鲁终端盒号，请确认已打开帕鲁终端（{format_box_diag(probe0)}）{saved_note}。",
                )

            prev_fp: Optional[str] = None
            last_click_completed_iso: Optional[str] = None
            total = len(verified_actions)
            i = 0
            while i < total:
                idx = i + 1
                a = verified_actions[i]
                done_clicks = 0
                actual_lock = a.current_lock
                entered_detail = False
                started_clicking = False

                while True:
                    if apply and a.clicks_needed == 0 and not started_clicking:
                        res = LockActionResult(
                            rank=a.rank,
                            pos_code=a.pos_code,
                            status=a.status,
                            before_lock=a.current_lock,
                            target_lock=a.target_lock,
                            clicks_done=0,
                            note="已达到目标锁等级（或高于目标且受保护），跳过（0次点击）",
                            instance_id=a.instance_id,
                            species_zh=a.species_zh,
                            after_lock=a.current_lock,
                            action_kind=a.action_kind,
                        )
                        report.results.append(res)
                        _write_json_atomic(log_path, report.to_dict())
                        emit(idx, total, f"[{idx}/{total}] {a.pos_code} 已达标，跳过")
                        break

                    if not apply:
                        try:
                            self.inp.check_emergency_stop()
                            emit(idx, total, f"[{idx}/{total}] 前往 {a.pos_code} ({a.species_zh})...")
                            cur_box = self._turn_to_box(win, cur_box, a.box, evidence_dir=evidence_dir)
                            prev_fp = self._hover_and_wait_panel(win, a, prev_fp, evidence_dir=evidence_dir)
                            report.results.append(
                                LockActionResult(
                                    rank=a.rank,
                                    pos_code=a.pos_code,
                                    status="preview_ok",
                                    before_lock=a.current_lock,
                                    target_lock=a.target_lock,
                                    clicks_done=0,
                                    note=f"预演定位成功（如需正式执行，将点击 {a.clicks_needed} 下）",
                                    instance_id=a.instance_id,
                                    species_zh=a.species_zh,
                                    after_lock=a.current_lock,
                                    action_kind=a.action_kind,
                                )
                            )
                            _write_json_atomic(log_path, report.to_dict())
                            break
                        except EmergencyStopError as esc:
                            resumed_win = self._handle_pause_and_resume(
                                esc,
                                on_pause=on_pause,
                                completed_count=len(report.results),
                                total_count=total,
                                current_action=a,
                                clicks_done=report.clicks_done,
                                in_detail=False,
                                resume_countdown_sec=resume_countdown_sec,
                                emit=emit,
                            )
                            if resumed_win is None:
                                raise
                            win = resumed_win
                            t_obs = self.vis.probe_terminal(win)
                            if isinstance(t_obs.get("box"), int):
                                cur_box = t_obs["box"]
                            prev_fp = None
                            continue

                    # Apply mode: press F (if not already inside detail) -> verify live lock level
                    # -> click remaining exact steps -> Tab back
                    try:
                        self.inp.check_emergency_stop()
                        already_in_detail = False
                        if entered_detail:
                            try:
                                already_in_detail = bool(self.vis.probe_detail_lock(win).get("in_detail_screen"))
                            except Exception:
                                already_in_detail = False

                        if not already_in_detail:
                            if entered_detail:
                                # User backed out to terminal during pause; re-verify current box
                                t_obs = self.vis.probe_terminal(win)
                                seen_box = t_obs.get("box")
                                if not isinstance(seen_box, int):
                                    saved_note = self._save_box_unverified_artifacts(win, evidence_dir, f"{a.pos_code}_resume")
                                    raise ScreenerError(
                                        "BOX_UNVERIFIED",
                                        f"恢复执行 {a.pos_code} 时无法识别当前盒号（{format_box_diag(t_obs)}）{saved_note}，已安全中止。",
                                    )
                                cur_box = seen_box
                                prev_fp = None
                            emit(idx, total, f"[{idx}/{total}] 前往 {a.pos_code} ({a.species_zh})...")
                            cur_box = self._turn_to_box(win, cur_box, a.box, evidence_dir=evidence_dir)
                            prev_fp = self._hover_and_wait_panel(win, a, prev_fp, evidence_dir=evidence_dir)
                            self.inp.ensure_foreground(win.hwnd)
                            self.inp.press_key("f", hold_ms=55, settle_ms=self.detail_settle_ms)
                            lock_before = self.vis.probe_detail_lock(win)
                            for _ in range(2):
                                if lock_before.get("in_detail_screen"):
                                    break
                                self._safe_sleep(0.15)
                                lock_before = self.vis.probe_detail_lock(win)
                            if not lock_before.get("in_detail_screen"):
                                self.vis.save_screenshot(win, evidence_dir / f"error_{a.pos_code}_no_detail.png")
                                raise ScreenerError(
                                    "DETAIL_OPEN_FAILED",
                                    f"{a.pos_code} 按 F 后未检测到详情页锁图标，已立即中止。",
                                )
                            entered_detail = True
                        else:
                            lock_before = self.vis.probe_detail_lock(win)

                        live_before = lock_before.get("lock_level")
                        if not started_clicking:
                            if live_before != a.current_lock:
                                self.vis.save_screenshot(win, evidence_dir / f"error_{a.pos_code}_before_mismatch.png")
                                raise ScreenerError(
                                    "LOCK_STATE_MISMATCH",
                                    f"{a.pos_code} 游戏实时锁等级为 {live_before}，与存档记录 {a.current_lock} 不一致（游戏可能尚未保存最新变动），已立即中止（0次点击）。",
                                )
                            self.vis.save_evidence_compact(win, evidence_dir / f"{a.pos_code}_before.jpg")
                        else:
                            if live_before not in (0, 1, 2, 3):
                                self.vis.save_screenshot(win, evidence_dir / f"error_{a.pos_code}_resume_mismatch.png")
                                raise ScreenerError(
                                    "LOCK_STATE_MISMATCH",
                                    f"{a.pos_code} 恢复执行时实时锁等级无法识别（{live_before}），已安全中止。",
                                )
                            live_lv = int(live_before)
                            if live_lv != actual_lock:
                                added = (live_lv - actual_lock) % 4
                                done_clicks += added
                                report.clicks_done += added
                                last_click_completed_iso = datetime.now().astimezone().isoformat(timespec="seconds")
                                actual_lock = live_lv

                        lx, ly = self.cfg.lock_point_screen(win.client_left, win.client_top, win.client_w, win.client_h)

                        if actual_lock == a.target_lock:
                            rem_clicks = 0
                        elif a.exact_target:
                            rem_clicks = (a.target_lock - actual_lock) % 4
                        else:
                            rem_clicks = max(0, a.target_lock - actual_lock)

                        for _step_rem in range(1, rem_clicks + 1):
                            pre_expected = actual_lock
                            expected_level = (actual_lock + 1) % 4
                            live_now = self.vis.probe_detail_lock(win)
                            if not live_now.get("in_detail_screen") or live_now.get("lock_level") != pre_expected:
                                self.vis.save_screenshot(win, evidence_dir / f"error_{a.pos_code}_preclick{done_clicks + 1}.png")
                                raise ScreenerError(
                                    "LOCK_STATE_MISMATCH",
                                    f"{a.pos_code} 第 {done_clicks + 1} 次点击前实时锁等级为 {live_now.get('lock_level')}（期望 {pre_expected}），已立即中止。",
                                )
                            self.inp.ensure_foreground(win.hwnd)
                            self.inp.check_emergency_stop()
                            started_clicking = True
                            self.inp.click_left(lx, ly, hold_ms=45, settle_ms=self.click_settle_ms)
                            done_clicks += 1
                            report.clicks_done += 1
                            last_click_completed_iso = datetime.now().astimezone().isoformat(timespec="seconds")
                            after = self.vis.probe_detail_lock(win)
                            for _ in range(2):
                                if after.get("lock_level") == expected_level:
                                    break
                                self._safe_sleep(0.15)
                                after = self.vis.probe_detail_lock(win)
                            if after.get("lock_level") != expected_level:
                                seen_lv = after.get("lock_level")
                                if seen_lv in (0, 1, 2, 3):
                                    actual_lock = int(seen_lv)
                                self.vis.save_screenshot(win, evidence_dir / f"error_{a.pos_code}_step{done_clicks}.png")
                                raise ScreenerError(
                                    "LOCK_VERIFY_FAILED",
                                    f"{a.pos_code} 第 {done_clicks} 次点击后实际锁等级为 {seen_lv}（期望 {expected_level}），已立即中止（不继续下一只）。",
                                )
                            actual_lock = expected_level
                            self.vis.save_evidence_compact(win, evidence_dir / f"{a.pos_code}_after_{done_clicks}.jpg")

                        self.inp.ensure_foreground(win.hwnd)
                        self.inp.check_emergency_stop()
                        self.inp.press_key("tab", hold_ms=55, settle_ms=self.return_settle_ms)
                        back_obs = self.vis.probe_terminal(win)
                        if back_obs.get("box") != a.box:
                            saved_note = self._save_box_unverified_artifacts(win, evidence_dir, f"{a.pos_code}_after_tab")
                            raise ScreenerError(
                                "BOX_MISMATCH",
                                f"{a.pos_code} 退出详情后未返回第 {a.box} 盒（实际 {back_obs.get('box')}；{format_box_diag(back_obs)}）{saved_note}，已立即停止。",
                            )
                        cur_box = a.box
                        prev_fp = None
                        if a.action_kind == "undo":
                            res_status = "restored"
                            res_note = f"已撤销恢复并通过实时校验（{a.current_lock} -> {a.target_lock}）"
                        elif a.target_lock == 0:
                            res_status = "unlocked"
                            res_note = f"已退锁并通过实时校验（{a.current_lock} -> 0）"
                        elif a.target_lock < a.current_lock:
                            res_status = "downgraded"
                            res_note = f"已降档并通过实时校验（{a.current_lock} -> {a.target_lock}）"
                        else:
                            res_status = "locked"
                            res_note = f"已加锁并通过实时锁等级校验（{a.current_lock} -> {a.target_lock}）"
                        report.results.append(
                            LockActionResult(
                                rank=a.rank,
                                pos_code=a.pos_code,
                                status=res_status,
                                before_lock=a.current_lock,
                                target_lock=a.target_lock,
                                clicks_done=done_clicks,
                                note=res_note,
                                instance_id=a.instance_id,
                                species_zh=a.species_zh,
                                after_lock=a.target_lock,
                                action_kind=a.action_kind,
                            )
                        )
                        _write_json_atomic(log_path, report.to_dict())
                        break
                    except EmergencyStopError as esc:
                        # Check if a click landed right before emergency drift triggered during settle_ms
                        if started_clicking and entered_detail:
                            try:
                                probe_after = self.vis.probe_detail_lock(win)
                                p_lv = probe_after.get("lock_level")
                                if probe_after.get("in_detail_screen") and p_lv in (0, 1, 2, 3) and int(p_lv) != actual_lock:
                                    added = (int(p_lv) - actual_lock) % 4
                                    done_clicks += added
                                    report.clicks_done += added
                                    last_click_completed_iso = datetime.now().astimezone().isoformat(timespec="seconds")
                                    actual_lock = int(p_lv)
                            except Exception:
                                pass
                        if on_pause is None:
                            if done_clicks > 0:
                                report.results.append(
                                    LockActionResult(
                                        rank=a.rank,
                                        pos_code=a.pos_code,
                                        status="partial_aborted",
                                        before_lock=a.current_lock,
                                        target_lock=a.target_lock,
                                        clicks_done=done_clicks,
                                        note=f"中途急停（已从 {a.current_lock} 变更为 {actual_lock}）",
                                        instance_id=a.instance_id,
                                        species_zh=a.species_zh,
                                        after_lock=actual_lock,
                                        action_kind=a.action_kind,
                                    )
                                )
                            raise
                        resumed_win = self._handle_pause_and_resume(
                            esc,
                            on_pause=on_pause,
                            completed_count=len(report.results),
                            total_count=total,
                            current_action=a,
                            clicks_done=report.clicks_done,
                            in_detail=entered_detail,
                            resume_countdown_sec=resume_countdown_sec,
                            emit=emit,
                        )
                        if resumed_win is not None:
                            win = resumed_win
                            continue
                        if done_clicks > 0:
                            report.results.append(
                                LockActionResult(
                                    rank=a.rank,
                                    pos_code=a.pos_code,
                                    status="partial_aborted",
                                    before_lock=a.current_lock,
                                    target_lock=a.target_lock,
                                    clicks_done=done_clicks,
                                    note=f"中途取消（已从 {a.current_lock} 变更为 {actual_lock}）",
                                    instance_id=a.instance_id,
                                    species_zh=a.species_zh,
                                    after_lock=actual_lock,
                                    action_kind=a.action_kind,
                                )
                            )
                        raise
                    except Exception:
                        if done_clicks > 0:
                            report.results.append(
                                LockActionResult(
                                    rank=a.rank,
                                    pos_code=a.pos_code,
                                    status="partial_aborted",
                                    before_lock=a.current_lock,
                                    target_lock=a.target_lock,
                                    clicks_done=done_clicks,
                                    note=f"中途中断（已从 {a.current_lock} 变更为 {actual_lock}）",
                                    instance_id=a.instance_id,
                                    species_zh=a.species_zh,
                                    after_lock=actual_lock,
                                    action_kind=a.action_kind,
                                )
                            )
                        raise
                i += 1

            # All click actions finished: immediately disarm mouse-drift emergency stop!
            if callable(reset_fn):
                reset_fn()

            if apply and self.save_loader is not None and report.clicks_done > 0 and post_verify_wait_sec > 0:
                emit(total, total, "全部点击已完成，可自由移动鼠标，正在等待游戏自动存档复核...")
                verification, refreshed_snap = verify_lock_results_against_save(
                    verified_actions,
                    save_loader=self.save_loader,
                    pre_lock_mtime_iso=save_mtime_iso,
                    min_save_mtime_iso=last_click_completed_iso,
                    wait_timeout_sec=post_verify_wait_sec,
                    sleep_fn=self.sleep,
                    on_progress=lambda m: emit(total, total, m),
                )
                report.post_save_verification = verification
                self.last_verified_snapshot = refreshed_snap
                report.status = str(verification.get("status") or "complete")
                _write_json_atomic(log_path, report.to_dict())
                emit(total, total, verification.get("message", f"完成！共点击 {report.clicks_done} 次。"))
            else:
                report.status = "complete"
                _write_json_atomic(log_path, report.to_dict())
                emit(total, total, f"完成！模式={mode}，共点击 {report.clicks_done} 次。")
            return report
        except Exception as exc:
            report.status = "aborted"
            report.error = str(exc)
            try:
                _write_json_atomic(log_path, report.to_dict())
            except Exception:
                pass
            emit(len(report.results), report.total_actions, f"已中止：{exc}")
            raise


def run_box_sweep_check(
    input_driver: InputDriver,
    vision_driver: VisionDriver,
    out_dir: Path | str,
    cfg: Optional[CalibrationConfig] = None,
    countdown_sec: float = 3.0,
    save_all_crops: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Optional[ProgressFn] = None,
) -> dict[str, Any]:
    """Read-only sweep across all 1..32 Palboxes to verify 100% box-number recognition.

    Never presses F or clicks anything. Stops cleanly if F8 or mouse drift triggers.
    """
    c = cfg or load_calibration()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    crops_dir = out / "crops"
    err_dir = out / "evidence"
    report_path = out / "box_sweep_report.json"

    def emit(cur: int, total: int, msg: str) -> None:
        if on_progress:
            on_progress(cur, total, msg)

    def _safe_sleep(sec: float) -> None:
        safe_fn = getattr(input_driver, "safe_sleep", None)
        if callable(safe_fn):
            safe_fn(sec)
        else:
            sleep_fn(sec)

    reset_fn = getattr(input_driver, "reset_emergency", None)
    if callable(reset_fn):
        reset_fn()

    total_boxes = c.total_boxes
    items: list[dict[str, Any]] = []
    status = "complete"
    error_msg = ""
    start_box: Optional[int] = None

    try:
        if countdown_sec > 0:
            emit(0, total_boxes, f"1～{total_boxes} 盒只读自检将在 {countdown_sec:.0f} 秒后开始，请切回帕鲁终端（按 F8 或动鼠标可中止）...")
            _safe_sleep(countdown_sec)

        win = input_driver.get_window()
        if win is None:
            raise ScreenerError("WINDOW_NOT_FOUND", "未找到《幻兽帕鲁》窗口。")
        if win.is_minimized:
            raise ScreenerError("WINDOW_MINIMIZED", "《幻兽帕鲁》窗口处于最小化状态，请还原后重试。")
        target_ratio = c.norm_width / c.norm_height
        cur_ratio = win.client_w / max(1, win.client_h)
        if abs(cur_ratio - target_ratio) >= 0.03:
            raise ScreenerError(
                "ASPECT_RATIO_MISMATCH",
                f"窗口宽高比不匹配（{win.client_w}×{win.client_h}，期望约 16:10），已停止自检。"
                "说明：搜索、筛选、盒位图与报告导出支持全分辨率；自动加锁与盒号自检当前仅适配 16:10 分辨率窗口，16:9 适配将在后续版本更新。",
            )
        bind_fn = getattr(input_driver, "bind_window", None)
        if callable(bind_fn):
            bind_fn(win)
        input_driver.ensure_foreground(win.hwnd)
        input_driver.check_emergency_stop()

        nx, ny = c.neutral_point_screen(win.client_left, win.client_top, win.client_w, win.client_h)
        input_driver.move_mouse(nx, ny)
        _safe_sleep(0.15)

        crop_fn = getattr(vision_driver, "save_box_crop", None)

        for step in range(1, total_boxes + 1):
            input_driver.ensure_foreground(win.hwnd)
            input_driver.check_emergency_stop()
            if step > 1:
                input_driver.press_key("e", hold_ms=55, settle_ms=300)

            obs = vision_driver.probe_terminal(win)
            for _p in range(2):
                if isinstance(obs.get("box"), int):
                    break
                _safe_sleep(0.12)
                obs = vision_driver.probe_terminal(win)

            det = obs.get("box")
            if step == 1:
                start_box = det if isinstance(det, int) else (
                    obs.get("best_candidate") if isinstance(obs.get("best_candidate"), int) else 1
                )
            expected = ((start_box - 1 + (step - 1)) % total_boxes) + 1
            ok = (det == expected)

            saved_crop = ""
            saved_full = ""
            if callable(crop_fn) and (save_all_crops or not ok):
                cp = crops_dir / f"sweep_box_{expected:02d}.png"
                try:
                    crop_fn(win, cp)
                    saved_crop = str(cp)
                except Exception:
                    pass
            if not ok:
                fp = err_dir / f"error_sweep_exp{expected:02d}_box_unverified.png"
                try:
                    vision_driver.save_screenshot(win, fp)
                    saved_full = str(fp)
                except Exception:
                    pass
                if callable(crop_fn):
                    ecp = err_dir / f"error_sweep_exp{expected:02d}_box_crop.png"
                    try:
                        crop_fn(win, ecp)
                        saved_crop = saved_crop or str(ecp)
                    except Exception:
                        pass

            rec = {
                "step": step,
                "expected_box": expected,
                "detected_box": det,
                "ok": ok,
                "best_candidate": obs.get("best_candidate"),
                "best_score": obs.get("best_score"),
                "second_candidate": obs.get("second_candidate"),
                "second_score": obs.get("second_score"),
                "margin": obs.get("margin"),
                "has_second_digit": obs.get("has_second_digit"),
                "tens_score": obs.get("tens_score"),
                "ones_score": obs.get("ones_score"),
                "best_shift": obs.get("best_shift"),
                "source": obs.get("source"),
                "saved_crop": saved_crop,
                "saved_full": saved_full,
            }
            items.append(rec)
            mark = "OK" if ok else "FAIL"
            emit(
                step,
                total_boxes,
                f"[{step}/{total_boxes}] 期望第 {expected} 盒 -> 识别 {det} ({mark}) | 分值={obs.get('best_score')} 分差={obs.get('margin')}",
            )
    except Exception as exc:
        status = "aborted"
        error_msg = str(exc)

    passed = sum(1 for x in items if x["ok"])
    failures = [x for x in items if not x["ok"]]
    margins = [(float(x["margin"]), int(x["expected_box"])) for x in items if x.get("margin") is not None]
    min_margin, min_margin_box = min(margins) if margins else (0.0, None)
    summary = {
        "status": status,
        "error": error_msg,
        "start_box": start_box,
        "total": len(items),
        "target_total": total_boxes,
        "passed": passed,
        "failed": len(failures),
        "min_margin": round(min_margin, 4),
        "min_margin_box": min_margin_box,
        "report_path": str(report_path),
        "crops_dir": str(crops_dir),
        "failures": failures,
        "items": items,
    }
    _write_json_atomic(report_path, summary)
    return summary
