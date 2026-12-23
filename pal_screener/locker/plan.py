"""Option 2 lock-plan builder (supports grouped/tiered Main vs Reserve locks).

Live SendInput auto-clicking + pixel verification runs via pal_screener.locker.runner.
"""
from __future__ import annotations

from typing import Optional

from pal_screener.models import LockAction, PalRecord, RankedPal, ScreenerError, Snapshot
from pal_screener.storage.lock_history import LockBatchRecord, ManagedLedger


def cycle_clicks(current_lock: int, target_lock: int) -> int:
    """Return exact click count in the verified 0 -> 1 -> 2 -> 3 -> 0 cycle."""
    if current_lock not in (0, 1, 2, 3) or target_lock not in (0, 1, 2, 3):
        raise ScreenerError(
            "INVALID_LOCK_LEVEL",
            f"锁等级必须在 0..3 范围内，收到: current={current_lock}, target={target_lock}",
        )
    return (target_lock - current_lock) % 4


def build_lock_plan(
    selected: list[RankedPal],
    target_lock: Optional[int] = None,
    main_target_lock: Optional[int] = None,
    reserve_target_lock: Optional[int] = None,
) -> list[LockAction]:
    for label, lv in (
        ("target_lock", target_lock),
        ("main_target_lock", main_target_lock),
        ("reserve_target_lock", reserve_target_lock),
    ):
        if lv is not None and lv not in (1, 2, 3):
            raise ScreenerError("INVALID_TARGET_LOCK", f"{label} 必须为 1、2、3 或 None，收到: {lv}")

    actions: list[LockAction] = []
    for item in selected:
        if item.group == "主力" and main_target_lock is not None:
            resolved_target: Optional[int] = main_target_lock
        elif item.group == "预备队" and reserve_target_lock is not None:
            resolved_target = reserve_target_lock
        else:
            resolved_target = target_lock

        if resolved_target is None:
            item.target_lock = None
            item.clicks_needed = 0
            continue

        p = item.pal
        cur = int(p.favorite_level)
        if cur == resolved_target:
            clicks = 0
            status = "already_at_target"
        elif cur > resolved_target:
            clicks = 0
            status = "already_higher"
        else:
            clicks = resolved_target - cur
            status = "to_lock"

        item.target_lock = resolved_target
        item.clicks_needed = clicks

        actions.append(
            LockAction(
                rank=item.rank,
                group=item.group,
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
                current_lock=cur,
                target_lock=resolved_target,
                clicks_needed=clicks,
                status=status,
                passive_ids=[ps.id for ps in p.passives],
            )
        )
    # Sort execution order by box/row/col to minimize page turns
    actions.sort(key=lambda a: (a.box, a.row, a.col))
    return actions


def build_sync_lock_plan(
    selected: list[RankedPal],
    all_snapshot_pals: list[PalRecord],
    ledger: Optional[ManagedLedger],
    *,
    target_lock: Optional[int] = None,
    main_target_lock: Optional[int] = None,
    reserve_target_lock: Optional[int] = None,
    scope_boxes: Optional[set[int]] = None,
) -> tuple[list[LockAction], list[str]]:
    """Build Strategy A ledger-based differential lock plan (upgrades, downgrades, and dropped unlocks)."""
    for label, lv in (
        ("target_lock", target_lock),
        ("main_target_lock", main_target_lock),
        ("reserve_target_lock", reserve_target_lock),
    ):
        if lv is not None and lv not in (1, 2, 3):
            raise ScreenerError("INVALID_TARGET_LOCK", f"{label} 必须为 1、2、3 或 None，收到: {lv}")

    managed_entries = ledger.entries if ledger is not None else {}
    sync_notes: list[str] = []
    actions: list[LockAction] = []
    selected_ids: set[str] = set()

    for item in selected:
        if item.group == "主力" and main_target_lock is not None:
            resolved_target: Optional[int] = main_target_lock
        elif item.group == "预备队" and reserve_target_lock is not None:
            resolved_target = reserve_target_lock
        else:
            resolved_target = target_lock

        if resolved_target is None:
            item.target_lock = None
            item.clicks_needed = 0
            continue

        p = item.pal
        selected_ids.add(p.instance_id)
        cur = int(p.favorite_level)
        entry = managed_entries.get(p.instance_id)

        if entry is not None:
            if cur == resolved_target:
                clicks = 0
                status = "already_at_target"
                exact_target = True
                action_kind = "lock"
                note = "台账内已达目标锁"
            elif cur > resolved_target:
                if cur != entry.managed_lock:
                    clicks = 0
                    status = "already_higher"
                    exact_target = False
                    action_kind = "lock"
                    note = f"已被手动改为 {cur} 级（台账记录 {entry.managed_lock} 级），跳过降级"
                    sync_notes.append(
                        f"{p.pos_code} ({p.species_zh}) {note}"
                    )
                else:
                    clicks = cycle_clicks(cur, resolved_target)
                    status = "to_downgrade"
                    exact_target = True
                    action_kind = "downgrade"
                    note = f"排名变动降档（{cur} -> {resolved_target}）"
            else:
                clicks = cycle_clicks(cur, resolved_target)
                status = "to_lock"
                exact_target = True
                action_kind = "lock"
                note = f"排名变动升档（{cur} -> {resolved_target}）"
        else:
            if cur == resolved_target:
                clicks = 0
                status = "already_at_target"
                exact_target = False
                action_kind = "lock"
                note = "已达目标锁"
            elif cur > resolved_target:
                clicks = 0
                status = "already_higher"
                exact_target = False
                action_kind = "lock"
                note = f"已有更高手动锁（{cur} 级），跳过保护"
            else:
                clicks = resolved_target - cur
                status = "to_lock"
                exact_target = False
                action_kind = "lock"
                note = f"新入选加锁（{cur} -> {resolved_target}）"

        item.target_lock = resolved_target
        item.clicks_needed = clicks

        actions.append(
            LockAction(
                rank=item.rank,
                group=item.group,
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
                current_lock=cur,
                target_lock=resolved_target,
                clicks_needed=clicks,
                status=status,
                passive_ids=[ps.id for ps in p.passives],
                exact_target=exact_target,
                action_kind=action_kind,
                note=note,
            )
        )

    # Dropped managed Pals: return ONLY Strategy A ledger entries to their original_lock
    by_id = {p.instance_id: p for p in all_snapshot_pals}
    for inst_id, entry in managed_entries.items():
        if inst_id in selected_ids:
            continue
        pal = by_id.get(inst_id)
        if pal is None:
            sync_notes.append(
                f"{entry.last_pos_code} ({entry.species_zh}) 已不在帕鲁终端中（可能在队伍/据点或已分解），跳过退锁"
            )
            continue
        if scope_boxes is not None and pal.box not in scope_boxes:
            sync_notes.append(
                f"{pal.pos_code} ({pal.species_zh}) 已移出本次筛选盒范围，跳过退锁以防误伤"
            )
            continue
        cur_lv = int(pal.favorite_level)
        if cur_lv == entry.original_lock:
            continue
        if cur_lv != entry.managed_lock:
            sync_notes.append(
                f"{pal.pos_code} ({pal.species_zh}) 锁级已被手动改为 {cur_lv}（台账记录 {entry.managed_lock}），跳过退锁以防误伤"
            )
            continue
        tgt = int(entry.original_lock)
        clicks = cycle_clicks(cur_lv, tgt)
        is_unlock = tgt == 0
        actions.append(
            LockAction(
                rank=0,
                group="落选退锁",
                box=pal.box,
                row=pal.row,
                col=pal.col,
                pos_code=pal.pos_code,
                instance_id=pal.instance_id,
                species_zh=pal.species_zh,
                is_alpha=pal.is_alpha,
                hp_iv=pal.hp_iv,
                atk_iv=pal.atk_iv,
                def_iv=pal.def_iv,
                current_lock=cur_lv,
                target_lock=tgt,
                clicks_needed=clicks,
                status="to_unlock" if is_unlock else "to_downgrade",
                passive_ids=[ps.id for ps in pal.passives],
                exact_target=True,
                action_kind="unlock" if is_unlock else "downgrade",
                note="本次未入选，退回入账前锁级",
            )
        )

    actions.sort(key=lambda a: (a.box, a.row, a.col))
    return actions, sync_notes


def build_undo_plan(batch: LockBatchRecord, snapshot: Snapshot) -> tuple[list[LockAction], list[str]]:
    """Build an exact reverse LockAction plan for a previously executed batch against a fresh snapshot."""
    if snapshot.meta.anomalies:
        raise ScreenerError(
            "SAVE_ANOMALY",
            f"存档存在 {len(snapshot.meta.anomalies)} 处数据异常，已禁止撤销操作（0次点击）。",
        )
    if (
        batch.storage_container_id
        and snapshot.meta.storage_container_id
        and batch.storage_container_id != snapshot.meta.storage_container_id
    ):
        raise ScreenerError(
            "WORLD_MISMATCH",
            "当前存档世界/玩家容器与该历史批次不一致，已禁止撤销操作（0次点击）。",
        )

    by_id = {p.instance_id: p for p in snapshot.pals}
    actions: list[LockAction] = []
    notes: list[str] = []

    for item in batch.items:
        if item.clicks_done <= 0 or item.after_lock == item.before_lock:
            continue
        pal = by_id.get(item.instance_id)
        if pal is None:
            notes.append(f"{item.pos_code} ({item.species_zh}) 已不在终端中，跳过撤销")
            continue
        cur_lv = int(pal.favorite_level)
        if cur_lv == item.before_lock:
            notes.append(f"{pal.pos_code} ({pal.species_zh}) 当前已是操作前锁级（{item.before_lock}），无需撤销")
            continue
        if cur_lv != item.after_lock:
            notes.append(
                f"{pal.pos_code} ({pal.species_zh}) 当前锁级为 {cur_lv}，与该批次结果（{item.after_lock}）不一致，可能游戏尚未自动保存或已被手动修改，跳过撤销"
            )
            continue
        clicks = cycle_clicks(item.after_lock, item.before_lock)
        actions.append(
            LockAction(
                rank=0,
                group="撤销恢复",
                box=pal.box,
                row=pal.row,
                col=pal.col,
                pos_code=pal.pos_code,
                instance_id=pal.instance_id,
                species_zh=pal.species_zh,
                is_alpha=pal.is_alpha,
                hp_iv=pal.hp_iv,
                atk_iv=pal.atk_iv,
                def_iv=pal.def_iv,
                current_lock=item.after_lock,
                target_lock=item.before_lock,
                clicks_needed=clicks,
                status="to_restore",
                passive_ids=[ps.id for ps in pal.passives],
                exact_target=True,
                action_kind="undo",
                note=f"恢复批次 {batch.batch_id} 前状态（{item.after_lock} -> {item.before_lock}）",
            )
        )

    actions.sort(key=lambda a: (a.box, a.row, a.col))
    return actions, notes
