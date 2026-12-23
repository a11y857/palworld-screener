from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pal_screener.cli import parse_box_range
from pal_screener.data.dictionary import canonicalize_species_query, get_passive_info, get_species_zh
from pal_screener.engine.screener import screen_snapshot
from pal_screener.models import FilterSpec, PalRecord, PassiveInfo, ScreenerError, Snapshot, SnapshotMeta
from pal_screener.reports.exporter import export_result
from pal_screener.storage.cache import load_snapshot, save_snapshot


def _make_pal(
    idx: int,
    box: int,
    row: int,
    col: int,
    species_id: str = "NightLady_Dark",
    species_zh: str = "贝菈露洁",
    is_alpha: bool = False,
    hp: int = 100,
    atk: int = 100,
    dfn: int = 100,
    passives: list[tuple[str, str, str]] | None = None,
    fav: int = 0,
) -> PalRecord:
    p_list = [PassiveInfo(id=pid, name_zh=name, tier=tier) for pid, name, tier in (passives or [])]
    return PalRecord(
        instance_id=f"inst-{idx}",
        slot_index=(box - 1) * 30 + (row - 1) * 6 + (col - 1),
        box=box,
        row=row,
        col=col,
        species_id=("BOSS_" + species_id) if is_alpha else species_id,
        base_species_id=species_id,
        species_zh=species_zh,
        is_alpha=is_alpha,
        is_lucky=False,
        level=1,
        condense_rank=1,
        hp_iv=hp,
        atk_iv=atk,
        def_iv=dfn,
        passives=p_list,
        favorite_level=fav,
    )


def _make_snapshot(pals: list[PalRecord]) -> Snapshot:
    meta = SnapshotMeta(
        source_type="save",
        save_path="test.sav",
        save_mtime_iso="2026-12-20T18:00:00+08:00",
        save_size_bytes=1234,
        parsed_at_iso="2026-12-20T18:00:01+08:00",
        parse_elapsed_sec=0.1,
        total_boxes=32,
        total_slots=960,
        occupied_count=len(pals),
    )
    return Snapshot(meta=meta, pals=pals)


class TestScreener(unittest.TestCase):
    def test_dictionary_and_alias(self):
        zh, base, is_alpha = get_species_zh("BOSS_NightLady_Dark")
        self.assertEqual(zh, "贝菈露洁")
        self.assertEqual(base, "NightLady_Dark")
        self.assertTrue(is_alpha)
        self.assertEqual(canonicalize_species_query("贝拉露洁"), "贝菈露洁")

        witch = get_passive_info("Witch")
        self.assertEqual(witch.name_zh, "魔女")
        self.assertEqual(witch.tier, "rainbow")

        demon = get_passive_info("PAL_ALLAttack_up3")
        self.assertEqual(demon.name_zh, "鬼神")
        self.assertEqual(demon.tier, "rainbow")

    def test_parse_box_range(self):
        self.assertEqual(parse_box_range("3-5, 1, 4"), [1, 3, 4, 5])
        self.assertIsNone(parse_box_range(""))
        with self.assertRaises(ScreenerError):
            parse_box_range("5-3")

    def test_filter_rank_special_flag_and_lock_plan(self):
        pals = [
            _make_pal(1, 2, 1, 1, is_alpha=True, passives=[("Witch", "魔女", "rainbow")]),  # outside box 3-10
            _make_pal(2, 3, 1, 1, is_alpha=False, passives=[("Witch", "魔女", "rainbow")], fav=0),
            _make_pal(3, 3, 1, 2, is_alpha=True, passives=[("Witch", "魔女", "rainbow")], fav=2),
            _make_pal(4, 4, 2, 3, is_alpha=False, hp=90, atk=100, dfn=100, passives=[("PAL_ALLAttack_up3", "鬼神", "rainbow")]),
            _make_pal(5, 5, 1, 1, is_alpha=False, passives=[("Witch", "魔女", "rainbow"), ("Legend", "传说", "rainbow")], fav=1),
            _make_pal(6, 5, 1, 2, species_id="MoonQueen", species_zh="辉月伊", passives=[("Legend", "传说", "rainbow")]),
        ]
        snap = _make_snapshot(pals)
        spec = FilterSpec(
            boxes=list(range(3, 11)),
            species="贝拉露洁",  # alias test
            min_hp=100,
            min_atk=100,
            min_def=100,
            alpha_priority=True,
            limit=22,
            flag_tiers=["rainbow"],
            flag_rainbow_except=["魔女"],
            target_lock=2,
        )
        res = screen_snapshot(snap, spec)
        self.assertEqual(res.scope_count, 4)
        self.assertEqual(res.qualified_count, 3)
        self.assertEqual([x.pal.instance_id for x in res.selected], ["inst-3", "inst-2", "inst-5"])
        # Special rainbow traits outside 魔女: inst-4 (鬼神, not selected) and inst-5 (传说, selected)
        flagged_ids = [f.pal.instance_id for f in res.special_flagged]
        self.assertEqual(flagged_ids, ["inst-5", "inst-4"])
        # Lock plan: inst-3 already at 2 -> 0 clicks; inst-2 at 0 -> 2 clicks; inst-5 at 1 -> 1 click
        clicks_map = {a.instance_id: (a.clicks_needed, a.status) for a in res.lock_plan}
        self.assertEqual(clicks_map["inst-3"], (0, "already_at_target"))
        self.assertEqual(clicks_map["inst-2"], (2, "to_lock"))
        self.assertEqual(clicks_map["inst-5"], (1, "to_lock"))

    def test_required_and_excluded_traits_and_invalid_weights(self):
        pals = [
            _make_pal(1, 3, 1, 1, passives=[("Witch", "魔女", "rainbow"), ("Noukin", "脑筋", "gold")]),
            _make_pal(2, 3, 1, 2, passives=[("Witch", "魔女", "rainbow"), ("Deffence_down2", "脆皮", "red")]),
        ]
        snap = _make_snapshot(pals)
        spec = FilterSpec(required_traits=["魔女"], excluded_traits=["脆皮"])
        res = screen_snapshot(snap, spec)
        self.assertEqual([x.pal.instance_id for x in res.selected], ["inst-1"])

        bad = FilterSpec(weights={"hp": 0.5, "atk": 0.5, "def": 0.5})
        with self.assertRaises(ScreenerError):
            screen_snapshot(snap, bad)

    def test_tiered_main_and_reserve_locks(self):
        pals = [
            _make_pal(1, 3, 1, 1, hp=100, atk=100, dfn=100, fav=0),  # rank 1 主力 -> 2 clicks
            _make_pal(2, 3, 1, 2, hp=100, atk=99, dfn=100, fav=1),   # rank 2 主力 -> 1 click (1->2)
            _make_pal(3, 3, 1, 3, hp=100, atk=98, dfn=100, fav=0),   # rank 3 预备队 -> 1 click (0->1)
            _make_pal(4, 3, 1, 4, hp=100, atk=97, dfn=100, fav=2),   # rank 4 预备队 -> 0 clicks (already_higher)
        ]
        snap = _make_snapshot(pals)
        spec = FilterSpec(
            boxes=[3],
            species="贝菈露洁",
            main_count=2,
            limit=4,
            main_target_lock=2,
            reserve_target_lock=1,
        )
        res = screen_snapshot(snap, spec)
        self.assertEqual([x.group for x in res.selected], ["主力", "主力", "预备队", "预备队"])
        self.assertEqual([(x.target_lock, x.clicks_needed) for x in res.selected], [(2, 2), (2, 1), (1, 1), (1, 0)])
        by_id = {a.instance_id: (a.target_lock, a.clicks_needed, a.status) for a in res.lock_plan}
        self.assertEqual(by_id["inst-1"], (2, 2, "to_lock"))
        self.assertEqual(by_id["inst-2"], (2, 1, "to_lock"))
        self.assertEqual(by_id["inst-3"], (1, 1, "to_lock"))
        self.assertEqual(by_id["inst-4"], (1, 0, "already_higher"))

    def test_cache_and_export(self):
        pals = [_make_pal(1, 3, 1, 1, is_alpha=True, passives=[("Witch", "魔女", "rainbow"), ("Vampire", "吸血鬼", "rainbow")])]
        snap = _make_snapshot(pals)
        with tempfile.TemporaryDirectory() as td:
            cpath = Path(td) / "snap.json"
            save_snapshot(snap, cpath)
            loaded = load_snapshot(cpath)
            self.assertEqual(loaded.meta.occupied_count, 1)
            res = screen_snapshot(loaded, FilterSpec(boxes=[3], species="贝菈露洁", flag_rainbow_except=["魔女"], target_lock=2))
            paths = export_result(res, Path(td) / "out")
            for k in ("json", "selected_csv", "flagged_csv", "lock_plan", "html"):
                self.assertTrue(paths[k].exists())
            html_txt = paths["html"].read_text(encoding="utf-8")
            self.assertIn("吸血鬼", html_txt)
            self.assertIn("B03-R01-C01", html_txt)

    def test_validation_edges_and_exact_passive_id(self):
        from pal_screener.data.dictionary import trait_matches
        from pal_screener.sources.save_source import decompress_sav

        snap = _make_snapshot([
            _make_pal(1, 3, 1, 1, species_zh="贝菈露洁"),
            _make_pal(2, 3, 1, 2, species_id="MoonQueen", species_zh="辉月伊"),
        ])
        # Negative reserve_cutoff rejected
        with self.assertRaises(ScreenerError):
            screen_snapshot(snap, FilterSpec(reserve_cutoff=-1))
        # Invalid max_favorite_level rejected
        with self.assertRaises(ScreenerError):
            screen_snapshot(snap, FilterSpec(max_favorite_level=5))

        # Exact passive ID query does NOT cross-match another ID with identical Chinese display name
        p1 = get_passive_info("BossDefeatReward_BadCatgirl")
        p2 = get_passive_info("BossDefeatReward_AmaterasuWolf_Dark")
        self.assertTrue(trait_matches(p1, "BossDefeatReward_BadCatgirl"))
        if p1.name_zh == p2.name_zh:
            self.assertFalse(trait_matches(p2, "BossDefeatReward_BadCatgirl"))

        # HTML box grid renders out-of-scope species as out-of-scope, NOT empty
        res = screen_snapshot(snap, FilterSpec(boxes=[3], species="贝菈露洁"))
        with tempfile.TemporaryDirectory() as td:
            paths = export_result(res, Path(td) / "out")
            html_txt = paths["html"].read_text(encoding="utf-8")
            self.assertIn("out-of-scope", html_txt)
            self.assertIn("范围外", html_txt)
            self.assertIn("未收藏", html_txt)

            # Truncated 12-byte CNK & corrupt PlZ raise ScreenerError("SAVE_CORRUPT")
            cnk = Path(td) / "trunc.sav"
            cnk.write_bytes(b"\x00\x00\x00\x00\x00\x00\x00\x00CNK\x01")
            with self.assertRaises(ScreenerError) as ctx1:
                decompress_sav(cnk)
            self.assertEqual(ctx1.exception.code, "SAVE_CORRUPT")

            bad_plz = Path(td) / "bad_plz.sav"
            bad_plz.write_bytes(b"\x10\x00\x00\x00\x04\x00\x00\x00PlZ\x31xxxx")
            with self.assertRaises(ScreenerError) as ctx2:
                decompress_sav(bad_plz)
            self.assertEqual(ctx2.exception.code, "SAVE_CORRUPT")

    def test_split_required_and_any_traits_and_legacy_compat(self):
        snap = _make_snapshot([
            _make_pal(1, 3, 1, 1, passives=[("Witch", "魔女", "rainbow"), ("Noukin", "脑筋", "gold")]),
            _make_pal(2, 3, 1, 2, passives=[("Witch", "魔女", "rainbow"), ("Ferocious", "凶猛", "gold")]),
            _make_pal(3, 3, 1, 3, passives=[("Witch", "魔女", "rainbow"), ("Cool", "沉着冷静", "gold")]),
            _make_pal(4, 3, 1, 4, passives=[("Ferocious", "凶猛", "gold")]),
        ])
        # Required=魔女 AND Any=[凶猛, 沉着冷静] -> only inst-2 and inst-3
        spec = FilterSpec(required_traits=["魔女"], any_traits=["凶猛", "沉着冷静"])
        res = screen_snapshot(snap, spec)
        self.assertEqual([x.pal.instance_id for x in res.selected], ["inst-2", "inst-3"])

        # Legacy preset compatibility: required_traits + trait_match="any"
        legacy = FilterSpec(required_traits=["凶猛", "沉着冷静"], trait_match="any")
        res_legacy = screen_snapshot(snap, legacy)
        self.assertEqual([x.pal.instance_id for x in res_legacy.selected], ["inst-2", "inst-3", "inst-4"])

        # Total required + any > 4 must raise INVALID_SPEC
        too_many = FilterSpec(required_traits=["魔女", "脑筋"], any_traits=["凶猛", "沉着冷静", "传说"])
        with self.assertRaises(ScreenerError) as ctx:
            screen_snapshot(snap, too_many)
        self.assertEqual(ctx.exception.code, "INVALID_SPEC")

    def test_search_passives_fuzzy_autocomplete(self):
        from pal_screener.data.dictionary import search_passives

        self.assertEqual(search_passives(""), [])
        hits = search_passives("魔", limit=10)
        names = [h["name_zh"] for h in hits]
        self.assertIn("魔女", names)
        self.assertEqual(len(names), len(set(names)))  # deduplicated by name_zh

    def test_search_species_fuzzy_and_owned_priority(self):
        from pal_screener.data.dictionary import is_exact_species_query, search_species

        self.assertEqual(search_species(""), [])
        jet_hits = search_species("空涡", limit=10)
        self.assertTrue(jet_hits)
        self.assertEqual(jet_hits[0]["name_zh"], "空涡龙")

        bella_hits = search_species("贝拉", owned_counts={"贝菈诺娃": 5, "贝菈露洁": 2}, limit=10)
        bella_names = [h["name_zh"] for h in bella_hits]
        self.assertIn("贝菈露洁", bella_names)
        self.assertIn("贝菈诺娃", bella_names)
        # Higher owned count ranks first among matched prefix aliases
        self.assertEqual(bella_hits[0]["name_zh"], "贝菈诺娃")
        self.assertEqual(bella_hits[0]["owned"], 5)

        placeholder_hits = search_species("zh_hans", limit=20)
        self.assertEqual(placeholder_hits, [])

        self.assertTrue(is_exact_species_query("美露帕"))
        self.assertTrue(is_exact_species_query("贝拉露洁"))
        self.assertFalse(is_exact_species_query("空涡"))
        self.assertFalse(is_exact_species_query("贝拉"))

    def test_species_partial_fallback_vs_exact_isolation(self):
        snap = _make_snapshot([
            _make_pal(1, 3, 1, 1, species_id="JetDragon", species_zh="空涡龙"),
            _make_pal(2, 3, 1, 2, species_id="NightLady_Dark", species_zh="贝菈露洁"),
            _make_pal(3, 3, 1, 3, species_id="Alpaca", species_zh="美露帕"),
            _make_pal(4, 3, 1, 4, species_id="KingAlpaca", species_zh="君王美露帕"),
            _make_pal(5, 3, 1, 5, species_id="KingAlpaca_Ice", species_zh="冰帝美露帕"),
        ])

        res_jet = screen_snapshot(snap, FilterSpec(boxes=[3], species="空涡"))
        self.assertEqual([x.pal.instance_id for x in res_jet.selected], ["inst-1"])

        res_bella = screen_snapshot(snap, FilterSpec(boxes=[3], species="贝拉"))
        self.assertEqual([x.pal.instance_id for x in res_bella.selected], ["inst-2"])

        res_alpaca = screen_snapshot(snap, FilterSpec(boxes=[3], species="美露帕"))
        self.assertEqual([x.pal.instance_id for x in res_alpaca.selected], ["inst-3"])

    def test_score_mode_none_sum_weighted_and_validation(self):
        snap = _make_snapshot([
            _make_pal(1, 1, 1, 1, hp=50, atk=90, dfn=60, is_alpha=False),   # sum 200
            _make_pal(2, 1, 1, 2, hp=90, atk=95, dfn=100, is_alpha=False),  # sum 285
            _make_pal(3, 2, 1, 1, hp=100, atk=100, dfn=40, is_alpha=True),  # sum 240
        ])

        # score_mode="none": ignores invalid weights, score="-", strict box/row/col when alpha_priority=False
        spec_none = FilterSpec(
            boxes=[1, 2],
            score_mode="none",
            weights={"hp": 0.9, "atk": 0.9, "def": 0.9},  # intentionally invalid sum
            alpha_priority=False,
            attack_tiebreak=True,  # ignored in none mode
        )
        res_none = screen_snapshot(snap, spec_none)
        self.assertEqual([x.pal.instance_id for x in res_none.selected], ["inst-1", "inst-2", "inst-3"])
        self.assertEqual([x.score for x in res_none.selected], ["-", "-", "-"])

        # score_mode="none" with alpha_priority=True puts alpha first, then box/row/col
        spec_none_alpha = FilterSpec(boxes=[1, 2], score_mode="none", alpha_priority=True)
        res_none_alpha = screen_snapshot(snap, spec_none_alpha)
        self.assertEqual([x.pal.instance_id for x in res_none_alpha.selected], ["inst-3", "inst-1", "inst-2"])

        # score_mode="sum": ignores invalid weights, ranks by HP+ATK+DEF integer string
        spec_sum = FilterSpec(
            boxes=[1, 2],
            score_mode="sum",
            weights={"hp": 0.0, "atk": 0.0, "def": 0.0},  # intentionally invalid sum
            alpha_priority=False,
        )
        res_sum = screen_snapshot(snap, spec_sum)
        self.assertEqual([x.pal.instance_id for x in res_sum.selected], ["inst-2", "inst-3", "inst-1"])
        self.assertEqual([x.score for x in res_sum.selected], ["285", "240", "200"])

        # score_mode="weighted": still validates weight sum == 1
        with self.assertRaises(ScreenerError) as ctx_w:
            screen_snapshot(snap, FilterSpec(score_mode="weighted", weights={"hp": 0.6, "atk": 0.6, "def": 0.1}))
        self.assertEqual(ctx_w.exception.code, "INVALID_WEIGHT")

        # invalid score_mode raises INVALID_SPEC
        with self.assertRaises(ScreenerError) as ctx_m:
            screen_snapshot(snap, FilterSpec(score_mode="bogus"))
        self.assertEqual(ctx_m.exception.code, "INVALID_SPEC")

    def test_legacy_preset_compat_without_score_mode(self):
        snap = _make_snapshot([
            _make_pal(1, 1, 1, 1, hp=80, atk=100, dfn=80),
            _make_pal(2, 1, 1, 2, hp=100, atk=60, dfn=100),
        ])
        legacy_dict = {
            "boxes": [1],
            "weights": {"hp": 0.25, "atk": 0.5, "def": 0.25},
        }
        spec = FilterSpec.from_dict(legacy_dict)
        self.assertEqual(spec.score_mode, "weighted")
        res = screen_snapshot(snap, spec)
        self.assertEqual([x.pal.instance_id for x in res.selected], ["inst-1", "inst-2"])
        self.assertEqual(res.selected[0].score, "90.00")

        none_field = FilterSpec.from_dict({"boxes": [1], "score_mode": None})
        self.assertEqual(none_field.score_mode, "weighted")

    def test_builtin_presets_valid_and_clean(self):
        import json
        from pal_screener.engine.screener import validate_spec

        profiles_dir = Path(__file__).resolve().parent.parent / "profiles"
        self.assertFalse((profiles_dir / "全终端_彩色词条普查.json").exists())

        expected_presets = [
            "搜索_全终端找指定帕鲁",
            "搜索_全终端找词条种马",
            "筛选_毕业战斗打手（三满100）",
            "筛选_准毕业输出培养（80+ 玻璃大炮）",
            "筛选_据点打工仔（纯看词条）",
        ]
        snap = _make_snapshot([
            _make_pal(1, 1, 1, 1, hp=100, atk=100, dfn=100, is_alpha=True),
            _make_pal(2, 5, 2, 3, hp=85, atk=90, dfn=80, is_alpha=False),
        ])
        for name in expected_presets:
            path = profiles_dir / f"{name}.json"
            self.assertTrue(path.exists(), f"Missing preset: {path}")
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            spec = FilterSpec.from_dict(raw)
            validate_spec(spec)
            res = screen_snapshot(snap, spec)
            self.assertIsNotNone(res)
            if name.startswith("搜索_"):
                self.assertEqual(spec.score_mode, "none")
                self.assertIsNone(spec.target_lock)
                self.assertIsNone(spec.limit)

    def test_save_discovery_and_manual_world_resolution(self):
        import os
        from pal_screener.sources.save_source import (
            discover_save_dirs,
            format_world_option_label,
            resolve_world_dir,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "SaveGames"
            steam_dir = root / "11111111111111111"
            w_old = steam_dir / "AAAA0000111122223333444455550001"
            w_new = steam_dir / "BBBB0000111122223333444455550002"
            w_backup = w_old / "backup" / "world" / "20260101"
            for d in (w_old, w_new, w_backup):
                (d / "Players").mkdir(parents=True, exist_ok=True)
                (d / "Level.sav").write_bytes(b"dummy")

            os.utime(w_old / "Level.sav", (1000, 1000))
            os.utime(w_new / "Level.sav", (2000, 2000))
            os.utime(w_backup / "Level.sav", (3000, 3000))

            dirs = discover_save_dirs(root)
            self.assertEqual(dirs, [w_new.resolve(), w_old.resolve()])

            # Resolving world dir, Players dir, Level.sav file, and Steam parent dir
            self.assertEqual(resolve_world_dir(w_old), w_old.resolve())
            self.assertEqual(resolve_world_dir(w_old / "Players"), w_old.resolve())
            self.assertEqual(resolve_world_dir(w_old / "Level.sav"), w_old.resolve())
            self.assertEqual(resolve_world_dir(steam_dir), w_new.resolve())

            # Privacy-masked world label hides full ID and username
            lbl = format_world_option_label(w_new)
            self.assertIn("...550002", lbl)
            self.assertNotIn("11111111111111111", lbl)
            self.assertNotIn("BBBB0000", lbl)

            with self.assertRaises(ScreenerError):
                resolve_world_dir(Path(td) / "nonexistent")


if __name__ == "__main__":
    unittest.main()
