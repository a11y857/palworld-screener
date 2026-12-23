from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from pal_screener.models import PassiveInfo
from pal_screener.paths import data_dir

DATA_DIR = data_dir()
SPECIES_PATH = DATA_DIR / "species_zh.json"
PASSIVES_PATH = DATA_DIR / "passives_zh.json"

_SPECIES_MAP: Optional[dict[str, str]] = None
_SPECIES_ALIASES: Optional[dict[str, str]] = None
_PASSIVES_MAP: Optional[dict[str, dict]] = None
_PASSIVE_ALIASES: Optional[dict[str, str]] = None
_NAME_TO_PASSIVE_IDS: Optional[dict[str, set[str]]] = None


def _load_species() -> tuple[dict[str, str], dict[str, str]]:
    global _SPECIES_MAP, _SPECIES_ALIASES
    if _SPECIES_MAP is None or _SPECIES_ALIASES is None:
        raw = json.loads(SPECIES_PATH.read_text(encoding="utf-8"))
        _SPECIES_MAP = {str(k): str(v) for k, v in raw.get("species", {}).items()}
        _SPECIES_ALIASES = {str(k): str(v) for k, v in raw.get("aliases", {}).items()}
    return _SPECIES_MAP, _SPECIES_ALIASES


def _load_passives() -> tuple[dict[str, dict], dict[str, set[str]]]:
    global _PASSIVES_MAP, _PASSIVE_ALIASES, _NAME_TO_PASSIVE_IDS
    if _PASSIVES_MAP is None or _NAME_TO_PASSIVE_IDS is None:
        raw = json.loads(PASSIVES_PATH.read_text(encoding="utf-8"))
        _PASSIVES_MAP = dict(raw.get("passives", {}))
        _PASSIVE_ALIASES = {str(k).strip(): str(v).strip() for k, v in (raw.get("aliases", {}) or {}).items()}
        rev: dict[str, set[str]] = {}
        for pid, info in _PASSIVES_MAP.items():
            zh = str(info.get("name_zh", pid)).strip()
            rev.setdefault(zh, set()).add(pid)
            rev.setdefault(pid.lower(), set()).add(pid)
        for alias, canonical in _PASSIVE_ALIASES.items():
            rev.setdefault(alias, set()).add(canonical)
            if canonical in _PASSIVES_MAP:
                zh = str(_PASSIVES_MAP[canonical].get("name_zh", canonical)).strip()
                rev.setdefault(alias, set()).update(rev.get(zh, set()))
        _NAME_TO_PASSIVE_IDS = rev
    return _PASSIVES_MAP, _NAME_TO_PASSIVE_IDS


def reload_dictionaries() -> None:
    global _SPECIES_MAP, _SPECIES_ALIASES, _PASSIVES_MAP, _PASSIVE_ALIASES, _NAME_TO_PASSIVE_IDS
    _SPECIES_MAP = None
    _SPECIES_ALIASES = None
    _PASSIVES_MAP = None
    _PASSIVE_ALIASES = None
    _NAME_TO_PASSIVE_IDS = None


def parse_species_id(char_id: str) -> tuple[str, bool]:
    """Return (base_species_id, is_alpha) handling BOSS_ / Boss_ prefixes and _otomo suffix."""
    raw = str(char_id or "").strip()
    is_alpha = False
    base = raw
    m = re.match(r"^(?:boss_)(.+)$", base, flags=re.IGNORECASE)
    if m:
        is_alpha = True
        base = m.group(1)
    if base.lower().endswith("_otomo"):
        base_no_otomo = base[:-6]
        smap, _ = _load_species()
        if base not in smap and base_no_otomo in smap:
            base = base_no_otomo
    return base, is_alpha


def _clean_species_name(name: str) -> str:
    # Remove redundant Alpha/Boss suffixes because Alpha is tracked in PalRecord.is_alpha
    return re.sub(r"\s*[（(](?:头目|首领|BOSS|Boss|Alpha)[)）]\s*$", "", name).strip()


def get_species_zh(char_id: str) -> tuple[str, str, bool]:
    """Return (base_species_zh, base_species_id, is_alpha)."""
    smap, _ = _load_species()
    base, is_alpha = parse_species_id(char_id)
    # Prefer base_species_id so BOSS_NightLady_Dark maps to 贝菈露洁 (not 贝菈露洁（头目）)
    if base in smap:
        return _clean_species_name(smap[base]), base, is_alpha
    lower_base = base.lower()
    for k, v in smap.items():
        if k.lower() == lower_base:
            return _clean_species_name(v), k, is_alpha
    if base.lower().endswith("_otomo"):
        stripped = base[:-6]
        for k, v in smap.items():
            if k.lower() == stripped.lower():
                return _clean_species_name(v), k, is_alpha
    if char_id in smap:
        return _clean_species_name(smap[char_id]), base, is_alpha
    return base, base, is_alpha


def canonicalize_species_query(query: str) -> str:
    """Normalize a user-provided species name or alias (e.g., 贝拉露洁 -> 贝菈露洁)."""
    q = str(query or "").strip()
    smap, aliases = _load_species()
    if q in aliases:
        return aliases[q]
    if q in smap:
        return smap[q]
    base, _ = parse_species_id(q)
    if base in smap:
        return smap[base]
    for k, v in smap.items():
        if k.lower() == base.lower():
            return v
    return q


def is_exact_species_query(query: str) -> bool:
    """Return True when query exactly matches a known species name, alias, or species ID."""
    q = str(query or "").strip()
    if not q:
        return False
    smap, aliases = _load_species()
    if q in aliases or q in smap:
        return True
    base, _ = parse_species_id(q)
    base_lower = base.lower()
    if base in smap:
        return True
    for k, v in smap.items():
        if k.lower() == base_lower:
            return True
        if "zh_Hans_Text" in v:
            continue
        if _clean_species_name(v) == q:
            return True
    return False


def search_species(
    query: str,
    owned_counts: Optional[dict[str, int]] = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Fuzzy local search across Simplified Chinese species names, aliases, and species IDs."""
    q = str(query or "").strip().lower()
    if not q:
        return []
    smap, aliases = _load_species()
    counts = owned_counts or {}

    entries: dict[str, dict[str, Any]] = {}

    def _ensure_entry(name_zh: str) -> dict[str, Any]:
        ent = entries.get(name_zh)
        if ent is None:
            ent = {"ids": [], "aliases": [], "primary_id": ""}
            entries[name_zh] = ent
        return ent

    for sid, raw_name in smap.items():
        if "zh_Hans_Text" in raw_name:
            continue
        clean = _clean_species_name(raw_name)
        if not clean:
            continue
        ent = _ensure_entry(clean)
        ent["ids"].append(sid)
        if not ent["primary_id"] and not re.match(r"^boss_", sid, flags=re.IGNORECASE):
            ent["primary_id"] = sid

    for alias, target in aliases.items():
        if "zh_Hans_Text" in target:
            continue
        clean_target = _clean_species_name(canonicalize_species_query(target))
        if not clean_target:
            continue
        ent = _ensure_entry(clean_target)
        ent["aliases"].append(alias)

    for owned_name in counts:
        clean_owned = _clean_species_name(str(owned_name))
        if clean_owned and "zh_Hans_Text" not in clean_owned:
            _ensure_entry(clean_owned)

    scored: list[tuple[tuple[int, int, int, int, str], dict[str, Any]]] = []
    for name_zh, ent in entries.items():
        name_lower = name_zh.lower()
        alias_lowers = [a.lower() for a in ent["aliases"]]
        id_lowers = [s.lower() for s in ent["ids"]]

        if name_lower.startswith(q) or any(a.startswith(q) for a in alias_lowers):
            match_score = 0
        elif q in name_lower or any(q in a for a in alias_lowers):
            match_score = 1
        elif any(q in sid for sid in id_lowers):
            match_score = 2
        else:
            continue

        owned = int(counts.get(name_zh, 0))
        primary_id = ent["primary_id"] or (ent["ids"][0] if ent["ids"] else "")
        sort_key = (0 if owned > 0 else 1, match_score, -owned, len(name_zh), name_zh)
        scored.append((sort_key, {"name_zh": name_zh, "owned": owned, "id": primary_id}))

    scored.sort(key=lambda x: x[0])
    return [entry for _, entry in scored[: max(0, limit)]]


def get_passive_info(passive_id: str) -> PassiveInfo:
    pmap, _ = _load_passives()
    pid = str(passive_id or "").strip()
    info = pmap.get(pid)
    if info is None:
        lower = pid.lower()
        for k, v in pmap.items():
            if k.lower() == lower:
                info = v
                pid = k
                break
    if info is None:
        return PassiveInfo(id=pid, name_zh=pid, tier="unknown", rank=0, effect_zh="")
    return PassiveInfo(
        id=pid,
        name_zh=str(info.get("name_zh", pid)),
        tier=str(info.get("tier", "unknown")),
        rank=int(info.get("rank", 0)),
        effect_zh=str(info.get("effect_zh", "")),
    )


def normalize_trait_name(trait: str) -> str:
    """Normalize user trait query to Chinese display name when known."""
    t = str(trait or "").strip()
    pmap, rev = _load_passives()
    if t in pmap:
        return str(pmap[t].get("name_zh", t))
    if t.lower() in rev:
        pid = next(iter(rev[t.lower()]))
        return str(pmap[pid].get("name_zh", t))
    if t in rev:
        pid = next(iter(rev[t]))
        return str(pmap[pid].get("name_zh", t))
    return t


def trait_matches(passive: PassiveInfo, query: str) -> bool:
    q = str(query or "").strip()
    if not q:
        return False
    pmap, _rev = _load_passives()
    q_lower = q.lower()
    # If query is an exact known passive ID (case-insensitive), match strictly by ID
    # so distinct IDs sharing the same Chinese display name never cross-match.
    if q in pmap or any(k.lower() == q_lower for k in pmap):
        return passive.id.lower() == q_lower
    norm_q = normalize_trait_name(q)
    return (
        passive.name_zh == norm_q
        or passive.name_zh == q
        or passive.id.lower() == q_lower
    )


_TIER_PRIORITY = {"rainbow": 0, "gold": 1, "white": 2, "red": 3, "unknown": 4}


def search_passives(query: str, limit: int = 12) -> list[dict[str, str]]:
    """Fuzzy local search across Simplified Chinese passive names, aliases, IDs, and effects."""
    q = str(query or "").strip().lower()
    if not q:
        return []
    pmap, _rev = _load_passives()
    aliases_by_id: dict[str, list[str]] = {}
    for alias, canonical in (_PASSIVE_ALIASES or {}).items():
        aliases_by_id.setdefault(canonical, []).append(alias.lower())

    best_by_name: dict[str, tuple[tuple[int, int, int, str], dict[str, str]]] = {}
    for pid, info in pmap.items():
        name_zh = str(info.get("name_zh", pid)).strip()
        if not name_zh:
            continue
        tier = str(info.get("tier", "unknown")).strip().lower()
        tier_rank = _TIER_PRIORITY.get(tier, 4)
        effect_zh = str(info.get("effect_zh", "")).strip()
        name_lower = name_zh.lower()
        alias_text = " ".join(aliases_by_id.get(pid, ()))

        if name_lower.startswith(q):
            match_score = 0
        elif q in name_lower:
            match_score = 1
        elif q in alias_text or q in pid.lower() or q in effect_zh.lower():
            match_score = 2
        else:
            continue

        sort_key = (match_score, tier_rank, len(name_zh), name_zh)
        entry = {
            "name_zh": name_zh,
            "tier": tier,
            "effect_zh": effect_zh,
            "id": pid,
        }
        prev = best_by_name.get(name_zh)
        if prev is None or sort_key < prev[0]:
            best_by_name[name_zh] = (sort_key, entry)

    ordered = sorted(best_by_name.values(), key=lambda x: x[0])
    return [entry for _, entry in ordered[: max(0, limit)]]
