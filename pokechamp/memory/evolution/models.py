"""Typed orchestration records, separate from the live memory schema."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .artifacts import canonical_json_bytes, sha256_bytes


_SHA256_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True, slots=True)
class GateOutcome:
    gate: str
    passed: bool
    detail: str = ""
    evidence_ids: tuple[str, ...] = ()
    experience_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "detail": self.detail,
            "evidence_ids": sorted(self.evidence_ids),
            "experience_index": self.experience_index,
        }


@dataclass(frozen=True, slots=True)
class ReplayVerdict:
    parse_valid: bool
    legal: bool
    helpful: bool
    hard_harm: bool
    action_id: str = ""
    detail: str = ""
    raw_response: str = ""
    identity: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for field_name in ("parse_valid", "legal", "helpful", "hard_harm"):
            if type(getattr(self, field_name)) is not bool:
                raise ValueError(f"{field_name} must be a bool")
        for field_name in ("action_id", "detail", "raw_response"):
            if not isinstance(getattr(self, field_name), str):
                raise ValueError(f"{field_name} must be a string")
        if not isinstance(self.identity, Mapping):
            raise ValueError("identity must be an object")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ReplayVerdict":
        return cls(
            parse_valid=value.get("parse_valid", False),
            legal=value.get("legal", False),
            helpful=value.get("helpful", False),
            hard_harm=value.get("hard_harm", False),
            action_id=value.get("action_id", ""),
            detail=value.get("detail", ""),
            raw_response=value.get("raw_response", ""),
            identity=value.get("identity", {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "parse_valid": self.parse_valid,
            "legal": self.legal,
            "helpful": self.helpful,
            "hard_harm": self.hard_harm,
            "action_id": self.action_id,
            "detail": self.detail,
            "raw_response": self.raw_response,
            "identity": dict(self.identity),
        }


def _iter_string_values(value: Any) -> Iterable[str]:
    """Yield strings from the list/mapping shapes used by frozen ledgers."""

    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for child in value.values():
            yield from _iter_string_values(child)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for child in value:
            yield from _iter_string_values(child)


def _normalise_digest(value: str) -> str:
    text = str(value or "").strip().lower()
    return text.removeprefix("sha256:")


def _require_sha256(value: Any, label: str) -> str:
    digest = _normalise_digest(str(value or ""))
    if len(digest) != 64 or any(char not in _SHA256_HEX for char in digest):
        raise ValueError(f"{label} must be a full SHA-256 digest")
    return digest


@dataclass(frozen=True, slots=True)
class ProtectedSplitLedger:
    protected_pairing_ids: frozenset[str] = frozenset()
    protected_team_fingerprints: frozenset[str] = frozenset()
    protected_manifest_hashes: frozenset[str] = frozenset()
    source_sha256: str = ""

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, Any], *, source_sha256: str = ""
    ) -> "ProtectedSplitLedger":
        # ``build_protected_ledger`` uses protected_packed_sha256.  The
        # generic name is retained for hand-authored fixtures/backwards
        # compatibility.  Store digests without the optional URI-like prefix
        # so assignments in either representation compare identically.
        protected_teams = tuple(
            _iter_string_values(value.get("protected_team_fingerprints", ()))
        ) + tuple(_iter_string_values(value.get("protected_packed_sha256", ())))
        return cls(
            protected_pairing_ids=frozenset(
                str(v) for v in value.get("protected_pairing_ids", ())
            ),
            protected_team_fingerprints=frozenset(
                _normalise_digest(v) for v in protected_teams if str(v).strip()
            ),
            protected_manifest_hashes=frozenset(
                _normalise_digest(v)
                for v in _iter_string_values(value.get("protected_manifest_hashes", ()))
                if str(v).strip()
            ),
            source_sha256=_normalise_digest(source_sha256),
        )

    @classmethod
    def from_authoring_mapping(cls, value: Mapping[str, Any]) -> "ProtectedSplitLedger":
        """Load the strict DEV/HOLDOUT authoring ledger used by live writes.

        The TRAIN manifest is bound to the prior protected-ledger digest.  The
        expanded authoring ledger carries that digest in
        ``source_protected_ledger_sha256`` while adding every DEV/HOLDOUT team,
        pairing, and manifest identity that must be excluded from authoring.
        """

        if (
            value.get("schema") != "pokechamp-authoring-protected-split-ledger-v1"
            or value.get("immutable") is not True
        ):
            raise ValueError("live authoring requires an immutable authoring ledger")
        source_sha256 = _require_sha256(
            value.get("source_protected_ledger_sha256"),
            "source_protected_ledger_sha256",
        )
        evaluation = value.get("evaluation_splits")
        if not isinstance(evaluation, Mapping) or set(evaluation) != {
            "dev",
            "holdout",
        }:
            raise ValueError("authoring ledger must contain DEV and HOLDOUT summaries")

        ledger = cls.from_mapping(value, source_sha256=source_sha256)
        if not ledger.protected_team_fingerprints:
            raise ValueError("authoring ledger has no protected team fingerprints")
        if not ledger.protected_pairing_ids:
            raise ValueError("authoring ledger has no protected pairing IDs")

        for split in ("dev", "holdout"):
            summary = evaluation[split]
            if not isinstance(summary, Mapping):
                raise ValueError(f"authoring ledger {split} summary is not an object")
            manifest_hash = _require_sha256(
                summary.get("manifest_sha256"), f"{split} manifest_sha256"
            )
            pairings = summary.get("pairing_ids")
            players = summary.get("player_team_fingerprints")
            opponents = summary.get("opponent_team_fingerprints")
            for label, rows in (
                ("pairing_ids", pairings),
                ("player_team_fingerprints", players),
                ("opponent_team_fingerprints", opponents),
            ):
                if not isinstance(rows, (list, tuple)) or not rows:
                    raise ValueError(f"authoring ledger {split} {label} is incomplete")
                if any(not isinstance(row, str) or not row for row in rows):
                    raise ValueError(f"authoring ledger {split} {label} is malformed")
            assert isinstance(pairings, (list, tuple))
            assert isinstance(players, (list, tuple))
            assert isinstance(opponents, (list, tuple))
            if len(pairings) != len(players) or len(pairings) != len(opponents):
                raise ValueError(
                    f"authoring ledger {split} pairing rows are misaligned"
                )

            player_values = tuple(str(item) for item in players)
            opponent_values = tuple(str(item) for item in opponents)
            player_hashes = tuple(
                _require_sha256(item, f"{split} player fingerprint")
                for item in player_values
            )
            opponent_hashes = tuple(
                _require_sha256(item, f"{split} opponent fingerprint")
                for item in opponent_values
            )
            expected_pairings = tuple(
                "matchup:" + sha256_bytes(f"{player}>{opponent}".encode("utf-8"))
                for player, opponent in zip(player_values, opponent_values)
            )
            if tuple(pairings) != expected_pairings:
                raise ValueError(
                    f"authoring ledger {split} pairing IDs do not match teams"
                )
            if not set(player_hashes + opponent_hashes).issubset(
                ledger.protected_team_fingerprints
            ):
                raise ValueError(f"authoring ledger {split} teams are not protected")
            if not set(expected_pairings).issubset(ledger.protected_pairing_ids):
                raise ValueError(f"authoring ledger {split} pairings are not protected")
            if manifest_hash not in ledger.protected_manifest_hashes:
                raise ValueError(f"authoring ledger {split} manifest is not protected")
        return ledger

    def assert_training_assignment(self, assignment: "Assignment") -> None:
        if assignment.split.lower() != "train":
            raise ValueError(
                f"protected split cannot be learned from: {assignment.split}"
            )
        if assignment.pairing_id in self.protected_pairing_ids:
            raise ValueError(f"protected pairing rejected: {assignment.pairing_id}")
        fingerprints = {
            _normalise_digest(assignment.player_team_fingerprint),
            _normalise_digest(assignment.opponent_team_fingerprint),
        } - {""}
        overlap = fingerprints & set(self.protected_team_fingerprints)
        if overlap:
            raise ValueError(f"protected team fingerprint rejected: {sorted(overlap)}")
        if (
            assignment.manifest_hash
            and _normalise_digest(assignment.manifest_hash)
            in self.protected_manifest_hashes
        ):
            raise ValueError(f"protected manifest rejected: {assignment.manifest_hash}")


@dataclass(frozen=True, slots=True)
class Assignment:
    assignment_id: str
    lineage_id: str
    experience_index: int
    pairing_id: str
    team_offset: int
    seed: int
    parent_hash: str
    split: str = "train"
    player_team_fingerprint: str = ""
    opponent_team_fingerprint: str = ""
    manifest_path: str = ""
    manifest_hash: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.assignment_id or not self.lineage_id or not self.pairing_id:
            raise ValueError("assignment_id, lineage_id and pairing_id are required")
        if self.experience_index <= 0:
            raise ValueError("assignment experience_index must be positive")
        if self.team_offset < 0:
            raise ValueError("team_offset must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "assignment_id": self.assignment_id,
            "lineage_id": self.lineage_id,
            "experience_index": self.experience_index,
            "pairing_id": self.pairing_id,
            "team_offset": self.team_offset,
            "seed": self.seed,
            "parent_hash": self.parent_hash.removeprefix("sha256:"),
            "split": self.split,
            "player_team_fingerprint": self.player_team_fingerprint,
            "opponent_team_fingerprint": self.opponent_team_fingerprint,
            "manifest_path": self.manifest_path,
            "manifest_hash": self.manifest_hash,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Assignment":
        return cls(
            assignment_id=str(value.get("assignment_id", "")),
            lineage_id=str(value.get("lineage_id", "")),
            experience_index=int(value.get("experience_index", 0)),
            pairing_id=str(value.get("pairing_id", "")),
            team_offset=int(value.get("team_offset", 0)),
            seed=int(value.get("seed", 0)),
            parent_hash=str(value.get("parent_hash", "")),
            split=str(value.get("split", "train")),
            player_team_fingerprint=str(value.get("player_team_fingerprint", "")),
            opponent_team_fingerprint=str(value.get("opponent_team_fingerprint", "")),
            manifest_path=str(value.get("manifest_path", "")),
            manifest_hash=str(value.get("manifest_hash", "")),
            metadata=dict(value.get("metadata", {})),
        )

    @property
    def fingerprint(self) -> str:
        return sha256_bytes(canonical_json_bytes(self.to_dict()))


@dataclass(frozen=True, slots=True)
class BattleArtifact:
    assignment_id: str
    battle_tag: str
    battle_format: str
    outcome: str
    turns: int
    decision_count: int
    decision_segments: tuple[dict[str, Any], ...]
    retrieved_skill_ids: tuple[str, ...] = ()
    retrieved_episode_ids: tuple[str, ...] = ()
    skill_exposures: tuple[dict[str, Any], ...] = ()
    candidate_skill: Mapping[str, Any] | None = None
    guide_candidate: Mapping[str, Any] | None = None
    gameplay_knowledge_context: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "BattleArtifact":
        outcome = str(value.get("outcome", ""))
        if outcome not in {"win", "loss", "tie"}:
            raise ValueError(f"invalid terminal outcome: {outcome!r}")
        segments = value.get("decision_segments", ())
        if not isinstance(segments, Sequence) or isinstance(segments, (str, bytes)):
            raise ValueError("decision_segments must be a sequence")
        return cls(
            assignment_id=str(value.get("assignment_id", "")),
            battle_tag=str(value.get("battle_tag", "")),
            battle_format=str(value.get("battle_format", "")),
            outcome=outcome,
            turns=int(value.get("turns", 0)),
            decision_count=int(value.get("decision_count", len(segments))),
            decision_segments=tuple(
                dict(v) for v in segments if isinstance(v, Mapping)
            ),
            retrieved_skill_ids=tuple(
                sorted(str(v) for v in value.get("retrieved_skill_ids", ()))
            ),
            retrieved_episode_ids=tuple(
                sorted(str(v) for v in value.get("retrieved_episode_ids", ()))
            ),
            skill_exposures=tuple(
                dict(v)
                for v in value.get("skill_exposures", ())
                if isinstance(v, Mapping)
            ),
            candidate_skill=(
                dict(value["candidate_skill"])
                if isinstance(value.get("candidate_skill"), Mapping)
                else None
            ),
            guide_candidate=(
                dict(value["guide_candidate"])
                if isinstance(value.get("guide_candidate"), Mapping)
                else None
            ),
            gameplay_knowledge_context=(
                dict(value["gameplay_knowledge_context"])
                if isinstance(value.get("gameplay_knowledge_context"), Mapping)
                else {}
            ),
            provenance=dict(value.get("provenance", {})),
            raw=dict(value),
        )

    @property
    def artifact_hash(self) -> str:
        return sha256_bytes(canonical_json_bytes(dict(self.raw) or self.to_dict()))

    def to_dict(self) -> dict[str, Any]:
        result = {
            "assignment_id": self.assignment_id,
            "battle_tag": self.battle_tag,
            "battle_format": self.battle_format,
            "outcome": self.outcome,
            "turns": self.turns,
            "decision_count": self.decision_count,
            "decision_segments": list(self.decision_segments),
            "retrieved_skill_ids": list(self.retrieved_skill_ids),
            "retrieved_episode_ids": list(self.retrieved_episode_ids),
            "skill_exposures": list(self.skill_exposures),
            "candidate_skill": dict(self.candidate_skill or {}),
            "guide_candidate": dict(self.guide_candidate or {}),
            "provenance": dict(self.provenance),
        }
        if self.gameplay_knowledge_context:
            result["gameplay_knowledge_context"] = dict(self.gameplay_knowledge_context)
        return result


@dataclass(frozen=True, slots=True)
class ChildDraft:
    episodes: tuple[dict[str, Any], ...]
    guides: Mapping[str, Any]
    skills: tuple[dict[str, Any], ...]
    audit: Mapping[str, Any]
    changed_layers: frozenset[str]
    episode_id: str
    candidate_disposition: str = "none"


@dataclass(frozen=True, slots=True)
class RunnerPaths:
    assignment_dir: Path
    result_path: Path
    lifecycle_path: Path
    log_dir: Path


__all__ = [
    "Assignment",
    "BattleArtifact",
    "ChildDraft",
    "GateOutcome",
    "ProtectedSplitLedger",
    "ReplayVerdict",
    "RunnerPaths",
]
