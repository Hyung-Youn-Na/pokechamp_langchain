"""Categorical key factories for typed memory retrieval.

Pokémon adaptation of AgenticSTS's categorical keys (enemy × character ×
combat type). Retrieval queries only the store matching the decision type
and categorical key, never raw-log similarity, so a similar-looking HP /
matchup with different revealed moves or hazards cannot be mis-remembered.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List, Sequence

if TYPE_CHECKING:  # duck-typed at runtime
    from poke_env.environment.abstract_battle import AbstractBattle


def normalize_species(name: str) -> str:
    """Lowercased, space/dash-stripped species id used in categorical keys."""
    return (name or "").lower().replace(" ", "").replace("-", "")


def classify_decision_type(
    battle: "AbstractBattle",
    state=None,
    decision_index: int = 0,
) -> str:
    """Classify the current decision into a retrieval type.

    - ``lead``: team-preview selection (``teampreview`` and turn 0).
    - ``forced_switch``: active fainted or ``force_switch`` flag set.
    - ``pivot_reselect``: a same-turn re-decision (``decision_index > 0`` on
      the same turn, e.g. after Volt Switch / U-turn).
    - ``normal_move``: otherwise.
    """
    if getattr(battle, "teampreview", False) and battle.turn <= 0:
        return "lead"
    if getattr(battle, "force_switch", False):
        return "forced_switch"
    active = getattr(battle, "active_pokemon", None)
    if active is not None and getattr(active, "fainted", False):
        return "forced_switch"
    if decision_index > 0:
        return "pivot_reselect"
    return "normal_move"


def matchup_key(active_species: str, opp_active_species: str, fmt: str) -> str:
    """Order-normalized species pair + format: ``a|b@fmt`` (A|B == B|A)."""
    a = normalize_species(active_species)
    b = normalize_species(opp_active_species)
    pair = "|".join(sorted((a, b)))
    return f"{pair}@{fmt}"


def opponent_team_key(revealed_opp_species: Sequence[str], fmt: str) -> str:
    """Sorted revealed opponent species: ``team:a+b@fmt``."""
    normalized = sorted(normalize_species(s) for s in revealed_opp_species)
    return f"team:{'+'.join(normalized)}@{fmt}"


def multi_species_key(species_list: List[str]) -> str:
    """``multi:a+b`` (sorted normalized) — mirrors AgenticSTS multi-enemy key."""
    normalized = sorted(normalize_species(s) for s in species_list)
    return f"multi:{'+'.join(normalized)}"


def turn_bucket(turn: int) -> str:
    if turn <= 10:
        return "early"
    if turn <= 25:
        return "mid"
    return "late"


def hp_bucket(fraction: float) -> str:
    if fraction <= 0.25:
        return "critical"
    if fraction <= 0.5:
        return "low"
    if fraction <= 0.75:
        return "mid"
    return "healthy"


def _slug(x) -> str:
    if x is None:
        return "none"
    return str(x).lower().replace(" ", "")


def field_state_key(weather, terrain, hazards) -> str:
    """Compact slug: ``weather:rain|terrain:none|haz:stealthrock1``."""
    parts = [f"weather:{_slug(weather)}", f"terrain:{_slug(terrain)}"]
    if hazards:
        parts.append("haz:" + "|".join(sorted(str(h) for h in hazards)))
    else:
        parts.append("haz:none")
    return "|".join(parts)
