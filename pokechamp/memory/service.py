"""Facade for the bounded-memory layer — the single integration point.

``LangChainPlayer`` calls exactly one object from this module. It owns the
read-only episode/guide/skill stores, the (fail-open) telemetry store, and
the per-battle in-memory aggregate. Retrieval is fully fail-open: any
exception, missing store, or corrupt file yields an empty context, never a
battle-breaking error.

``retrieve`` (read-only L4/L5), ``record_decision``, and ``record_terminal``
are live. ``finalize_battle`` intentionally writes nothing to the
episode/guide/skill stores: result-first authoring and child publication live
in the external evolution orchestrator.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

from .composer import render_memory_context
from .config import (
    MEMORY_TOTAL_TOKEN_CEILING,
    MEMORY_FORMAT,
    MemoryLayers,
    PREVIEW_PUBLIC_INFO_MASK,
    PUBLIC_INFO_MASK_DEFAULT,
    SCHEMA_VERSION,
)
from .keys import (
    action_to_id,
    classify_decision_type,
    field_state_key,
    hp_bucket,
    matchup_key,
    normalize_species,
    opponent_team_key,
    preview_matchup_key,
    turn_bucket,
)
from .models import (
    BattleMemoryContext,
    BattleMemorySnapshot,
    BattleResult,
    DecisionTelemetry,
    LegalAction,
    Provenance,
    WorkingContext,
)
from .public_info import (
    sanitize_preview_opponent_pokemon,
    sanitize_preview_own_pokemon,
)
from .retriever import estimate_tokens, query_for_decision
from .stores import (
    EpisodeStore,
    GuideStore,
    SkillStore,
    TelemetryStore,
    StoreHashMismatchError,
    StoreMutationError,
    StoreSchemaError,
    compute_store_hash,
)


class MemoryMode(str, Enum):
    """Memory injection mode (writes remain outside gameplay)."""

    OFF = "off"
    SHADOW = "shadow"
    READ_ONLY = "read_only"

    @classmethod
    def parse(cls, value: MemoryMode | str) -> MemoryMode:
        return value if isinstance(value, cls) else cls(str(value).lower())


class BattleMemoryServiceProtocol(Protocol):
    """Structural interface both the live and null services satisfy."""

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext: ...

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = ...,
        legal_action_count: int = ...,
        **kwargs: Any,
    ) -> bool: ...

    def finalize_battle(self, result: BattleResult) -> None: ...

    def record_terminal(self, battle: Any, result_summary: Dict[str, Any]) -> bool: ...

    def per_battle_telemetry_reset(self) -> None: ...

    def per_battle_telemetry_accumulate(self, context: BattleMemoryContext) -> None: ...

    def per_battle_telemetry_summary(self) -> Dict[str, Any]: ...

    def verify_store_unchanged(self) -> bool: ...


# --------------------------------------------------------------------------- #
# enum-slug helpers for poke_env battle/field/weather objects
# --------------------------------------------------------------------------- #
def _enum_slug(x: Any) -> str:
    if x is None:
        return "none"
    name = getattr(x, "name", None)
    s = str(name) if name is not None else str(x)
    s = s.lower().replace("_", "").replace(" ", "")
    for prefix in (
        "weather.",
        "field.",
        "terrain.",
        "sidecondition.",
        "status.",
        "move.",
    ):
        if s.startswith(prefix):
            s = s[len(prefix) :]
    return s


def _iter_keys(obj: Any) -> list:
    if obj is None:
        return []
    if isinstance(obj, dict):
        return list(obj.keys())
    try:
        return list(obj)
    except TypeError:
        return []


def _normalize_weather(w: Any) -> str:
    if w is None:
        return "none"
    # poke_env exposes weather as ``{Weather: start_turn}``; v1 stringified
    # the dict and produced non-matchable values.  Canonicalize its keys.
    values = _iter_keys(w) if isinstance(w, (dict, list, tuple, set)) else [w]
    slugs = sorted(
        s
        for s in (_enum_slug(value) for value in values)
        if s and "fail" not in s and s not in ("none", "0")
    )
    return slugs[0] if slugs else "none"


def _extract_terrain(fields: Any) -> Optional[str]:
    for f in _iter_keys(fields):
        s = _enum_slug(f)
        if "terrain" in s:
            return s
    return None


def _move_slug(m: Any) -> str:
    mid = getattr(m, "id", None)
    return str(mid) if mid is not None else str(m)


_HAZARD_SLUGS = frozenset(
    {"stealthrock", "spikes", "toxicspikes", "stickyweb", "gmaxsteelsurge"}
)


def _normalize_hazards(side_conditions: Any) -> tuple[str, ...]:
    """Canonical ``hazard:layers`` tuples from one side's conditions."""
    if not side_conditions:
        return ()
    items = (
        side_conditions.items()
        if isinstance(side_conditions, dict)
        else ((key, 1) for key in _iter_keys(side_conditions))
    )
    hazards = []
    for condition, raw_layers in items:
        slug = _enum_slug(condition)
        if slug not in _HAZARD_SLUGS:
            continue
        if slug in ("spikes", "toxicspikes"):
            try:
                layers = max(1, int(raw_layers))
            except (TypeError, ValueError):
                layers = 1
        else:
            # poke_env stores the *start turn* for non-stackable conditions.
            layers = 1
        hazards.append(f"{slug}:{layers}")
    return tuple(sorted(hazards))


# --------------------------------------------------------------------------- #
# provenance + snapshot builders
# --------------------------------------------------------------------------- #
def build_provenance(
    *,
    model: str = "",
    prompt_algo: str = "",
    git_commit: str = "",
    experiment_id: str = "",
    source_battle_tag: str = "",
    source: str = "seed",
    public_info_mask: str = PUBLIC_INFO_MASK_DEFAULT,
    model_version: str = "",
    temperature: Optional[float] = None,
    prompt_hash: str = "",
) -> Provenance:
    return Provenance(
        schema_version=SCHEMA_VERSION,
        format=MEMORY_FORMAT,
        model=model,
        prompt_algo=prompt_algo,
        git_commit=git_commit,
        experiment_id=experiment_id,
        source_battle_tag=source_battle_tag,
        source=source,
        public_info_mask=public_info_mask,
        model_version=model_version,
        temperature=temperature,
        prompt_hash=prompt_hash,
    )


def build_memory_snapshot(
    battle,
    state,
    decision_index: int,
    battle_format: str,
    provenance: Provenance,
    *,
    snapshot_id: Optional[str] = None,
    timestamp: Optional[float] = None,
    experience_index: int = 0,
) -> BattleMemorySnapshot:
    """Build a public, per-decision snapshot from a poke_env battle.

    Opponent info is revealed-only (ability if not None, item if not the
    unknown sentinel, moves only in ``p.moves``, tera-type only once
    terastallized) — collected lazily via the sanitizer's conventions but
    kept lightweight here (only the fields retrieval scores on).
    """
    turn = int(getattr(battle, "turn", 0))
    active = getattr(battle, "active_pokemon", None)
    opp_active = getattr(battle, "opponent_active_pokemon", None)
    active_species = str(getattr(active, "species", "")) if active is not None else ""
    opp_species = (
        str(getattr(opp_active, "species", "")) if opp_active is not None else ""
    )
    dtype = classify_decision_type(battle, state, decision_index)

    opp_team = getattr(battle, "opponent_team", None) or {}
    revealed_opp_species = tuple(
        sorted(
            str(p.species) for p in opp_team.values() if getattr(p, "revealed", False)
        )
    )
    revealed_moves: tuple[str, ...] = ()
    revealed_abilities: tuple[str, ...] = ()
    if opp_active is not None:
        revealed_moves = tuple(
            sorted(str(m) for m in (getattr(opp_active, "moves", {}) or {}))
        )
        ab = getattr(opp_active, "ability", None)
        if ab is not None:
            revealed_abilities = (str(ab),)

    weather_slug = _normalize_weather(getattr(battle, "weather", None))
    terrain_slug = _extract_terrain(getattr(battle, "fields", None))
    own_hazards = _normalize_hazards(getattr(battle, "side_conditions", None))
    opponent_hazards = _normalize_hazards(
        getattr(battle, "opponent_side_conditions", None)
    )
    fkey = field_state_key(
        weather_slug if weather_slug != "none" else None,
        terrain_slug,
        own_hazards,
        opponent_hazards,
    )

    active_hp = (
        float(getattr(active, "current_hp_fraction", 1.0))
        if active is not None
        else 1.0
    )

    can_tera = bool(getattr(battle, "can_tera", False))
    can_dynamax = bool(getattr(battle, "can_dynamax", False))
    legal_actions = []
    for move in getattr(battle, "available_moves", None) or []:
        move_id = _move_slug(move).lower().replace(" ", "")
        legal_actions.append(LegalAction(f"move:{move_id}", "move", move_id))
        if can_tera:
            legal_actions.append(
                LegalAction(f"move:{move_id}:tera", "move", move_id, use_tera=True)
            )
        if can_dynamax:
            legal_actions.append(
                LegalAction(
                    f"move:{move_id}:dynamax",
                    "move",
                    move_id,
                    use_dynamax=True,
                )
            )
    for pokemon in getattr(battle, "available_switches", None) or []:
        raw_species = (
            pokemon if isinstance(pokemon, str) else getattr(pokemon, "species", "")
        )
        species = normalize_species(str(raw_species))
        if species:
            legal_actions.append(LegalAction(f"switch:{species}", "switch", species))
    legal_actions = sorted(legal_actions, key=lambda action: action.action_id)
    available_actions = tuple(action.action_id for action in legal_actions)

    own_team = getattr(battle, "team", None) or {}
    own_mons = own_team.values() if isinstance(own_team, dict) else own_team
    tera_used = any(bool(getattr(mon, "terastallized", False)) for mon in own_mons)
    state = state or {}
    my_plan = str(state.get("my_plan", "")) if isinstance(state, dict) else ""
    opponent_win_condition = (
        str(state.get("opp_win_condition", "")) if isinstance(state, dict) else ""
    )

    mk = matchup_key(active_species, opp_species, battle_format)
    otk = opponent_team_key(revealed_opp_species, battle_format)

    return BattleMemorySnapshot(
        snapshot_id=snapshot_id or uuid.uuid4().hex,
        timestamp=timestamp if timestamp is not None else time.time(),
        battle_tag=str(getattr(battle, "battle_tag", "")),
        battle_format=str(battle_format),
        turn=turn,
        decision_index=int(decision_index),
        decision_type=dtype,
        matchup_key=mk,
        opponent_team_key=otk,
        field_state_key=fkey,
        turn_bucket=turn_bucket(turn),
        hp_bucket=hp_bucket(active_hp),
        active_species=active_species,
        opponent_active_species=opp_species,
        revealed_opponent_species=revealed_opp_species,
        revealed_opponent_moves=revealed_moves,
        revealed_opponent_abilities=revealed_abilities,
        weather=weather_slug,
        terrain=terrain_slug or "none",
        hazards=own_hazards,
        active_hp_fraction=round(active_hp, 3),
        available_actions=available_actions,
        legal_actions=tuple(legal_actions),
        own_hazards=own_hazards,
        opponent_hazards=opponent_hazards,
        can_tera=can_tera,
        tera_used=tera_used,
        my_plan=my_plan,
        opponent_win_condition=opponent_win_condition,
        experience_index=int(experience_index),
        public_info_mask=PUBLIC_INFO_MASK_DEFAULT,
        provenance=provenance,
    )


def build_preview_memory_snapshot(
    battle,
    battle_format: str,
    provenance: Provenance,
    *,
    snapshot_id: Optional[str] = None,
    timestamp: Optional[float] = None,
    experience_index: int = 0,
) -> BattleMemorySnapshot:
    """Build the fail-closed public snapshot used for lead selection.

    Own descriptors may include the player's known packed set.  Opponent
    descriptors are deliberately restricted to preview-visible dex facts;
    their exact item, moves, ability and Tera type are never inspected.
    """

    own_raw = getattr(battle, "team", None) or {}
    own_team = list(own_raw.values() if isinstance(own_raw, dict) else own_raw)
    opponent_team = list(getattr(battle, "_teampreview_opponent_team", None) or ())
    if not own_team or not opponent_team:
        raise ValueError("lead snapshot requires both team-preview rosters")

    own_species = tuple(str(getattr(mon, "species", "") or "") for mon in own_team)
    opponent_species = tuple(
        str(getattr(mon, "species", "") or "") for mon in opponent_team
    )
    if any(not normalize_species(value) for value in own_species + opponent_species):
        raise ValueError("team-preview roster contains an empty species")
    normalized_own = tuple(normalize_species(value) for value in own_species)
    if len(set(normalized_own)) != len(normalized_own):
        raise ValueError("team-preview own roster has duplicate action IDs")

    own_descriptors = tuple(sanitize_preview_own_pokemon(mon) for mon in own_team)
    opponent_descriptors = tuple(
        sanitize_preview_opponent_pokemon(mon) for mon in opponent_team
    )
    legal_actions = tuple(
        LegalAction(f"lead:{species}", "lead", species) for species in normalized_own
    )
    fmt = str(battle_format)
    preview_provenance = replace(provenance, public_info_mask=PREVIEW_PUBLIC_INFO_MASK)

    return BattleMemorySnapshot(
        snapshot_id=snapshot_id or uuid.uuid4().hex,
        timestamp=timestamp if timestamp is not None else time.time(),
        battle_tag=str(getattr(battle, "battle_tag", "")),
        battle_format=fmt,
        turn=0,
        decision_index=0,
        decision_type="lead",
        matchup_key=preview_matchup_key(own_species, opponent_species, fmt),
        opponent_team_key=opponent_team_key(opponent_species, fmt),
        field_state_key=field_state_key(None, None, (), ()),
        turn_bucket=turn_bucket(0),
        hp_bucket=hp_bucket(1.0),
        active_species="",
        opponent_active_species="",
        revealed_opponent_species=opponent_species,
        revealed_opponent_moves=(),
        revealed_opponent_abilities=(),
        weather="none",
        terrain="none",
        hazards=(),
        active_hp_fraction=1.0,
        available_actions=tuple(action.action_id for action in legal_actions),
        legal_actions=legal_actions,
        own_hazards=(),
        opponent_hazards=(),
        can_tera=False,
        tera_used=False,
        my_plan="",
        opponent_win_condition="",
        preview_own_species=own_species,
        preview_opponent_species=opponent_species,
        preview_own_team=own_descriptors,
        preview_opponent_team=opponent_descriptors,
        experience_index=int(experience_index),
        public_info_mask=PREVIEW_PUBLIC_INFO_MASK,
        provenance=preview_provenance,
    )


# --------------------------------------------------------------------------- #
# live service
# --------------------------------------------------------------------------- #
class BattleMemoryService:
    """Live bounded-memory service (read-only L4/L5 + fail-open telemetry)."""

    def __init__(
        self,
        episode_store: EpisodeStore,
        guide_store: GuideStore,
        skill_store: SkillStore,
        telemetry_store: TelemetryStore,
        provenance: Provenance,
        *,
        read_store_dir: str = "",
        mode: MemoryMode | str = MemoryMode.READ_ONLY,
        layers: MemoryLayers | str = MemoryLayers.BOTH,
        experience_index: int = 0,
    ) -> None:
        self._episodes = episode_store
        self._guides = guide_store
        self._skills = skill_store
        self._telemetry = telemetry_store
        self._provenance = provenance
        self._read_store_dir = read_store_dir
        self._mode = MemoryMode.parse(mode)
        if self._mode is MemoryMode.OFF:
            raise ValueError("off mode uses NullBattleMemoryService")
        self._layers = MemoryLayers.parse(layers)
        self._experience_index = int(experience_index)
        if self._experience_index < 0:
            raise ValueError("memory experience_index must be non-negative")
        self._effective_snapshots: Dict[str, BattleMemorySnapshot] = {}
        self.store_hash: str = ""
        self.store_hash_end: str = ""
        self._reset_per_battle()

    def _reset_per_battle(self) -> None:
        self._per_battle: Dict[str, Any] = {
            "decisions": 0,
            "tokens_total": 0,
            "retrieved_tokens_total": 0,
            "l4_hits": 0,
            "l5_hits": 0,
            "failopen_count": 0,
            "latency_total_ms": 0.0,
            "max_tokens": 0,
            "token_ceiling_violations": 0,
        }

    @property
    def provenance(self) -> Provenance:
        return self._provenance

    @property
    def experience_index(self) -> int:
        return self._experience_index

    @property
    def mode(self) -> MemoryMode:
        return self._mode

    @property
    def layers(self) -> MemoryLayers:
        return self._layers

    def verify_store_unchanged(self) -> bool:
        """Raise if the read store changed after service construction."""
        if not self._read_store_dir:
            self.store_hash_end = self.store_hash
            return True
        current = compute_store_hash(self._read_store_dir)
        self.store_hash_end = current
        if self.store_hash and current != self.store_hash:
            raise StoreMutationError(
                f"memory store mutated: opened={self.store_hash} current={current}"
            )
        return True

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext:
        t0 = time.perf_counter()
        try:
            self.verify_store_unchanged()
            effective = snapshot
            if snapshot.experience_index != self._experience_index:
                effective = replace(snapshot, experience_index=self._experience_index)
            self._effective_snapshots[snapshot.snapshot_id] = effective
            wc = query_for_decision(
                effective,
                self._episodes,
                self._guides,
                self._skills,
                layers=self._layers,
            )
            retrieved_rendered = render_memory_context(wc)
            injected = self._mode is MemoryMode.READ_ONLY
            rendered = retrieved_rendered if injected else ""
            latency = (time.perf_counter() - t0) * 1000.0
            return BattleMemoryContext(
                working_context=wc,
                rendered_context=rendered,
                snapshot_id=snapshot.snapshot_id,
                decision_type=snapshot.decision_type,
                estimated_tokens=estimate_tokens(rendered),
                retrieved_estimated_tokens=estimate_tokens(retrieved_rendered),
                retrieval_latency_ms=latency,
                failopen=False,
                mode=self._mode.value,
                layers=self._layers.value,
                injected=injected,
            )
        except Exception:
            # Fail-open: never break a battle. Empty context, flag the fall.
            latency = (time.perf_counter() - t0) * 1000.0
            return BattleMemoryContext(
                working_context=WorkingContext(),
                rendered_context="",
                snapshot_id=snapshot.snapshot_id,
                decision_type=snapshot.decision_type,
                estimated_tokens=0,
                retrieved_estimated_tokens=0,
                retrieval_latency_ms=latency,
                failopen=True,
                mode=self._mode.value,
                layers=self._layers.value,
                injected=False,
            )

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = None,
        legal_action_count: int = 0,
        *,
        executed_action_id: Optional[str] = None,
        action_legal: Optional[bool] = None,
        fallback_used: bool = False,
        fallback_reason: str = "",
        prompt_hash: str = "",
        raw_action: Any = None,
        parse_valid: Optional[bool] = None,
        action_source_response: str = "",
        action_parse_mode: str = "",
        next_snapshot_fingerprint: str = "",
        next_public_snapshot: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Append a durable ``decisions.jsonl`` row (fail-open)."""
        try:
            effective = self._effective_snapshots.get(snapshot.snapshot_id, snapshot)
            proposal_source = raw_action if raw_action is not None else action_chosen
            proposed_action_id = action_to_id(proposal_source)
            actual_action_id = action_to_id(executed_action_id)
            if parse_valid is None:
                parse_valid = proposed_action_id is not None
            record = DecisionTelemetry(
                timestamp=effective.timestamp,
                battle_tag=effective.battle_tag,
                battle_format=effective.battle_format,
                turn=effective.turn,
                decision_index=effective.decision_index,
                decision_type=effective.decision_type,
                snapshot_id=effective.snapshot_id,
                snapshot_fingerprint=effective.fingerprint(),
                retrieved_skill_ids=context.working_context.skill_ids,
                retrieved_episode_ids=context.working_context.episode_ids,
                guide_id=context.working_context.guide_id,
                estimated_tokens=context.estimated_tokens,
                retrieval_latency_ms=context.retrieval_latency_ms,
                failopen=context.failopen,
                action_chosen=action_chosen,
                legal_action_count=(legal_action_count or len(effective.legal_actions)),
                proposed_action_id=proposed_action_id,
                actual_action_id=actual_action_id,
                parse_valid=parse_valid,
                legal=action_legal,
                fallback_used=bool(fallback_used),
                fallback_reason=str(fallback_reason),
                prompt_hash=str(prompt_hash),
                raw_action=(str(raw_action) if raw_action is not None else None),
                action_source_response=str(action_source_response),
                action_parse_mode=str(action_parse_mode),
                experience_index=effective.experience_index,
                memory_mode=self._mode.value,
                memory_layers=self._layers.value,
                next_snapshot_fingerprint=str(next_snapshot_fingerprint),
                next_public_snapshot=next_public_snapshot,
                # Persist the already-computed, oracle-sanitized snapshot so the
                # Phase-B offline extractor can rebuild the legal-action set +
                # public state at decision time without touching the gameplay
                # process. Cheap (the snapshot is the retrieval query, in hand)
                # and fail-open (this whole block is wrapped in try/except: pass).
                snapshot=effective.to_dict(),
            )
            return self._telemetry.append(record)
        except Exception:
            return False  # telemetry is best-effort

    def finalize_battle(self, result: BattleResult) -> None:
        """Gameplay boundary: never write episode/guide/skill stores."""
        return None

    def record_terminal(self, battle: Any, result_summary: Dict[str, Any]) -> bool:
        """Durably append a sanitized terminal event (fail-open).

        This closes the final decision transition for the offline extractor;
        it does not mutate L4/L5 stores.
        """
        try:
            terminal_snapshot = build_memory_snapshot(
                battle,
                {},
                int(result_summary.get("decision_index", 0)),
                str(
                    result_summary.get("battle_format")
                    or getattr(battle, "format", "")
                    or getattr(battle, "_format", "")
                ),
                self._provenance,
                snapshot_id=f"terminal-{uuid.uuid4().hex}",
                experience_index=self._experience_index,
            )
            allowed_result_keys = {
                "outcome",
                "won",
                "tied",
                "turns",
                "terminal_reason",
                "surviving_pokemon",
                "opponent_surviving_pokemon",
            }
            clean_result = {
                str(key): value
                for key, value in result_summary.items()
                if key in allowed_result_keys
            }
            return self._telemetry.append_terminal(
                {
                    "event_type": "terminal",
                    "timestamp": time.time(),
                    "battle_tag": terminal_snapshot.battle_tag,
                    "battle_format": terminal_snapshot.battle_format,
                    "experience_index": self._experience_index,
                    "snapshot_fingerprint": terminal_snapshot.fingerprint(),
                    "snapshot": terminal_snapshot.to_dict(),
                    "result": clean_result,
                }
            )
        except Exception:
            return False

    def per_battle_telemetry_reset(self) -> None:
        self._reset_per_battle()

    def per_battle_telemetry_accumulate(self, context: BattleMemoryContext) -> None:
        d = self._per_battle
        d["decisions"] += 1
        d["tokens_total"] += int(context.estimated_tokens)
        d["retrieved_tokens_total"] += int(context.retrieved_estimated_tokens)
        if (
            context.working_context.episode_ids
            or context.working_context.guide_id is not None
        ):
            d["l4_hits"] += 1
        if context.working_context.skill_ids:
            d["l5_hits"] += 1
        if context.failopen:
            d["failopen_count"] += 1
        observed_tokens = max(
            int(context.estimated_tokens),
            int(context.retrieved_estimated_tokens),
        )
        d["max_tokens"] = max(d["max_tokens"], observed_tokens)
        if observed_tokens > MEMORY_TOTAL_TOKEN_CEILING:
            d["token_ceiling_violations"] += 1
        d["latency_total_ms"] += float(context.retrieval_latency_ms)

    def per_battle_telemetry_summary(self) -> Dict[str, Any]:
        d = self._per_battle
        n = max(1, d["decisions"])
        return {
            "memory_decisions_total": d["decisions"],
            "memory_avg_tokens_per_decision": round(d["tokens_total"] / n, 2),
            "memory_avg_retrieved_tokens_per_decision": round(
                d["retrieved_tokens_total"] / n, 2
            ),
            "memory_l4_hit_rate": round(d["l4_hits"] / n, 3),
            "memory_l5_hit_rate": round(d["l5_hits"] / n, 3),
            "memory_failopen_count": d["failopen_count"],
            "memory_max_tokens_per_decision": d["max_tokens"],
            "token_ceiling_violations": d["token_ceiling_violations"],
            "memory_avg_retrieval_latency_ms": round(d["latency_total_ms"] / n, 3),
            "memory_mode": self._mode.value,
            "memory_layers": self._layers.value,
            "memory_store_hash_start": self.store_hash,
            "memory_store_hash_end": self.store_hash_end or self.store_hash,
        }


# --------------------------------------------------------------------------- #
# null (off) service
# --------------------------------------------------------------------------- #
class NullBattleMemoryService:
    """Off-mode service: retrieval yields an empty, byte-identical context."""

    def __init__(self) -> None:
        self.store_hash: str = ""
        self.store_hash_end: str = ""

    @property
    def provenance(self) -> Provenance:
        return Provenance(source="off")

    @property
    def experience_index(self) -> int:
        return 0

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext:
        return BattleMemoryContext(
            working_context=WorkingContext(),
            rendered_context="",
            snapshot_id=snapshot.snapshot_id,
            decision_type=snapshot.decision_type,
            estimated_tokens=0,
            retrieved_estimated_tokens=0,
            retrieval_latency_ms=0.0,
            failopen=False,
            mode=MemoryMode.OFF.value,
            layers=MemoryLayers.NONE.value,
            injected=False,
        )

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = None,
        legal_action_count: int = 0,
        **kwargs: Any,
    ) -> bool:
        return True

    def finalize_battle(self, result: BattleResult) -> None:
        return None

    def record_terminal(self, battle: Any, result_summary: Dict[str, Any]) -> bool:
        return True

    def verify_store_unchanged(self) -> bool:
        return True

    def per_battle_telemetry_reset(self) -> None:
        return None

    def per_battle_telemetry_accumulate(self, context: BattleMemoryContext) -> None:
        return None

    def per_battle_telemetry_summary(self) -> Dict[str, Any]:
        return {}


# --------------------------------------------------------------------------- #
# factory
# --------------------------------------------------------------------------- #
def open_read_only_memory_service(
    read_store_dir: str,
    telemetry_dir: Optional[str] = None,
    *,
    git_commit: str = "",
    experiment_id: str = "",
    model: str = "",
    prompt_algo: str = "",
    source: str = "seed",
    mode: MemoryMode | str = MemoryMode.READ_ONLY,
    layers: MemoryLayers | str = MemoryLayers.BOTH,
    experience_index: int = 0,
    expected_hash: Optional[str] = None,
    strict_schema: bool = True,
) -> tuple:
    """Open a read-only memory service and return ``(service, store_hash)``.

    Episode/guide/skill stores are opened read-only from ``read_store_dir``
    (the seed store or a run-time experiment store). Telemetry is written to
    ``telemetry_dir/decisions.jsonl`` (writable, gitignored); if
    ``telemetry_dir`` is None, telemetry is in-memory only. The returned
    ``store_hash`` records the exact memory content used, for the experiment
    config block.
    """
    provenance = build_provenance(
        model=model,
        prompt_algo=prompt_algo,
        git_commit=git_commit,
        experiment_id=experiment_id,
        source=source,
    )
    parsed_mode = MemoryMode.parse(mode)
    parsed_layers = MemoryLayers.parse(layers)
    if parsed_mode is MemoryMode.OFF:
        raise ValueError("open_read_only_memory_service does not open off mode")
    if experience_index < 0:
        raise ValueError("experience_index must be non-negative")
    if strict_schema:
        store_root = Path(read_store_dir)
        if (
            not store_root.is_dir()
            or store_root.is_symlink()
            or any(
                not (store_root / name).is_file() or (store_root / name).is_symlink()
                for name in ("episodes.jsonl", "guides.json", "skills.json")
            )
        ):
            raise StoreSchemaError(
                "strict v2 memory store requires non-symlink regular "
                "episodes.jsonl, guides.json, and skills.json files"
            )
    store_hash = compute_store_hash(read_store_dir)
    if expected_hash is not None and store_hash != expected_hash:
        raise StoreHashMismatchError(
            f"memory snapshot hash mismatch: expected={expected_hash} actual={store_hash}"
        )
    expected_schema = SCHEMA_VERSION if strict_schema else None
    expected_format = MEMORY_FORMAT if strict_schema else None
    episodes = EpisodeStore(
        os.path.join(read_store_dir, "episodes.jsonl"),
        read_only=True,
        expected_schema_version=expected_schema,
        expected_format=expected_format,
        strict=strict_schema,
    )
    guides = GuideStore(
        os.path.join(read_store_dir, "guides.json"),
        read_only=True,
        expected_schema_version=expected_schema,
        expected_format=expected_format,
        strict=strict_schema,
    )
    skills = SkillStore(
        os.path.join(read_store_dir, "skills.json"),
        read_only=True,
        expected_schema_version=expected_schema,
        expected_format=expected_format,
        strict=strict_schema,
    )
    if strict_schema:
        episodes.validate()
        guides.validate()
        skills.validate()
    if telemetry_dir is not None:
        telemetry = TelemetryStore(os.path.join(telemetry_dir, "decisions.jsonl"))
    else:
        telemetry = TelemetryStore(None)
    service = BattleMemoryService(
        episodes,
        guides,
        skills,
        telemetry,
        provenance,
        read_store_dir=read_store_dir,
        mode=parsed_mode,
        layers=parsed_layers,
        experience_index=experience_index,
    )
    service.store_hash = store_hash
    service.store_hash_end = store_hash
    return service, store_hash


__all__ = [
    "MemoryMode",
    "BattleMemoryServiceProtocol",
    "BattleMemoryService",
    "NullBattleMemoryService",
    "open_read_only_memory_service",
    "build_provenance",
    "build_memory_snapshot",
    "build_preview_memory_snapshot",
]
