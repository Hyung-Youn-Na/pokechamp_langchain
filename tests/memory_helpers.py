"""Shared fixtures for the bounded-memory (L4/L5) test suite.

Every ``test_memory_*.py`` file is synchronous (``def test_*``) — this env has
no ``pytest-asyncio`` — so these helpers build ``BattleMemorySnapshot`` /
store / pokemon doubles directly from the frozen dataclasses and lightweight
duck-typed mock objects, never a live ``poke_env`` battle or an async runner.
Importable from sibling test files because pytest's default (prepend) import
mode places this directory on ``sys.path``.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Dict, Optional, Sequence, Tuple

import orjson

from pokechamp.memory import (
    BattleEpisode,
    BattleMemorySnapshot,
    MatchupGuide,
    Provenance,
    Skill,
    SkillTrigger,
    field_state_key,
    hp_bucket,
    matchup_key,
    opponent_team_key,
    turn_bucket,
)
from pokechamp.memory.config import (
    MEMORY_FORMAT,
    PUBLIC_INFO_MASK_DEFAULT,
    SCHEMA_VERSION,
)

MASK = PUBLIC_INFO_MASK_DEFAULT

# Tracked seed store committed in the repo (used by determinism / round-trip
# integration checks against real fixture data).
SEED_STORE_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__), "..", "pokechamp", "memory", "seed", "gen9ou"
    )
)


# --------------------------------------------------------------------------- #
# provenance + snapshot builders
# --------------------------------------------------------------------------- #
def make_provenance(source: str = "seed", model: str = "test") -> Provenance:
    return Provenance(
        schema_version=SCHEMA_VERSION,
        format=MEMORY_FORMAT,
        model=model,
        prompt_algo="react",
        git_commit="test",
        experiment_id="test",
        source_battle_tag="",
        source=source,
        public_info_mask=MASK,
    )


def make_snapshot(
    *,
    snapshot_id: str = "snap-1",
    timestamp: float = 1754294400.0,
    battle_tag: str = "battle-1",
    battle_format: str = "gen9ou",
    turn: int = 5,
    decision_index: int = 0,
    decision_type: str = "normal_move",
    active_species: str = "dragonite",
    opp_species: str = "kingambit",
    revealed_opp_species: Tuple[str, ...] = ("kingambit",),
    revealed_opp_moves: Tuple[str, ...] = (),
    revealed_opp_abilities: Tuple[str, ...] = (),
    weather: str = "none",
    terrain: str = "none",
    hazards: Tuple[str, ...] = (),
    active_hp_fraction: float = 1.0,
    available_actions: Tuple[str, ...] = ("earthquake", "extremespeed"),
    provenance: Optional[Provenance] = None,
) -> BattleMemorySnapshot:
    mk = matchup_key(active_species, opp_species, battle_format)
    otk = opponent_team_key(revealed_opp_species, battle_format)
    fkey = field_state_key(
        weather if weather != "none" else None,
        terrain if terrain != "none" else None,
        hazards,
    )
    return BattleMemorySnapshot(
        snapshot_id=snapshot_id,
        timestamp=timestamp,
        battle_tag=battle_tag,
        battle_format=battle_format,
        turn=turn,
        decision_index=decision_index,
        decision_type=decision_type,
        matchup_key=mk,
        opponent_team_key=otk,
        field_state_key=fkey,
        turn_bucket=turn_bucket(turn),
        hp_bucket=hp_bucket(active_hp_fraction),
        active_species=active_species,
        opponent_active_species=opp_species,
        revealed_opponent_species=revealed_opp_species,
        revealed_opponent_moves=revealed_opp_moves,
        revealed_opponent_abilities=revealed_opp_abilities,
        weather=weather,
        terrain=terrain,
        hazards=hazards,
        active_hp_fraction=round(active_hp_fraction, 3),
        available_actions=available_actions,
        public_info_mask=MASK,
        provenance=provenance or make_provenance(),
    )


# --------------------------------------------------------------------------- #
# record builders (skills / guides / episodes)
# --------------------------------------------------------------------------- #
def make_skill(
    skill_id: str = "skill-1",
    name: str = "Skill",
    category: str = "general",
    priority: float = 1.0,
    confidence: float = 1.0,
    usage_count: int = 0,
    status: str = "active",
    source: str = "seed",
    content: str = "Do the thing.",
    trigger: Optional[SkillTrigger] = None,
) -> Skill:
    return Skill(
        skill_id=skill_id,
        name=name,
        category=category,
        priority=priority,
        confidence=confidence,
        usage_count=usage_count,
        last_used_turn=-1,
        status=status,
        trigger=trigger or SkillTrigger(),
        content=content,
        provenance=make_provenance(source=source),
    )


def make_guide(
    matchup_key_str: str = "dragonite|kingambit@gen9ou",
    confidence: float = 0.7,
    mechanic_summary: str = "Summary.",
    guide_id: str = "guide-1",
    battle_format: str = "gen9ou",
) -> MatchupGuide:
    return MatchupGuide(
        guide_id=guide_id,
        matchup_key=matchup_key_str,
        battle_format=battle_format,
        mechanic_summary=mechanic_summary,
        confidence=confidence,
        sample_size=1,
        source_episode_ids=("ep-1",),
        updated_at=1754294400.0,
        provenance=make_provenance(),
    )


def make_episode(
    episode_id: str = "ep-1",
    matchup_key_str: str = "dragonite|kingambit@gen9ou",
    opponent_team_key_str: str = "team:kingambit@gen9ou",
    won: bool = True,
    turns: int = 20,
    battle_format: str = "gen9ou",
    timestamp: float = 1754294400.0,
    terminal_reason: str = "win",
) -> BattleEpisode:
    return BattleEpisode(
        episode_id=episode_id,
        battle_tag="battle-1",
        battle_format=battle_format,
        matchup_key=matchup_key_str,
        opponent_team_key=opponent_team_key_str,
        decision_count=20,
        turns=turns,
        won=won,
        terminal_reason=terminal_reason,
        retrieved_skill_ids=(),
        retrieved_episode_ids=(),
        public_snapshot_summary={
            "final_active": "dragonite",
            "opp_revealed_species": ["kingambit"],
        },
        timestamp=timestamp,
        provenance=make_provenance(),
    )


# --------------------------------------------------------------------------- #
# mock poke_env objects (duck-typed; sanitizer reads only these attrs)
# --------------------------------------------------------------------------- #
class _Type:
    def __init__(self, name: str) -> None:
        self.name = name


class MockPokemon:
    """Duck-typed stand-in for ``poke_env.environment.Pokemon``."""

    def __init__(
        self,
        species: str = "kingambit",
        ability: Optional[str] = None,
        item: Optional[str] = None,
        moves: Optional[Dict[str, Any]] = None,
        terastallized: bool = False,
        tera_type: Optional[str] = None,
        hp_fraction: float = 1.0,
        status: Optional[str] = None,
        boosts: Optional[Dict[str, int]] = None,
        level: int = 100,
        type_1: Optional[str] = "DARK",
        type_2: Optional[str] = "STEEL",
        possible_abilities: Optional[list] = None,
        fainted: bool = False,
        active: bool = False,
        revealed: bool = False,
        base_species: Optional[str] = None,
    ) -> None:
        self.species = species
        self.ability = ability
        self.item = item
        self.moves = moves if moves is not None else {}
        self.terastallized = terastallized
        self._terastallized_type = tera_type
        self.current_hp_fraction = hp_fraction
        self.status = status
        self.boosts = boosts if boosts is not None else {}
        self.level = level
        self.type_1 = _Type(type_1) if type_1 else None
        self.type_2 = _Type(type_2) if type_2 else None
        self.possible_abilities = (
            possible_abilities if possible_abilities is not None else []
        )
        self.fainted = fainted
        self.active = active
        self.revealed = revealed
        self.base_species = base_species or species


class MockBattle:
    """Duck-typed stand-in for ``AbstractBattle`` for ``build_memory_snapshot``."""

    def __init__(
        self,
        *,
        turn: int = 5,
        battle_tag: str = "battle-1",
        battle_format: str = "gen9ou",
        active: Optional[MockPokemon] = None,
        opp_active: Optional[MockPokemon] = None,
        opponent_team: Optional[Dict[str, MockPokemon]] = None,
        weather: Any = None,
        fields: Any = None,
        side_conditions: Any = None,
        available_moves: Optional[list] = None,
        available_switches: Any = None,
        force_switch: bool = False,
        teampreview: bool = False,
    ) -> None:
        self.turn = turn
        self.battle_tag = battle_tag
        self.format = battle_format
        self.active_pokemon = active
        self.opponent_active_pokemon = opp_active
        self.opponent_team = opponent_team or {}
        self.weather = weather
        self.fields = fields
        self.side_conditions = side_conditions
        self.available_moves = available_moves or []
        self.available_switches = available_switches or []
        self.force_switch = force_switch
        self.teampreview = teampreview


def move_stub(move_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=move_id)


# --------------------------------------------------------------------------- #
# store writers (write the three files into a directory)
# --------------------------------------------------------------------------- #
def write_store(
    store_dir: str,
    skills: Sequence[Skill] = (),
    guides: Sequence[MatchupGuide] = (),
    episodes: Sequence[BattleEpisode] = (),
) -> None:
    """Write ``skills.json`` / ``guides.json`` / ``episodes.jsonl`` into *store_dir*.

    Mirrors the seed-store serialization (``OPT_INDENT_2 | OPT_SORT_KEYS`` for
    JSON, compact for JSONL) so the read path is exercised against real files.
    """
    os.makedirs(store_dir, exist_ok=True)
    with open(os.path.join(store_dir, "skills.json"), "wb") as fh:
        fh.write(
            orjson.dumps(
                [s.to_dict() for s in skills],
                option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
            )
        )
    guide_dict: Dict[str, Any] = {g.matchup_key: g.to_dict() for g in guides}
    with open(os.path.join(store_dir, "guides.json"), "wb") as fh:
        fh.write(
            orjson.dumps(
                guide_dict,
                option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS,
            )
        )
    with open(os.path.join(store_dir, "episodes.jsonl"), "wb") as fh:
        for ep in episodes:
            fh.write(orjson.dumps(ep.to_dict()))
            fh.write(b"\n")
