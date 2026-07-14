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
from typing import Any, Dict, List, Optional, Sequence, Tuple

import orjson

from pokechamp.memory import (
    BattleEpisode,
    BattleMemorySnapshot,
    DecisionSegment,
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
    opponent_hazards: Tuple[str, ...] = (),
    active_hp_fraction: float = 1.0,
    available_actions: Tuple[str, ...] = ("earthquake", "extremespeed"),
    can_tera: bool = False,
    tera_used: bool = False,
    my_plan: str = "",
    opponent_win_condition: str = "",
    experience_index: int = 0,
    provenance: Optional[Provenance] = None,
) -> BattleMemorySnapshot:
    mk = matchup_key(active_species, opp_species, battle_format)
    otk = opponent_team_key(revealed_opp_species, battle_format)
    fkey = field_state_key(
        weather if weather != "none" else None,
        terrain if terrain != "none" else None,
        hazards,
        opponent_hazards,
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
        own_hazards=hazards,
        opponent_hazards=opponent_hazards,
        can_tera=can_tera,
        tera_used=tera_used,
        my_plan=my_plan,
        opponent_win_condition=opponent_win_condition,
        experience_index=experience_index,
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
    matchup_key_str: Optional[str] = None,
    confidence: float = 0.7,
    mechanic_summary: str = "Summary.",
    guide_id: str = "guide-1",
    battle_format: str = "gen9ou",
) -> MatchupGuide:
    matchup_key_str = matchup_key_str or matchup_key(
        "dragonite", "kingambit", battle_format
    )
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
    matchup_key_str: Optional[str] = None,
    opponent_team_key_str: str = "team:kingambit@gen9ou",
    won: bool = True,
    turns: int = 20,
    battle_format: str = "gen9ou",
    timestamp: float = 1754294400.0,
    terminal_reason: str = "win",
    experience_index: int = 0,
    decision_segments: Optional[Sequence[DecisionSegment]] = None,
) -> BattleEpisode:
    matchup_key_str = matchup_key_str or matchup_key(
        "dragonite", "kingambit", battle_format
    )
    if decision_segments is None:
        matchup_head = matchup_key_str.split("@", 1)[0]
        matchup_parts = dict(
            part.split(":", 1) for part in matchup_head.split("|") if ":" in part
        )
        active_species = matchup_parts.get("ours", "dragonite")
        opp_species = matchup_parts.get("opp", "kingambit")
        source = make_snapshot(
            snapshot_id=f"{episode_id}-source",
            battle_tag="battle-1",
            battle_format=battle_format,
            active_species=active_species,
            opp_species=opp_species,
            experience_index=experience_index,
        )
        following = make_snapshot(
            snapshot_id=f"{episode_id}-next",
            battle_tag="battle-1",
            battle_format=battle_format,
            turn=source.turn + 1,
            active_species=active_species,
            opp_species=opp_species,
            experience_index=experience_index,
        )
        actual = source.available_actions[0]
        decision_segments = (
            DecisionSegment(
                segment_id=f"{episode_id}-segment-1",
                turn=source.turn,
                decision_index=0,
                matchup_key=source.matchup_key,
                public_snapshot=source.to_dict(),
                legal_action_ids=source.available_actions,
                proposed_action_id=actual,
                actual_action_id=actual,
                next_public_snapshot=following.to_dict(),
                next_snapshot_fingerprint=following.fingerprint(),
                battle_outcome="win" if won else "loss",
                importance=1.0,
            ),
        )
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
        decision_segments=tuple(decision_segments),
        experience_index=experience_index,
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
# synthetic run-dir builders (Phase B extractor tests)
# --------------------------------------------------------------------------- #
def make_decision_row(
    battle_tag: str,
    turn: int,
    decision_index: int,
    *,
    active_species: str = "dragonite",
    opp_species: str = "kingambit",
    revealed_opp: Sequence[str] = ("kingambit",),
    battle_format: str = "gen9ou",
    retrieved_skill_ids: Sequence[str] = ("seed-skill-tera-timing",),
    retrieved_episode_ids: Sequence[str] = (),
    snapshot_override: Optional[Dict[str, Any]] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """One ``decisions.jsonl`` row with a full embedded ``snapshot`` dict.

    ``snapshot_override`` is merged into the snapshot (after the clean build)
    so a test can inject a forbidden/oracle field to exercise the leak gate.
    Extra kwargs extend the row (e.g. to drop ``snapshot`` for off-mode tests).
    """
    snap = make_snapshot(
        battle_tag=battle_tag,
        turn=turn,
        decision_index=decision_index,
        battle_format=battle_format,
        active_species=active_species,
        opp_species=opp_species,
        revealed_opp_species=tuple(revealed_opp),
    ).to_dict()
    if snapshot_override:
        snap = {**snap, **snapshot_override}
    row: Dict[str, Any] = {
        "timestamp": 1783427495.0 + turn,
        "battle_tag": battle_tag,
        "battle_format": battle_format,
        "turn": turn,
        "decision_index": decision_index,
        "decision_type": "normal_move",
        "snapshot_id": f"sid-{battle_tag}-{turn}-{decision_index}",
        "snapshot_fingerprint": "fp-" + battle_tag,
        "retrieved_skill_ids": list(retrieved_skill_ids),
        "retrieved_episode_ids": list(retrieved_episode_ids),
        "guide_id": None,
        "estimated_tokens": 61,
        "retrieval_latency_ms": 0.3,
        "failopen": False,
        "action_chosen": "move",
        "legal_action_count": 9,
        "snapshot": snap,
    }
    row.update(extra)
    return row


def make_run_json(
    battles: Sequence[Dict[str, Any]],
    *,
    backend: str = "ollama/glm-5.1:cloud",
    algo: str = "react",
    battle_format: str = "gen9ou",
    seed: int = 42,
    git_commit: str = "1066ddf17",
    git_branch: str = "feat/agenticsts-bounded-memory",
    player_indices: Optional[Sequence[int]] = None,
    opponent_indices: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """An ``experiment_*.json`` payload for *battles* (each a dict with tag /
    player_idx / opp_idx / won / turns / n_decisions)."""
    pj = (
        list(player_indices)
        if player_indices is not None
        else [b["player_idx"] for b in battles]
    )
    oj = (
        list(opponent_indices)
        if opponent_indices is not None
        else [b["opp_idx"] for b in battles]
    )
    config = {
        "algorithm": algo,
        "backend": backend,
        "battle_format": battle_format,
        "seed": seed,
        "team_mode": "fixed",
        "team_manifest": ".temp/experiments/fixed-baselines/manifests/dynamic-v2.json",
        "team_manifest_hash": "sha256:564353a6",
        "teams": {"player": {"indices": pj}, "opponent": {"indices": oj}},
        "memory_mode": "read_only",
        "memory_snapshot_hash": "x",
        "memory_schema_version": 1,
    }
    bj = [
        {
            "won": int(b["won"]),
            "turns": b["turns"],
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "llm_calls": 1,
            "json_parse_failures": 0,
            "elapsed_seconds": 1.0,
            "player_team_idx": b["player_idx"],
            "opponent_team_idx": b["opp_idx"],
            "memory": {"memory_decisions_total": b["n_decisions"]},
        }
        for b in battles
    ]
    return {
        "timestamp": "2026-07-07T15:26:24.461999+00:00",
        "script": "local_1v1_langchain",
        "config": config,
        "summary": {},
        "battles": bj,
        "meta": {"git_commit": git_commit, "git_branch": git_branch},
    }


def save_run(
    run_dir: str, run_json: Dict[str, Any], rows: Sequence[Dict[str, Any]]
) -> None:
    """Write ``experiment_synthetic.json`` + ``memory/decisions.jsonl``."""
    os.makedirs(os.path.join(run_dir, "memory"), exist_ok=True)
    with open(os.path.join(run_dir, "memory", "decisions.jsonl"), "wb") as fh:
        for r in rows:
            fh.write(orjson.dumps(r))
            fh.write(b"\n")
    with open(os.path.join(run_dir, "experiment_synthetic.json"), "wb") as fh:
        fh.write(orjson.dumps(run_json))


def build_synthetic_run(
    run_dir: str,
    battles_spec: Sequence[Tuple[Any, ...]],
) -> Tuple[str, Dict[str, Any], List[Dict[str, Any]]]:
    """Build a full synthetic run dir from a compact battle spec.

    ``battles_spec`` is a list of tuples::

        (tag, player_idx, opp_idx, won, turns,
         [(turn, decision_index, active, opp, [revealed_opp...]), ...])

    Returns ``(run_dir, run_json, rows)`` so a test can mutate and re-save.
    """
    rows: List[Dict[str, Any]] = []
    battles: List[Dict[str, Any]] = []
    for spec in battles_spec:
        tag, pidx, oidx, won, turns, decisions = spec
        for t, di, active, opp, rev in decisions:
            rows.append(
                make_decision_row(
                    tag, t, di, active_species=active, opp_species=opp, revealed_opp=rev
                )
            )
        battles.append(
            {
                "tag": tag,
                "player_idx": pidx,
                "opp_idx": oidx,
                "won": won,
                "turns": turns,
                "n_decisions": len(decisions),
            }
        )
    run_json = make_run_json(battles)
    save_run(run_dir, run_json, rows)
    return run_dir, run_json, rows


def make_live_episode(
    episode_id: str = "ep-live-1",
    *,
    model: str = "ollama/glm-5.1:cloud",
    schema_version: int = SCHEMA_VERSION,
    fmt: str = MEMORY_FORMAT,
    battle_format: str = "gen9ou",
    battle_tag: str = "battle-gen9ou-1",
    matchup_key_str: str = "dragonite|kingambit@gen9ou",
    won: bool = True,
) -> BattleEpisode:
    """A ``BattleEpisode`` with a live provenance the caller can mismatch.

    Used by the schema/model/format-mix guard tests to build an episode whose
    provenance deliberately disagrees with a candidate store's envelope.
    """
    return BattleEpisode(
        episode_id=episode_id,
        battle_tag=battle_tag,
        battle_format=battle_format,
        matchup_key=matchup_key_str,
        opponent_team_key="team:kingambit@gen9ou",
        decision_count=5,
        turns=10,
        won=won,
        terminal_reason="win" if won else "loss",
        public_snapshot_summary={
            "final_active": "dragonite",
            "opp_revealed_species": ["kingambit"],
        },
        timestamp=1754294400.0,
        provenance=Provenance(
            schema_version=schema_version,
            format=fmt,
            model=model,
            prompt_algo="react",
            git_commit="1066ddf17",
            experiment_id="langchain-react",
            source_battle_tag=battle_tag,
            source="live",
        ),
    )


def write_eval_manifest(
    path: str,
    player_indices: Sequence[int],
    opponent_indices: Sequence[int],
    *,
    battle_format: str = "gen9ou",
) -> str:
    """Write a tiny fixed-team eval manifest (hermetic — ``.temp/`` is gitignored)."""
    data = {
        "version": 2,
        "mode": "fixed",
        "battle_format": battle_format,
        "description": "synthetic eval manifest for tests",
        "player": {
            "set": "modern_replays",
            "indices": list(player_indices),
            "selection": "x",
        },
        "opponent": {
            "set": "modern_replays",
            "indices": list(opponent_indices),
            "selection": "neutral_random",
            "seed": 42,
        },
        "n_battles": len(player_indices),
        "custom_purpose": "test",
    }
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(orjson.dumps(data, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS))
    return path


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
