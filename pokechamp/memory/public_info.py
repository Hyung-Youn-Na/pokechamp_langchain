"""Public-information boundary for memory snapshots.

Single authority for what battle state may be recorded in a
``BattleMemorySnapshot``. The opponent side is *revealed-only*: unrevealed
ability, item, full moveset, and pre-Tera tera-type are dropped so the
memory layer can never leak hidden/oracle information into a future
decision (the AgenticSTS *read contract*). Showdown-oracle worker outputs
are never collected here regardless of the ``enable_showdown_oracle`` flag
— this module is flag-agnostic.

The player's OWN pokemon use full info (everything is public to us); the
opponent uses ``sanitize_opponent_pokemon``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Mapping, NamedTuple

if TYPE_CHECKING:  # duck-typed at runtime; import only for type checkers
    from poke_env.environment.pokemon import Pokemon

# poke_env sentinel for an unrevealed held item (poke_env/data/gen_data.py:15).
UNKNOWN_ITEM_SENTINEL: str = "unknown_item"

# Battle attributes allowed in a per-decision snapshot.
PUBLIC_BATTLE_FIELDS: frozenset[str] = frozenset(
    {
        "battle_tag",
        "turn",
        "available_moves",
        "available_switches",
        "can_dynamax",
        "can_tera",
        "active_pokemon",
        "opponent_active_pokemon",
        "team",
        "opponent_team",
        "weather",
        "fields",
        "side_conditions",
        "opponent_side_conditions",
        "force_switch",
        "maybe_trapped",
        "opponent_can_dynamax",
        "opponent_can_tera",
        "teampreview",
        "_teampreview_opponent_team",
        "max_team_size",
        "team_size",
        "reviving",
        "move_on_next_request",
        "player_username",
        "opponent_username",
    }
)

PREVIEW_OWN_DESCRIPTOR_FIELDS: frozenset[str] = frozenset(
    {"species", "types", "ability", "item", "moves", "base_stats"}
)
PREVIEW_OPPONENT_DESCRIPTOR_FIELDS: frozenset[str] = frozenset(
    {"species", "types", "possible_abilities", "base_stats"}
)
_BASE_STAT_FIELDS: tuple[str, ...] = ("hp", "atk", "def", "spa", "spd", "spe")

# Battle attributes forbidden at decision time (only valid post-battle, in a
# ``BattleEpisode``; never in a per-decision ``BattleMemorySnapshot``).
FORBIDDEN_BATTLE_FIELDS: frozenset[str] = frozenset(
    {"won", "lost", "finished", "rating", "opponent_rating"}
)

# Opponent pokemon fields included only when revealed (via sanitizer).
OPPONENT_REVEALED_ONLY: frozenset[str] = frozenset(
    {"moves", "ability", "item", "terastallized_type"}
)

# Pokemon fields always public (dex-derived or observable).
PUBLIC_POKEMON_FIELDS: frozenset[str] = frozenset(
    {
        "species",
        "base_species",
        "types",
        "level",
        "hp_fraction",
        "status",
        "boosts",
        "possible_abilities",
        "terastallized",
        "fainted",
        "active",
    }
)

# Ordered mask component names (must match ``PUBLIC_INFO_MASK_DEFAULT``).
_MASK_COMPONENTS: tuple[str, ...] = (
    "active",
    "team",
    "opp_revealed",
    "weather",
    "terrain",
    "own_hazards",
    "opponent_hazards",
    "turn",
    "legal_actions",
    "tera_state",
    "plan_state",
)


class OracleLeakError(ValueError):
    """Raised when a snapshot/record contains forbidden (oracle/hidden) fields."""


class PublicInfoMask(NamedTuple):
    """Which public-info slices a record was assembled from."""

    active: bool = True
    team: bool = True
    opp_revealed: bool = True
    weather: bool = True
    terrain: bool = True
    own_hazards: bool = True
    opponent_hazards: bool = True
    turn: bool = True
    legal_actions: bool = True
    tera_state: bool = True
    plan_state: bool = True

    def to_string(self) -> str:
        return ",".join(name for name, on in zip(_MASK_COMPONENTS, self) if on)


def _pokemon_types(p: "Pokemon") -> List[str]:
    """Clean uppercase type names; reflects terastallized type when tera'd."""
    types: List[str] = []
    if p.type_1:
        types.append(p.type_1.name)
    if p.type_2:
        types.append(p.type_2.name)
    return types


def pokemon_full_info(p: "Pokemon") -> Dict[str, Any]:
    """Full info for the player's OWN pokemon (all info is public to us)."""
    tera_type = None
    if p.terastallized and getattr(p, "_terastallized_type", None) is not None:
        tera_type = str(p._terastallized_type)
    return {
        "species": str(p.species),
        "base_species": str(getattr(p, "base_species", p.species)),
        "types": _pokemon_types(p),
        "level": p.level,
        "hp_fraction": round(p.current_hp_fraction, 3),
        "status": str(p.status) if p.status else None,
        "boosts": dict(p.boosts) if p.boosts else {},
        "ability": p.ability,
        "item": p.item,
        "moves": sorted(str(m) for m in p.moves),
        "possible_abilities": list(getattr(p, "possible_abilities", []) or []),
        "terastallized": bool(p.terastallized),
        "terastallized_type": tera_type,
        "fainted": bool(p.fainted),
        "active": bool(getattr(p, "active", False)),
    }


def sanitize_opponent_pokemon(p: "Pokemon") -> Dict[str, Any]:
    """Revealed-only info for an OPPONENT pokemon.

    Drops unrevealed ability/item, limits moves to those actually revealed
    (``p.moves`` is the revealed-moves dict), and includes the tera-type only
    once terastallized. Never infers a full moveset or hidden set.
    """
    info: Dict[str, Any] = {
        "species": str(p.species),
        "base_species": str(getattr(p, "base_species", p.species)),
        "types": _pokemon_types(p),
        "level": p.level,
        "hp_fraction": round(p.current_hp_fraction, 3),
        "status": str(p.status) if p.status else None,
        "boosts": dict(p.boosts) if p.boosts else {},
        "possible_abilities": list(getattr(p, "possible_abilities", []) or []),
        "terastallized": bool(p.terastallized),
        "fainted": bool(p.fainted),
        "active": bool(getattr(p, "active", False)),
    }
    # Revealed-only fields.
    if p.ability is not None:
        info["ability"] = p.ability
    if p.item is not None and p.item != UNKNOWN_ITEM_SENTINEL:
        info["item"] = p.item
    revealed_moves = sorted(str(m) for m in p.moves)
    if revealed_moves:
        info["moves"] = revealed_moves
    if p.terastallized and getattr(p, "_terastallized_type", None) is not None:
        info["terastallized_type"] = str(p._terastallized_type)
    return info


def _preview_base_stats(p: "Pokemon") -> Dict[str, int]:
    raw = getattr(p, "base_stats", None) or {}
    if not isinstance(raw, Mapping):
        return {}
    return {
        stat: int(raw.get(stat, 0))
        for stat in _BASE_STAT_FIELDS
        if isinstance(raw.get(stat, 0), (int, float))
        and not isinstance(raw.get(stat, 0), bool)
    }


def _preview_moves(p: "Pokemon", pack: Any) -> List[str]:
    from .keys import normalize_action_target

    packed = getattr(pack, "moves", None) if pack is not None else None
    if packed:
        raw_moves = packed
    else:
        moves = getattr(p, "moves", None) or {}
        raw_moves = moves.values() if isinstance(moves, Mapping) else moves
    result = []
    for move in raw_moves or ():
        value = getattr(move, "id", None) or getattr(move, "name", None) or move
        slug = normalize_action_target(str(value))
        if slug:
            result.append(slug)
    return sorted(set(result))


def sanitize_preview_own_pokemon(p: "Pokemon") -> Dict[str, Any]:
    """Known own-set descriptor permitted in a preview retrieval snapshot."""

    pack = getattr(p, "_own_pack_set", None)
    ability = (
        (getattr(pack, "ability", None) if pack is not None else None)
        or getattr(p, "ability", None)
        or None
    )
    item = (
        (getattr(pack, "item", None) if pack is not None else None)
        or getattr(p, "item", None)
        or None
    )
    if item == UNKNOWN_ITEM_SENTINEL:
        item = None
    return {
        "species": str(getattr(p, "species", "") or ""),
        "types": _pokemon_types(p),
        "ability": str(ability) if ability is not None else None,
        "item": str(item) if item is not None else None,
        "moves": _preview_moves(p, pack),
        "base_stats": _preview_base_stats(p),
    }


def sanitize_preview_opponent_pokemon(p: "Pokemon") -> Dict[str, Any]:
    """Dex-only opponent descriptor safe before either lead is selected.

    Exact item, moves, ability and Tera are intentionally never inspected.
    """

    possible = getattr(p, "possible_abilities", None)
    if possible is None:
        possible = getattr(p, "_possible_abilities", None)
    return {
        "species": str(getattr(p, "species", "") or ""),
        "types": _pokemon_types(p),
        "possible_abilities": sorted(str(value) for value in (possible or ())),
        "base_stats": _preview_base_stats(p),
    }


def validate_preview_descriptor(
    value: Mapping[str, Any], *, opponent: bool
) -> Dict[str, Any]:
    """Validate and canonicalize a persisted preview descriptor fail-closed."""

    if not isinstance(value, Mapping):
        raise OracleLeakError("preview descriptor must be an object")
    allowed = (
        PREVIEW_OPPONENT_DESCRIPTOR_FIELDS
        if opponent
        else PREVIEW_OWN_DESCRIPTOR_FIELDS
    )
    unexpected = set(value) - allowed
    if unexpected:
        side = "opponent" if opponent else "own"
        raise OracleLeakError(
            f"forbidden {side} preview descriptor fields: {sorted(unexpected)}"
        )
    if set(value) != allowed:
        missing = allowed - set(value)
        raise OracleLeakError(f"preview descriptor fields missing: {sorted(missing)}")
    species = value.get("species")
    types = value.get("types")
    abilities = value.get("possible_abilities") if opponent else None
    moves = None if opponent else value.get("moves")
    stats = value.get("base_stats")
    if not isinstance(species, str) or not species:
        raise OracleLeakError("preview descriptor species is missing")
    if not isinstance(types, (list, tuple)) or any(
        not isinstance(item, str) for item in types
    ):
        raise OracleLeakError("preview descriptor types are malformed")
    if opponent and (
        not isinstance(abilities, (list, tuple))
        or any(not isinstance(item, str) for item in abilities)
    ):
        raise OracleLeakError("preview possible abilities are malformed")
    if not opponent and (
        not isinstance(moves, (list, tuple))
        or any(not isinstance(item, str) for item in moves)
    ):
        raise OracleLeakError("preview own moves are malformed")
    if not isinstance(stats, Mapping) or set(stats) - set(_BASE_STAT_FIELDS):
        raise OracleLeakError("preview base stats are malformed")
    if any(
        not isinstance(number, (int, float)) or isinstance(number, bool)
        for number in stats.values()
    ):
        raise OracleLeakError("preview base stats must be numeric")
    result: Dict[str, Any] = {
        "species": species,
        "types": tuple(str(item) for item in types),
        "base_stats": {
            key: int(stats[key]) for key in _BASE_STAT_FIELDS if key in stats
        },
    }
    if opponent:
        result["possible_abilities"] = tuple(
            sorted(str(item) for item in (abilities or ()))
        )
    else:
        ability = value.get("ability")
        item = value.get("item")
        if ability is not None and not isinstance(ability, str):
            raise OracleLeakError("preview own ability is malformed")
        if item is not None and not isinstance(item, str):
            raise OracleLeakError("preview own item is malformed")
        result.update(
            {
                "ability": ability,
                "item": item,
                "moves": tuple(sorted(str(move) for move in (moves or ()))),
            }
        )
    return result


def assert_no_oracle_fields(d: Dict[str, Any]) -> None:
    """Raise ``OracleLeakError`` if *d* contains forbidden top-level fields.

    Called by ``BattleMemorySnapshot.from_dict`` to enforce the read
    contract: per-decision snapshots must never carry post-battle or
    oracle-only fields.
    """
    forbidden = FORBIDDEN_BATTLE_FIELDS.intersection(d.keys())
    oracle_keys = {k for k in d.keys() if str(k).startswith("oracle_")}
    bad = forbidden | oracle_keys
    if bad:
        raise OracleLeakError(f"forbidden fields in snapshot: {sorted(bad)}")
