"""Frozen dataclass models for the bounded-memory layer.

Reimplemented in stdlib ``@dataclass(frozen=True)`` + orjson (not ported from
AgenticSTS's ``models_v2.py`` — Python 3.10-safe, no pydantic runtime
validation coupling). Every record carries a ``Provenance`` so the external
post-battle evolution worker can distinguish seed, evolved, and synthetic
data.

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
    model_version: str = ""
    temperature: Optional[float] = None
    prompt_hash: str = ""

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
            model_version=str(d.get("model_version", "")),
            temperature=(
                float(d["temperature"]) if d.get("temperature") is not None else None
            ),
            prompt_hash=str(d.get("prompt_hash", "")),
        )


# --------------------------------------------------------------------------- #
# LegalAction — stable, typed action identity
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class LegalAction:
    """A legal action with a stable ID independent of object ``repr`` output."""

    action_id: str
    action_type: str  # "move" | "switch" | "lead"
    target_id: str
    use_tera: bool = False
    use_dynamax: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "LegalAction":
        return cls(
            action_id=str(d.get("action_id", "")),
            action_type=str(d.get("action_type", d.get("kind", ""))),
            target_id=str(d.get("target_id", d.get("target", ""))),
            use_tera=bool(d.get("use_tera", False)),
            use_dynamax=bool(d.get("use_dynamax", False)),
        )

    @classmethod
    def from_action_id(cls, action_id: str) -> "LegalAction":
        """Best-effort parser for v1 bare IDs and v2 typed IDs."""
        raw = str(action_id or "")
        parts = raw.split(":")
        if len(parts) >= 2 and parts[0] in ("move", "switch", "lead"):
            kind = parts[0]
            target = parts[1]
            return cls(
                raw,
                kind,
                target,
                use_tera=("tera" in parts[2:]),
                use_dynamax=("dynamax" in parts[2:]),
            )
        # A v1 bare action can only safely be treated as a move ID.  It remains
        # readable for migration, but strict v2 stores are expected to carry
        # typed IDs.
        return cls(f"move:{raw}", "move", raw, False)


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
    legal_actions: Tuple[LegalAction, ...] = ()
    own_hazards: Tuple[str, ...] = ()
    opponent_hazards: Tuple[str, ...] = ()
    can_tera: bool = False
    tera_used: bool = False
    my_plan: str = ""
    opponent_win_condition: str = ""
    preview_own_species: Tuple[str, ...] = ()
    preview_opponent_species: Tuple[str, ...] = ()
    preview_own_team: Tuple[Dict[str, Any], ...] = ()
    preview_opponent_team: Tuple[Dict[str, Any], ...] = ()
    experience_index: int = 0
    public_info_mask: str = ""
    provenance: Provenance = field(default_factory=Provenance)

    def __post_init__(self) -> None:
        # Canonicalize legacy aliases at construction time so a round-trip is
        # lossless and fingerprints never depend on caller ordering.
        own_hazards = tuple(sorted(self.own_hazards or self.hazards))
        object.__setattr__(self, "own_hazards", own_hazards)
        object.__setattr__(self, "hazards", own_hazards)  # deprecated alias
        object.__setattr__(
            self, "opponent_hazards", tuple(sorted(self.opponent_hazards))
        )

        from .keys import (
            field_state_key,
            hp_bucket,
            matchup_key,
            opponent_team_key,
            preview_matchup_key,
            turn_bucket,
        )
        from .config import PREVIEW_PUBLIC_INFO_MASK
        from .public_info import OracleLeakError, validate_preview_descriptor

        preview_own_species = tuple(str(value) for value in self.preview_own_species)
        preview_opponent_species = tuple(
            str(value) for value in self.preview_opponent_species
        )
        preview_own_team = tuple(
            validate_preview_descriptor(value, opponent=False)
            for value in self.preview_own_team
        )
        preview_opponent_team = tuple(
            validate_preview_descriptor(value, opponent=True)
            for value in self.preview_opponent_team
        )
        object.__setattr__(self, "preview_own_species", preview_own_species)
        object.__setattr__(self, "preview_opponent_species", preview_opponent_species)
        object.__setattr__(self, "preview_own_team", preview_own_team)
        object.__setattr__(self, "preview_opponent_team", preview_opponent_team)

        is_lead = self.decision_type == "lead"
        expected_matchup_key = (
            preview_matchup_key(
                preview_own_species, preview_opponent_species, self.battle_format
            )
            if is_lead
            else matchup_key(
                self.active_species,
                self.opponent_active_species,
                self.battle_format,
            )
        )
        expected_opponent_species = (
            preview_opponent_species if is_lead else self.revealed_opponent_species
        )

        expected_keys = {
            "matchup_key": expected_matchup_key,
            "opponent_team_key": opponent_team_key(
                expected_opponent_species, self.battle_format
            ),
            "field_state_key": field_state_key(
                self.weather,
                self.terrain,
                own_hazards,
                self.opponent_hazards,
            ),
            "turn_bucket": turn_bucket(self.turn),
            "hp_bucket": hp_bucket(self.active_hp_fraction),
        }
        for name, expected in expected_keys.items():
            supplied = getattr(self, name)
            if supplied not in (None, "") and supplied != expected:
                raise ValueError(
                    f"snapshot {name} is inconsistent: " f"{supplied!r} != {expected!r}"
                )
            object.__setattr__(self, name, expected)
        if self.experience_index < 0:
            raise ValueError("snapshot experience_index must be non-negative")

        actions = tuple(self.legal_actions)
        if not actions and self.available_actions:
            actions = tuple(
                LegalAction.from_action_id(action_id)
                for action_id in self.available_actions
            )
        actions = tuple(sorted(actions, key=lambda a: a.action_id))
        object.__setattr__(self, "legal_actions", actions)
        object.__setattr__(
            self, "available_actions", tuple(a.action_id for a in actions)
        )

        if is_lead:
            from .keys import normalize_species

            if self.turn != 0 or self.decision_index != 0:
                raise ValueError("lead snapshot must be turn 0, decision index 0")
            if not preview_own_species or not preview_opponent_species:
                raise ValueError("lead snapshot requires both public preview rosters")
            if len(preview_own_team) != len(preview_own_species) or len(
                preview_opponent_team
            ) != len(preview_opponent_species):
                raise ValueError("preview descriptor/roster cardinality mismatch")
            own_descriptor_species = tuple(
                normalize_species(str(value["species"])) for value in preview_own_team
            )
            opponent_descriptor_species = tuple(
                normalize_species(str(value["species"]))
                for value in preview_opponent_team
            )
            if own_descriptor_species != tuple(
                normalize_species(value) for value in preview_own_species
            ) or opponent_descriptor_species != tuple(
                normalize_species(value) for value in preview_opponent_species
            ):
                raise ValueError("preview descriptor species/order differs from roster")
            if tuple(self.revealed_opponent_species) != preview_opponent_species:
                raise ValueError(
                    "lead snapshot preview/revealed opponent roster must be identical"
                )
            forbidden_state = (
                self.active_species,
                self.opponent_active_species,
                self.revealed_opponent_moves,
                self.revealed_opponent_abilities,
                own_hazards,
                self.opponent_hazards,
                self.my_plan,
                self.opponent_win_condition,
            )
            if any(forbidden_state):
                raise OracleLeakError("lead snapshot contains non-preview battle state")
            if (
                self.weather != "none"
                or self.terrain != "none"
                or self.can_tera
                or self.tera_used
                or self.active_hp_fraction != 1.0
            ):
                raise OracleLeakError("lead snapshot contains field/tera/HP state")
            if self.public_info_mask != PREVIEW_PUBLIC_INFO_MASK:
                raise OracleLeakError(
                    "lead snapshot public-info mask is not preview-only"
                )
            expected_actions = {
                f"lead:{normalize_species(value)}" for value in preview_own_species
            }
            actual_actions = {action.action_id for action in actions}
            if (
                len(actions) != len(preview_own_species)
                or actual_actions != expected_actions
                or any(action.action_type != "lead" for action in actions)
            ):
                raise ValueError("lead snapshot legal actions differ from own roster")
        elif (
            preview_own_species
            or preview_opponent_species
            or preview_own_team
            or preview_opponent_team
        ):
            raise ValueError("preview roster fields are only valid on lead snapshots")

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
        raw_legal = d.get("legal_actions") or ()
        legal_actions = tuple(
            (
                LegalAction.from_dict(a)
                if isinstance(a, dict)
                else LegalAction.from_action_id(str(a))
            )
            for a in raw_legal
        )
        own_hazards = d.get("own_hazards", d.get("hazards", ()))
        opponent_hazards = _as_tuple(d.get("opponent_hazards"))
        revealed_species = _as_tuple(d.get("revealed_opponent_species"))
        preview_own_species = _as_tuple(d.get("preview_own_species"))
        preview_opponent_species = _as_tuple(d.get("preview_opponent_species"))
        raw_preview_own_team = d.get("preview_own_team") or ()
        raw_preview_opponent_team = d.get("preview_opponent_team") or ()
        if not isinstance(raw_preview_own_team, (list, tuple)) or any(
            not isinstance(value, dict) for value in raw_preview_own_team
        ):
            raise ValueError("preview own-team descriptors must be objects")
        if not isinstance(raw_preview_opponent_team, (list, tuple)) or any(
            not isinstance(value, dict) for value in raw_preview_opponent_team
        ):
            raise ValueError("preview opponent-team descriptors must be objects")
        preview_own_team = tuple(dict(value) for value in raw_preview_own_team)
        preview_opponent_team = tuple(
            dict(value) for value in raw_preview_opponent_team
        )
        battle_format = str(d.get("battle_format", ""))
        active_species = str(d.get("active_species", ""))
        opponent_active_species = str(d.get("opponent_active_species", ""))
        weather = str(d.get("weather", "none"))
        terrain = str(d.get("terrain", "none"))
        turn = int(d.get("turn", 0))
        active_hp_fraction = float(d.get("active_hp_fraction", 1.0))
        decision_type = str(d.get("decision_type", "normal_move"))
        from .keys import (
            field_state_key,
            hp_bucket,
            matchup_key,
            opponent_team_key,
            preview_matchup_key,
            turn_bucket,
        )

        derived = {
            "matchup_key": (
                preview_matchup_key(
                    preview_own_species, preview_opponent_species, battle_format
                )
                if decision_type == "lead"
                else matchup_key(active_species, opponent_active_species, battle_format)
            ),
            "opponent_team_key": opponent_team_key(
                (
                    preview_opponent_species
                    if decision_type == "lead"
                    else revealed_species
                ),
                battle_format,
            ),
            "field_state_key": field_state_key(
                weather,
                terrain,
                tuple(sorted(own_hazards)),
                tuple(sorted(opponent_hazards)),
            ),
            "turn_bucket": turn_bucket(turn),
            "hp_bucket": hp_bucket(active_hp_fraction),
        }
        for name, expected in derived.items():
            supplied = d.get(name)
            if supplied not in (None, "") and str(supplied) != expected:
                raise ValueError(
                    f"snapshot {name} is inconsistent: {supplied!r} != {expected!r}"
                )
        return cls(
            snapshot_id=str(d["snapshot_id"]),
            timestamp=float(d.get("timestamp", 0.0)),
            battle_tag=str(d.get("battle_tag", "")),
            battle_format=battle_format,
            turn=turn,
            decision_index=int(d.get("decision_index", 0)),
            decision_type=decision_type,
            matchup_key=derived["matchup_key"],
            opponent_team_key=derived["opponent_team_key"],
            field_state_key=derived["field_state_key"],
            turn_bucket=derived["turn_bucket"],
            hp_bucket=derived["hp_bucket"],
            active_species=active_species,
            opponent_active_species=opponent_active_species,
            revealed_opponent_species=revealed_species,
            revealed_opponent_moves=_as_tuple(d.get("revealed_opponent_moves")),
            revealed_opponent_abilities=_as_tuple(d.get("revealed_opponent_abilities")),
            weather=weather,
            terrain=terrain,
            hazards=_as_tuple(own_hazards),
            active_hp_fraction=active_hp_fraction,
            available_actions=_as_tuple(d.get("available_actions")),
            legal_actions=legal_actions,
            own_hazards=_as_tuple(own_hazards),
            opponent_hazards=opponent_hazards,
            can_tera=bool(d.get("can_tera", False)),
            tera_used=bool(d.get("tera_used", False)),
            my_plan=str(d.get("my_plan", "")),
            opponent_win_condition=str(d.get("opponent_win_condition", "")),
            preview_own_species=preview_own_species,
            preview_opponent_species=preview_opponent_species,
            preview_own_team=preview_own_team,
            preview_opponent_team=preview_opponent_team,
            experience_index=int(d.get("experience_index", 0)),
            public_info_mask=str(d.get("public_info_mask", "")),
            provenance=provenance,
        )

    def fingerprint(self) -> str:
        """Stable sha256 over canonical JSON, excluding volatile fields.

        Excludes ``snapshot_id``/``battle_tag``/``timestamp``/
        ``experience_index`` (identity/build/retrieval metadata) and
        ``provenance`` (origin stamp) so two builds of the same observable
        source state share a fingerprint; a changed legal action or revealed
        opponent fact changes it.
        """
        payload = self.to_dict()
        for k in (
            "snapshot_id",
            "battle_tag",
            "timestamp",
            "experience_index",
            "provenance",
        ):
            payload.pop(k, None)
        return hashlib.sha256(_canonical_json(payload)).hexdigest()


# --------------------------------------------------------------------------- #
# DecisionSegment / BattleEpisode — rich L4 record
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class DecisionSegment:
    """One important public decision transition retained by an L4 episode."""

    segment_id: str
    turn: int
    decision_index: int
    matchup_key: str
    public_snapshot: Dict[str, Any] = field(default_factory=dict)
    legal_action_ids: Tuple[str, ...] = ()
    proposed_action_id: Optional[str] = None
    actual_action_id: Optional[str] = None
    next_public_snapshot: Dict[str, Any] = field(default_factory=dict)
    next_snapshot_fingerprint: str = ""
    battle_outcome: str = "unknown"
    mistake: str = ""
    correction: str = ""
    mistake_public_evidence: Dict[str, Any] = field(default_factory=dict)
    importance: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DecisionSegment":
        return cls(
            segment_id=str(d.get("segment_id", "")),
            turn=int(d.get("turn", 0)),
            decision_index=int(d.get("decision_index", 0)),
            matchup_key=str(d.get("matchup_key", "")),
            public_snapshot=dict(d.get("public_snapshot", {})),
            legal_action_ids=tuple(
                sorted(str(x) for x in (d.get("legal_action_ids") or ()))
            ),
            proposed_action_id=(
                str(d["proposed_action_id"])
                if d.get("proposed_action_id") is not None
                else None
            ),
            actual_action_id=(
                str(d["actual_action_id"])
                if d.get("actual_action_id") is not None
                else None
            ),
            next_public_snapshot=dict(d.get("next_public_snapshot", {})),
            next_snapshot_fingerprint=str(d.get("next_snapshot_fingerprint", "")),
            battle_outcome=str(d.get("battle_outcome", "unknown")),
            mistake=str(d.get("mistake", "")),
            correction=str(d.get("correction", "")),
            mistake_public_evidence=dict(d.get("mistake_public_evidence", {})),
            importance=float(d.get("importance", 0.0)),
        )


@dataclass(frozen=True, slots=True)
class BattleEpisode:
    """L4 battle outcome with at most three important decision segments."""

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
    decision_segments: Tuple[DecisionSegment, ...] = ()
    experience_index: int = 0
    timestamp: float = 0.0
    provenance: Provenance = field(default_factory=Provenance)

    def __post_init__(self) -> None:
        if len(self.decision_segments) > 3:
            raise ValueError("BattleEpisode supports at most 3 decision segments")

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BattleEpisode":
        prov = d.get("provenance")
        provenance = (
            Provenance.from_dict(prov) if isinstance(prov, dict) else Provenance()
        )
        raw_segments = d.get("decision_segments") or ()
        segments = tuple(
            DecisionSegment.from_dict(s) for s in raw_segments if isinstance(s, dict)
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
            decision_segments=segments,
            experience_index=int(d.get("experience_index", 0)),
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
    experience_index: int = 0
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
            experience_index=int(d.get("experience_index", 0)),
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
    requires_legal_actions: frozenset[str] = field(default_factory=frozenset)
    requires_any_legal_actions: frozenset[str] = field(default_factory=frozenset)
    requires_own_hazards: frozenset[str] = field(default_factory=frozenset)
    requires_opponent_hazards: frozenset[str] = field(default_factory=frozenset)
    own_hazards_present: Optional[bool] = None
    opponent_hazards_present: Optional[bool] = None
    can_tera: Optional[bool] = None
    tera_used: Optional[bool] = None
    requires_plan: Optional[bool] = None
    requires_win_condition: Optional[bool] = None
    plan_terms: frozenset[str] = field(default_factory=frozenset)
    win_condition_terms: frozenset[str] = field(default_factory=frozenset)
    requires_own_team_species: frozenset[str] = field(default_factory=frozenset)
    requires_any_own_team_species: frozenset[str] = field(default_factory=frozenset)
    requires_opponent_team_species: frozenset[str] = field(default_factory=frozenset)
    requires_any_opponent_team_species: frozenset[str] = field(
        default_factory=frozenset
    )

    def __post_init__(self) -> None:
        """Canonicalize roster conditions at the model boundary.

        Matching has always used canonical species IDs.  Persisting the same
        representation keeps exact/Jaccard duplicate gates from treating
        spelling variants such as ``Great Tusk`` and ``greattusk`` as
        different triggers.
        """

        from .keys import normalize_species

        for name in (
            "requires_own_team_species",
            "requires_any_own_team_species",
            "requires_opponent_team_species",
            "requires_any_opponent_team_species",
        ):
            canonical = frozenset(
                slug
                for slug in (
                    normalize_species(str(value)) for value in getattr(self, name)
                )
                if slug
            )
            object.__setattr__(self, name, canonical)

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
            requires_legal_actions=_as_frozenset(d.get("requires_legal_actions")),
            requires_any_legal_actions=_as_frozenset(
                d.get("requires_any_legal_actions")
            ),
            requires_own_hazards=_as_frozenset(d.get("requires_own_hazards")),
            requires_opponent_hazards=_as_frozenset(d.get("requires_opponent_hazards")),
            own_hazards_present=d.get("own_hazards_present"),
            opponent_hazards_present=d.get("opponent_hazards_present"),
            can_tera=d.get("can_tera"),
            tera_used=d.get("tera_used"),
            requires_plan=d.get("requires_plan"),
            requires_win_condition=d.get("requires_win_condition"),
            plan_terms=_as_frozenset(d.get("plan_terms")),
            win_condition_terms=_as_frozenset(d.get("win_condition_terms")),
            requires_own_team_species=_as_frozenset(d.get("requires_own_team_species")),
            requires_any_own_team_species=_as_frozenset(
                d.get("requires_any_own_team_species")
            ),
            requires_opponent_team_species=_as_frozenset(
                d.get("requires_opponent_team_species")
            ),
            requires_any_opponent_team_species=_as_frozenset(
                d.get("requires_any_opponent_team_species")
            ),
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
        if self.requires_legal_actions:
            n += 1
        if self.requires_any_legal_actions:
            n += 1
        if self.requires_own_hazards:
            n += 1
        if self.requires_opponent_hazards:
            n += 1
        if self.own_hazards_present is not None:
            n += 1
        if self.opponent_hazards_present is not None:
            n += 1
        if self.can_tera is not None:
            n += 1
        if self.tera_used is not None:
            n += 1
        if self.requires_plan is not None:
            n += 1
        if self.requires_win_condition is not None:
            n += 1
        if self.plan_terms:
            n += 1
        if self.win_condition_terms:
            n += 1
        if self.requires_own_team_species:
            n += 1
        if self.requires_any_own_team_species:
            n += 1
        if self.requires_opponent_team_species:
            n += 1
        if self.requires_any_opponent_team_species:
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
        legal = {a.action_id.lower() for a in snapshot.legal_actions}
        if self.requires_legal_actions:
            required = {x.lower() for x in self.requires_legal_actions}
            if required.issubset(legal):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_any_legal_actions:
            required_any = {x.lower() for x in self.requires_any_legal_actions}
            if legal & required_any:
                satisfied += 1
            else:
                return False, 0.0

        def _hazard_names(values: Tuple[str, ...]) -> set[str]:
            out: set[str] = set()
            for value in values:
                slug = str(value).lower()
                out.add(slug)
                out.add(slug.split(":", 1)[0])
            return out

        own_hazards = _hazard_names(snapshot.own_hazards)
        opp_hazards = _hazard_names(snapshot.opponent_hazards)
        if self.requires_own_hazards:
            required = {x.lower() for x in self.requires_own_hazards}
            if required.issubset(own_hazards):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_opponent_hazards:
            required = {x.lower() for x in self.requires_opponent_hazards}
            if required.issubset(opp_hazards):
                satisfied += 1
            else:
                return False, 0.0
        if self.own_hazards_present is not None:
            if bool(own_hazards) == self.own_hazards_present:
                satisfied += 1
            else:
                return False, 0.0
        if self.opponent_hazards_present is not None:
            if bool(opp_hazards) == self.opponent_hazards_present:
                satisfied += 1
            else:
                return False, 0.0
        if self.can_tera is not None:
            if snapshot.can_tera == self.can_tera:
                satisfied += 1
            else:
                return False, 0.0
        if self.tera_used is not None:
            if snapshot.tera_used == self.tera_used:
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_plan is not None:
            if bool(snapshot.my_plan.strip()) == self.requires_plan:
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_win_condition is not None:
            if (
                bool(snapshot.opponent_win_condition.strip())
                == self.requires_win_condition
            ):
                satisfied += 1
            else:
                return False, 0.0
        plan = snapshot.my_plan.lower()
        if self.plan_terms:
            if all(term.lower() in plan for term in self.plan_terms):
                satisfied += 1
            else:
                return False, 0.0
        win_condition = snapshot.opponent_win_condition.lower()
        if self.win_condition_terms:
            if all(term.lower() in win_condition for term in self.win_condition_terms):
                satisfied += 1
            else:
                return False, 0.0
        from .keys import normalize_species

        own_preview = {
            normalize_species(value) for value in snapshot.preview_own_species
        }
        opponent_preview = {
            normalize_species(value) for value in snapshot.preview_opponent_species
        }
        if self.requires_own_team_species:
            required = {
                normalize_species(value) for value in self.requires_own_team_species
            }
            if required.issubset(own_preview):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_any_own_team_species:
            required = {
                normalize_species(value) for value in self.requires_any_own_team_species
            }
            if required & own_preview:
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_opponent_team_species:
            required = {
                normalize_species(value)
                for value in self.requires_opponent_team_species
            }
            if required.issubset(opponent_preview):
                satisfied += 1
            else:
                return False, 0.0
        if self.requires_any_opponent_team_species:
            required = {
                normalize_species(value)
                for value in self.requires_any_opponent_team_species
            }
            if required & opponent_preview:
                satisfied += 1
            else:
                return False, 0.0
        relevance = satisfied / active
        return True, relevance


# --------------------------------------------------------------------------- #
# SkillGateResult / Skill — L5 triggered policy with lifecycle audit
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SkillGateResult:
    """Immutable result of one candidate/probation gate."""

    gate: str
    passed: bool
    detail: str = ""
    evidence_ids: Tuple[str, ...] = ()
    experience_index: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SkillGateResult":
        return cls(
            gate=str(d.get("gate", d.get("name", ""))),
            passed=bool(d.get("passed", False)),
            detail=str(d.get("detail", d.get("reason", ""))),
            evidence_ids=tuple(sorted(str(x) for x in (d.get("evidence_ids") or ()))),
            experience_index=int(d.get("experience_index", 0)),
        )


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
    status: str = "active"
    trigger: SkillTrigger = field(default_factory=SkillTrigger)
    content: str = ""
    policy: str = ""
    evidence_decision_ids: Tuple[str, ...] = ()
    gate_results: Tuple[SkillGateResult, ...] = ()
    exposure_count: int = 0
    helpful_count: int = 0
    hard_harm_count: int = 0
    created_experience_index: int = 0
    updated_experience_index: int = 0
    supersedes_skill_ids: Tuple[str, ...] = ()
    superseded_by: Optional[str] = None
    provenance: Provenance = field(default_factory=Provenance)

    def __post_init__(self) -> None:
        # ``content`` is retained as a migration alias.  v2 serializes both
        # fields identically so existing prompt consumers remain compatible.
        policy = self.policy or self.content
        object.__setattr__(self, "policy", policy)
        object.__setattr__(self, "content", policy)

    @property
    def injectable(self) -> bool:
        return self.status in ("active", "probation")

    @property
    def is_evolved(self) -> bool:
        return self.provenance.source != "seed" or self.status == "probation"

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
        raw_gates = d.get("gate_results") or ()
        gates = tuple(
            SkillGateResult.from_dict(g) for g in raw_gates if isinstance(g, dict)
        )
        policy = str(d.get("policy", d.get("content", "")))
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
            content=policy,
            policy=policy,
            evidence_decision_ids=tuple(
                sorted(str(x) for x in (d.get("evidence_decision_ids") or ()))
            ),
            gate_results=gates,
            exposure_count=int(d.get("exposure_count", 0)),
            helpful_count=int(d.get("helpful_count", 0)),
            hard_harm_count=int(d.get("hard_harm_count", 0)),
            created_experience_index=int(d.get("created_experience_index", 0)),
            updated_experience_index=int(d.get("updated_experience_index", 0)),
            supersedes_skill_ids=tuple(
                sorted(str(x) for x in (d.get("supersedes_skill_ids") or ()))
            ),
            superseded_by=(
                str(d["superseded_by"]) if d.get("superseded_by") is not None else None
            ),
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
    retrieved_estimated_tokens: int = 0
    retrieval_latency_ms: float = 0.0
    failopen: bool = False
    mode: str = "read_only"
    layers: str = "both"
    injected: bool = True

    @property
    def is_empty(self) -> bool:
        return self.rendered_context == ""

    def telemetry(self) -> Dict[str, Any]:
        """Flat dict for the per-battle experiment summary + JSONL record."""
        return {
            "snapshot_id": self.snapshot_id,
            "decision_type": self.decision_type,
            "estimated_tokens": self.estimated_tokens,
            "retrieved_estimated_tokens": self.retrieved_estimated_tokens,
            "retrieval_latency_ms": round(self.retrieval_latency_ms, 3),
            "failopen": self.failopen,
            "mode": self.mode,
            "layers": self.layers,
            "injected": self.injected,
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
    proposed_action_id: Optional[str] = None
    actual_action_id: Optional[str] = None
    parse_valid: Optional[bool] = None
    legal: Optional[bool] = None
    fallback_used: bool = False
    fallback_reason: str = ""
    prompt_hash: str = ""
    raw_action: Optional[str] = None
    action_source_response: str = ""
    action_parse_mode: str = ""
    experience_index: int = 0
    memory_mode: str = "read_only"
    memory_layers: str = "both"
    next_snapshot_fingerprint: str = ""
    next_public_snapshot: Optional[Dict[str, Any]] = None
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
            proposed_action_id=d.get("proposed_action_id"),
            actual_action_id=d.get("actual_action_id"),
            parse_valid=d.get("parse_valid"),
            legal=d.get("legal"),
            fallback_used=bool(d.get("fallback_used", False)),
            fallback_reason=str(d.get("fallback_reason", "")),
            prompt_hash=str(d.get("prompt_hash", "")),
            raw_action=d.get("raw_action"),
            action_source_response=str(d.get("action_source_response", "")),
            action_parse_mode=str(d.get("action_parse_mode", "")),
            experience_index=int(d.get("experience_index", 0)),
            memory_mode=str(d.get("memory_mode", "read_only")),
            memory_layers=str(d.get("memory_layers", "both")),
            next_snapshot_fingerprint=str(d.get("next_snapshot_fingerprint", "")),
            next_public_snapshot=d.get("next_public_snapshot"),
            snapshot=d.get("snapshot"),
        )


# --------------------------------------------------------------------------- #
# BattleResult — legacy finalize_battle input (gameplay never writes stores)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class BattleResult:
    """Outcome accepted by the intentionally non-writing live facade."""

    battle_tag: str
    battle_format: str
    won: bool
    terminal_reason: str
    turns: int
    decision_count: int
    experience_index: int = 0
    rating: Optional[str] = None
    opponent_rating: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _ser(self)


# Explicit v2 interface names while retaining legacy imports.
BattleEpisodeV2 = BattleEpisode
SkillV2 = Skill


__all__ = [
    "Provenance",
    "LegalAction",
    "BattleMemorySnapshot",
    "DecisionSegment",
    "BattleEpisode",
    "BattleEpisodeV2",
    "MatchupGuide",
    "SkillTrigger",
    "SkillGateResult",
    "Skill",
    "SkillV2",
    "WorkingContext",
    "BattleMemoryContext",
    "DecisionTelemetry",
    "BattleResult",
]
