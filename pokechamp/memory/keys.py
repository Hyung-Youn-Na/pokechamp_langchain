"""Categorical key factories for typed memory retrieval.

Pokémon adaptation of AgenticSTS's categorical keys (enemy × character ×
combat type). Retrieval queries only the store matching the decision type
and categorical key, never raw-log similarity, so a similar-looking HP /
matchup with different revealed moves or hazards cannot be mis-remembered.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, List, Optional, Sequence

if TYPE_CHECKING:  # duck-typed at runtime
    from poke_env.environment.abstract_battle import AbstractBattle


def normalize_species(name: str) -> str:
    """Canonical alphanumeric species id used in categorical keys."""
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def normalize_action_target(name: str) -> str:
    """Canonical move/species target used inside an action ID."""
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


def action_to_id(action: Any) -> Optional[str]:
    """Convert a parsed action to a stable typed ID.

    IDs are ``move:<id>``, ``move:<id>:tera``,
    ``move:<id>:dynamax``, ``switch:<species>`` or ``lead:<species>``.
    ``action`` may be the
    parsed dict itself or the legacy ``str(dict)`` telemetry value.
    """
    if action is None:
        return None
    obj = action
    # Duck-type poke_env's BattleOrder without importing it (avoids a memory
    # <-> battle-engine dependency cycle).
    if not isinstance(obj, (str, dict)) and hasattr(obj, "order"):
        order = getattr(obj, "order", None)
        if order is None:
            return None
        move_id = getattr(order, "id", None)
        if move_id is not None:
            target = normalize_action_target(str(move_id))
            suffix = ""
            if bool(getattr(obj, "terastallize", False)):
                suffix = ":tera"
            elif bool(getattr(obj, "dynamax", False)):
                suffix = ":dynamax"
            return f"move:{target}{suffix}" if target else None
        species = getattr(order, "species", None)
        if species is not None:
            target = normalize_species(str(species))
            return f"switch:{target}" if target else None
        return None
    if isinstance(obj, str):
        raw = obj.strip()
        if raw.startswith(("move:", "switch:", "lead:")):
            return raw
        try:
            obj = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            # A bare legacy string is assumed to be a move ID.
            target = normalize_action_target(raw)
            return f"move:{target}" if target else None
    if not isinstance(obj, dict):
        return None
    if obj.get("lead"):
        target = normalize_species(str(obj["lead"]))
        return f"lead:{target}" if target else None
    move = obj.get("move") or obj.get("terastallize") or obj.get("dynamax")
    if move:
        target = normalize_action_target(str(move))
        if not target:
            return None
        suffix = ""
        if obj.get("tera") or obj.get("terastallize"):
            suffix = ":tera"
        elif obj.get("dynamax"):
            suffix = ":dynamax"
        return f"move:{target}{suffix}"
    if obj.get("switch"):
        target = normalize_species(str(obj["switch"]))
        return f"switch:{target}" if target else None
    return None


def json_source_action_id(response: Any) -> Optional[str]:
    """Parse the explicitly selected JSON response into its typed action ID."""

    if not isinstance(response, str) or not response:
        return None
    # Lazy import avoids imposing the battle-agent module graph on memory-store
    # readers that never audit gameplay telemetry.
    from pokechamp.agents.common import parse_action_json

    parsed = parse_action_json(response, None)  # type: ignore[arg-type]
    return action_to_id(parsed)


def _valid_team_order(order: str, team_size: int) -> bool:
    return len(order) == team_size and set(order) == {
        str(index) for index in range(1, team_size + 1)
    }


def _parse_preview_order_response(
    response: Any,
    team_size: int,
    *,
    critic: bool,
) -> Optional[str]:
    """Mirror the runtime primary/critic preview order parsers."""

    if not isinstance(response, str) or not response:
        return None
    raw = response.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw[:4].lower() == "json":
            raw = raw[4:]
    try:
        value = json.loads(raw)
        parsed_json = True
    except (json.JSONDecodeError, ValueError):
        value = None
        parsed_json = False

    if isinstance(value, Mapping):
        if critic:
            order_value = value.get("revised_team_order")
        else:
            order_value = value.get("team_order") or value.get("order")
        if isinstance(order_value, str):
            digits = "".join(
                character for character in order_value if character.isdigit()
            )
            if _valid_team_order(digits, team_size):
                return digits
    if critic and parsed_json:
        return None

    match = re.search(r"\b(\d{%d})\b" % team_size, raw)
    if match and _valid_team_order(match.group(1), team_size):
        return match.group(1)
    return None


def preview_response_supports_order(preview: Mapping[str, Any], team_size: int) -> bool:
    """Cross-check primary/critic raw output, derived fields, and final order."""

    order = preview.get("order")
    if not isinstance(order, str) or not _valid_team_order(order, team_size):
        return False
    primary_order = _parse_preview_order_response(
        preview.get("response"),
        team_size,
        critic=False,
    )
    if primary_order is None:
        return False
    critic = preview.get("critic")
    if critic is None:
        return order == primary_order
    if not isinstance(critic, Mapping) or type(critic.get("applied")) is not bool:
        return False
    if "revised_order" not in critic or not isinstance(
        critic.get("critic_response"), str
    ):
        return False
    raw_revised_order = _parse_preview_order_response(
        critic["critic_response"],
        team_size,
        critic=True,
    )
    revised_order = critic.get("revised_order")
    if critic["applied"] is True:
        return (
            isinstance(revised_order, str)
            and _valid_team_order(revised_order, team_size)
            and raw_revised_order == revised_order == order
        )
    return (
        revised_order is None and raw_revised_order is None and order == primary_order
    )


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
    """Role-qualified matchup key: ``ours:a|opp:b@fmt``.

    Matchup advice is directional: a policy for our Dragonite into an
    opposing Kingambit is not valid for our Kingambit into Dragonite.  v1
    sorted the pair and silently reversed guides; v2 makes the roles part of
    the key contract.
    """
    ours = normalize_species(active_species)
    opp = normalize_species(opp_active_species)
    return f"ours:{ours}|opp:{opp}@{fmt}"


def preview_matchup_key(
    own_species: Sequence[str], opponent_species: Sequence[str], fmt: str
) -> str:
    """Directed, composition-level team-preview key.

    Slot order is intentionally excluded from retrieval identity: the same
    two compositions must retrieve the same lessons even when a packed team
    lists its members in another order.  Direction remains explicit.
    """

    ours = "+".join(sorted(normalize_species(s) for s in own_species if s))
    opponents = "+".join(sorted(normalize_species(s) for s in opponent_species if s))
    return f"ours-team:{ours}|opp-team:{opponents}@{fmt}"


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
    name = getattr(x, "name", None)
    value = str(name) if name is not None else str(x)
    value = value.lower().replace("_", "").replace(" ", "").replace("-", "")
    for prefix in ("weather.", "field.", "terrain.", "sidecondition."):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    return value or "none"


def _hazard_slug(value) -> str:
    raw, separator, layers = str(value).partition(":")
    base = _slug(raw)
    return f"{base}:{layers}" if separator and layers else base


def field_state_key(weather, terrain, hazards=(), opponent_hazards=()) -> str:
    """Canonical weather/terrain and role-qualified hazards."""
    parts = [f"weather:{_slug(weather)}", f"terrain:{_slug(terrain)}"]
    if hazards:
        parts.append("ownhaz:" + "+".join(sorted(_hazard_slug(h) for h in hazards)))
    else:
        parts.append("ownhaz:none")
    if opponent_hazards:
        parts.append(
            "opphaz:" + "+".join(sorted(_hazard_slug(h) for h in opponent_hazards))
        )
    else:
        parts.append("opphaz:none")
    return "|".join(parts)
