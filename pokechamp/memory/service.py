"""Facade for the bounded-memory layer — the single integration point.

``LangChainPlayer`` calls exactly one object from this module. It owns the
read-only episode/guide/skill stores, the (fail-open) telemetry store, and
the per-battle in-memory aggregate. Retrieval is fully fail-open: any
exception, missing store, or corrupt file yields an empty context, never a
battle-breaking error.

Phase A scope: ``retrieve`` (read-only L4/L5) and ``record_decision``
(durable ``decisions.jsonl`` telemetry + in-memory aggregate) are live;
``finalize_battle`` is a **stub** that writes nothing to the episode/guide/
skill stores (no auto-evolution, no postrun LLM extraction).
"""

from __future__ import annotations

import os
import time
import uuid
from enum import Enum
from typing import Any, Dict, Optional, Protocol

from .composer import render_memory_context
from .config import (
    MEMORY_FORMAT,
    PUBLIC_INFO_MASK_DEFAULT,
    SCHEMA_VERSION,
)
from .keys import (
    classify_decision_type,
    field_state_key,
    hp_bucket,
    matchup_key,
    opponent_team_key,
    turn_bucket,
)
from .models import (
    BattleMemoryContext,
    BattleMemorySnapshot,
    BattleResult,
    DecisionTelemetry,
    Provenance,
    WorkingContext,
)
from .retriever import estimate_tokens, query_for_decision
from .stores import (
    EpisodeStore,
    GuideStore,
    SkillStore,
    TelemetryStore,
    compute_store_hash,
)


class MemoryMode(str, Enum):
    """Off vs read-only memory injection (Phase A has no write-back mode)."""

    OFF = "off"
    READ_ONLY = "read_only"


class BattleMemoryServiceProtocol(Protocol):
    """Structural interface both the live and null services satisfy."""

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext: ...

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = ...,
        legal_action_count: int = ...,
    ) -> bool: ...

    def finalize_battle(self, result: BattleResult) -> None: ...

    def per_battle_telemetry_reset(self) -> None: ...

    def per_battle_telemetry_accumulate(self, context: BattleMemoryContext) -> None: ...

    def per_battle_telemetry_summary(self) -> Dict[str, Any]: ...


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
    s = _enum_slug(w)
    if not s or "fail" in s or s in ("none", "0"):
        return "none"
    return s


def _extract_terrain(fields: Any) -> Optional[str]:
    for f in _iter_keys(fields):
        s = _enum_slug(f)
        if "terrain" in s:
            return s
    return None


def _move_slug(m: Any) -> str:
    mid = getattr(m, "id", None)
    return str(mid) if mid is not None else str(m)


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
) -> BattleMemorySnapshot:
    """Build a public, per-decision snapshot from a poke_env battle.

    Opponent info is revealed-only (ability if not None, item if not the
    unknown sentinel, moves only in ``p.moves``, tera-type only once
    terastallized) — collected lazily via the sanitizer's conventions but
    kept lightweight here (only the fields retrieval scores on).
    """
    from .public_info import PublicInfoMask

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
    hazards = tuple(
        sorted(
            _enum_slug(h) for h in _iter_keys(getattr(battle, "side_conditions", None))
        )
    )
    fkey = field_state_key(
        weather_slug if weather_slug != "none" else None,
        terrain_slug,
        hazards,
    )

    active_hp = (
        float(getattr(active, "current_hp_fraction", 1.0))
        if active is not None
        else 1.0
    )

    avail_moves = sorted(
        _move_slug(m) for m in (getattr(battle, "available_moves", None) or [])
    )
    avail_switches = sorted(
        str(s) for s in (getattr(battle, "available_switches", None) or {})
    )
    available_actions = tuple(avail_moves + avail_switches)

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
        hazards=hazards,
        active_hp_fraction=round(active_hp, 3),
        available_actions=available_actions,
        public_info_mask=PublicInfoMask().to_string(),
        provenance=provenance,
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
    ) -> None:
        self._episodes = episode_store
        self._guides = guide_store
        self._skills = skill_store
        self._telemetry = telemetry_store
        self._provenance = provenance
        self.store_hash: str = ""
        self._reset_per_battle()

    def _reset_per_battle(self) -> None:
        self._per_battle: Dict[str, Any] = {
            "decisions": 0,
            "tokens_total": 0,
            "l4_hits": 0,
            "l5_hits": 0,
            "failopen_count": 0,
            "latency_total_ms": 0.0,
        }

    @property
    def provenance(self) -> Provenance:
        return self._provenance

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext:
        t0 = time.perf_counter()
        try:
            wc = query_for_decision(
                snapshot, self._episodes, self._guides, self._skills
            )
            rendered = render_memory_context(wc)
            latency = (time.perf_counter() - t0) * 1000.0
            return BattleMemoryContext(
                working_context=wc,
                rendered_context=rendered,
                snapshot_id=snapshot.snapshot_id,
                decision_type=snapshot.decision_type,
                estimated_tokens=estimate_tokens(rendered),
                retrieval_latency_ms=latency,
                failopen=False,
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
                retrieval_latency_ms=latency,
                failopen=True,
            )

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = None,
        legal_action_count: int = 0,
    ) -> bool:
        """Append a durable ``decisions.jsonl`` row (fail-open)."""
        try:
            record = DecisionTelemetry(
                timestamp=snapshot.timestamp,
                battle_tag=snapshot.battle_tag,
                battle_format=snapshot.battle_format,
                turn=snapshot.turn,
                decision_index=snapshot.decision_index,
                decision_type=snapshot.decision_type,
                snapshot_id=snapshot.snapshot_id,
                snapshot_fingerprint=snapshot.fingerprint(),
                retrieved_skill_ids=context.working_context.skill_ids,
                retrieved_episode_ids=context.working_context.episode_ids,
                guide_id=context.working_context.guide_id,
                estimated_tokens=context.estimated_tokens,
                retrieval_latency_ms=context.retrieval_latency_ms,
                failopen=context.failopen,
                action_chosen=action_chosen,
                legal_action_count=legal_action_count,
                # Persist the already-computed, oracle-sanitized snapshot so the
                # Phase-B offline extractor can rebuild the legal-action set +
                # public state at decision time without touching the gameplay
                # process. Cheap (the snapshot is the retrieval query, in hand)
                # and fail-open (this whole block is wrapped in try/except: pass).
                snapshot=snapshot.to_dict(),
            )
            return self._telemetry.append(record)
        except Exception:
            return False  # telemetry is best-effort

    def finalize_battle(self, result: BattleResult) -> None:
        """Phase A stub: no write to episode/guide/skill stores."""
        return None

    def per_battle_telemetry_reset(self) -> None:
        self._reset_per_battle()

    def per_battle_telemetry_accumulate(self, context: BattleMemoryContext) -> None:
        d = self._per_battle
        d["decisions"] += 1
        d["tokens_total"] += int(context.estimated_tokens)
        if (
            context.working_context.episode_ids
            or context.working_context.guide_id is not None
        ):
            d["l4_hits"] += 1
        if context.working_context.skill_ids:
            d["l5_hits"] += 1
        if context.failopen:
            d["failopen_count"] += 1
        d["latency_total_ms"] += float(context.retrieval_latency_ms)

    def per_battle_telemetry_summary(self) -> Dict[str, Any]:
        d = self._per_battle
        n = max(1, d["decisions"])
        return {
            "memory_decisions_total": d["decisions"],
            "memory_avg_tokens_per_decision": round(d["tokens_total"] / n, 2),
            "memory_l4_hit_rate": round(d["l4_hits"] / n, 3),
            "memory_l5_hit_rate": round(d["l5_hits"] / n, 3),
            "memory_failopen_count": d["failopen_count"],
            "memory_avg_retrieval_latency_ms": round(d["latency_total_ms"] / n, 3),
        }


# --------------------------------------------------------------------------- #
# null (off) service
# --------------------------------------------------------------------------- #
class NullBattleMemoryService:
    """Off-mode service: retrieval yields an empty, byte-identical context."""

    def __init__(self) -> None:
        self.store_hash: str = ""

    @property
    def provenance(self) -> Provenance:
        return Provenance(source="off")

    def retrieve(self, snapshot: BattleMemorySnapshot) -> BattleMemoryContext:
        return BattleMemoryContext(
            working_context=WorkingContext(),
            rendered_context="",
            snapshot_id=snapshot.snapshot_id,
            decision_type=snapshot.decision_type,
            estimated_tokens=0,
            retrieval_latency_ms=0.0,
            failopen=False,
        )

    def record_decision(
        self,
        snapshot: BattleMemorySnapshot,
        context: BattleMemoryContext,
        action_chosen: Optional[str] = None,
        legal_action_count: int = 0,
    ) -> bool:
        return True

    def finalize_battle(self, result: BattleResult) -> None:
        return None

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
    episodes = EpisodeStore(
        os.path.join(read_store_dir, "episodes.jsonl"), read_only=True
    )
    guides = GuideStore(os.path.join(read_store_dir, "guides.json"), read_only=True)
    skills = SkillStore(os.path.join(read_store_dir, "skills.json"), read_only=True)
    if telemetry_dir is not None:
        telemetry = TelemetryStore(os.path.join(telemetry_dir, "decisions.jsonl"))
    else:
        telemetry = TelemetryStore(None)
    store_hash = compute_store_hash(read_store_dir)
    service = BattleMemoryService(episodes, guides, skills, telemetry, provenance)
    service.store_hash = store_hash
    return service, store_hash


__all__ = [
    "MemoryMode",
    "BattleMemoryServiceProtocol",
    "BattleMemoryService",
    "NullBattleMemoryService",
    "open_read_only_memory_service",
    "build_provenance",
    "build_memory_snapshot",
]
