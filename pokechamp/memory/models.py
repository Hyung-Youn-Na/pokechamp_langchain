"""Frozen dataclass models for the bounded-memory layer.

Reimplemented in stdlib ``@dataclass(frozen=True)`` + orjson (not ported from
AgenticSTS's ``models_v2.py`` — Python 3.10-safe, no pydantic runtime
validation coupling). Every record carries a ``Provenance`` so an offline
Phase-B extractor can tell seed vs live vs synthetic data apart.

All container fields are immutable (``tuple``/``frozenset``); ``to_dict``
serializes them to sorted lists and ``from_dict`` restores them, so a
round-trip is lossless and canonical. ``BattleMemorySnapshot.fingerprint``
is a sha256 over the canonical JSON with ``snapshot_id``/``timestamp``/
``provenance`` excluded, so two builds of the *same* battle state share a
fingerprint and a changed legal-action set changes it.
"""

from __future__ import annotations

import hashlib
import orjson
from dataclasses import dataclass, field, fields
from typing import Any, Dict, Optional, Tuple

from .config import MEMORY_FORMAT, SCHEMA_VERSION, TOKEN_CHARS_PER_TOKEN


# --------------------------------------------------------------------------- #
# serialization helpers
# --------------------------------------------------------------------------- #
def _is_dataclass_instance(obj: Any) -> bool:
    return hasattr(obj, "__dataclass_fields__") and not isinstance(obj, type)


def _ser(value: Any) -> Any:
    """Recursively serialize a model tree to JSON-native values.

    ``frozenset``/``set`` -> sorted list (deterministic); ``tuple`` -> list;
    nested dataclasses -> dict; everything else passed through.
    """
    if isinstance(value, (frozenset, set)):
        return sorted(_ser(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_ser(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _ser(v) for k, v in value.items()}
    if _is_dataclass_instance(value):
        return {f.name: _ser(getattr(value, f.name)) for f in fields(value)}
    return value


def _as_tuple(value: Any) -> Tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(value)
    return (value,)


def _as_frozenset(value: Any) -> frozenset:
    if value is None:
        return frozenset()
    if isinstance(value, (list, tuple, set, frozenset)):
        return frozenset(value)
    return frozenset({value})


def _canonical_json(obj: Any) -> bytes:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS)


# --------------------------------------------------------------------------- #
# Provenance
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class Provenance:
    """Origin stamp carried by every record (AgenticSTS provenance)."""

    schema_version: int = SCHEMA_VERSION
    format: str = MEMORY_FORMAT
    model: str = ""
    prompt_algo: str = ""
    git_commit: str = ""
    experiment_id: str = ""
    source_battle_tag: str = ""
    source: str = "seed"  # "seed" | "live" | "synthetic" | "imported"
    public_info_mask: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Provenance":
        return cls(
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
            format=str(d.get("format", MEMORY_FORMAT)),
            model=str(d.get("model", "")),
            prompt_algo=str(d.get("prompt_algo", "")),
            git_commit=str(d.get("git_commit", "")),
            experiment_id=str(d.get("experiment_id", "")),
            source_battle_tag=str(d.get("source_battle_tag", "")),
            source=str(d.get("source", "seed")),
            public_info_mask=str(d.get("public_info_mask", "")),
        )


# --------------------------------------------------------------------------- #
# BattleMemorySnapshot — per-decision public state (read contract enforced)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BattleMemorySnapshot:
    """Public, per-decision battle state used as the retrieval query.

    The opponent side is *revealed-only* (built via
    ``public_info.sanitize_opponent_pokemon``); ``from_dict`` rejects
    forbidden/oracle top-level fields via ``assert_no_oracle_fields``.
    """

    snapshot_id: str
    timestamp: float
    battle_tag: str
    battle_format: str
    turn: int
    decision_index: int
    decision_type: str
    matchup_key: str
    opponent_team_key: str
    field_state_key: str
    turn_bucket: str
    hp_bucket: str
    active_species: str
    opponent_active_species: str
    revealed_opponent_species: Tuple[str, ...] = ()
    revealed_opponent_moves: Tuple[str, ...] = ()
    revealed_opponent_abilities: Tuple[str, ...] = ()
    weather: str = "none"
    terrain: str = "none"
    hazards: Tuple[str, ...] = ()
    active_hp_fraction: float = 1.0
    available_actions: Tuple[str, ...] = ()
    public_info_mask: str = ""
    provenance: Provenance = field(default_factory=Provenance)

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BattleMemorySnapshot":
        from .public_info import assert_no_oracle_fields

        assert_no_oracle_fields(d)
        prov = d.get("provenance")
        provenance = (
            Provenance.from_dict(prov) if isinstance(prov, dict) else Provenance()
        )
        return cls(
            snapshot_id=str(d["snapshot_id"]),
            timestamp=float(d.get("timestamp", 0.0)),
            battle_tag=str(d.get("battle_tag", "")),
            battle_format=str(d.get("battle_format", "")),
            turn=int(d.get("turn", 0)),
            decision_index=int(d.get("decision_index", 0)),
            decision_type=str(d.get("decision_type", "normal_move")),
            matchup_key=str(d.get("matchup_key", "")),
            opponent_team_key=str(d.get("opponent_team_key", "")),
            field_state_key=str(d.get("field_state_key", "")),
            turn_bucket=str(d.get("turn_bucket", "early")),
            hp_bucket=str(d.get("hp_bucket", "healthy")),
            active_species=str(d.get("active_species", "")),
            opponent_active_species=str(d.get("opponent_active_species", "")),
            revealed_opponent_species=_as_tuple(d.get("revealed_opponent_species")),
            revealed_opponent_moves=_as_tuple(d.get("revealed_opponent_moves")),
            revealed_opponent_abilities=_as_tuple(d.get("revealed_opponent_abilities")),
            weather=str(d.get("weather", "none")),
            terrain=str(d.get("terrain", "none")),
            hazards=_as_tuple(d.get("hazards")),
            active_hp_fraction=float(d.get("active_hp_fraction", 1.0)),
            available_actions=_as_tuple(d.get("available_actions")),
            public_info_mask=str(d.get("public_info_mask", "")),
            provenance=provenance,
        )

    def fingerprint(self) -> str:
        """Stable sha256 over canonical JSON, excluding volatile fields.

        Excludes ``snapshot_id``/``timestamp`` (per-build) and ``provenance``
        (origin stamp) so two builds of the same observable state share a
        fingerprint; a changed ``available_actions``/``revealed_opponent_*``
        changes it.
        """
        payload = self.to_dict()
        for k in ("snapshot_id", "timestamp", "provenance"):
            payload.pop(k, None)
        return hashlib.sha256(_canonical_json(payload)).hexdigest()


# --------------------------------------------------------------------------- #
# BattleEpisode — L4 terminal record
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BattleEpisode:
    """L4 episodic outcome record (one finished battle)."""

    episode_id: str
    battle_tag: str
    battle_format: str
    matchup_key: str
    opponent_team_key: str
    decision_count: int
    turns: int
    won: bool
    terminal_reason: str
    retrieved_skill_ids: Tuple[str, ...] = ()
    retrieved_episode_ids: Tuple[str, ...] = ()
    public_snapshot_summary: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0
    provenance: Provenance = field(default_factory=Provenance)

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BattleEpisode":
        prov = d.get("provenance")
        provenance = (
            Provenance.from_dict(prov) if isinstance(prov, dict) else Provenance()
        )
        return cls(
            episode_id=str(d["episode_id"]),
            battle_tag=str(d.get("battle_tag", "")),
            battle_format=str(d.get("battle_format", "")),
            matchup_key=str(d.get("matchup_key", "")),
            opponent_team_key=str(d.get("opponent_team_key", "")),
            decision_count=int(d.get("decision_count", 0)),
            turns=int(d.get("turns", 0)),
            won=bool(d.get("won", False)),
            terminal_reason=str(d.get("terminal_reason", "")),
            retrieved_skill_ids=_as_tuple(d.get("retrieved_skill_ids")),
            retrieved_episode_ids=_as_tuple(d.get("retrieved_episode_ids")),
            public_snapshot_summary=dict(d.get("public_snapshot_summary", {})),
            timestamp=float(d.get("timestamp", 0.0)),
            provenance=provenance,
        )


# --------------------------------------------------------------------------- #
# MatchupGuide — L4 consolidated guide
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class MatchupGuide:
    """L4 consolidated matchup guide, injected under ``## Past Experience``."""

    guide_id: str
    matchup_key: str
    battle_format: str
    mechanic_summary: str
    confidence: float
    sample_size: int = 1
    source_episode_ids: Tuple[str, ...] = ()
    updated_at: float = 0.0
    provenance: Provenance = field(default_factory=Provenance)

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MatchupGuide":
        prov = d.get("provenance")
        provenance = (
            Provenance.from_dict(prov) if isinstance(prov, dict) else Provenance()
        )
        return cls(
            guide_id=str(d["guide_id"]),
            matchup_key=str(d.get("matchup_key", "")),
            battle_format=str(d.get("battle_format", "")),
            mechanic_summary=str(d.get("mechanic_summary", "")),
            confidence=float(d.get("confidence", 0.0)),
            sample_size=int(d.get("sample_size", 1)),
            source_episode_ids=_as_tuple(d.get("source_episode_ids")),
            updated_at=float(d.get("updated_at", 0.0)),
            provenance=provenance,
        )


# --------------------------------------------------------------------------- #
# SkillTrigger — AND-combined trigger conditions
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SkillTrigger:
    """AND-combined trigger conditions for an L5 skill.

    A condition left at its default (``None``/empty/``-1``) is a *wildcard*.
    ``matches`` returns ``(matched, relevance)``: ``matched`` is True only if
    every non-wildcard condition is satisfied (AND semantics); ``relevance``
    is the fraction of active conditions satisfied (1.0 on full match) — used
    only as a diagnostic/tie-break, never as a probability.
    """

    decision_type: Optional[str] = None
    opponent_species_prefix: frozenset[str] = field(default_factory=frozenset)
    requires_moves: frozenset[str] = field(default_factory=frozenset)
    requires_enemy_abilities: frozenset[str] = field(default_factory=frozenset)
    min_turn: int = -1
    max_turn: int = -1
    hp_bucket: Optional[str] = None
    weather: Optional[str] = None
    terrain: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SkillTrigger":
        return cls(
            decision_type=d.get("decision_type"),
            opponent_species_prefix=_as_frozenset(d.get("opponent_species_prefix")),
            requires_moves=_as_frozenset(d.get("requires_moves")),
            requires_enemy_abilities=_as_frozenset(d.get("requires_enemy_abilities")),
            min_turn=int(d.get("min_turn", -1)),
            max_turn=int(d.get("max_turn", -1)),
            hp_bucket=d.get("hp_bucket"),
            weather=d.get("weather"),
            terrain=d.get("terrain"),
        )

    def _active_count(self) -> int:
        n = 0
        if self.decision_type is not None:
            n += 1
        if self.opponent_species_prefix:
            n += 1
        if self.requires_moves:
            n += 1
        if self.requires_enemy_abilities:
            n += 1
        if self.min_turn >= 0:
            n += 1
        if self.max_turn >= 0:
            n += 1
        if self.hp_bucket is not None:
            n += 1
        if self.weather is not None:
            n += 1
        if self.terrain is not None:
            n += 1
        return n

    def matches(self, snapshot: BattleMemorySnapshot) -> Tuple[bool, float]:
        """Return ``(matched, relevance)`` against a snapshot (AND)."""
        active = self._active_count()
        if active == 0:
            # Pure wildcard: always matches at full relevance.
            return True, 1.0
        satisfied = 0
        if self.decision_type is not None:
            if snapshot.decision_type == self.decision_type:
                satisfied += 1
            else:
                return False, 0.0
        if self.opponent_species_prefix:
            opp = snapshot.opponent_active_species.lower()
            if any(
                opp.startswith(pref.lower()) for pref in self.opponent_species_prefix
            ):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_moves:
            revealed = {m.lower() for m in snapshot.revealed_opponent_moves}
            if {r.lower() for r in self.requires_moves}.issubset(revealed):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_enemy_abilities:
            revealed_ab = {a.lower() for a in snapshot.revealed_opponent_abilities}
            if {a.lower() for a in self.requires_enemy_abilities}.issubset(revealed_ab):
                satisfied += 1
            else:
                return False, 0.0
        if self.min_turn >= 0:
            if snapshot.turn >= self.min_turn:
                satisfied += 1
            else:
                return False, 0.0
        if self.max_turn >= 0:
            if snapshot.turn <= self.max_turn:
                satisfied += 1
            else:
                return False, 0.0
        if self.hp_bucket is not None:
            if snapshot.hp_bucket == self.hp_bucket:
                satisfied += 1
            else:
                return False, 0.0
        if self.weather is not None:
            if snapshot.weather.lower() == self.weather.lower():
                satisfied += 1
            else:
                return False, 0.0
        if self.terrain is not None:
            if snapshot.terrain.lower() == self.terrain.lower():
                satisfied += 1
            else:
                return False, 0.0
        relevance = satisfied / active
        return True, relevance


# --------------------------------------------------------------------------- #
# Skill — L5 triggered skill
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class Skill:
    """L5 triggered skill (strategic reminder injected under ``## Skills``)."""

    skill_id: str
    name: str
    category: str = "general"
    priority: float = 1.0
    confidence: float = 1.0
    usage_count: int = 0
    last_used_turn: int = -1
    status: str = "active"  # "active" | "deactivated"
    trigger: SkillTrigger = field(default_factory=SkillTrigger)
    content: str = ""
    provenance: Provenance = field(default_factory=Provenance)

    @property
    def effective_priority(self) -> float:
        """AgenticSTS formula: priority*confidence + usage*2.0*confidence."""
        return (
            self.priority * self.confidence
            + min(self.usage_count, 10) * 2.0 * self.confidence
        )

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Skill":
        prov = d.get("provenance")
        provenance = (
            Provenance.from_dict(prov) if isinstance(prov, dict) else Provenance()
        )
        trig = d.get("trigger")
        trigger = (
            SkillTrigger.from_dict(trig) if isinstance(trig, dict) else SkillTrigger()
        )
        return cls(
            skill_id=str(d["skill_id"]),
            name=str(d.get("name", "")),
            category=str(d.get("category", "general")),
            priority=float(d.get("priority", 1.0)),
            confidence=float(d.get("confidence", 1.0)),
            usage_count=int(d.get("usage_count", 0)),
            last_used_turn=int(d.get("last_used_turn", -1)),
            status=str(d.get("status", "active")),
            trigger=trigger,
            content=str(d.get("content", "")),
            provenance=provenance,
        )


# --------------------------------------------------------------------------- #
# WorkingContext — assembled hints before rendering
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class WorkingContext:
    """Assembled hints (L5/L4) before rendering, with retrieval telemetry."""

    skill_hints: Tuple[str, ...] = ()
    matchup_guide_hints: Tuple[str, ...] = ()
    short_term_hints: Tuple[str, ...] = ()
    episode_hints: Tuple[str, ...] = ()
    skill_ids: Tuple[str, ...] = ()
    episode_ids: Tuple[str, ...] = ()
    guide_id: Optional[str] = None
    skill_scores: Tuple[float, ...] = ()
    episode_scores: Tuple[float, ...] = ()
    guide_score: float = 0.0

    def all_hints(self) -> Tuple[str, ...]:
        return (
            self.skill_hints
            + self.matchup_guide_hints
            + self.short_term_hints
            + self.episode_hints
        )

    def estimated_tokens(self) -> int:
        return sum(len(h) for h in self.all_hints()) // TOKEN_CHARS_PER_TOKEN

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)


# --------------------------------------------------------------------------- #
# BattleMemoryContext — facade output
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BattleMemoryContext:
    """Immutable facade output consumed by ``LangChainPlayer``."""

    working_context: WorkingContext
    rendered_context: str
    snapshot_id: str
    decision_type: str
    estimated_tokens: int
    retrieval_latency_ms: float = 0.0
    failopen: bool = False

    @property
    def is_empty(self) -> bool:
        return self.rendered_context == ""

    def telemetry(self) -> Dict[str, Any]:
        """Flat dict for the per-battle experiment summary + JSONL record."""
        return {
            "snapshot_id": self.snapshot_id,
            "decision_type": self.decision_type,
            "estimated_tokens": self.estimated_tokens,
            "retrieval_latency_ms": round(self.retrieval_latency_ms, 3),
            "failopen": self.failopen,
            "l4_episode_count": len(self.working_context.episode_ids),
            "l5_skill_count": len(self.working_context.skill_ids),
            "guide_hit": self.working_context.guide_id is not None,
            "skill_ids": list(self.working_context.skill_ids),
            "episode_ids": list(self.working_context.episode_ids),
            "guide_id": self.working_context.guide_id,
        }


# --------------------------------------------------------------------------- #
# DecisionTelemetry — per-decision JSONL record
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class DecisionTelemetry:
    """One row in ``decisions.jsonl`` — durable for a future Phase-B extractor."""

    timestamp: float
    battle_tag: str
    battle_format: str
    turn: int
    decision_index: int
    decision_type: str
    snapshot_id: str
    snapshot_fingerprint: str
    retrieved_skill_ids: Tuple[str, ...] = ()
    retrieved_episode_ids: Tuple[str, ...] = ()
    guide_id: Optional[str] = None
    estimated_tokens: int = 0
    retrieval_latency_ms: float = 0.0
    failopen: bool = False
    action_chosen: Optional[str] = None
    legal_action_count: int = 0
    # Full per-decision public snapshot (BattleMemorySnapshot.to_dict()), already
    # oracle-sanitized at build time. Persisted so the Phase-B offline extractor can
    # reconstruct the legal-action set + public state at decision time without parsing
    # the replay HTML or the LLM prompt. ``None`` for stale (pre-Phase-B) logs; the
    # extractor quarantines episodes it cannot rebuild (fail-open). NOT re-validated on
    # telemetry load (kept cheap) — the extractor re-runs the read contract on read.
    snapshot: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DecisionTelemetry":
        return cls(
            timestamp=float(d.get("timestamp", 0.0)),
            battle_tag=str(d.get("battle_tag", "")),
            battle_format=str(d.get("battle_format", "")),
            turn=int(d.get("turn", 0)),
            decision_index=int(d.get("decision_index", 0)),
            decision_type=str(d.get("decision_type", "normal_move")),
            snapshot_id=str(d.get("snapshot_id", "")),
            snapshot_fingerprint=str(d.get("snapshot_fingerprint", "")),
            retrieved_skill_ids=_as_tuple(d.get("retrieved_skill_ids")),
            retrieved_episode_ids=_as_tuple(d.get("retrieved_episode_ids")),
            guide_id=d.get("guide_id"),
            estimated_tokens=int(d.get("estimated_tokens", 0)),
            retrieval_latency_ms=float(d.get("retrieval_latency_ms", 0.0)),
            failopen=bool(d.get("failopen", False)),
            action_chosen=d.get("action_chosen"),
            legal_action_count=int(d.get("legal_action_count", 0)),
            snapshot=d.get("snapshot"),
        )


# --------------------------------------------------------------------------- #
# BattleResult — finalize_battle input (Phase A: stub, not written to store)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BattleResult:
    """Outcome of a finished battle. Phase A ``finalize_battle`` is a stub."""

    battle_tag: str
    battle_format: str
    won: bool
    terminal_reason: str
    turns: int
    decision_count: int
    rating: Optional[str] = None
    opponent_rating: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)


__all__ = [
    "Provenance",
    "BattleMemorySnapshot",
    "BattleEpisode",
    "MatchupGuide",
    "SkillTrigger",
    "Skill",
    "WorkingContext",
    "BattleMemoryContext",
    "DecisionTelemetry",
    "BattleResult",
]
