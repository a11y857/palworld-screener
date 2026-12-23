from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pal_screener.gui as gui_mod
from pal_screener.gui import PRESET_TRAIT_CODE_TO_LABEL, PalScreenerApp, merge_trait_lists
from pal_screener.models import FilterSpec, PalRecord, PassiveInfo, Snapshot, SnapshotMeta


def _sample_snapshot() -> Snapshot:
    pals = [
        PalRecord(
            instance_id="inst-jet-1",
            slot_index=0,
            box=1,
            row=1,
            col=1,
            species_id="JetDragon",
            base_species_id="JetDragon",
            species_zh="空涡龙",
            is_alpha=True,
            is_lucky=False,
            level=60,
            condense_rank=5,
            hp_iv=100,
            atk_iv=100,
            def_iv=100,
            passives=[
                PassiveInfo(id="Legend", name_zh="传说", tier="rainbow"),
                PassiveInfo(id="Noukin", name_zh="脑筋", tier="gold"),
            ],
            favorite_level=0,
        ),
        PalRecord(
            instance_id="inst-bella-2",
            slot_index=1,
            box=1,
            row=1,
            col=2,
            species_id="NightLady_Dark",
            base_species_id="NightLady_Dark",
            species_zh="贝菈露洁",
            is_alpha=False,
            is_lucky=False,
            level=55,
            condense_rank=1,
            hp_iv=85,
            atk_iv=95,
            def_iv=82,
            passives=[
                PassiveInfo(id="Witch", name_zh="魔女", tier="rainbow"),
                PassiveInfo(id="Ferocious", name_zh="凶猛", tier="gold"),
            ],
            favorite_level=0,
        ),
    ]
    meta = SnapshotMeta(
        source_type="save",
        save_path="test.sav",
        save_mtime_iso="2026-12-23T12:00:00+08:00",
        save_size_bytes=1024,
        parsed_at_iso="2026-12-23T12:00:01+08:00",
        parse_elapsed_sec=0.05,
        total_boxes=32,
        total_slots=960,
        occupied_count=len(pals),
        storage_container_id="test-world-cid",
        world_label="测试世界",
    )
    return Snapshot(meta=meta, pals=pals)


class TestPresetSwitchBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.profiles_dir = Path(self._tmp.name) / "profiles"
        self.profiles_dir.mkdir(parents=True, exist_ok=True)

        # Write representative presets into isolated temp profiles directory
        presets = {
            "搜索_全终端找指定帕鲁": FilterSpec(
                boxes=list(range(1, 33)),
                species=None,
                score_mode="none",
            ),
            "筛选_毕业三满": FilterSpec(
                boxes=list(range(1, 33)),
                species=None,
                min_hp=100,
                min_atk=100,
                min_def=100,
                required_traits=["传说"],
                any_traits=["凶猛", "沉着冷静"],
                excluded_traits=["脆皮"],
                flag_rainbow_except=["传说"],
                score_mode="none",
                target_lock=2,
            ),
            "筛选_专属贝菈露洁": FilterSpec(
                boxes=[3, 4, 5],
                species="贝菈露洁",
                min_hp=80,
                min_atk=80,
                min_def=80,
                required_traits=["魔女", "脑筋"],
                any_traits=["传说", "鬼神"],
                excluded_traits=["笨手笨脚"],
                flag_rainbow_except=["魔女"],
                score_mode="weighted",
                weights={"hp": 0.25, "atk": 0.50, "def": 0.25},
                limit=20,
                target_lock=1,
            ),
        }
        for name, spec in presets.items():
            (self.profiles_dir / f"{name}.json").write_text(
                json.dumps(spec.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        self._patch_profiles = mock.patch.object(gui_mod, "PROFILES_DIR", self.profiles_dir)
        self._patch_profiles.start()
        self.app = PalScreenerApp(auto_load=False)

    def tearDown(self) -> None:
        try:
            self.app.destroy()
        except Exception:
            pass
        self._patch_profiles.stop()
        self._tmp.cleanup()

    def test_merge_trait_lists_deduplicates_aliases_and_cross_groups(self) -> None:
        # "Witch" (internal ID) and "魔女" (Chinese name) normalize to the same trait
        merged_req = merge_trait_lists(["Witch", "脑筋"], ["魔女", "脑筋", "鬼神"])
        self.assertEqual(merged_req, ["Witch", "脑筋", "鬼神"])

        # Any-traits skips items already present in required-traits
        merged_any = merge_trait_lists(["凶猛"], ["魔女", "凶猛", "沉着冷静"], already_taken=merged_req)
        self.assertEqual(merged_any, ["凶猛", "沉着冷静"])

    def test_keep_species_default_and_uncheck_reset(self) -> None:
        # Default checkbox is checked
        self.assertTrue(self.app.keep_species_on_preset_var.get())

        # 1) User typed "空涡龙" -> switching to preset with species=None keeps "空涡龙"
        self.app.species_var.set("空涡龙")
        self.app.preset_var.set("筛选_毕业三满")
        self.app.on_load_preset()
        self.assertEqual(self.app.app_mode, "screen")
        self.assertEqual(self.app.species_var.get(), "空涡龙")
        self.assertEqual(self.app.min_hp_var.get(), "100")
        self.assertEqual(self.app.target_lock_var.get(), "2")

        # Even switching to a preset that specifies "贝菈露洁" still preserves user's "空涡龙" while checked
        self.app.preset_var.set("筛选_专属贝菈露洁")
        self.app.on_load_preset()
        self.assertEqual(self.app.species_var.get(), "空涡龙")
        self.assertEqual(self.app.boxes_var.get(), "3-5")

        # 2) When species box is currently empty, loading a preset with species="贝菈露洁" applies "贝菈露洁"
        self.app.species_var.set("")
        self.app.preset_var.set("筛选_专属贝菈露洁")
        self.app.on_load_preset()
        self.assertEqual(self.app.species_var.get(), "贝菈露洁")

        # 3) When user unchecks "切换时保留物种", switching to preset with species=None resets species to ""
        self.app.keep_species_on_preset_var.set(False)
        self.app.preset_var.set("筛选_毕业三满")
        self.app.on_load_preset()
        self.assertEqual(self.app.species_var.get(), "")

    def test_trait_modes_replace_keep_and_append_without_popups(self) -> None:
        self.app._apply_snapshot(_sample_snapshot())

        # Seed user traits
        self.app.species_var.set("空涡龙")
        self.app.req_traits_var.set("脑筋, 鬼神")
        self.app.any_traits_var.set("工匠精神")
        self.app.exc_traits_var.set("脆皮")
        self.app.except_rainbow_var.set("鬼神")

        with mock.patch.object(gui_mod.messagebox, "showerror") as mock_err, \
             mock.patch.object(gui_mod.messagebox, "showwarning") as mock_warn, \
             mock.patch.object(gui_mod.messagebox, "askyesno") as mock_ask:

            # Mode A: 保留当前词条 -> updates IVs/locks/mode, leaves all 4 trait fields intact
            self.app.preset_trait_mode_var.set(PRESET_TRAIT_CODE_TO_LABEL["keep"])
            self.app.preset_var.set("筛选_毕业三满")
            self.app.on_load_preset()
            self.assertEqual(self.app.req_traits_var.get(), "脑筋, 鬼神")
            self.assertEqual(self.app.any_traits_var.get(), "工匠精神")
            self.assertEqual(self.app.exc_traits_var.get(), "脆皮")
            self.assertEqual(self.app.except_rainbow_var.get(), "鬼神")
            self.assertEqual(self.app.min_atk_var.get(), "100")

            # Mode B: 追加合并词条 -> deduplicates & appends (even if total > 4, ZERO popups!)
            self.app.preset_trait_mode_var.set(PRESET_TRAIT_CODE_TO_LABEL["append"])
            self.app.preset_var.set("筛选_专属贝菈露洁")
            self.app.on_load_preset()
            # Existing ["脑筋", "鬼神"] + incoming ["魔女", "脑筋"] -> ["脑筋", "鬼神", "魔女"]
            self.assertEqual(self.app.req_traits_var.get(), "脑筋, 鬼神, 魔女")
            # Existing ["工匠精神"] + incoming ["传说", "鬼神"] ("鬼神" already in req!) -> ["工匠精神", "传说"]
            self.assertEqual(self.app.any_traits_var.get(), "工匠精神, 传说")
            self.assertEqual(self.app.exc_traits_var.get(), "脆皮, 笨手笨脚")
            self.assertEqual(self.app.except_rainbow_var.get(), "鬼神, 魔女")
            # Total req(3) + any(2) = 5 > 4 -> status bar warns gently, zero modal popups!
            mock_err.assert_not_called()
            mock_warn.assert_not_called()
            mock_ask.assert_not_called()
            self.assertIn("参数待调整", self.app.status_var.get())

            # Mode C: 替换词条 (default) -> replaces with preset's traits cleanly
            self.app.preset_trait_mode_var.set(PRESET_TRAIT_CODE_TO_LABEL["replace"])
            self.app.preset_var.set("筛选_毕业三满")
            self.app.on_load_preset()
            self.assertEqual(self.app.req_traits_var.get(), "传说")
            self.assertEqual(self.app.any_traits_var.get(), "凶猛, 沉着冷静")
            self.assertEqual(self.app.exc_traits_var.get(), "脆皮")
            self.assertEqual(self.app.except_rainbow_var.get(), "传说")
            mock_err.assert_not_called()

    def test_undo_last_preset_switch_restores_full_form_and_mode(self) -> None:
        self.app._apply_snapshot(_sample_snapshot())

        # Initially undo button is disabled
        self.assertEqual(str(self.app.btn_undo_preset.cget("state")), "disabled")

        # User configures custom search form in "search" mode
        self.app._set_mode("search")
        self.app.boxes_var.set("1-8")
        self.app.species_var.set("空涡龙")
        self.app.min_hp_var.set("90")
        self.app.req_traits_var.set("传说, 脑筋")
        self.app.any_traits_var.set("神速")
        self.app.exc_traits_var.set("胆小")
        self.app.alpha_only_var.set(True)

        # User accidentally switches to "筛选_毕业三满" with "替换词条" (overwriting traits, boxes, IVs, mode)
        self.app.preset_trait_mode_var.set(PRESET_TRAIT_CODE_TO_LABEL["replace"])
        self.app.preset_var.set("筛选_毕业三满")
        self.app.on_load_preset()

        self.assertEqual(self.app.app_mode, "screen")
        self.assertEqual(self.app.boxes_var.get(), "1-32")
        self.assertEqual(self.app.req_traits_var.get(), "传说")
        self.assertEqual(self.app.any_traits_var.get(), "凶猛, 沉着冷静")
        self.assertFalse(self.app.alpha_only_var.get())
        self.assertEqual(str(self.app.btn_undo_preset.cget("state")), "normal")

        # Click "撤销上次预设切换" -> everything returns to exact pre-switch state!
        self.app.on_undo_preset_switch()
        self.assertEqual(self.app.app_mode, "search")
        self.assertEqual(self.app.preset_var.get(), "")
        self.assertEqual(self.app.boxes_var.get(), "1-8")
        self.assertEqual(self.app.species_var.get(), "空涡龙")
        self.assertEqual(self.app.min_hp_var.get(), "90")
        self.assertEqual(self.app.req_traits_var.get(), "传说, 脑筋")
        self.assertEqual(self.app.any_traits_var.get(), "神速")
        self.assertEqual(self.app.exc_traits_var.get(), "胆小")
        self.assertTrue(self.app.alpha_only_var.get())
        self.assertIn("已撤销上次预设切换", self.app.status_var.get())
        # Undo button disables itself once consumed
        self.assertEqual(str(self.app.btn_undo_preset.cget("state")), "disabled")


if __name__ == "__main__":
    unittest.main()
