from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from pal_screener.engine.screener import screen_snapshot
from pal_screener.models import FilterSpec, ScreenerError, Snapshot
from pal_screener.reports.exporter import export_result
from pal_screener.sources.save_source import SaveFileSource
from pal_screener.storage.cache import DEFAULT_CACHE_PATH, load_snapshot, save_snapshot
from pal_screener.storage.lock_history import DEFAULT_HISTORY_PATH, LockHistoryStore


def parse_box_range(expr: Optional[str]) -> Optional[list[int]]:
    if expr is None or not str(expr).strip():
        return None
    out: set[int] = set()
    for part in str(expr).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            a, b = int(a_s.strip()), int(b_s.strip())
            if a < 1 or b < a:
                raise ScreenerError("INVALID_BOX_RANGE", f"非法盒号范围: {part}")
            out.update(range(a, b + 1))
        else:
            b = int(part)
            if b < 1:
                raise ScreenerError("INVALID_BOX_RANGE", f"非法盒号: {part}")
            out.add(b)
    return sorted(out)


def _get_snapshot(args: argparse.Namespace) -> Snapshot:
    cache_path = Path(args.cache) if getattr(args, "cache", None) else DEFAULT_CACHE_PATH
    if getattr(args, "snapshot_level", None) and getattr(args, "snapshot_player", None):
        src = SaveFileSource(
            use_existing_snapshot=True,
            snapshot_level_path=args.snapshot_level,
            snapshot_player_path=args.snapshot_player,
        )
        snap = src.load_snapshot()
        save_snapshot(snap, cache_path)
        return snap

    if getattr(args, "save_dir", None):
        src = SaveFileSource(world_dir=args.save_dir)
        snap = src.load_snapshot()
        save_snapshot(snap, cache_path)
        return snap

    if getattr(args, "refresh", False) or not cache_path.exists():
        src = SaveFileSource()
        snap = src.load_snapshot()
        save_snapshot(snap, cache_path)
        return snap

    return load_snapshot(cache_path)


def _build_spec(args: argparse.Namespace) -> FilterSpec:
    if args.spec:
        data = json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
        spec = FilterSpec.from_dict(data)
    else:
        spec = FilterSpec()

    if args.boxes is not None:
        spec.boxes = parse_box_range(args.boxes)
    if args.species is not None:
        spec.species = args.species.strip() or None
    if args.min_hp is not None:
        spec.min_hp = args.min_hp
    if args.min_atk is not None:
        spec.min_atk = args.min_atk
    if args.min_def is not None:
        spec.min_def = args.min_def
    if args.require_trait is not None:
        spec.required_traits = [t.strip() for t in args.require_trait if t.strip()]
    if args.any_trait is not None:
        spec.any_traits = [t.strip() for t in args.any_trait if t.strip()]
    if args.trait_match is not None:
        spec.trait_match = args.trait_match
    if args.exclude_trait is not None:
        spec.excluded_traits = [t.strip() for t in args.exclude_trait if t.strip()]
    if args.alpha_only:
        spec.alpha_only = True
    if args.alpha_priority:
        spec.alpha_priority = True
    if args.alpha_strict_first:
        spec.alpha_strict_first = True
    if args.exclude_favorited:
        spec.exclude_favorited = True
    if args.max_lock is not None:
        spec.max_favorite_level = args.max_lock
    if args.limit is not None:
        spec.limit = args.limit
    if args.main is not None:
        spec.main_count = args.main
    if args.reserve is not None:
        spec.reserve_cutoff = args.reserve
    if args.score_mode is not None:
        spec.score_mode = args.score_mode
    if args.weight_hp is not None or args.weight_atk is not None or args.weight_def is not None:
        spec.weights = {
            "hp": args.weight_hp if args.weight_hp is not None else spec.weights.get("hp", 0.25),
            "atk": args.weight_atk if args.weight_atk is not None else spec.weights.get("atk", 0.5),
            "def": args.weight_def if args.weight_def is not None else spec.weights.get("def", 0.25),
        }
    if args.flag_rainbow_except is not None:
        spec.flag_rainbow_except = [t.strip() for t in args.flag_rainbow_except if t.strip()]
    if args.target_lock is not None:
        spec.target_lock = args.target_lock
    if args.main_lock is not None:
        spec.main_target_lock = args.main_lock
    if args.reserve_lock is not None:
        spec.reserve_target_lock = args.reserve_lock
    return spec


def _add_source_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--save-dir", help="指定存档世界目录（默认自动查找最新存档）")
    p.add_argument("--snapshot-level", help="直接使用已复制的 Level.sav 副本")
    p.add_argument("--snapshot-player", help="直接使用已复制的 player.sav 副本")
    p.add_argument("--cache", help=f"快照缓存路径（默认 {DEFAULT_CACHE_PATH}）")


def main(argv: Optional[list[str]] = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    if not effective_argv:
        from pal_screener.gui import run_gui
        run_gui()
        return 0

    parser = argparse.ArgumentParser(prog="pal_screener", description="《幻兽帕鲁》只读存档批量筛选工具（零大模型）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="只读读取存档并刷新本地快照缓存")
    _add_source_args(p_scan)
    p_scan.set_defaults(refresh=True)

    p_screen = sub.add_parser("screen", help="按条件筛选、排名并导出报告")
    _add_source_args(p_screen)
    p_screen.add_argument("--refresh", action="store_true", help="重新从原存档只读复制并解析")
    p_screen.add_argument("--spec", help="FilterSpec JSON 配置文件路径")
    p_screen.add_argument("--boxes", help="盒号范围，如 3-10 或 1,3,5-8")
    p_screen.add_argument("--species", help="帕鲁中文名/别名/内部ID，如 贝菈露洁")
    p_screen.add_argument("--min-hp", type=int)
    p_screen.add_argument("--min-atk", type=int)
    p_screen.add_argument("--min-def", type=int)
    p_screen.add_argument("--require-trait", action="append", help="必选词条，必须全部满足（可重复指定）")
    p_screen.add_argument("--any-trait", action="append", help="任选词条，至少满足其中 1 个（可重复指定）")
    p_screen.add_argument("--trait-match", choices=("all", "any"))
    p_screen.add_argument("--exclude-trait", action="append", help="排除词条（可重复指定）")
    p_screen.add_argument("--alpha-only", action="store_true", help="只要首领个体")
    p_screen.add_argument("--alpha-priority", action="store_true", help="同分时首领优先")
    p_screen.add_argument("--alpha-strict-first", action="store_true", help="首领严格排在普通个体之前")
    p_screen.add_argument("--exclude-favorited", action="store_true", help="排除已加锁帕鲁")
    p_screen.add_argument("--max-lock", type=int, help="允许的最大当前锁等级（0~3）")
    p_screen.add_argument(
        "--score-mode",
        choices=("none", "sum", "weighted"),
        help="评分模式：none=不启用权重（按盒位顺序），sum=纯看三维总和，weighted=加权评分",
    )
    p_screen.add_argument("--weight-hp", type=float)
    p_screen.add_argument("--weight-atk", type=float)
    p_screen.add_argument("--weight-def", type=float)
    p_screen.add_argument("--limit", type=int, help="最多筛选多少只")
    p_screen.add_argument("--main", type=int, help="主力数量")
    p_screen.add_argument("--reserve", type=int, help="预备队截止名次")
    p_screen.add_argument("--flag-rainbow-except", action="append", help="彩色词条额外标记时排除的词条（可重复指定）")
    p_screen.add_argument("--target-lock", type=int, choices=(1, 2, 3), help="默认目标锁等级（未按主力/预备分组时使用）")
    p_screen.add_argument("--main-lock", type=int, choices=(1, 2, 3), help="主力目标锁等级（如 2 表示二级锁点2下）")
    p_screen.add_argument("--reserve-lock", type=int, choices=(1, 2, 3), help="预备队目标锁等级（如 1 表示一级锁点1下）")
    p_screen.add_argument("--sync-ledger", help="策略 A：启用指定台账组的重排差量同步（退旧锁/改档）")
    p_screen.add_argument("--history", default=str(DEFAULT_HISTORY_PATH), help=f"操作台账文件路径（默认 {DEFAULT_HISTORY_PATH}）")
    p_screen.add_argument("--out", default="output/latest", help="报告输出目录")

    p_cal = sub.add_parser("calibrate", help="只读检测游戏窗口并保存校准预览图（不发任何键鼠）")
    p_cal.add_argument("--out", default="output/calibration_check.png", help="校准预览图保存路径")

    p_sweep = sub.add_parser("check-boxes", help="只读遍历 1～32 号盒，检查盒号识别准确率与分差")
    p_sweep.add_argument("--out", default="output/box_sweep", help="自检报告与裁剪小图输出目录")
    p_sweep.add_argument("--countdown", type=float, default=3.0, help="开始前倒计时秒数")
    p_sweep.add_argument("--no-crops", action="store_true", help="仅在失败盒保存裁剪图，不保存全部 32 盒小图")

    p_lock = sub.add_parser("lock", help="方案二：仅针对入选名单执行预演定位或自动加锁（默认仅预演）")
    p_lock.add_argument("--plan", required=True, help="由 screen 导出的 lock_plan.json")
    mode_grp = p_lock.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", default=True, help="仅预演定位，不按F、不点击锁（默认）")
    mode_grp.add_argument("--apply", action="store_true", help="正式点击加锁（需游戏前台并提前确认）")
    p_lock.add_argument("--ledger", help="覆盖记录使用的台账组名称")
    p_lock.add_argument("--history", default=str(DEFAULT_HISTORY_PATH), help=f"操作台账文件路径（默认 {DEFAULT_HISTORY_PATH}）")
    p_lock.add_argument("--no-history", action="store_true", help="本次执行不写入台账与撤销历史")
    p_lock.add_argument("--out", default="output/lock_run", help="执行日志与核验图输出目录")
    p_lock.add_argument("--countdown", type=float, default=3.0, help="开始前倒计时秒数")
    p_lock.add_argument("--verify-wait", type=float, default=38.0, help="正式加锁后等待新自动存档回读验真的最长秒数（0 表示跳过）")

    p_undo = sub.add_parser("undo", help="撤销最近一次（或指定批次）自动加锁/退锁操作")
    _add_source_args(p_undo)
    p_undo.add_argument("--batch-id", help="指定要撤销的历史批次 ID（默认最新未撤销批次）")
    p_undo.add_argument("--history", default=str(DEFAULT_HISTORY_PATH), help=f"操作台账文件路径（默认 {DEFAULT_HISTORY_PATH}）")
    undo_mode = p_undo.add_mutually_exclusive_group()
    undo_mode.add_argument("--dry-run", action="store_true", default=True, help="仅生成并展示撤销预演计划（默认）")
    undo_mode.add_argument("--apply", action="store_true", help="正式执行撤销点击并回滚台账")
    p_undo.add_argument("--out", default="output/lock_undo", help="执行日志与核验图输出目录")
    p_undo.add_argument("--countdown", type=float, default=3.0, help="开始前倒计时秒数")
    p_undo.add_argument("--verify-wait", type=float, default=38.0, help="撤销后等待新自动存档回读验真的最长秒数")

    p_clean = sub.add_parser("clean-evidence", help="清理 output 目录中累积的核验截图与校准预览图")
    p_clean.add_argument("--out-root", default="output", help="输出根目录（默认 output）")

    sub.add_parser("gui", help="启动独立桌面图形界面")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "gui":
            from pal_screener.gui import run_gui
            run_gui()
            return 0

        if args.cmd == "scan":
            snap = _get_snapshot(args)
            print(json.dumps(snap.meta.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "calibrate":
            from pal_screener.locker.vision import calibrate_live
            report = calibrate_live(args.out)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "check-boxes":
            from pal_screener.locker.runner import run_box_sweep_check
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            rep = run_box_sweep_check(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                out_dir=args.out,
                countdown_sec=args.countdown,
                save_all_crops=not args.no_crops,
                on_progress=lambda _c, _t, msg: print(msg),
            )
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if (rep["status"] == "complete" and rep["failed"] == 0) else 2

        if args.cmd == "clean-evidence":
            from pal_screener.locker.vision import scan_evidence_stats
            count, _total_bytes, paths = scan_evidence_stats(Path(args.out_root))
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
            print(json.dumps({
                "found_files": count,
                "removed_files": removed,
                "freed_bytes": freed,
                "freed_mb": round(freed / (1024 * 1024), 2),
            }, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "lock":
            from pal_screener.locker.runner import LockRunner, load_lock_plan_actions
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            plan_raw = json.loads(Path(args.plan).read_text(encoding="utf-8"))
            actions = load_lock_plan_actions(args.plan)
            apply_mode = bool(args.apply)
            expected_cid = str(plan_raw.get("storage_container_id") or "").strip()
            world_label = str(plan_raw.get("world_label") or "").strip()
            ledger_key = (args.ledger or plan_raw.get("ledger_key") or "默认台账").strip()
            has_sync_action = any(a.exact_target or a.action_kind in ("unlock", "downgrade") for a in actions)
            runner = LockRunner(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                save_loader=lambda: SaveFileSource().load_snapshot(),
            )
            try:
                rep = runner.run(
                    actions,
                    out_dir=args.out,
                    apply=apply_mode,
                    countdown_sec=args.countdown,
                    on_progress=lambda c, t, msg: print(f"[{c}/{t}] {msg}"),
                    post_verify_wait_sec=args.verify_wait if apply_mode else 0.0,
                    expected_storage_id=expected_cid or None,
                )
            finally:
                if (
                    apply_mode
                    and not args.no_history
                    and runner.last_report is not None
                    and runner.last_report.clicks_done > 0
                ):
                    store = LockHistoryStore.load(args.history)
                    store.record_forward_run(
                        storage_container_id=expected_cid,
                        world_label=world_label,
                        ledger_key=ledger_key,
                        ledger_label=ledger_key,
                        batch_type="sync" if has_sync_action else "apply",
                        report=runner.last_report,
                        actions=runner.last_verified_actions,
                    )
                    store.save()
            print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
            return 2 if rep.status == "mismatch" else 0

        if args.cmd == "undo":
            from pal_screener.locker.plan import build_undo_plan
            from pal_screener.locker.runner import LockRunner
            from pal_screener.locker.vision import LocalVisionDriver
            from pal_screener.locker.win_input import WinInputDriver

            # Always read fresh snapshot for undo unless explicit snapshot/cache path provided
            if args.snapshot_level and args.snapshot_player:
                snap = SaveFileSource(
                    use_existing_snapshot=True,
                    snapshot_level_path=args.snapshot_level,
                    snapshot_player_path=args.snapshot_player,
                ).load_snapshot()
            elif args.save_dir:
                snap = SaveFileSource(world_dir=args.save_dir).load_snapshot()
            else:
                snap = SaveFileSource().load_snapshot()

            store = LockHistoryStore.load(args.history)
            batch = (
                store.get_batch(args.batch_id)
                if args.batch_id
                else store.get_latest_undoable_batch(snap.meta.storage_container_id)
            )
            if batch is None:
                raise ScreenerError("BATCH_NOT_FOUND", "未找到可撤销的历史批次。")
            undo_actions, notes = build_undo_plan(batch, snap)
            apply_mode = bool(args.apply)
            if not apply_mode or not undo_actions:
                print(json.dumps({
                    "mode": "dry_run" if not apply_mode else "apply",
                    "batch_id": batch.batch_id,
                    "ledger_key": batch.ledger_key,
                    "total_actions": len(undo_actions),
                    "total_clicks_needed": sum(a.clicks_needed for a in undo_actions),
                    "notes": notes,
                    "actions": [a.to_dict() for a in undo_actions],
                }, ensure_ascii=False, indent=2))
                return 0

            runner = LockRunner(
                input_driver=WinInputDriver(),
                vision_driver=LocalVisionDriver(),
                save_loader=lambda: SaveFileSource().load_snapshot(),
            )
            try:
                rep = runner.run(
                    undo_actions,
                    out_dir=args.out,
                    apply=True,
                    countdown_sec=args.countdown,
                    on_progress=lambda c, t, msg: print(f"[{c}/{t}] {msg}"),
                    post_verify_wait_sec=args.verify_wait,
                    expected_storage_id=batch.storage_container_id or None,
                )
            finally:
                if runner.last_report is not None and runner.last_report.clicks_done > 0:
                    store.record_undo_run(batch, runner.last_report, runner.last_verified_actions)
                    store.save()
            print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
            return 2 if rep.status == "mismatch" else 0

        snap = _get_snapshot(args)
        spec = _build_spec(args)
        managed_ledger = None
        sync_ledger = False
        if args.sync_ledger:
            store = LockHistoryStore.load(args.history)
            managed_ledger = store.get_ledger(snap.meta.storage_container_id, args.sync_ledger)
            sync_ledger = True
        res = screen_snapshot(snap, spec, managed_ledger=managed_ledger, sync_ledger=sync_ledger)
        if args.sync_ledger:
            res.ledger_key = args.sync_ledger
        paths = export_result(res, args.out)
        summary = res.to_dict()["summary"]
        print(json.dumps({"summary": summary, "sync_notes": res.sync_notes, "outputs": {k: str(v) for k, v in paths.items()}}, ensure_ascii=False, indent=2))
        return 0
    except ScreenerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
