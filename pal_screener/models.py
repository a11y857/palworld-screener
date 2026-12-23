from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional


class ScreenerError(Exception):
    """Typed error raised by core modules (never calls sys.exit)."""

    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class PassiveInfo:
    id: str
    name_zh: str
    tier: str  # "rainbow" | "gold" | "white" | "red" | "unknown"
    rank: int = 0
    effect_zh: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PassiveInfo":
        return cls(
            id=str(d["id"]),
            name_zh=str(d.get("name_zh", d["id"])),
            tier=str(d.get("tier", "unknown")),
            rank=int(d.get("rank", 0)),
            effect_zh=str(d.get("effect_zh", "")),
        )


@dataclass
class PalRecord:
    instance_id: str
    slot_index: int
    box: int
    row: int
    col: int
    species_id: str
    base_species_id: str
    species_zh: str
    is_alpha: bool
    is_lucky: bool
    level: int
    condense_rank: int  # 1..5 (Save Rank; 1 = 0 stars, 5 = 4 stars)
    hp_iv: int
    atk_iv: int
    def_iv: int
    passives: list[PassiveInfo]
    favorite_level: int  # 0=unlocked, 1=I, 2=II, 3=III
    favorite_changed_by_friendship: bool = False
    gender: str = ""
    evidence_image: Optional[str] = None

    @property
    def pos_code(self) -> str:
        return f"B{self.box:02d}-R{self.row:02d}-C{self.col:02d}"

    @property
    def stars(self) -> int:
        return max(0, self.condense_rank - 1)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["passives"] = [p.to_dict() for p in self.passives]
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PalRecord":
        return cls(
            instance_id=str(d["instance_id"]),
            slot_index=int(d["slot_index"]),
            box=int(d["box"]),
            row=int(d["row"]),
            col=int(d["col"]),
            species_id=str(d["species_id"]),
            base_species_id=str(d["base_species_id"]),
            species_zh=str(d["species_zh"]),
            is_alpha=bool(d.get("is_alpha", False)),
            is_lucky=bool(d.get("is_lucky", False)),
            level=int(d.get("level", 1)),
            condense_rank=int(d.get("condense_rank", 1)),
            hp_iv=int(d["hp_iv"]),
            atk_iv=int(d["atk_iv"]),
            def_iv=int(d["def_iv"]),
            passives=[PassiveInfo.from_dict(p) for p in d.get("passives", [])],
            favorite_level=int(d.get("favorite_level", 0)),
            favorite_changed_by_friendship=bool(d.get("favorite_changed_by_friendship", False)),
            gender=str(d.get("gender", "")),
            evidence_image=d.get("evidence_image"),
        )


@dataclass
class SnapshotMeta:
    source_type: str  # "save" | "screen"
    save_path: str
    save_mtime_iso: str
    save_size_bytes: int
    parsed_at_iso: str
    parse_elapsed_sec: float
    total_boxes: int
    total_slots: int
    occupied_count: int
    storage_container_id: str = ""
    trailer_ok: bool = True
    world_label: str = ""
    anomalies: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SnapshotMeta":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class Snapshot:
    meta: SnapshotMeta
    pals: list[PalRecord]

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta": self.meta.to_dict(),
            "pals": [p.to_dict() for p in self.pals],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Snapshot":
        return cls(
            meta=SnapshotMeta.from_dict(d["meta"]),
            pals=[PalRecord.from_dict(p) for p in d.get("pals", [])],
        )


@dataclass
class FilterSpec:
    boxes: Optional[list[int]] = None  # None means all boxes
    species: Optional[str] = None  # Chinese name, alias, or internal ID
    min_hp: int = 0
    min_atk: int = 0
    min_def: int = 0
    required_traits: list[str] = field(default_factory=list)
    any_traits: list[str] = field(default_factory=list)
    trait_match: str = "all"  # legacy compatibility: "all" | "any"
    excluded_traits: list[str] = field(default_factory=list)
    alpha_only: bool = False
    alpha_priority: bool = True  # when sorting: alpha first (either overall tiebreak or strict priority)
    alpha_strict_first: bool = False  # if True, alpha ranks above non-alpha even before score
    attack_tiebreak: bool = True
    score_mode: str = "weighted"  # "none" | "sum" | "weighted"
    weights: dict[str, float] = field(default_factory=lambda: {"hp": 0.25, "atk": 0.5, "def": 0.25})
    exclude_favorited: bool = False
    max_favorite_level: Optional[int] = None
    limit: Optional[int] = None
    main_count: Optional[int] = None
    reserve_cutoff: Optional[int] = None
    flag_tiers: list[str] = field(default_factory=lambda: ["rainbow"])
    flag_rainbow_except: list[str] = field(default_factory=list)
    target_lock: Optional[int] = None  # default lock 1, 2, or 3 when no group override applies
    main_target_lock: Optional[int] = None  # lock level for 主力 (e.g., 2)
    reserve_target_lock: Optional[int] = None  # lock level for 预备队 (e.g., 1)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FilterSpec":
        kwargs = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        if not kwargs.get("score_mode"):
            kwargs["score_mode"] = "weighted"
        return cls(**kwargs)


@dataclass
class RankedPal:
    rank: int
    group: str  # "入选" | "主力" | "预备队"
    score: str  # "-" (none) | integer string (sum) | 2-decimal string (weighted)
    pal: PalRecord
    special_traits: list[PassiveInfo] = field(default_factory=list)
    target_lock: Optional[int] = None
    clicks_needed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "group": self.group,
            "score": self.score,
            "pal": self.pal.to_dict(),
            "special_traits": [p.to_dict() for p in self.special_traits],
            "target_lock": self.target_lock,
            "clicks_needed": self.clicks_needed,
        }


@dataclass
class SpecialFlaggedPal:
    pal: PalRecord
    special_traits: list[PassiveInfo]
    in_selected: bool
    selected_rank: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pal": self.pal.to_dict(),
            "special_traits": [p.to_dict() for p in self.special_traits],
            "in_selected": self.in_selected,
            "selected_rank": self.selected_rank,
        }


@dataclass
class LockAction:
    rank: int
    group: str
    box: int
    row: int
    col: int
    pos_code: str
    instance_id: str
    species_zh: str
    is_alpha: bool
    hp_iv: int
    atk_iv: int
    def_iv: int
    current_lock: int
    target_lock: int
    clicks_needed: int
    status: str  # "to_lock" | "already_at_target" | "already_higher" | "to_downgrade" | "to_unlock" | "to_restore"
    passive_ids: Optional[list[str]] = None
    exact_target: bool = False
    action_kind: str = "lock"  # "lock" | "downgrade" | "unlock" | "undo"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScreeningResult:
    meta: SnapshotMeta
    spec: FilterSpec
    scope_count: int
    qualified_count: int
    selected: list[RankedPal]
    special_flagged: list[SpecialFlaggedPal]
    lock_plan: list[LockAction]
    all_scope_pals: list[PalRecord] = field(default_factory=list)
    box_occupancy_pals: list[PalRecord] = field(default_factory=list)
    sync_notes: list[str] = field(default_factory=list)
    ledger_key: Optional[str] = None

    def to_dict(self, include_all_scope: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "meta": self.meta.to_dict(),
            "spec": self.spec.to_dict(),
            "ledger_key": self.ledger_key,
            "sync_notes": list(self.sync_notes),
            "summary": {
                "scope_count": self.scope_count,
                "qualified_count": self.qualified_count,
                "selected_count": len(self.selected),
                "selected_alpha_count": sum(1 for x in self.selected if x.pal.is_alpha),
                "special_flagged_count": len(self.special_flagged),
                "lock_actions_needing_clicks": sum(1 for a in self.lock_plan if a.clicks_needed > 0),
                "lock_actions_unlock": sum(1 for a in self.lock_plan if a.action_kind == "unlock" and a.clicks_needed > 0),
                "lock_actions_downgrade": sum(1 for a in self.lock_plan if a.action_kind == "downgrade" and a.clicks_needed > 0),
                "total_clicks_needed": sum(a.clicks_needed for a in self.lock_plan),
            },
            "selected": [x.to_dict() for x in self.selected],
            "special_flagged": [x.to_dict() for x in self.special_flagged],
            "lock_plan": [a.to_dict() for a in self.lock_plan],
        }
        if include_all_scope:
            d["all_scope_pals"] = [p.to_dict() for p in self.all_scope_pals]
        return d
