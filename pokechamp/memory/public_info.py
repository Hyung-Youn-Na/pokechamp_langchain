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

from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple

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
        "max_team_size",
        "team_size",
        "reviving",
        "move_on_next_request",
        "player_username",
        "opponent_username",
    }
)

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
