from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from pal_screener.engine.screener import screen_snapshot
from pal_screener.locker.plan import build_undo_plan, cycle_clicks
from pal_screener.locker.runner import LockRunner, load_lock_plan_actions, verify_lock_results_against_save
from pal_screener.locker.win_input import EmergencyStopError
from pal_screener.models import FilterSpec, LockAction, PalRecord, PassiveInfo, ScreenerError, Snapshot, SnapshotMeta
from pal_screener.reports.exporter import export_result
from pal_screener.storage.lock_history import LockHistoryStore
from tests.test_locker import FakeGame


def _make_pal(
    inst_id: str,
    box: int,
    row: int,
    col: int,
    *,
    hp: int = 100,
    atk: int = 100,
    dfn: int = 100,
    is_alpha: bool = False,
    fav: int = 0,
    passives: list[tuple[str, str, str]] | None = None,
) -> PalRecord:
    return PalRecord(
        instance_id=inst_id,
        slot_index=(box - 1) * 30 + (row - 1) * 6 + (col - 1),
        box=box,
        row=row,
        col=col,
        species_id="NightLady_Dark",
        base_species_id="NightLady_Dark",
        species_zh="贝菈露洁",
        is_alpha=is_alpha,
        is_lucky=False,
        level=1,
        condense_rank=1,
        hp_iv=hp,
        atk_iv=atk,
        def_iv=dfn,
        passives=[PassiveInfo(id=pid, name_zh=name, tier=tier) for pid, name, tier in (passives or [])],
        favorite_level=fav,
    )


def _make_snap(pals: list[PalRecord], storage_id: str = "world-1", mtime: str = "2026-12-20T21:00:00+08:00") -> Snapshot:
    meta = SnapshotMeta(
        source_type="save",
        save_path="test.sav",
        save_mtime_iso=mtime,
        save_size_bytes=123,
        parsed_at_iso=mtime,
        parse_elapsed_sec=0.05,
        total_boxes=32,
        total_slots=960,
        occupied_count=len(pals),
        storage_container_id=storage_id,
        world_label="测试存档",
    )
    return Snapshot(meta=meta, pals=pals)


def _apply_sim_locks_to_snap(snap: Snapshot, game: FakeGame) -> Snapshot:
    """Sync FakeGame's mutated cell_locks back into a new Snapshot copy (simulating auto-save)."""
    new_snap = copy.deepcopy(snap)
    for p in new_snap.pals:
        key = (p.box, p.row, p.col)
        if key in game.cell_locks:
            p.favorite_level = game.cell_locks[key]
    return new_snap


def _seed_game_locks(game: FakeGame, snap: Snapshot) -> None:
    game.cell_locks.clear()
    for p in snap.pals:
        game.cell_locks[(p.box, p.row, p.col)] = p.favorite_level


class TestSyncAndUndo(unittest.TestCase):
    def test_cycle_clicks_all_16_pairs(self):
        for cur in range(4):
            for tgt in range(4):
                clicks = cycle_clicks(cur, tgt)
                self.assertEqual((cur + clicks) % 4, tgt)
                self.assertIn(clicks, (0, 1, 2, 3))
        with self.assertRaises(ScreenerError):
            cycle_clicks(0, 4)

    def test_runner_wraparound_exact_targets(self):
        cases = [(2, 0, 2), (1, 0, 3), (2, 1, 3), (3, 0, 1), (3, 2, 3)]
        for cur, tgt, expected_clicks in cases:
            with self.subTest(cur=cur, tgt=tgt):
                snap = _make_snap([_make_pal("p1", 3, 1, 1, fav=cur)])
                game = FakeGame(current_box=3)
                _seed_game_locks(game, snap)
                act = LockAction(
                    rank=1,
                    group="测试",
                    box=3,
                    row=1,
                    col=1,
                    pos_code="B03-R01-C01",
                    instance_id="p1",
                    species_zh="贝菈露洁",
                    is_alpha=False,
                    hp_iv=100,
                    atk_iv=100,
                    def_iv=100,
                    current_lock=cur,
                    target_lock=tgt,
                    clicks_needed=expected_clicks,
                    status="to_unlock" if tgt == 0 else "to_downgrade",
                    passive_ids=[],
                    exact_target=True,
                    action_kind="unlock" if tgt == 0 else "downgrade",
                )
                runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
                with tempfile.TemporaryDirectory() as td:
                    rep = runner.run([act], td, apply=True)
                self.assertEqual(rep.status, "complete")
                self.assertEqual(rep.clicks_done, expected_clicks)
                self.assertEqual(game.cell_locks[(3, 1, 1)], tgt)
                self.assertEqual(rep.results[0].after_lock, tgt)

                # Verify post-save check accepts target_lock == 0 and catches exact_target mismatch on 0-click action
                saved = _apply_sim_locks_to_snap(snap, game)
                saved.meta.save_mtime_iso = "2026-12-20T21:00:30+08:00"
                ver_ok, _ = verify_lock_results_against_save(
                    [act],
                    save_loader=lambda: saved,
                    pre_lock_mtime_iso=snap.meta.save_mtime_iso,
                    wait_timeout_sec=0.0,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(ver_ok["status"], "verified")

                zero_exact = LockAction(
                    **{
                        **act.to_dict(),
                        "instance_id": "p2",
                        "col": 2,
                        "pos_code": "B03-R01-C02",
                        "current_lock": tgt,
                        "clicks_needed": 0,
                    }
                )
                wrong_snap = copy.deepcopy(saved)
                wrong_snap.pals.append(_make_pal("p2", 3, 1, 2, fav=(tgt + 1) % 4))
                ver_bad, _ = verify_lock_results_against_save(
                    [act, zero_exact],
                    save_loader=lambda: wrong_snap,
                    pre_lock_mtime_iso=snap.meta.save_mtime_iso,
                    wait_timeout_sec=0.0,
                    sleep_fn=lambda _s: None,
                )
                self.assertEqual(ver_bad["status"], "mismatch")
                self.assertEqual(ver_bad["mismatches"][0]["reason"], "skipped_lock_mismatch")

    def test_strategy_a_rerank_sync_and_manual_lock_protection(self):
        with tempfile.TemporaryDirectory() as td:
            hist_path = Path(td) / "lock_history.json"
            store = LockHistoryStore.load(hist_path)

            # Initial snapshot: inst-1 (100/100/100), inst-2 (95/95/95), inst-manual (100/100/100 manually locked II)
            snap1 = _make_snap([
                _make_pal("inst-1", 3, 1, 1, hp=100, atk=100, dfn=100, fav=0),
                _make_pal("inst-2", 3, 1, 2, hp=95, atk=95, dfn=95, fav=0),
                _make_pal("inst-manual", 3, 1, 3, hp=100, atk=100, dfn=100, fav=2),
            ])
            spec = FilterSpec(
                boxes=[3, 4],
                species="贝菈露洁",
                exclude_favorited=True,
                limit=2,
                target_lock=2,
            )

            # Run #1: locks inst-1 & inst-2 to II, ignores inst-manual
            res1 = screen_snapshot(snap1, spec, managed_ledger=store.get_ledger("world-1", "主力队"), sync_ledger=True)
            self.assertEqual([x.pal.instance_id for x in res1.selected], ["inst-1", "inst-2"])
            game = FakeGame(current_box=3)
            _seed_game_locks(game, snap1)
            runner1 = LockRunner(game, game, save_loader=lambda: snap1, sleep_fn=lambda _s: None)
            rep1 = runner1.run(res1.lock_plan, Path(td) / "r1", apply=True)
            store.record_forward_run("world-1", "测试", "主力队", "主力队", "sync", rep1, runner1.last_verified_actions, species_zh="贝菈露洁")
            store.save()

            # Simulate auto-save + newly bred better Pal inst-3 (alpha 100/100/100)
            snap2 = _apply_sim_locks_to_snap(snap1, game)
            snap2.pals.append(_make_pal("inst-3", 3, 1, 4, hp=100, atk=100, dfn=100, is_alpha=True, fav=0))

            store = LockHistoryStore.load(hist_path)
            ledger2 = store.get_ledger("world-1", "主力队")
            self.assertEqual(set(ledger2.entries.keys()), {"inst-1", "inst-2"})

            # Run #2: with exclude_favorited=True + sync_ledger=True:
            # inst-1 & inst-2 remain eligible; inst-manual stays excluded; inst-3 enters Top 2; inst-2 drops & unlocks!
            res2 = screen_snapshot(snap2, spec, managed_ledger=ledger2, sync_ledger=True)
            self.assertEqual([x.pal.instance_id for x in res2.selected], ["inst-3", "inst-1"])
            by_id = {a.instance_id: a for a in res2.lock_plan}
            self.assertEqual((by_id["inst-3"].target_lock, by_id["inst-3"].clicks_needed, by_id["inst-3"].action_kind), (2, 2, "lock"))
            self.assertEqual((by_id["inst-1"].target_lock, by_id["inst-1"].clicks_needed), (2, 0))
            self.assertEqual((by_id["inst-2"].target_lock, by_id["inst-2"].clicks_needed, by_id["inst-2"].action_kind), (0, 2, "unlock"))
            self.assertNotIn("inst-manual", by_id)

            _seed_game_locks(game, snap2)
            runner2 = LockRunner(game, game, save_loader=lambda: snap2, sleep_fn=lambda _s: None)
            rep2 = runner2.run(res2.lock_plan, Path(td) / "r2", apply=True)
            batch2 = store.record_forward_run("world-1", "测试", "主力队", "主力队", "sync", rep2, runner2.last_verified_actions, species_zh="贝菈露洁")
            store.save()
            self.assertEqual(game.cell_locks[(3, 1, 1)], 2)
            self.assertEqual(game.cell_locks[(3, 1, 2)], 0)
            self.assertEqual(game.cell_locks[(3, 1, 3)], 2)  # manual untouched
            self.assertEqual(game.cell_locks[(3, 1, 4)], 2)

            # Verify undo finds inst-2 even AFTER user moved it to box 4 col 5!
            snap3 = _apply_sim_locks_to_snap(snap2, game)
            for p in snap3.pals:
                if p.instance_id == "inst-2":
                    p.box, p.row, p.col, p.slot_index = 4, 2, 5, 3 * 30 + 6 + 4
            undo_actions, notes = build_undo_plan(batch2, snap3)
            self.assertEqual(len(undo_actions), 2)
            by_uid = {a.instance_id: a for a in undo_actions}
            self.assertEqual((by_uid["inst-2"].box, by_uid["inst-2"].row, by_uid["inst-2"].col), (4, 2, 5))
            self.assertEqual((by_uid["inst-2"].current_lock, by_uid["inst-2"].target_lock, by_uid["inst-2"].clicks_needed), (0, 2, 2))
            self.assertEqual((by_uid["inst-3"].current_lock, by_uid["inst-3"].target_lock, by_uid["inst-3"].clicks_needed), (2, 0, 2))

            _seed_game_locks(game, snap3)
            undo_runner = LockRunner(game, game, save_loader=lambda: snap3, sleep_fn=lambda _s: None)
            rep_undo = undo_runner.run(undo_actions, Path(td) / "undo", apply=True)
            store.record_undo_run(batch2, rep_undo, undo_runner.last_verified_actions)
            store.save()

            self.assertEqual(game.cell_locks[(4, 2, 5)], 2)  # inst-2 restored to II
            self.assertEqual(game.cell_locks[(3, 1, 4)], 0)  # inst-3 restored to 0
            ledger_after = store.get_ledger("world-1", "主力队")
            self.assertEqual(set(ledger_after.entries.keys()), {"inst-1", "inst-2"})
            self.assertIsNotNone(store.get_batch(batch2.batch_id).undone_by_batch_id)

    def test_tier_downgrade_and_safety_guards(self):
        with tempfile.TemporaryDirectory() as td:
            store = LockHistoryStore(Path(td) / "hist.json")
            # Seed ledger with managed entries
            snap0 = _make_snap([
                _make_pal("down-ok", 3, 1, 1, hp=100, atk=90, dfn=100, fav=2),      # managed 2 -> reserve 1 (3 clicks)
                _make_pal("manual-mod", 3, 1, 2, hp=80, atk=80, dfn=80, fav=3),     # managed 2, manually raised to 3 -> skip drop
                _make_pal("moved-out", 6, 1, 1, hp=70, atk=70, dfn=70, fav=2),      # outside box 3 -> skip drop
                _make_pal("orig-one", 3, 1, 3, hp=60, atk=60, dfn=60, fav=2),       # original_lock=1 -> drop back to 1 (3 clicks)
            ])
            from pal_screener.storage.lock_history import ManagedLedger, ManagedPalEntry
            ledger = ManagedLedger(
                ledger_key="分级队",
                species_zh="贝菈露洁",
                updated_at_iso="2026-12-20T21:00:00+08:00",
                entries={
                    "down-ok": ManagedPalEntry("down-ok", "贝菈露洁", 2, 0, "b1", "B03-R01-C01", "t"),
                    "manual-mod": ManagedPalEntry("manual-mod", "贝菈露洁", 2, 0, "b1", "B03-R01-C02", "t"),
                    "moved-out": ManagedPalEntry("moved-out", "贝菈露洁", 2, 0, "b1", "B03-R01-C04", "t"),
                    "in-party": ManagedPalEntry("in-party", "贝菈露洁", 2, 0, "b1", "B03-R01-C05", "t"),
                    "orig-one": ManagedPalEntry("orig-one", "贝菈露洁", 2, 1, "b1", "B03-R01-C03", "t"),
                },
            )
            # Add a new #1 main Pal so down-ok becomes #2 reserve
            snap0.pals.append(_make_pal("new-main", 3, 1, 4, hp=100, atk=100, dfn=100, fav=0))
            spec = FilterSpec(
                boxes=[3],
                species="贝菈露洁",
                main_count=1,
                limit=2,
                main_target_lock=2,
                reserve_target_lock=1,
            )
            res = screen_snapshot(snap0, spec, managed_ledger=ledger, sync_ledger=True)
            by_id = {a.instance_id: a for a in res.lock_plan}
            self.assertEqual((by_id["new-main"].target_lock, by_id["new-main"].clicks_needed), (2, 2))
            self.assertEqual((by_id["down-ok"].target_lock, by_id["down-ok"].clicks_needed, by_id["down-ok"].action_kind), (1, 3, "downgrade"))
            self.assertEqual((by_id["orig-one"].target_lock, by_id["orig-one"].clicks_needed, by_id["orig-one"].action_kind), (1, 3, "downgrade"))
            self.assertNotIn("manual-mod", by_id)
            self.assertNotIn("moved-out", by_id)
            self.assertNotIn("in-party", by_id)
            self.assertEqual(len(res.sync_notes), 3)

            # Verify exporter writes metadata required by CLI lock/undo
            paths = export_result(res, Path(td) / "out")
            loaded_actions = load_lock_plan_actions(paths["lock_plan"])
            self.assertEqual(len(loaded_actions), 3)
            self.assertTrue(any(a.action_kind == "downgrade" for a in loaded_actions))

    def test_partial_abort_and_resumable_undo(self):
        with tempfile.TemporaryDirectory() as td:
            store = LockHistoryStore(Path(td) / "hist.json")
            snap = _make_snap([
                _make_pal("p1", 3, 1, 1, fav=0),
                _make_pal("p2", 3, 1, 2, fav=0),
            ])
            # Stop right after p1 finishes 1st click (press_log: f, click triggers on next emergency check)
            class AbortAfterFirstClickGame(FakeGame):
                def check_emergency_stop(self, expected_cursor_pos=None) -> None:
                    if len(self.click_log) >= 1:
                        raise EmergencyStopError("F8 pressed mid-pal")

            game = AbortAfterFirstClickGame(current_box=3)
            _seed_game_locks(game, snap)
            act1 = LockAction(1, "入选", 3, 1, 1, "B03-R01-C01", "p1", "贝菈露洁", False, 100, 100, 100, 0, 2, 2, "to_lock", [])
            runner = LockRunner(game, game, save_loader=lambda: snap, sleep_fn=lambda _s: None)
            with self.assertRaises(EmergencyStopError):
                runner.run([act1], Path(td) / "abort", apply=True)
            self.assertEqual(runner.last_report.clicks_done, 1)
            self.assertEqual(len(runner.last_report.results), 1)
            self.assertEqual(runner.last_report.results[0].status, "partial_aborted")
            self.assertEqual(runner.last_report.results[0].after_lock, 1)

            batch = store.record_forward_run("world-1", "测试", "默认", "默认", "apply", runner.last_report, runner.last_verified_actions)
            self.assertEqual(batch.items[0].after_lock, 1)

            # Undo restores p1 from 1 -> 0 (3 clicks)
            snap_after = _apply_sim_locks_to_snap(snap, game)
            undo_acts, _ = build_undo_plan(batch, snap_after)
            self.assertEqual((undo_acts[0].current_lock, undo_acts[0].target_lock, undo_acts[0].clicks_needed), (1, 0, 3))

            # Resumable interrupted Undo across 2 pals
            store2 = LockHistoryStore(Path(td) / "hist2.json")
            game2 = FakeGame(current_box=3)
            _seed_game_locks(game2, snap)
            runner_ok = LockRunner(game2, game2, save_loader=lambda: snap, sleep_fn=lambda _s: None)
            acts2 = [
                LockAction(1, "入选", 3, 1, 1, "B03-R01-C01", "p1", "贝菈露洁", False, 100, 100, 100, 0, 2, 2, "to_lock", []),
                LockAction(2, "入选", 3, 1, 2, "B03-R01-C02", "p2", "贝菈露洁", False, 100, 100, 100, 0, 2, 2, "to_lock", []),
            ]
            rep_fwd = runner_ok.run(acts2, Path(td) / "fwd2", apply=True)
            batch_fwd = store2.record_forward_run("world-1", "测试", "默认", "默认", "sync", rep_fwd, runner_ok.last_verified_actions)

            snap_fwd = _apply_sim_locks_to_snap(snap, game2)
            # First undo attempt aborts after p1 is restored (2 clicks done)
            class AbortOnThirdClick(FakeGame):
                def check_emergency_stop(self, expected_cursor_pos=None) -> None:
                    if len(self.click_log) >= 2:
                        raise EmergencyStopError("F8 stop before p2")

            g_u1 = AbortOnThirdClick(current_box=3)
            _seed_game_locks(g_u1, snap_fwd)
            u_acts1, _ = build_undo_plan(batch_fwd, snap_fwd)
            r_u1 = LockRunner(g_u1, g_u1, save_loader=lambda: snap_fwd, sleep_fn=lambda _s: None)
            with self.assertRaises(EmergencyStopError):
                r_u1.run(u_acts1, Path(td) / "u1", apply=True)
            store2.record_undo_run(batch_fwd, r_u1.last_report, r_u1.last_verified_actions)
            self.assertIsNone(store2.get_batch(batch_fwd.batch_id).undone_by_batch_id)

            # Second undo attempt skips p1 (already 0) and restores p2 (2 -> 0), then marks batch undone
            snap_mid = _apply_sim_locks_to_snap(snap_fwd, g_u1)
            u_acts2, notes2 = build_undo_plan(batch_fwd, snap_mid)
            self.assertEqual([a.instance_id for a in u_acts2], ["p2"])
            self.assertTrue(any("p1" in n or "R01-C01" in n for n in notes2))

            g_u2 = FakeGame(current_box=3)
            _seed_game_locks(g_u2, snap_mid)
            r_u2 = LockRunner(g_u2, g_u2, save_loader=lambda: snap_mid, sleep_fn=lambda _s: None)
            rep_u2 = r_u2.run(u_acts2, Path(td) / "u2", apply=True)
            store2.record_undo_run(batch_fwd, rep_u2, r_u2.last_verified_actions)
            self.assertIsNotNone(store2.get_batch(batch_fwd.batch_id).undone_by_batch_id)
            self.assertEqual(g_u2.cell_locks[(3, 1, 1)], 0)
            self.assertEqual(g_u2.cell_locks[(3, 1, 2)], 0)


if __name__ == "__main__":
    unittest.main()
