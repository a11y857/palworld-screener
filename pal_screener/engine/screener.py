"""Pure deterministic filtering, scoring, ranking, and special-trait flagging engine.

Rules:
- Zero print() calls, zero sys.exit() calls.
- Exact Decimal arithmetic for weighted scoring.
- Never mutates Snapshot or PalRecord objects.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Callable, Optional

from pal_screener.data.dictionary import (
    canonicalize_species_query,
    is_exact_species_query,
    search_species,
    trait_matches,
)
from pal_screener.locker.plan import build_lock_plan, build_sync_lock_plan
from pal_screener.storage.lock_history import ManagedLedger
from pal_screener.models import (
    FilterSpec,
    PalRecord,
    PassiveInfo,
    RankedPal,
    ScreenerError,
    ScreeningResult,
    Snapshot,
    SpecialFlaggedPal,
)


VALID_SCORE_MODES = ("none", "sum", "weighted")


def _to_dec(value: object, name: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ScreenerError("INVALID_WEIGHT", f"权重 {name} 不是合法数字: {value}") from exc
    if not d.is_finite() or d < 0:
        raise ScreenerError("INVALID_WEIGHT", f"权重 {name} 必须为非负有限数字: {value}")
    return d


def resolve_trait_groups(spec: FilterSpec) -> tuple[list[str], list[str]]:
    """Return (required_traits, any_traits), honoring legacy trait_match='any' presets."""
    req = [t.strip() for t in spec.required_traits if t.strip()]
    opt = [t.strip() for t in spec.any_traits if t.strip()]
    if spec.trait_match == "any" and req and not opt:
        return [], req
    return req, opt


def validate_spec(spec: FilterSpec) -> dict[str, Decimal]:
    if spec.trait_match not in ("all", "any"):
        raise ScreenerError("INVALID_SPEC", f"trait_match 必须是 'all' 或 'any'，收到: {spec.trait_match}")
    req_traits, any_traits = resolve_trait_groups(spec)
    if len(req_traits) + len(any_traits) > 4:
        raise ScreenerError(
            "INVALID_SPEC",
            f"必选词条（{len(req_traits)} 个）与任选词条（{len(any_traits)} 个）合计不能超过 4 个（当前共 {len(req_traits) + len(any_traits)} 个）。",
        )
    for name in ("min_hp", "min_atk", "min_def"):
        val = getattr(spec, name)
        if not (0 <= val <= 100):
            raise ScreenerError("INVALID_SPEC", f"{name} 必须在 0..100 范围内，收到: {val}")
    if spec.limit is not None and spec.limit < 0:
        raise ScreenerError("INVALID_SPEC", f"limit 不能为负数: {spec.limit}")
    if spec.main_count is not None and spec.main_count < 0:
        raise ScreenerError("INVALID_SPEC", f"main_count 不能为负数: {spec.main_count}")
    if spec.reserve_cutoff is not None and spec.reserve_cutoff < 0:
        raise ScreenerError("INVALID_SPEC", f"reserve_cutoff 不能为负数: {spec.reserve_cutoff}")
    if spec.reserve_cutoff is not None and spec.main_count is not None and spec.reserve_cutoff < spec.main_count:
        raise ScreenerError("INVALID_SPEC", "reserve_cutoff 不能小于 main_count")
    if spec.max_favorite_level is not None and spec.max_favorite_level not in (0, 1, 2, 3):
        raise ScreenerError("INVALID_SPEC", f"max_favorite_level 必须为 0/1/2/3 或 None，收到: {spec.max_favorite_level}")
    for lock_field in ("target_lock", "main_target_lock", "reserve_target_lock"):
        val = getattr(spec, lock_field)
        if val is not None and val not in (1, 2, 3):
            raise ScreenerError("INVALID_SPEC", f"{lock_field} 必须为 1/2/3 或 None，收到: {val}")
    if spec.boxes is not None:
        if any((not isinstance(b, int) or b < 1) for b in spec.boxes):
            raise ScreenerError("INVALID_SPEC", f"boxes 包含非法盒号: {spec.boxes}")
    if spec.score_mode not in VALID_SCORE_MODES:
        raise ScreenerError(
            "INVALID_SPEC",
            f"score_mode 必须是 'none'、'sum' 或 'weighted'，收到: {spec.score_mode}",
        )

    if spec.score_mode == "none":
        return {"hp": Decimal("0"), "atk": Decimal("0"), "def": Decimal("0")}
    if spec.score_mode == "sum":
        return {"hp": Decimal("1"), "atk": Decimal("1"), "def": Decimal("1")}

    w = {
        "hp": _to_dec(spec.weights.get("hp", 0.25), "hp"),
        "atk": _to_dec(spec.weights.get("atk", 0.5), "atk"),
        "def": _to_dec(spec.weights.get("def", 0.25), "def"),
    }
    total = w["hp"] + w["atk"] + w["def"]
    if total <= 0:
        raise ScreenerError("INVALID_WEIGHT", "权重总和必须大于 0")
    if abs(total - Decimal("1")) > Decimal("0.000001"):
        raise ScreenerError("INVALID_WEIGHT", f"权重总和必须等于 1，当前为 {total}")
    return w


def find_special_traits(
    pal: PalRecord,
    flag_tiers: list[str],
    flag_rainbow_except: list[str],
) -> list[PassiveInfo]:
    if not flag_tiers:
        return []
    tier_set = {t.strip().lower() for t in flag_tiers if t.strip()}
    out: list[PassiveInfo] = []
    for passive in pal.passives:
        if passive.tier.lower() not in tier_set:
            continue
        if passive.tier.lower() == "rainbow" and any(
            trait_matches(passive, exc) for exc in flag_rainbow_except
        ):
            continue
        out.append(passive)
    return out


def _matches_species(pal: PalRecord, target_query: str) -> bool:
    canon = canonicalize_species_query(target_query)
    if pal.species_zh == canon:
        return True
    if pal.species_zh == target_query.strip():
        return True
    if pal.base_species_id.lower() == target_query.strip().lower():
        return True
    if pal.species_id.lower() == target_query.strip().lower():
        return True
    return False


def _build_species_matcher(target_query: str, snapshot_pals: list[PalRecord]) -> Callable[[PalRecord], bool]:
    raw_q = target_query.strip()
    q_lower = raw_q.lower()
    canon = canonicalize_species_query(raw_q)

    is_exact = is_exact_species_query(raw_q) or any(
        p.species_zh == raw_q
        or p.species_zh == canon
        or p.base_species_id.lower() == q_lower
        or p.species_id.lower() == q_lower
        for p in snapshot_pals
    )
    if is_exact:
        return lambda pal: (
            pal.species_zh == canon
            or pal.species_zh == raw_q
            or pal.base_species_id.lower() == q_lower
            or pal.species_id.lower() == q_lower
        )

    matched_names = {entry["name_zh"] for entry in search_species(raw_q, limit=100)}
    return lambda pal: (
        pal.species_zh in matched_names
        or q_lower in pal.species_zh.lower()
        or q_lower in pal.base_species_id.lower()
        or q_lower in pal.species_id.lower()
    )


def screen_snapshot(
    snapshot: Snapshot,
    spec: FilterSpec,
    managed_ledger: Optional[ManagedLedger] = None,
    sync_ledger: bool = False,
) -> ScreeningResult:
    weights = validate_spec(spec)
    box_set = set(spec.boxes) if spec.boxes is not None else None
    req_traits, any_traits = resolve_trait_groups(spec)
    exc_traits = [t.strip() for t in spec.excluded_traits if t.strip()]
    except_rainbow = [t.strip() for t in spec.flag_rainbow_except if t.strip()]
    managed_ids = set(managed_ledger.entries.keys()) if (sync_ledger and managed_ledger is not None) else None

    # Step 1: Scope filter (box occupancy + species scope)
    species_matcher = _build_species_matcher(spec.species, snapshot.pals) if spec.species else None
    box_occupancy_pals: list[PalRecord] = []
    scope_pals: list[PalRecord] = []
    for p in snapshot.pals:
        if box_set is not None and p.box not in box_set:
            continue
        box_occupancy_pals.append(p)
        if species_matcher is not None and not species_matcher(p):
            continue
        scope_pals.append(p)

    # Step 2: Qualification filter
    qualified: list[tuple[Decimal, PalRecord, list[PassiveInfo]]] = []
    for p in scope_pals:
        if p.hp_iv < spec.min_hp or p.atk_iv < spec.min_atk or p.def_iv < spec.min_def:
            continue
        if spec.alpha_only and not p.is_alpha:
            continue
        is_managed = managed_ids is not None and p.instance_id in managed_ids
        if spec.exclude_favorited and p.favorite_level > 0 and not is_managed:
            continue
        if spec.max_favorite_level is not None and p.favorite_level > spec.max_favorite_level and not is_managed:
            continue
        if req_traits and not all(
            any(trait_matches(ps, req) for ps in p.passives) for req in req_traits
        ):
            continue
        if any_traits and not any(
            any(trait_matches(ps, opt) for ps in p.passives) for opt in any_traits
        ):
            continue
        if exc_traits and any(
            any(trait_matches(ps, ex) for ps in p.passives) for ex in exc_traits
        ):
            continue

        if spec.score_mode == "none":
            score = Decimal("0")
        elif spec.score_mode == "sum":
            score = Decimal(p.hp_iv + p.atk_iv + p.def_iv)
        else:
            score = weights["hp"] * p.hp_iv + weights["atk"] * p.atk_iv + weights["def"] * p.def_iv
        special = find_special_traits(p, spec.flag_tiers, except_rainbow)
        qualified.append((score, p, special))

    # Step 3: Deterministic sort
    def sort_key(item: tuple[Decimal, PalRecord, list[PassiveInfo]]):
        sc, pal, _ = item
        parts: list[object] = []
        if spec.score_mode == "none":
            if spec.alpha_strict_first or spec.alpha_priority:
                parts.append(0 if pal.is_alpha else 1)
            parts.extend([pal.box, pal.row, pal.col])
            return tuple(parts)
        if spec.alpha_strict_first:
            parts.append(0 if pal.is_alpha else 1)
        parts.append(-sc)
        if spec.alpha_priority and not spec.alpha_strict_first:
            parts.append(0 if pal.is_alpha else 1)
        if spec.attack_tiebreak:
            parts.append(-pal.atk_iv)
        parts.extend([pal.box, pal.row, pal.col])
        return tuple(parts)

    qualified.sort(key=sort_key)

    # Step 4: Limit and group labels
    effective_limit = spec.limit
    if effective_limit is None and spec.reserve_cutoff is not None:
        effective_limit = spec.reserve_cutoff
    chosen = qualified[:effective_limit] if effective_limit is not None else qualified

    effective_reserve = spec.reserve_cutoff
    if effective_reserve is None and spec.main_count is not None and effective_limit is not None and effective_limit > spec.main_count:
        effective_reserve = effective_limit

    selected: list[RankedPal] = []
    selected_rank_by_id: dict[str, int] = {}
    for rank, (sc, pal, special) in enumerate(chosen, start=1):
        if spec.main_count is not None:
            if rank <= spec.main_count:
                group = "主力"
            elif effective_reserve is None or rank <= effective_reserve:
                group = "预备队"
            else:
                group = "入选"
        else:
            group = "入选"
        if spec.score_mode == "none":
            score_str = "-"
        elif spec.score_mode == "sum":
            score_str = str(int(sc))
        else:
            score_str = f"{sc:.2f}"
        selected.append(
            RankedPal(
                rank=rank,
                group=group,
                score=score_str,
                pal=pal,
                special_traits=special,
            )
        )
        selected_rank_by_id[pal.instance_id] = rank

    # Step 5: Flag special rainbow traits across ALL Pals in scope (box + species)
    special_flagged: list[SpecialFlaggedPal] = []
    for p in scope_pals:
        special = find_special_traits(p, spec.flag_tiers, except_rainbow)
        if special:
            sel_rank = selected_rank_by_id.get(p.instance_id)
            special_flagged.append(
                SpecialFlaggedPal(
                    pal=p,
                    special_traits=special,
                    in_selected=sel_rank is not None,
                    selected_rank=sel_rank,
                )
            )
    special_flagged.sort(key=lambda x: (0 if x.in_selected else 1, x.pal.box, x.pal.row, x.pal.col))

    # Step 6: Optional dry-run lock plan for Option 2 (blocked when snapshot has anomalies)
    has_lock_rule = any(
        v is not None for v in (spec.target_lock, spec.main_target_lock, spec.reserve_target_lock)
    )
    sync_notes: list[str] = []
    if has_lock_rule and not snapshot.meta.anomalies:
        if sync_ledger and managed_ledger is not None:
            lock_plan, sync_notes = build_sync_lock_plan(
                selected,
                snapshot.pals,
                managed_ledger,
                target_lock=spec.target_lock,
                main_target_lock=spec.main_target_lock,
                reserve_target_lock=spec.reserve_target_lock,
                scope_boxes=box_set,
            )
        else:
            lock_plan = build_lock_plan(
                selected,
                target_lock=spec.target_lock,
                main_target_lock=spec.main_target_lock,
                reserve_target_lock=spec.reserve_target_lock,
            )
    else:
        lock_plan = []

    return ScreeningResult(
        meta=snapshot.meta,
        spec=spec,
        scope_count=len(scope_pals),
        qualified_count=len(qualified),
        selected=selected,
        special_flagged=special_flagged,
        lock_plan=lock_plan,
        all_scope_pals=scope_pals,
        box_occupancy_pals=box_occupancy_pals,
        sync_notes=sync_notes,
        ledger_key=(managed_ledger.ledger_key if managed_ledger is not None else None),
    )
