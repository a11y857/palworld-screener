"""Read-only Palworld save file data source (supports PlM1 Oodle and PlZ zlib)."""
from __future__ import annotations

import datetime as dt
import os
import shutil
import time
import zlib
from pathlib import Path
from typing import Any, Optional

import ooz
from palworld_save_tools.archive import FArchiveReader
from palworld_save_tools.gvas import GvasFile, GvasHeader
from palworld_save_tools.paltypes import PALWORLD_CUSTOM_PROPERTIES, PALWORLD_TYPE_HINTS

from pal_screener.data.dictionary import get_passive_info, get_species_zh
from pal_screener.models import PalRecord, ScreenerError, Snapshot, SnapshotMeta
from pal_screener.paths import app_root
from pal_screener.sources.base import PalSource, ProgressCallback

DEFAULT_SNAPSHOT_DIR = app_root() / "cache" / "save_snapshot"

KEEP_WORLD_KEYS = {
    ".worldSaveData.CharacterSaveParameterMap",
    ".worldSaveData.CharacterContainerSaveData",
}


class _SelectiveFArchiveReader(FArchiveReader):
    """Skip unrelated worldSaveData sections in O(1) while handling Palworld 1.1 types."""

    def internal_copy(self, data: bytes, debug: bool) -> "_SelectiveFArchiveReader":
        return _SelectiveFArchiveReader(
            data,
            self.type_hints,
            self.custom_properties,
            debug=debug,
            allow_nan=self.allow_nan,
        )

    def prop_value(self, type_name: str, struct_type_name: str, path: str) -> Any:
        if type_name == "Int64Property":
            return self.i64()
        if type_name == "UInt64Property":
            return self.u64()
        if type_name == "UInt32Property":
            return self.u32()
        if type_name == "Int8Property":
            return int.from_bytes(self.read(1), "little", signed=True)
        if type_name == "ByteProperty":
            return self.byte()
        if type_name == "FloatProperty":
            return self.float()
        if type_name == "DoubleProperty":
            return self.double()
        if type_name == "StrProperty":
            return self.fstring()
        return super().prop_value(type_name, struct_type_name, path)

    def property(
        self,
        type_name: str,
        size: int,
        path: str,
        nested_caller_path: str = "",
    ) -> dict[str, Any]:
        if path.startswith(".worldSaveData.") and path.count(".") == 2 and path not in KEEP_WORLD_KEYS:
            if type_name == "StructProperty":
                self.fstring()
                self.guid()
                self.optional_guid()
                self.read(size)
            elif type_name == "MapProperty":
                self.fstring()
                self.fstring()
                self.optional_guid()
                self.read(size)
            elif type_name in ("ArrayProperty", "SetProperty"):
                self.fstring()
                self.optional_guid()
                self.read(size)
            elif type_name in ("EnumProperty", "ByteProperty"):
                self.fstring()
                self.optional_guid()
                self.read(size)
            elif type_name == "BoolProperty":
                self.bool()
                self.optional_guid()
                if size > 0:
                    self.read(size)
            else:
                self.optional_guid()
                self.read(size)
            return {"type": type_name, "skipped": True, "size": size}

        if type_name == "UInt64Property":
            return {"id": self.optional_guid(), "value": self.u64(), "type": type_name}
        if type_name == "DoubleProperty":
            return {"id": self.optional_guid(), "value": self.double(), "type": type_name}
        if type_name == "Int8Property":
            return {
                "id": self.optional_guid(),
                "value": int.from_bytes(self.read(1), "little", signed=True),
                "type": type_name,
            }
        if type_name == "SetProperty":
            set_type = self.fstring()
            _id = self.optional_guid()
            raw_set = self.read(size)
            return {"set_type": set_type, "id": _id, "skipped_len": len(raw_set), "type": type_name}
        return super().property(type_name, size, path, nested_caller_path)


def _lenient_character_decode(reader: FArchiveReader, type_name: str, size: int, path: str) -> dict[str, Any]:
    if type_name != "ArrayProperty":
        raise ScreenerError("SAVE_FORMAT_ERROR", f"Expected ArrayProperty for character RawData, got {type_name}")
    value = reader.property(type_name, size, path, nested_caller_path=path)
    char_bytes = bytes(value["value"]["values"])
    sub = reader.internal_copy(char_bytes, debug=False)
    obj = sub.properties_until_end()
    trailing = sub.read_to_end()
    value["value"] = {"object": obj, "trailing_len": len(trailing)}
    return value


def _lenient_container_slot_decode(reader: FArchiveReader, type_name: str, size: int, path: str) -> dict[str, Any]:
    if type_name != "ArrayProperty":
        raise ScreenerError("SAVE_FORMAT_ERROR", f"Expected ArrayProperty for slot RawData, got {type_name}")
    value = reader.property(type_name, size, path, nested_caller_path=path)
    slot_bytes = bytes(value["value"]["values"])
    sub = reader.internal_copy(slot_bytes, debug=False)
    player_uid = sub.guid()
    instance_id = sub.guid()
    trailing = sub.read_to_end()
    value["value"] = {
        "player_uid": player_uid,
        "instance_id": instance_id,
        "trailing_len": len(trailing),
    }
    return value


_MINIMAL_CUSTOM_PROPS = {
    ".worldSaveData.CharacterSaveParameterMap.Value.RawData": (_lenient_character_decode, None),
    ".worldSaveData.CharacterContainerSaveData.Value.Slots.Slots.RawData": (_lenient_container_slot_decode, None),
}


def _unwrap(prop: Any) -> Any:
    if isinstance(prop, dict) and "value" in prop:
        return prop["value"]
    return prop


def _unwrap_deep(prop: Any, default: Any = None) -> Any:
    if prop is None:
        return default
    cur = prop
    while isinstance(cur, dict) and "value" in cur:
        cur = cur["value"]
    return default if cur is None else cur


def get_default_savegames_root() -> Optional[Path]:
    """Return standard %LOCALAPPDATA%\\Pal\\Saved\\SaveGames path if LOCALAPPDATA is set."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    return Path(local_app_data) / "Pal" / "Saved" / "SaveGames"


def _scan_level_savs_under(root: Path) -> list[tuple[float, Path]]:
    """Find candidate world dirs containing Level.sav under root (excluding backup folders)."""
    seen: set[Path] = set()
    found: list[tuple[float, Path]] = []
    for pattern in ("*/*/Level.sav", "*/Level.sav"):
        for level_sav in root.glob(pattern):
            try:
                rel_parts = [p.lower() for p in level_sav.relative_to(root).parts[:-1]]
                if "backup" in rel_parts:
                    continue
                world_dir = level_sav.parent.resolve()
                if world_dir in seen:
                    continue
                seen.add(world_dir)
                found.append((level_sav.stat().st_mtime, world_dir))
            except OSError:
                continue
    found.sort(key=lambda x: -x[0])
    return found


def discover_save_dirs(save_games_root: Optional[Path | str] = None) -> list[Path]:
    """Return Palworld save world directories containing Level.sav, newest first."""
    root = Path(save_games_root) if save_games_root is not None else get_default_savegames_root()
    if root is None or not root.exists():
        return []
    return [d for _, d in _scan_level_savs_under(root)]


def resolve_world_dir(path: Path | str) -> Path:
    """Resolve a user-chosen save directory (world dir, Players dir, Level.sav, or parent folder)."""
    p = Path(path).expanduser()
    if not p.exists():
        raise ScreenerError("SAVE_NOT_FOUND", f"指定的存档路径不存在: {p}")
    if p.is_file():
        if p.name.lower() == "level.sav":
            return p.parent.resolve()
        raise ScreenerError("SAVE_NOT_FOUND", f"请选择包含 Level.sav 的世界存档文件夹，而不是文件: {p.name}")
    if (p / "Level.sav").is_file():
        return p.resolve()
    if p.name.lower() == "players" and (p.parent / "Level.sav").is_file():
        return p.parent.resolve()
    sub_worlds = _scan_level_savs_under(p)
    if sub_worlds:
        return sub_worlds[0][1]
    raise ScreenerError(
        "SAVE_NOT_FOUND",
        f"在所选目录中未找到 Level.sav: {p}（请选择包含 Level.sav 与 Players 文件夹的世界存档目录）",
    )


def format_world_option_label(world_dir: Path, is_custom: bool = False) -> str:
    """Format a privacy-safe world label (masks full path & SteamID, shows tail ID + mtime)."""
    name = world_dir.name
    short_id = f"...{name[-6:]}" if len(name) > 6 else name
    prefix = "自定义" if is_custom else "世界"
    level_sav = world_dir / "Level.sav"
    try:
        mtime = dt.datetime.fromtimestamp(level_sav.stat().st_mtime).strftime("%m-%d %H:%M")
        return f"{prefix} {short_id} ({mtime})"
    except OSError:
        return f"{prefix} {short_id}"


def find_player_sav(world_dir: Path) -> Path:
    players_dir = world_dir / "Players"
    if not players_dir.exists():
        raise ScreenerError("PLAYER_SAVE_NOT_FOUND", f"存档目录缺少 Players 文件夹: {world_dir}")
    # Single-player host is almost always 00000000000000000000000000000001.sav
    host = players_dir / "00000000000000000000000000000001.sav"
    if host.exists():
        return host
    savs = sorted(players_dir.glob("*.sav"), key=lambda p: -p.stat().st_mtime)
    if not savs:
        raise ScreenerError("PLAYER_SAVE_NOT_FOUND", f"Players 目录下未找到玩家存档: {players_dir}")
    return savs[0]


def safe_copy_readonly(src: Path, dst: Path, retries: int = 5, delay: float = 1.0) -> tuple[int, float]:
    """Copy a save file safely without modifying src, retrying if the 30s auto-save writes mid-copy."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            st_before = src.stat()
            sig_before = (st_before.st_size, st_before.st_mtime_ns)
            shutil.copy2(src, dst)
            st_after = src.stat()
            sig_after = (st_after.st_size, st_after.st_mtime_ns)
            if sig_before != sig_after:
                if attempt < retries:
                    time.sleep(delay)
                    continue
                raise ScreenerError("SAVE_CHANGING", f"存档 {src.name} 在复制期间持续变化，请稍后重试。")
            return st_before.st_size, st_before.st_mtime
        except OSError as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(delay)
    raise ScreenerError("SAVE_COPY_FAILED", f"无法只读复制存档 {src}: {last_err}")


def safe_copy_pair_readonly(
    level_src: Path,
    player_src: Path,
    level_dst: Path,
    player_dst: Path,
    retries: int = 5,
    delay: float = 1.0,
) -> tuple[int, float]:
    """Copy Level.sav and player.sav together as a consistent read-only snapshot pair."""
    level_dst.parent.mkdir(parents=True, exist_ok=True)
    player_dst.parent.mkdir(parents=True, exist_ok=True)
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            l_before = level_src.stat()
            p_before = player_src.stat()
            sig_before = (
                (l_before.st_size, l_before.st_mtime_ns),
                (p_before.st_size, p_before.st_mtime_ns),
            )
            shutil.copy2(level_src, level_dst)
            shutil.copy2(player_src, player_dst)
            l_after = level_src.stat()
            p_after = player_src.stat()
            sig_after = (
                (l_after.st_size, l_after.st_mtime_ns),
                (p_after.st_size, p_after.st_mtime_ns),
            )
            if sig_before != sig_after:
                if attempt < retries:
                    time.sleep(delay)
                    continue
                raise ScreenerError("SAVE_CHANGING", "存档文件在成对复制期间持续变化，请稍后重试。")
            return l_before.st_size, l_before.st_mtime
        except OSError as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(delay)
    raise ScreenerError("SAVE_COPY_FAILED", f"无法只读复制存档对 {level_src}: {last_err}")


def decompress_sav(path: Path) -> bytes:
    data = path.read_bytes()
    if len(data) < 12:
        raise ScreenerError("SAVE_CORRUPT", f"存档文件过小或损坏: {path}")
    uncompressed_len = int.from_bytes(data[0:4], "little")
    compressed_len = int.from_bytes(data[4:8], "little")
    magic = data[8:11]
    save_type = data[11]
    offset = 12
    if magic == b"CNK":
        if len(data) < 24:
            raise ScreenerError("SAVE_CORRUPT", f"{path.name}: CNK 头部截断")
        uncompressed_len = int.from_bytes(data[12:16], "little")
        compressed_len = int.from_bytes(data[16:20], "little")
        magic = data[20:23]
        save_type = data[23]
        offset = 24

    if magic == b"PlM":
        if compressed_len != len(data) - offset:
            raise ScreenerError("SAVE_CORRUPT", f"{path.name}: PlM 压缩长度不匹配")
        try:
            raw = ooz.decompress(data[offset:], uncompressed_len)
        except Exception as exc:
            raise ScreenerError("SAVE_CORRUPT", f"{path.name}: PlM 解压失败，请重试复制 ({exc})") from exc
    elif magic == b"PlZ":
        try:
            raw = zlib.decompress(data[offset:])
            if save_type == 0x32:
                raw = zlib.decompress(raw)
        except Exception as exc:
            raise ScreenerError("SAVE_CORRUPT", f"{path.name}: PlZ 解压失败，请重试复制 ({exc})") from exc
    else:
        raise ScreenerError("SAVE_UNSUPPORTED", f"{path.name}: 未知压缩格式 {magic!r}")

    if len(raw) != uncompressed_len:
        raise ScreenerError("SAVE_CORRUPT", f"{path.name}: 解压长度不匹配 ({len(raw)} != {uncompressed_len})")
    return raw


class SaveFileSource(PalSource):
    """Strictly read-only Palworld save file source."""

    def __init__(
        self,
        world_dir: Optional[Path | str] = None,
        snapshot_dir: Optional[Path | str] = None,
        use_existing_snapshot: bool = False,
        snapshot_level_path: Optional[Path | str] = None,
        snapshot_player_path: Optional[Path | str] = None,
    ):
        self.world_dir = Path(world_dir) if world_dir else None
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else DEFAULT_SNAPSHOT_DIR
        self.use_existing_snapshot = use_existing_snapshot
        self.snapshot_level_path = Path(snapshot_level_path) if snapshot_level_path else None
        self.snapshot_player_path = Path(snapshot_player_path) if snapshot_player_path else None

    def load_snapshot(self, on_progress: Optional[ProgressCallback] = None) -> Snapshot:
        t0 = time.perf_counter()

        def emit(cur: int, total: int, msg: str) -> None:
            if on_progress:
                on_progress(cur, total, msg)

        if self.use_existing_snapshot:
            snap_level = self.snapshot_level_path or (self.snapshot_dir / "Level.sav")
            snap_player = self.snapshot_player_path or (self.snapshot_dir / "player.sav")
            if not snap_level.exists() or not snap_player.exists():
                raise ScreenerError("SNAPSHOT_NOT_FOUND", f"未找到存档副本: {snap_level}")
            st = snap_level.stat()
            save_path_str = str(snap_level)
            save_size, save_mtime = st.st_size, st.st_mtime
            world_label = f"副本:{snap_level.name}"
            emit(1, 4, "正在读取本地存档副本...")
        else:
            wdir = self.world_dir
            if wdir is None:
                dirs = discover_save_dirs()
                if not dirs:
                    raise ScreenerError(
                        "SAVE_NOT_FOUND",
                        "未在默认路径 %LOCALAPPDATA%\\Pal\\Saved\\SaveGames 中找到存档；"
                        "若存档在其他位置，请点击界面顶部「选择目录...」或使用 --save-dir 手动指定。",
                    )
                wdir = dirs[0]
            else:
                wdir = resolve_world_dir(wdir)
            level_src = wdir / "Level.sav"
            if not level_src.exists():
                raise ScreenerError("SAVE_NOT_FOUND", f"未找到 Level.sav: {level_src}")
            player_src = find_player_sav(wdir)
            emit(1, 4, "正在成对只读复制存档副本（不碰原存档）...")
            snap_level = self.snapshot_dir / "Level.sav"
            snap_player = self.snapshot_dir / "player.sav"
            save_size, save_mtime = safe_copy_pair_readonly(level_src, player_src, snap_level, snap_player)
            save_path_str = str(level_src)
            world_label = f"世界...{wdir.name[-6:]} / {player_src.stem[-4:]}"

        emit(2, 4, "正在解压并解析玩家存档...")
        p_raw = decompress_sav(snap_player)
        player_gvas = GvasFile.read(p_raw, PALWORLD_TYPE_HINTS, PALWORLD_CUSTOM_PROPERTIES)
        p_save = player_gvas.properties["SaveData"]["value"]
        storage_id = str(_unwrap(p_save["PalStorageContainerId"]["value"]["ID"]))

        emit(3, 4, "正在解压并解析世界终端数据...")
        l_raw = decompress_sav(snap_level)
        with _SelectiveFArchiveReader(
            l_raw,
            type_hints=PALWORLD_TYPE_HINTS,
            custom_properties=_MINIMAL_CUSTOM_PROPS,
        ) as reader:
            GvasHeader.read(reader)
            level_props = reader.properties_until_end()
            trailer = reader.read_to_end()

        trailer_ok = trailer == b"\x00\x00\x00\x00"
        if not trailer_ok:
            raise ScreenerError(
                "SAVE_ALIGNMENT_ERROR",
                f"世界存档解析校验尾巴异常: {trailer[:16]!r}（可能游戏版本已更新导致结构变化）",
            )

        wsd = level_props["worldSaveData"]["value"]
        containers = wsd["CharacterContainerSaveData"]["value"]
        target_container = None
        for c in containers:
            if str(_unwrap(c["key"]["ID"])) == storage_id:
                target_container = c["value"]
                break
        if target_container is None:
            raise ScreenerError("CONTAINER_NOT_FOUND", f"未在世界存档中找到帕鲁终端容器: {storage_id}")

        slots = target_container["Slots"]["value"]["values"]
        slot_num = int(_unwrap_deep(target_container.get("SlotNum"), 0))
        char_map: dict[str, dict[str, Any]] = {}
        for entry in wsd["CharacterSaveParameterMap"]["value"]:
            inst_id = str(_unwrap(entry["key"]["InstanceId"]))
            char_map[inst_id] = entry["value"]["RawData"]["value"]["object"]["SaveParameter"]["value"]

        emit(4, 4, "正在整理帕鲁属性与词条...")
        pals: list[PalRecord] = []
        anomalies: list[str] = []
        seen_slots: set[int] = set()
        seen_ids: set[str] = set()
        max_slot_idx = -1
        for s in slots:
            slot_idx = int(_unwrap_deep(s.get("SlotIndex"), 0))
            if slot_idx > max_slot_idx:
                max_slot_idx = slot_idx
            inst_id = str(s["RawData"]["value"]["instance_id"])
            if inst_id == "00000000-0000-0000-0000-000000000000":
                continue
            if slot_idx < 0 or (slot_num > 0 and slot_idx >= slot_num):
                anomalies.append(f"槽位越界: {slot_idx} (SlotNum={slot_num})")
                continue
            if slot_idx in seen_slots:
                anomalies.append(f"重复槽位: {slot_idx}")
                continue
            if inst_id in seen_ids:
                anomalies.append(f"重复实例ID: {inst_id[:8]}")
                continue
            sp = char_map.get(inst_id)
            if sp is None:
                anomalies.append(f"槽位 {slot_idx} 缺少角色记录 ({inst_id[:8]})")
                continue

            rev_slot = _unwrap(sp.get("SlotId"))
            if isinstance(rev_slot, dict):
                rev_cid_obj = _unwrap(rev_slot.get("ContainerId"))
                rev_cid = str(_unwrap(rev_cid_obj.get("ID"))) if isinstance(rev_cid_obj, dict) else ""
                if rev_cid and rev_cid != storage_id:
                    anomalies.append(f"槽位 {slot_idx} 角色反向容器不一致 ({inst_id[:8]})")
                if "SlotIndex" in rev_slot:
                    rev_idx = int(_unwrap_deep(rev_slot.get("SlotIndex"), slot_idx))
                    if rev_idx != slot_idx:
                        anomalies.append(f"槽位 {slot_idx} 角色反向槽位不一致 ({rev_idx}, {inst_id[:8]})")

            char_id = str(_unwrap_deep(sp.get("CharacterID"), ""))
            species_zh, base_species_id, is_alpha = get_species_zh(char_id)
            is_lucky = bool(_unwrap_deep(sp.get("IsRarePal"), False))
            level = int(_unwrap_deep(sp.get("Level"), 1))
            condense_rank = int(_unwrap_deep(sp.get("Rank"), 1))
            hp_iv = int(_unwrap_deep(sp.get("Talent_HP"), 0))
            atk_iv = int(_unwrap_deep(sp.get("Talent_Shot"), 0))
            def_iv = int(_unwrap_deep(sp.get("Talent_Defense"), 0))
            fav_level = int(_unwrap_deep(sp.get("FavoriteIndex"), 0))
            for label, val, lo, hi in (
                ("生命潜力", hp_iv, 0, 100),
                ("攻击潜力", atk_iv, 0, 100),
                ("防御潜力", def_iv, 0, 100),
                ("收藏等级", fav_level, 0, 3),
            ):
                if not (lo <= val <= hi):
                    anomalies.append(f"槽位 {slot_idx} {label}越界: {val} ({inst_id[:8]})")
            fav_friend = bool(_unwrap_deep(sp.get("bFavoriteChangedByFriendship"), False))
            gender_raw = str(_unwrap_deep(sp.get("Gender"), ""))
            gender = "雌" if "Female" in gender_raw else ("雄" if "Male" in gender_raw else "")

            ps_val = _unwrap(sp.get("PassiveSkillList"))
            raw_passives = ps_val.get("values", []) if isinstance(ps_val, dict) else []
            passives = [get_passive_info(str(pid)) for pid in raw_passives]

            seen_slots.add(slot_idx)
            seen_ids.add(inst_id)
            box = slot_idx // 30 + 1
            row = (slot_idx % 30) // 6 + 1
            col = (slot_idx % 6) + 1
            pals.append(
                PalRecord(
                    instance_id=inst_id,
                    slot_index=slot_idx,
                    box=box,
                    row=row,
                    col=col,
                    species_id=char_id,
                    base_species_id=base_species_id,
                    species_zh=species_zh,
                    is_alpha=is_alpha,
                    is_lucky=is_lucky,
                    level=level,
                    condense_rank=condense_rank,
                    hp_iv=hp_iv,
                    atk_iv=atk_iv,
                    def_iv=def_iv,
                    passives=passives,
                    favorite_level=fav_level,
                    favorite_changed_by_friendship=fav_friend,
                    gender=gender,
                )
            )

        pals.sort(key=lambda p: (p.box, p.row, p.col))
        total_slots = max(slot_num, (max_slot_idx + 1) if max_slot_idx >= 0 else 0, 960)
        total_boxes = max(32, (total_slots + 29) // 30)
        elapsed = round(time.perf_counter() - t0, 3)
        now_iso = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        mtime_iso = dt.datetime.fromtimestamp(save_mtime).astimezone().isoformat(timespec="seconds")
        meta = SnapshotMeta(
            source_type="save",
            save_path=save_path_str,
            save_mtime_iso=mtime_iso,
            save_size_bytes=save_size,
            parsed_at_iso=now_iso,
            parse_elapsed_sec=elapsed,
            total_boxes=total_boxes,
            total_slots=total_slots,
            occupied_count=len(pals),
            storage_container_id=storage_id,
            trailer_ok=trailer_ok,
            world_label=world_label,
            anomalies=anomalies,
        )
        return Snapshot(meta=meta, pals=pals)
