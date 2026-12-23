"""Strategy A managed-lock ledger & undoable batch history persistence."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any, Optional
import uuid

from pal_screener.models import LockAction, PalRecord, ScreenerError
from pal_screener.paths import app_root

DEFAULT_HISTORY_PATH = app_root() / "cache" / "lock_history.json"
MAX_BATCHES = 50


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_batch_id(prefix: str = "batch") -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{prefix}_{ts}_{uuid.uuid4().hex[:6]}"


@dataclass
class ManagedPalEntry:
    instance_id: str
    species_zh: str
    managed_lock: int
    original_lock: int
    last_batch_id: str
    last_pos_code: str
    updated_at_iso: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ManagedPalEntry":
        return cls(
            instance_id=str(d["instance_id"]),
            species_zh=str(d.get("species_zh", "")),
            managed_lock=int(d["managed_lock"]),
            original_lock=int(d.get("original_lock", 0)),
            last_batch_id=str(d.get("last_batch_id", "")),
            last_pos_code=str(d.get("last_pos_code", "")),
            updated_at_iso=str(d.get("updated_at_iso", "")),
        )


@dataclass
class ManagedLedger:
    ledger_key: str
    species_zh: Optional[str] = None
    updated_at_iso: str = ""
    entries: dict[str, ManagedPalEntry] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_key": self.ledger_key,
            "species_zh": self.species_zh,
            "updated_at_iso": self.updated_at_iso,
            "entries": {k: v.to_dict() for k, v in self.entries.items()},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ManagedLedger":
        raw_entries = d.get("entries", {}) or {}
        return cls(
            ledger_key=str(d["ledger_key"]),
            species_zh=d.get("species_zh"),
            updated_at_iso=str(d.get("updated_at_iso", "")),
            entries={str(k): ManagedPalEntry.from_dict(v) for k, v in raw_entries.items()},
        )


@dataclass
class LockBatchItem:
    instance_id: str
    species_zh: str
    pos_code: str
    is_alpha: bool
    hp_iv: int
    atk_iv: int
    def_iv: int
    passive_ids: list[str]
    before_lock: int
    after_lock: int
    target_lock: int
    clicks_done: int
    status: str
    action_kind: str
    was_managed_before: bool
    managed_lock_before: Optional[int]
    original_lock_before: Optional[int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LockBatchItem":
        return cls(
            instance_id=str(d["instance_id"]),
            species_zh=str(d.get("species_zh", "")),
            pos_code=str(d.get("pos_code", "")),
            is_alpha=bool(d.get("is_alpha", False)),
            hp_iv=int(d.get("hp_iv", 0)),
            atk_iv=int(d.get("atk_iv", 0)),
            def_iv=int(d.get("def_iv", 0)),
            passive_ids=[str(x) for x in (d.get("passive_ids") or [])],
            before_lock=int(d["before_lock"]),
            after_lock=int(d["after_lock"]),
            target_lock=int(d["target_lock"]),
            clicks_done=int(d.get("clicks_done", 0)),
            status=str(d.get("status", "")),
            action_kind=str(d.get("action_kind", "lock")),
            was_managed_before=bool(d.get("was_managed_before", False)),
            managed_lock_before=(
                int(d["managed_lock_before"]) if d.get("managed_lock_before") is not None else None
            ),
            original_lock_before=(
                int(d["original_lock_before"]) if d.get("original_lock_before") is not None else None
            ),
        )


@dataclass
class LockBatchRecord:
    batch_id: str
    created_at_iso: str
    world_label: str
    storage_container_id: str
    ledger_key: str
    ledger_label: str
    batch_type: str  # "apply" | "sync" | "undo"
    status: str
    clicks_done: int
    items: list[LockBatchItem] = field(default_factory=list)
    undone_by_batch_id: Optional[str] = None
    reverts_batch_id: Optional[str] = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "created_at_iso": self.created_at_iso,
            "world_label": self.world_label,
            "storage_container_id": self.storage_container_id,
            "ledger_key": self.ledger_key,
            "ledger_label": self.ledger_label,
            "batch_type": self.batch_type,
            "status": self.status,
            "clicks_done": self.clicks_done,
            "undone_by_batch_id": self.undone_by_batch_id,
            "reverts_batch_id": self.reverts_batch_id,
            "error": self.error,
            "items": [it.to_dict() for it in self.items],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LockBatchRecord":
        return cls(
            batch_id=str(d["batch_id"]),
            created_at_iso=str(d.get("created_at_iso", "")),
            world_label=str(d.get("world_label", "")),
            storage_container_id=str(d.get("storage_container_id", "")),
            ledger_key=str(d.get("ledger_key", "")),
            ledger_label=str(d.get("ledger_label", "")),
            batch_type=str(d.get("batch_type", "apply")),
            status=str(d.get("status", "")),
            clicks_done=int(d.get("clicks_done", 0)),
            items=[LockBatchItem.from_dict(x) for x in (d.get("items") or [])],
            undone_by_batch_id=d.get("undone_by_batch_id"),
            reverts_batch_id=d.get("reverts_batch_id"),
            error=str(d.get("error", "")),
        )


def _norm_world_key(storage_container_id: Optional[str]) -> str:
    return (storage_container_id or "").strip() or "_default"


class LockHistoryStore:
    """Stores per-world Strategy A managed ledgers and undoable run batches."""

    def __init__(
        self,
        path: Path | str = DEFAULT_HISTORY_PATH,
        ledgers: Optional[dict[str, dict[str, ManagedLedger]]] = None,
        batches: Optional[list[LockBatchRecord]] = None,
    ):
        self.path = Path(path)
        self.ledgers: dict[str, dict[str, ManagedLedger]] = ledgers or {}
        self.batches: list[LockBatchRecord] = batches or []

    @classmethod
    def load(cls, path: Path | str = DEFAULT_HISTORY_PATH) -> "LockHistoryStore":
        p = Path(path)
        if not p.exists():
            return cls(path=p)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ScreenerError("HISTORY_CORRUPT", f"操作台账文件解析失败 ({p}): {exc}") from exc
        if not isinstance(raw, dict):
            raise ScreenerError("HISTORY_CORRUPT", f"操作台账格式错误 ({p})")

        ledgers: dict[str, dict[str, ManagedLedger]] = {}
        try:
            raw_ledgers = raw.get("ledgers") or {}
            for wkey, groups in raw_ledgers.items():
                if not isinstance(groups, dict):
                    continue
                ledgers[str(wkey)] = {
                    str(lk): ManagedLedger.from_dict(lv) for lk, lv in groups.items()
                }
            batches = [LockBatchRecord.from_dict(b) for b in (raw.get("batches") or [])]
        except Exception as exc:
            raise ScreenerError("HISTORY_CORRUPT", f"操作台账字段损坏 ({p}): {exc}") from exc
        return cls(path=p, ledgers=ledgers, batches=batches)

    def save(self, path: Optional[Path | str] = None) -> Path:
        dest = Path(path) if path is not None else self.path
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "ledgers": {
                wkey: {lk: lv.to_dict() for lk, lv in groups.items()}
                for wkey, groups in self.ledgers.items()
            },
            "batches": [b.to_dict() for b in self.batches],
        }
        tmp = dest.with_name(f".{dest.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, dest)
        return dest

    def get_ledger(self, storage_container_id: Optional[str], ledger_key: str) -> Optional[ManagedLedger]:
        wkey = _norm_world_key(storage_container_id)
        return self.ledgers.get(wkey, {}).get(ledger_key)

    def _ensure_ledger(
        self,
        storage_container_id: Optional[str],
        ledger_key: str,
        species_zh: Optional[str] = None,
    ) -> ManagedLedger:
        wkey = _norm_world_key(storage_container_id)
        groups = self.ledgers.setdefault(wkey, {})
        ledger = groups.get(ledger_key)
        if ledger is None:
            ledger = ManagedLedger(ledger_key=ledger_key, species_zh=species_zh, updated_at_iso=_now_iso())
            groups[ledger_key] = ledger
        elif species_zh and not ledger.species_zh:
            ledger.species_zh = species_zh
        return ledger

    def list_ledgers(self, storage_container_id: Optional[str]) -> list[ManagedLedger]:
        wkey = _norm_world_key(storage_container_id)
        groups = self.ledgers.get(wkey, {})
        return sorted(
            groups.values(),
            key=lambda l: (0 if l.entries else 1, l.updated_at_iso),
            reverse=False,
        ) if not groups else sorted(
            groups.values(),
            key=lambda l: (1 if l.entries else 0, l.updated_at_iso),
            reverse=True,
        )

    def get_batch(self, batch_id: str) -> Optional[LockBatchRecord]:
        for b in self.batches:
            if b.batch_id == batch_id:
                return b
        return None

    def get_latest_undoable_batch(self, storage_container_id: Optional[str]) -> Optional[LockBatchRecord]:
        target_cid = (storage_container_id or "").strip()
        for b in reversed(self.batches):
            if (b.storage_container_id or "").strip() != target_cid:
                continue
            if b.batch_type not in ("apply", "sync"):
                continue
            if b.undone_by_batch_id is not None:
                continue
            if any(it.clicks_done > 0 and it.after_lock != it.before_lock for it in b.items):
                return b
        return None

    def prune_synced_entries(
        self,
        storage_container_id: Optional[str],
        ledger_key: str,
        snapshot_pals_by_id: dict[str, PalRecord],
    ) -> int:
        ledger = self.get_ledger(storage_container_id, ledger_key)
        if ledger is None:
            return 0
        removed = 0
        for inst_id in list(ledger.entries.keys()):
            pal = snapshot_pals_by_id.get(inst_id)
            if pal is None:
                # May be temporarily in Party/Base — do not prune!
                continue
            entry = ledger.entries[inst_id]
            if int(pal.favorite_level) == entry.original_lock:
                del ledger.entries[inst_id]
                removed += 1
        if removed:
            ledger.updated_at_iso = _now_iso()
        return removed

    def record_forward_run(
        self,
        storage_container_id: str,
        world_label: str,
        ledger_key: str,
        ledger_label: str,
        batch_type: str,
        report: Any,
        actions: list[LockAction],
        species_zh: Optional[str] = None,
        snapshot_pals_by_id: Optional[dict[str, PalRecord]] = None,
    ) -> Optional[LockBatchRecord]:
        if getattr(report, "clicks_done", 0) <= 0:
            if (
                batch_type == "sync"
                and getattr(report, "status", "") in ("complete", "verified", "pending_save")
                and snapshot_pals_by_id is not None
            ):
                self.prune_synced_entries(storage_container_id, ledger_key, snapshot_pals_by_id)
            return None

        now = _now_iso()
        batch_id = _new_batch_id(batch_type)
        clean_key = (ledger_key or "").strip() or "默认台账"
        ledger = self._ensure_ledger(storage_container_id, clean_key, species_zh=species_zh)
        actions_by_id = {a.instance_id: a for a in actions if a.instance_id}

        items: list[LockBatchItem] = []
        for res in report.results:
            if res.clicks_done <= 0:
                continue
            inst_id = (getattr(res, "instance_id", "") or "").strip()
            act = actions_by_id.get(inst_id)
            if not inst_id:
                continue
            final_lv = res.after_lock if getattr(res, "after_lock", None) is not None else res.target_lock
            existing = ledger.entries.get(inst_id)
            was_managed_before = existing is not None
            managed_lock_before = existing.managed_lock if existing is not None else None
            original_lock_before = existing.original_lock if existing is not None else None
            action_kind = getattr(res, "action_kind", None) or (act.action_kind if act else "lock")
            sp_zh = getattr(res, "species_zh", "") or (act.species_zh if act else "")

            items.append(
                LockBatchItem(
                    instance_id=inst_id,
                    species_zh=sp_zh,
                    pos_code=res.pos_code,
                    is_alpha=act.is_alpha if act else False,
                    hp_iv=act.hp_iv if act else 0,
                    atk_iv=act.atk_iv if act else 0,
                    def_iv=act.def_iv if act else 0,
                    passive_ids=list(act.passive_ids or []) if act else [],
                    before_lock=int(res.before_lock),
                    after_lock=int(final_lv),
                    target_lock=int(res.target_lock),
                    clicks_done=int(res.clicks_done),
                    status=str(res.status),
                    action_kind=str(action_kind),
                    was_managed_before=was_managed_before,
                    managed_lock_before=managed_lock_before,
                    original_lock_before=original_lock_before,
                )
            )

            # Update Strategy A managed ledger AFTER capturing pre-state
            if final_lv == 0 or (
                action_kind == "unlock" and existing is not None and final_lv == existing.original_lock
            ):
                ledger.entries.pop(inst_id, None)
            elif final_lv in (1, 2, 3):
                if existing is not None:
                    existing.managed_lock = int(final_lv)
                    existing.last_batch_id = batch_id
                    existing.last_pos_code = res.pos_code
                    existing.updated_at_iso = now
                    if sp_zh:
                        existing.species_zh = sp_zh
                else:
                    ledger.entries[inst_id] = ManagedPalEntry(
                        instance_id=inst_id,
                        species_zh=sp_zh,
                        managed_lock=int(final_lv),
                        original_lock=int(res.before_lock),
                        last_batch_id=batch_id,
                        last_pos_code=res.pos_code,
                        updated_at_iso=now,
                    )

        ledger.updated_at_iso = now
        if (
            batch_type == "sync"
            and getattr(report, "status", "") in ("complete", "verified", "pending_save")
            and snapshot_pals_by_id is not None
        ):
            self.prune_synced_entries(storage_container_id, clean_key, snapshot_pals_by_id)

        batch = LockBatchRecord(
            batch_id=batch_id,
            created_at_iso=now,
            world_label=world_label,
            storage_container_id=(storage_container_id or "").strip(),
            ledger_key=clean_key,
            ledger_label=ledger_label or clean_key,
            batch_type=batch_type,
            status=str(getattr(report, "status", "complete")),
            clicks_done=int(getattr(report, "clicks_done", 0)),
            items=items,
            error=str(getattr(report, "error", "")),
        )
        self.batches.append(batch)
        if len(self.batches) > MAX_BATCHES:
            self.batches = self.batches[-MAX_BATCHES:]
        return batch

    def record_undo_run(
        self,
        orig_batch: LockBatchRecord,
        report: Any,
        actions: list[LockAction],
    ) -> Optional[LockBatchRecord]:
        if getattr(report, "clicks_done", 0) <= 0:
            return None

        now = _now_iso()
        undo_batch_id = _new_batch_id("undo")
        ledger = self._ensure_ledger(orig_batch.storage_container_id, orig_batch.ledger_key)
        orig_items_by_id = {it.instance_id: it for it in orig_batch.items if it.instance_id}
        actions_by_id = {a.instance_id: a for a in actions if a.instance_id}

        undo_items: list[LockBatchItem] = []
        for res in report.results:
            if res.clicks_done <= 0:
                continue
            inst_id = (getattr(res, "instance_id", "") or "").strip()
            if not inst_id:
                continue
            orig_item = orig_items_by_id.get(inst_id)
            act = actions_by_id.get(inst_id)
            final_lv = res.after_lock if getattr(res, "after_lock", None) is not None else res.target_lock
            existing = ledger.entries.get(inst_id)
            sp_zh = getattr(res, "species_zh", "") or (orig_item.species_zh if orig_item else "")

            undo_items.append(
                LockBatchItem(
                    instance_id=inst_id,
                    species_zh=sp_zh,
                    pos_code=res.pos_code,
                    is_alpha=act.is_alpha if act else (orig_item.is_alpha if orig_item else False),
                    hp_iv=act.hp_iv if act else (orig_item.hp_iv if orig_item else 0),
                    atk_iv=act.atk_iv if act else (orig_item.atk_iv if orig_item else 0),
                    def_iv=act.def_iv if act else (orig_item.def_iv if orig_item else 0),
                    passive_ids=list(act.passive_ids or []) if act else (list(orig_item.passive_ids) if orig_item else []),
                    before_lock=int(res.before_lock),
                    after_lock=int(final_lv),
                    target_lock=int(res.target_lock),
                    clicks_done=int(res.clicks_done),
                    status=str(res.status),
                    action_kind="undo",
                    was_managed_before=existing is not None,
                    managed_lock_before=existing.managed_lock if existing is not None else None,
                    original_lock_before=existing.original_lock if existing is not None else None,
                )
            )

            # Roll back ledger entry ONLY when the Pal actually returned to its pre-batch lock level
            if orig_item is not None and int(final_lv) == orig_item.before_lock:
                if orig_item.was_managed_before and orig_item.managed_lock_before is not None:
                    ledger.entries[inst_id] = ManagedPalEntry(
                        instance_id=inst_id,
                        species_zh=orig_item.species_zh or sp_zh,
                        managed_lock=int(orig_item.managed_lock_before),
                        original_lock=(
                            int(orig_item.original_lock_before)
                            if orig_item.original_lock_before is not None
                            else 0
                        ),
                        last_batch_id=undo_batch_id,
                        last_pos_code=res.pos_code,
                        updated_at_iso=now,
                    )
                else:
                    ledger.entries.pop(inst_id, None)

        ledger.updated_at_iso = now
        undo_batch = LockBatchRecord(
            batch_id=undo_batch_id,
            created_at_iso=now,
            world_label=orig_batch.world_label,
            storage_container_id=orig_batch.storage_container_id,
            ledger_key=orig_batch.ledger_key,
            ledger_label=orig_batch.ledger_label,
            batch_type="undo",
            status=str(getattr(report, "status", "complete")),
            clicks_done=int(getattr(report, "clicks_done", 0)),
            items=undo_items,
            reverts_batch_id=orig_batch.batch_id,
            error=str(getattr(report, "error", "")),
        )
        self.batches.append(undo_batch)
        if len(self.batches) > MAX_BATCHES:
            self.batches = self.batches[-MAX_BATCHES:]

        # Mark original batch undone only after full/verified/pending_save completion
        if getattr(report, "status", "") in ("complete", "verified", "pending_save"):
            target_orig = self.get_batch(orig_batch.batch_id)
            if target_orig is not None:
                target_orig.undone_by_batch_id = undo_batch.batch_id
        return undo_batch
