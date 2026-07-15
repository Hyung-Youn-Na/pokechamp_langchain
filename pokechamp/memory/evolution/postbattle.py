"""Pure post-battle L4/L5 authoring and gate pipeline."""

from __future__ import annotations

import copy
from typing import Any, Mapping, Protocol, Sequence

from pokechamp.memory.config import MEMORY_FORMAT, SCHEMA_VERSION
from pokechamp.memory.models import DecisionSegment, MatchupGuide
from pokechamp.memory.models import BattleMemorySnapshot, SkillTrigger
from pokechamp.memory.validation import assert_snapshot_no_oracle

from .artifacts import canonical_json_bytes, sha256_bytes, stable_record_id
from .gates import (
    ContradictionDetector,
    MechanicsValidator,
    NormalizedContradictionDetector,
    ReplayJudge,
    contradiction_gate,
    duplicate_gate,
    episode_schema_gate,
    public_episode_gate,
    replay_b3_gate,
    skill_schema_gate,
    source_mistake_gate,
    source_trigger_gate,
)
from .models import Assignment, BattleArtifact, ChildDraft, GateOutcome, ReplayVerdict
from .snapshots import Snapshot


GUIDE_CHECKPOINTS = frozenset({10, 20, 30})
MAX_LINEAGE_CANDIDATES = 6
EVOLUTION_POLICY_GATED = "gated"
EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE = "diagnostic_force_active"
EVOLUTION_POLICIES = frozenset(
    {EVOLUTION_POLICY_GATED, EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE}
)
DIAGNOSTIC_BYPASSED_GATES = (
    "mechanics",
    "source_mistake",
    "duplicate",
    "contradiction",
    "replay_b3",
    "probation",
)
_SYSTEM_OWNED_CANDIDATE_FIELDS = frozenset(
    {
        "usage_count",
        "last_used_turn",
        "created_experience_index",
        "updated_experience_index",
        "exposure_count",
        "helpful_count",
        "hard_harm_count",
        "gate_results",
        "superseded_by",
        "provenance",
    }
)
_AUTHOR_CANDIDATE_FIELDS = frozenset(
    {
        "skill_id",
        "name",
        "category",
        "priority",
        "confidence",
        "status",
        "trigger",
        "policy",
        "content",
        "evidence_decision_ids",
        "supersedes_skill_ids",
    }
)


def _single_evidence_decision_id(
    candidate: Any,
    *,
    allow_scalar: bool = False,
) -> str | None:
    if not isinstance(candidate, Mapping):
        return None
    raw = candidate.get("evidence_decision_ids")
    if allow_scalar and isinstance(raw, str):
        return raw or None
    if (
        isinstance(raw, (list, tuple))
        and len(raw) == 1
        and isinstance(raw[0], str)
        and raw[0]
    ):
        return raw[0]
    return None


class EvolutionAuthor(Protocol):
    def build_episode(
        self, artifact: BattleArtifact, assignment: Assignment
    ) -> Mapping[str, Any]:
        pass

    def propose_skill(
        self,
        artifact: BattleArtifact,
        episode: Mapping[str, Any],
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        pass

    def consolidate_guide(
        self,
        episodes: Sequence[Mapping[str, Any]],
        artifact: BattleArtifact,
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        pass


class ArtifactAuthor:
    """Deterministic author using already-durable runner/postrun JSON.

    Production can inject an LLM author implementing :class:`EvolutionAuthor`;
    its raw response should be persisted before this class's gates run.
    """

    @staticmethod
    def _important_segments(
        artifact: BattleArtifact,
        *,
        reserved_segment_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if not artifact.decision_segments:
            raise ValueError("battle has no decision transitions")
        parsed = [
            DecisionSegment.from_dict(dict(item)).to_dict()
            for item in artifact.decision_segments
        ]

        def rank_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
            return (
                -float(item.get("importance", 0.0)),
                int(item.get("turn", 0)),
                int(item.get("decision_index", 0)),
                str(item.get("segment_id", "")),
            )

        # Team preview is a strategic decision in its own right.  Reserving
        # exactly one of the three L4 slots prevents a high-importance combat
        # annotation from silently evicting all lead-selection evidence.
        lead_segments = [
            item
            for item in parsed
            if str((item.get("public_snapshot") or {}).get("decision_type", ""))
            == "lead"
        ]
        non_lead_segments = [item for item in parsed if item not in lead_segments]
        # A skill must never cite evidence that its durable L4 episode pruned.
        # Reserve that source independently of the model-authored importance
        # scale, then use the remaining slots for the normal deterministic rank.
        reserved = None
        if reserved_segment_id is not None:
            reserved = next(
                (
                    item
                    for item in parsed
                    if str(item.get("segment_id", "")) == reserved_segment_id
                ),
                None,
            )
            if reserved is None:
                raise ValueError(
                    f"reserved decision segment is absent: {reserved_segment_id}"
                )
        ranked: list[dict[str, Any]] = []
        if lead_segments:
            reserved_is_lead = reserved is not None and reserved in lead_segments
            lead = (
                reserved
                if reserved_is_lead and reserved is not None
                else sorted(lead_segments, key=rank_key)[0]
            )
            ranked.append(lead)
            if reserved is not None and not reserved_is_lead:
                ranked.append(reserved)
            ranked.extend(
                item
                for item in sorted(non_lead_segments, key=rank_key)
                if item is not reserved
            )
        else:
            if reserved is not None:
                ranked.append(reserved)
            ranked.extend(
                item
                for item in sorted(non_lead_segments, key=rank_key)
                if item is not reserved
            )
        ranked = ranked[:3]
        return sorted(
            ranked,
            key=lambda item: (
                int(item.get("turn", 0)),
                int(item.get("decision_index", 0)),
                str(item.get("segment_id", "")),
            ),
        )

    def build_episode(
        self,
        artifact: BattleArtifact,
        assignment: Assignment,
        *,
        reserved_segment_id: str | None = None,
    ) -> Mapping[str, Any]:
        if reserved_segment_id is None:
            candidate_segment_id = _single_evidence_decision_id(
                artifact.candidate_skill
            )
            known_segment_ids = {
                str(segment.get("segment_id", ""))
                for segment in artifact.decision_segments
            }
            if candidate_segment_id in known_segment_ids:
                reserved_segment_id = candidate_segment_id
        segments = self._important_segments(
            artifact,
            reserved_segment_id=reserved_segment_id,
        )
        first_snapshot = segments[0].get("public_snapshot", {})
        # A retained turn-0 preview segment sorts first chronologically, but
        # the episode's legacy top-level matchup remains the first combat
        # matchup.  Preview retrieval uses the preview segment's own directed
        # roster key instead of replacing combat identity for the whole battle.
        ordered_source = sorted(
            (
                DecisionSegment.from_dict(dict(item)).to_dict()
                for item in artifact.decision_segments
            ),
            key=lambda item: (
                int(item.get("turn", 0)),
                int(item.get("decision_index", 0)),
                str(item.get("segment_id", "")),
            ),
        )
        combat_snapshot = next(
            (
                item.get("public_snapshot", {})
                for item in ordered_source
                if str((item.get("public_snapshot") or {}).get("decision_type", ""))
                in {"normal_move", "forced_switch", "pivot_reselect"}
            ),
            first_snapshot,
        )
        last_snapshot = segments[-1].get("next_public_snapshot", {})
        episode_id = (
            "evolved-"
            + sha256_bytes(
                canonical_json_bytes(
                    {
                        "assignment_id": assignment.assignment_id,
                        "battle_tag": artifact.battle_tag,
                        "outcome": artifact.outcome,
                        "decision_segment_ids": [
                            str(segment.get("segment_id", "")) for segment in segments
                        ],
                    }
                )
            )[:20]
        )
        provenance = {
            "schema_version": SCHEMA_VERSION,
            "format": MEMORY_FORMAT,
            "model": str(artifact.provenance.get("model", "")),
            "prompt_algo": str(artifact.provenance.get("prompt_algo", "")),
            "git_commit": str(artifact.provenance.get("git_commit", "")),
            "experiment_id": str(artifact.provenance.get("experiment_id", "")),
            "source_battle_tag": artifact.battle_tag,
            "source": "evolved",
            "public_info_mask": str(artifact.provenance.get("public_info_mask", "")),
            "model_version": str(artifact.provenance.get("model_version", "")),
            "temperature": artifact.provenance.get("temperature"),
            "prompt_hash": str(artifact.provenance.get("prompt_hash", "")),
        }
        return {
            "episode_id": episode_id,
            "battle_tag": artifact.battle_tag,
            "battle_format": artifact.battle_format,
            "matchup_key": str(combat_snapshot.get("matchup_key", "")),
            "opponent_team_key": str(combat_snapshot.get("opponent_team_key", "")),
            "decision_count": artifact.decision_count,
            "turns": artifact.turns,
            "won": artifact.outcome == "win",
            "terminal_reason": artifact.outcome,
            "retrieved_skill_ids": list(artifact.retrieved_skill_ids),
            "retrieved_episode_ids": list(artifact.retrieved_episode_ids),
            "public_snapshot_summary": {
                "final_active": str(last_snapshot.get("active_species", "")),
                "opponent_active": str(
                    last_snapshot.get("opponent_active_species", "")
                ),
                "revealed_opponent_species": list(
                    last_snapshot.get("revealed_opponent_species", ())
                ),
            },
            "decision_segments": segments,
            "experience_index": assignment.experience_index,
            "timestamp": 0.0,
            "provenance": provenance,
        }

    def propose_skill(
        self,
        artifact: BattleArtifact,
        episode: Mapping[str, Any],
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        return dict(artifact.candidate_skill) if artifact.candidate_skill else None

    def consolidate_guide(
        self,
        episodes: Sequence[Mapping[str, Any]],
        artifact: BattleArtifact,
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        return dict(artifact.guide_candidate) if artifact.guide_candidate else None


class StaticReplayJudge:
    """Deterministic fixture/CLI judge keyed by candidate skill ID."""

    def __init__(self, verdicts: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        from .models import ReplayVerdict

        self._verdicts = {
            str(skill_id): tuple(ReplayVerdict.from_mapping(item) for item in rows)
            for skill_id, rows in verdicts.items()
        }

    def evaluate(
        self,
        candidate: Mapping[str, Any],
        evidence: Mapping[str, Any],
        replicate: int,
    ):
        from .models import ReplayVerdict

        rows = self._verdicts.get(str(candidate.get("skill_id", "")), ())
        if replicate >= len(rows):
            return ReplayVerdict(False, False, False, False, detail="missing verdict")
        return rows[replicate]


def _gate_with_index(outcome: GateOutcome, gate: str, index: int) -> GateOutcome:
    return GateOutcome(
        gate=gate,
        passed=outcome.passed,
        detail=outcome.detail,
        evidence_ids=outcome.evidence_ids,
        experience_index=index,
    )


def _candidate_public_gate(candidate: Mapping[str, Any], index: int) -> GateOutcome:
    forbidden: list[str] = []

    def walk(value: Any, path: str = "") -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                key_string = str(key)
                child_path = f"{path}.{key_string}" if path else key_string
                if key_string.startswith("oracle_") or key_string in {
                    "hidden_item",
                    "hidden_ability",
                    "hidden_moves",
                    "unrevealed_tera_type",
                    "raw_response",
                    "system_prompt",
                    "user_prompt",
                    "full_prompt",
                }:
                    forbidden.append(child_path)
                walk(child, child_path)
        elif isinstance(value, (list, tuple)):
            for position, child in enumerate(value):
                walk(child, f"{path}[{position}]")
        elif isinstance(value, str):
            lowered = value.lower()
            if any(
                marker in lowered
                for marker in (
                    "oracle_",
                    "hidden_item",
                    "hidden item",
                    "hidden_ability",
                    "hidden ability",
                    "hidden_moves",
                    "unrevealed_tera_type",
                    "unrevealed tera",
                )
            ):
                forbidden.append(path or "<text>")

    walk(candidate)
    return GateOutcome(
        "public_info",
        not forbidden,
        "" if not forbidden else f"forbidden fields: {sorted(forbidden)}",
        experience_index=index,
    )


def _redact_raw_response(value: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(value)
    raw = str(result.pop("raw_response", ""))
    if raw:
        result["raw_response_sha256"] = sha256_bytes(raw.encode("utf-8"))
    detail = str(result.pop("detail", ""))
    if detail:
        result["detail_sha256"] = sha256_bytes(detail.encode("utf-8"))
    return result


def _apply_exposures(
    skills: list[dict[str, Any]],
    exposures: Sequence[Mapping[str, Any]],
    artifact: BattleArtifact,
    replay_judge: ReplayJudge,
    experience_index: int,
    assignment_id: str,
) -> list[dict[str, Any]]:
    by_id = {str(skill.get("skill_id", "")): skill for skill in skills}
    segments = {
        str(segment.get("segment_id", "")): segment
        for segment in artifact.decision_segments
        if segment.get("segment_id")
    }
    retrieved = set(artifact.retrieved_skill_ids)
    seen: set[tuple[str, str]] = set()
    audit: list[dict[str, Any]] = []
    for exposure in exposures:
        skill_id = str(exposure.get("skill_id", ""))
        segment_id = str(
            exposure.get("segment_id", exposure.get("decision_segment_id", ""))
        )
        disposition = "rejected"
        detail = ""
        skill = by_id.get(skill_id)
        segment = segments.get(segment_id)
        judge: Any = exposure.get("judge")
        if skill is None or skill.get("status") != "probation":
            detail = "unknown or non-probation skill"
        elif skill_id not in retrieved:
            detail = "skill was not retrieved in this battle"
        elif segment is None:
            detail = "unknown decision segment"
        elif (skill_id, segment_id) in seen:
            detail = "duplicate skill/decision exposure"
        else:
            try:
                public_snapshot = segment.get("public_snapshot")
                if not isinstance(public_snapshot, Mapping):
                    raise ValueError("exposure public snapshot is missing")
                assert_snapshot_no_oracle(dict(public_snapshot))
                parsed_snapshot = BattleMemorySnapshot.from_dict(dict(public_snapshot))
                trigger = SkillTrigger.from_dict(dict(skill.get("trigger", {})))
                matched, _relevance = trigger.matches(parsed_snapshot)
                if not matched:
                    raise ValueError("skill trigger does not match exposure state")
                evaluator = getattr(replay_judge, "evaluate_exposure", None)
                if not isinstance(judge, Mapping) and callable(evaluator):
                    verdict = evaluator(skill, segment, artifact)
                    judge = (
                        verdict.to_dict()
                        if hasattr(verdict, "to_dict")
                        else dict(verdict) if isinstance(verdict, Mapping) else None
                    )
                evaluable = exposure.get("evaluable", callable(evaluator))
                if type(evaluable) is not bool or not evaluable:
                    raise ValueError("exposure not marked evaluable")
                if not isinstance(judge, Mapping):
                    raise ValueError("missing exposure judge evidence")
                if not str(judge.get("raw_response", "")).strip() or not isinstance(
                    judge.get("identity"), Mapping
                ):
                    raise ValueError("judge raw response/identity missing")
                bool_fields = ("parse_valid", "legal", "helpful", "hard_harm")
                if any(type(judge.get(field)) is not bool for field in bool_fields):
                    raise ValueError("judge verdict fields must be JSON booleans")
                if not judge["parse_valid"] or not judge["legal"]:
                    raise ValueError("judge response is not parseable/legal")
                if not isinstance(judge.get("action_id"), str):
                    raise ValueError("judge action_id must be a string")
                if judge["action_id"] != str(segment.get("actual_action_id", "")):
                    raise ValueError("judge did not evaluate the executed action")
                helpful = judge["helpful"]
                hard_harm = judge["hard_harm"]
                for field, verdict in (
                    ("helpful", helpful),
                    ("hard_harm", hard_harm),
                ):
                    if field not in exposure:
                        continue
                    if type(exposure[field]) is not bool:
                        raise ValueError(f"top-level {field} must be a JSON boolean")
                    if exposure[field] != verdict:
                        raise ValueError(f"top-level {field} disagrees with judge")
            except Exception as exc:
                detail = str(exc)
            else:
                skill["exposure_count"] = int(skill.get("exposure_count", 0)) + 1
                skill["helpful_count"] = int(skill.get("helpful_count", 0)) + int(
                    helpful
                )
                skill["hard_harm_count"] = int(skill.get("hard_harm_count", 0)) + int(
                    hard_harm
                )
                skill["updated_experience_index"] = experience_index
                seen.add((skill_id, segment_id))
                disposition = "accepted"
                detail = "public matching trigger exposure with judge evidence"
        audit.append(
            {
                "assignment_id": assignment_id,
                "experience_index": experience_index,
                "skill_id": skill_id,
                "segment_id": segment_id,
                "disposition": disposition,
                "detail": detail,
                "judge": (
                    _redact_raw_response(judge) if isinstance(judge, Mapping) else {}
                ),
            }
        )
    return audit


def _freeze_probation(
    skills: list[dict[str, Any]], experience_index: int, assignment_id: str
) -> list[dict[str, Any]]:
    by_id = {str(skill.get("skill_id", "")): skill for skill in skills}
    probation = [skill for skill in skills if skill.get("status") == "probation"]
    eligible: dict[str, bool] = {}
    reasons: dict[str, str] = {}
    targets_by_id: dict[str, tuple[str, ...]] = {}
    audit_rows: list[dict[str, Any]] = []
    for skill in probation:
        skill_id = str(skill.get("skill_id", ""))
        exposures = int(skill.get("exposure_count", 0))
        helpful = int(skill.get("helpful_count", 0))
        harm = int(skill.get("hard_harm_count", 0))
        passed = exposures >= 3 and helpful * 3 >= exposures * 2 and harm == 0
        eligible[skill_id] = passed
        reasons[skill_id] = (
            "promotion_passed"
            if passed
            else (
                "hard_harm_observed" if harm > 0 else "insufficient_probation_evidence"
            )
        )
        targets = tuple(str(value) for value in skill.get("supersedes_skill_ids", ()))
        targets_by_id[skill_id] = targets
        invalid_targets = [
            target
            for target in targets
            if target == skill_id
            or target not in by_id
            or by_id[target].get("status") not in {"active", "probation"}
        ]
        if passed and invalid_targets:
            eligible[skill_id] = False
            reasons[skill_id] = f"invalid_supersedes_targets={sorted(invalid_targets)}"

    claims: dict[str, list[str]] = {}
    for skill_id, passed in eligible.items():
        if passed:
            for target in targets_by_id[skill_id]:
                claims.setdefault(target, []).append(skill_id)
    for target, claimants in claims.items():
        if len(claimants) > 1:
            for claimant in claimants:
                eligible[claimant] = False
                reasons[claimant] = (
                    f"ambiguous_supersedes_target={target}; "
                    f"claimants={sorted(claimants)}"
                )

    cycle_eligible = dict(eligible)

    def reaches(start: str, target: str, seen: set[str]) -> bool:
        if start == target:
            return True
        if start in seen or not cycle_eligible.get(start, False):
            return False
        seen.add(start)
        return any(reaches(child, target, seen) for child in targets_by_id[start])

    cyclic = [
        skill_id
        for skill_id, passed in cycle_eligible.items()
        if passed
        and any(reaches(target, skill_id, set()) for target in targets_by_id[skill_id])
    ]
    for skill_id in cyclic:
        eligible[skill_id] = False
        reasons[skill_id] = "cyclic_supersedes_relationship"

    for skill in probation:
        skill_id = str(skill.get("skill_id", ""))
        exposures = int(skill.get("exposure_count", 0))
        helpful = int(skill.get("helpful_count", 0))
        harm = int(skill.get("hard_harm_count", 0))
        passed = eligible[skill_id]
        skill["status"] = "active" if passed else "retired"
        reason = reasons[skill_id]
        gates = list(skill.get("gate_results", ()))
        gates.append(
            GateOutcome(
                "probation_promotion",
                passed,
                f"reason={reason}; exposures={exposures}; helpful={helpful}; hard_harm={harm}",
                evidence_ids=tuple(
                    str(v) for v in skill.get("evidence_decision_ids", ())
                ),
                experience_index=experience_index,
            ).to_dict()
        )
        skill["gate_results"] = gates
        skill["updated_experience_index"] = experience_index
        audit_rows.append(
            {
                "assignment_id": assignment_id,
                "experience_index": experience_index,
                "skill_id": skill_id,
                "previous_status": "probation",
                "disposition": "active" if passed else "retired",
                "reason": reason,
                "exposure_count": exposures,
                "helpful_count": helpful,
                "hard_harm_count": harm,
            }
        )

    # Supersession is atomic with a successful S30 promotion. A probation
    # candidate never disables its target during TRAIN.
    for skill in probation:
        skill_id = str(skill.get("skill_id", ""))
        if not eligible[skill_id]:
            continue
        for target_id in targets_by_id[skill_id]:
            target_skill = by_id[target_id]
            target_skill["status"] = "superseded"
            target_skill["superseded_by"] = skill_id
            target_skill["updated_experience_index"] = experience_index
            target_gates = list(target_skill.get("gate_results", ()))
            target_gates.append(
                GateOutcome(
                    "superseded",
                    True,
                    f"superseded by promoted skill {skill_id}",
                    evidence_ids=(skill_id,),
                    experience_index=experience_index,
                ).to_dict()
            )
            target_skill["gate_results"] = target_gates
            audit_rows.append(
                {
                    "assignment_id": assignment_id,
                    "experience_index": experience_index,
                    "skill_id": target_id,
                    "previous_status": "active",
                    "disposition": "superseded",
                    "superseded_by": skill_id,
                    "reason": "promoted_replacement",
                }
            )
    return audit_rows


class PostBattleUpdater:
    """Create a complete immutable child draft from one terminal battle."""

    def __init__(
        self,
        *,
        author: EvolutionAuthor,
        mechanics: MechanicsValidator,
        replay_judge: ReplayJudge,
        contradiction_detector: ContradictionDetector | None = None,
        max_lineage_candidates: int = MAX_LINEAGE_CANDIDATES,
        evolution_policy: str = EVOLUTION_POLICY_GATED,
        guide_checkpoints: frozenset[int] = GUIDE_CHECKPOINTS,
    ) -> None:
        if evolution_policy not in EVOLUTION_POLICIES:
            raise ValueError(f"unsupported evolution policy: {evolution_policy}")
        if max_lineage_candidates <= 0:
            raise ValueError("max_lineage_candidates must be positive")
        if any(type(index) is not int or index <= 0 for index in guide_checkpoints):
            raise ValueError("guide checkpoints must be positive integers")
        self.author = author
        self.mechanics = mechanics
        self.replay_judge = replay_judge
        self.contradictions = (
            contradiction_detector or NormalizedContradictionDetector()
        )
        self.max_lineage_candidates = max_lineage_candidates
        self.evolution_policy = evolution_policy
        self.guide_checkpoints = frozenset(guide_checkpoints)

    def set_postrun_attempt(self, attempt: int) -> None:
        for component in (self.author, self.replay_judge):
            setter = getattr(component, "set_postrun_attempt", None)
            if callable(setter):
                setter(attempt)

    def restore_postrun_failure(self, error: str) -> None:
        """Restore force-active retry feedback after a controller restart."""

        if self.evolution_policy != EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE:
            return
        feedback = str(error)
        prefix = "diagnostic hard admission gate failed: "
        if feedback.startswith(prefix):
            feedback = feedback.removeprefix(prefix)
        elif not feedback.startswith("candidate normalization: "):
            return
        recorder = getattr(self.author, "record_diagnostic_rejection", None)
        if callable(recorder):
            recorder(feedback)

    @staticmethod
    def _require_gate(outcome: GateOutcome) -> None:
        if not outcome.passed:
            raise ValueError(f"{outcome.gate} gate failed: {outcome.detail}")

    def update(
        self,
        parent: Snapshot,
        artifact: BattleArtifact,
        assignment: Assignment,
    ) -> ChildDraft:
        if artifact.assignment_id != assignment.assignment_id:
            raise ValueError("battle artifact assignment mismatch")
        if parent.snapshot_hash != assignment.parent_hash.removeprefix("sha256:"):
            raise ValueError("assignment parent hash mismatch")
        if assignment.experience_index != parent.experience_index + 1:
            raise ValueError("assignment does not follow parent experience index")
        gameplay_backend = str(
            artifact.provenance.get("model", artifact.provenance.get("backend", ""))
        )
        for component in (self.author, self.replay_judge):
            checker = getattr(component, "assert_gameplay_backbone", None)
            if callable(checker):
                checker(gameplay_backend)
        parent_context_setter = getattr(self.author, "set_parent_context", None)
        if callable(parent_context_setter):
            parent_context_setter(parent)

        episode = dict(self.author.build_episode(artifact, assignment))
        episode_gates = [
            public_episode_gate(episode, assignment.experience_index),
            episode_schema_gate(episode, assignment.experience_index),
            _gate_with_index(
                self.mechanics.validate_episode(episode),
                "mechanics",
                assignment.experience_index,
            ),
        ]
        hard_episode_gates = (
            episode_gates[:2]
            if self.evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
            else episode_gates
        )
        for gate in hard_episode_gates:
            self._require_gate(gate)
        episodes = [copy.deepcopy(item) for item in parent.episodes]
        episodes.append(episode)

        guides = copy.deepcopy(dict(parent.guides))
        skills = [copy.deepcopy(item) for item in parent.skills]
        audit = copy.deepcopy(dict(parent.audit))
        candidate_attempts = list(audit.get("candidate_attempts", ()))
        guide_attempts = list(audit.get("guide_attempts", ()))
        updates = list(audit.get("postbattle_updates", ()))
        exposure_attempts = list(audit.get("probation_exposures", ()))
        freeze_attempts = list(audit.get("probation_freezes", ()))

        exposure_attempts.extend(
            _apply_exposures(
                skills,
                artifact.skill_exposures,
                artifact,
                self.replay_judge,
                assignment.experience_index,
                assignment.assignment_id,
            )
        )

        if assignment.experience_index in self.guide_checkpoints:
            guide = self.author.consolidate_guide(episodes, artifact, assignment)
            if guide is not None:
                guide = dict(guide)
                source_ids = tuple(str(v) for v in guide.get("source_episode_ids", ()))
                episodes_by_id = {
                    str(item.get("episode_id", "")): item for item in episodes
                }
                evidence_exists = set(source_ids).issubset(episodes_by_id)
                schema_passed = False
                detail = ""
                try:
                    parsed_guide = MatchupGuide.from_dict(guide)
                    if len(set(source_ids)) < 3 or len(source_ids) != len(
                        set(source_ids)
                    ):
                        raise ValueError(
                            "guide requires at least 3 distinct source episodes"
                        )
                    if not evidence_exists:
                        raise ValueError("guide references unknown episode evidence")
                    if parsed_guide.battle_format != artifact.battle_format:
                        raise ValueError("guide battle_format mismatch")
                    if not parsed_guide.matchup_key.endswith(
                        f"@{artifact.battle_format}"
                    ):
                        raise ValueError("guide matchup_key format mismatch")
                    if parsed_guide.sample_size != len(set(source_ids)):
                        raise ValueError(
                            "guide sample_size must equal distinct evidence"
                        )
                    if parsed_guide.experience_index != assignment.experience_index:
                        raise ValueError("guide experience_index mismatch")
                    schema_passed = True
                except Exception as exc:
                    detail = str(exc)
                guide_gates = [
                    _candidate_public_gate(guide, assignment.experience_index),
                    GateOutcome(
                        "schema",
                        schema_passed,
                        detail,
                        source_ids,
                        assignment.experience_index,
                    ),
                ]
                if all(gate.passed for gate in guide_gates):
                    guide_gates.append(
                        _gate_with_index(
                            self.mechanics.validate_guide(guide),
                            "mechanics",
                            assignment.experience_index,
                        )
                    )
                if all(gate.passed for gate in guide_gates):
                    directional_key = str(guide.get("matchup_key", ""))
                    mismatched: list[str] = []
                    for source_id in source_ids:
                        source = episodes_by_id[source_id]
                        keys = {str(source.get("matchup_key", ""))}
                        keys.update(
                            str(segment.get("matchup_key", ""))
                            for segment in source.get("decision_segments", ())
                            if isinstance(segment, Mapping)
                        )
                        if directional_key not in keys:
                            mismatched.append(source_id)
                    guide_gates.append(
                        GateOutcome(
                            "source_trigger",
                            not mismatched,
                            (
                                ""
                                if not mismatched
                                else f"directional matchup mismatch: {sorted(mismatched)}"
                            ),
                            source_ids,
                            assignment.experience_index,
                        )
                    )
                accepted = all(gate.passed for gate in guide_gates)
                guide_attempts.append(
                    {
                        "assignment_id": assignment.assignment_id,
                        "experience_index": assignment.experience_index,
                        **(
                            {"guide": guide}
                            if guide_gates[0].passed
                            else {
                                "guide_sha256": sha256_bytes(
                                    canonical_json_bytes(guide)
                                )
                            }
                        ),
                        "gates": [gate.to_dict() for gate in guide_gates],
                        "disposition": "accepted" if accepted else "rejected",
                    }
                )
                if accepted:
                    guides[str(guide["matchup_key"])] = guide

        disposition = "none"
        candidate: Mapping[str, Any] | None = None
        if len(candidate_attempts) < self.max_lineage_candidates:
            candidate = self.author.propose_skill(artifact, episode, assignment)
        else:
            disposition = "candidate_cap"
        if (
            self.evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
            and candidate is None
        ):
            raise ValueError(
                "diagnostic force-active author produced no candidate; "
                f"disposition={disposition}"
            )
        if candidate is not None:
            candidate = dict(candidate)
            diagnostic_force = (
                self.evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE
            )
            authored_system_fields = sorted(
                set(candidate) & _SYSTEM_OWNED_CANDIDATE_FIELDS
            )
            authored_unknown_fields = sorted(
                set(candidate)
                - _AUTHOR_CANDIDATE_FIELDS
                - _SYSTEM_OWNED_CANDIDATE_FIELDS
            )
            candidate["usage_count"] = 0
            candidate["last_used_turn"] = -1
            candidate["created_experience_index"] = assignment.experience_index
            candidate["updated_experience_index"] = assignment.experience_index
            candidate["exposure_count"] = 0
            candidate["helpful_count"] = 0
            candidate["hard_harm_count"] = 0
            candidate["superseded_by"] = None
            candidate.pop("gate_results", None)
            candidate.setdefault("content", candidate.get("policy", ""))
            candidate.setdefault("policy", candidate.get("content", ""))
            if diagnostic_force:
                candidate["provenance"] = dict(episode.get("provenance", {}))
            else:
                candidate["provenance"] = {
                    "schema_version": SCHEMA_VERSION,
                    "format": MEMORY_FORMAT,
                    "model": str(artifact.provenance.get("model", "")),
                    "prompt_algo": str(artifact.provenance.get("prompt_algo", "")),
                    "source_battle_tag": artifact.battle_tag,
                    "source": "evolved",
                    "public_info_mask": str(
                        artifact.provenance.get("public_info_mask", "")
                    ),
                    "model_version": str(artifact.provenance.get("model_version", "")),
                    "temperature": artifact.provenance.get("temperature"),
                    "prompt_hash": str(artifact.provenance.get("prompt_hash", "")),
                }
            evidence_by_id = {
                str(item.get("segment_id", "")): item
                for item in episode.get("decision_segments", ())
                if item.get("segment_id")
            }
            evidence_ids = tuple(
                str(v) for v in candidate.get("evidence_decision_ids", ())
            )
            evidence = {
                key: evidence_by_id[key]
                for key in evidence_ids
                if key in evidence_by_id
            }
            schema_gate = skill_schema_gate(candidate, assignment.experience_index)
            if authored_system_fields or authored_unknown_fields:
                details = []
                if authored_system_fields:
                    details.append(
                        "author supplied system-owned fields: "
                        f"{authored_system_fields}"
                    )
                if authored_unknown_fields:
                    details.append(
                        f"author supplied unknown fields: {authored_unknown_fields}"
                    )
                schema_gate = GateOutcome(
                    "schema",
                    False,
                    "; ".join(details),
                    experience_index=assignment.experience_index,
                )
            gates: list[GateOutcome] = [
                _candidate_public_gate(candidate, assignment.experience_index),
                schema_gate,
            ]
            verdicts: tuple[ReplayVerdict, ...] = ()
            if diagnostic_force:
                if all(g.passed for g in gates):
                    gates.append(
                        source_trigger_gate(
                            candidate,
                            evidence_by_id,
                            assignment.experience_index,
                        )
                    )
                if all(g.passed for g in gates):
                    skill_id = str(candidate.get("skill_id", ""))
                    existing_ids = {str(skill.get("skill_id", "")) for skill in skills}
                    gates.append(
                        GateOutcome(
                            "skill_id_unique",
                            skill_id not in existing_ids,
                            (
                                ""
                                if skill_id not in existing_ids
                                else f"skill_id already exists: {skill_id}"
                            ),
                            evidence_ids=evidence_ids,
                            experience_index=assignment.experience_index,
                        )
                    )
                    supersedes = tuple(candidate.get("supersedes_skill_ids", ()))
                    gates.append(
                        GateOutcome(
                            "diagnostic_no_supersession",
                            not supersedes,
                            (
                                ""
                                if not supersedes
                                else "forced diagnostic skills cannot supersede"
                            ),
                            evidence_ids=evidence_ids,
                            experience_index=assignment.experience_index,
                        )
                    )
                hard_gate_count = len(gates)
                hard_passed = all(g.passed for g in gates)
                if hard_passed:
                    # These outcomes remain visible as advisory evidence, but
                    # the diagnostic deliberately does not use them for
                    # admission.  B=3 is not called at all, avoiding three
                    # extra model calls per battle.
                    gates.extend(
                        (
                            _gate_with_index(
                                self.mechanics.validate_skill(candidate, evidence),
                                "mechanics",
                                assignment.experience_index,
                            ),
                            source_mistake_gate(
                                candidate,
                                evidence_by_id,
                                assignment.experience_index,
                            ),
                            duplicate_gate(
                                candidate, skills, assignment.experience_index
                            ),
                            contradiction_gate(
                                candidate,
                                skills,
                                self.contradictions,
                                assignment.experience_index,
                            ),
                        )
                    )
                accepted = hard_passed
                gates.append(
                    GateOutcome(
                        "diagnostic_force_active",
                        accepted,
                        (
                            "bypassed efficacy gates: "
                            + ",".join(DIAGNOSTIC_BYPASSED_GATES)
                            if accepted
                            else "hard validity gate failed; override not applied"
                        ),
                        evidence_ids=evidence_ids,
                        experience_index=assignment.experience_index,
                    )
                )
                disposition = "forced_active" if accepted else "rejected"
            else:
                if all(g.passed for g in gates):
                    gates.append(
                        _gate_with_index(
                            self.mechanics.validate_skill(candidate, evidence),
                            "mechanics",
                            assignment.experience_index,
                        )
                    )
                if all(g.passed for g in gates):
                    gates.append(
                        source_trigger_gate(
                            candidate,
                            evidence_by_id,
                            assignment.experience_index,
                        )
                    )
                if all(g.passed for g in gates):
                    gates.append(
                        source_mistake_gate(
                            candidate, evidence_by_id, assignment.experience_index
                        )
                    )
                if all(g.passed for g in gates):
                    gates.append(
                        duplicate_gate(candidate, skills, assignment.experience_index)
                    )
                if all(g.passed for g in gates):
                    gates.append(
                        contradiction_gate(
                            candidate,
                            skills,
                            self.contradictions,
                            assignment.experience_index,
                        )
                    )
                if all(g.passed for g in gates):
                    replay_gate, verdicts = replay_b3_gate(
                        candidate,
                        evidence,
                        self.replay_judge,
                        assignment.experience_index,
                    )
                    gates.append(replay_gate)
                accepted = all(gate.passed for gate in gates)
                disposition = "probation" if accepted else "rejected"
            attempt_record: dict[str, Any] = {
                "assignment_id": assignment.assignment_id,
                "experience_index": assignment.experience_index,
                "skill_id": str(candidate.get("skill_id", "")),
                **(
                    {"candidate": candidate}
                    if gates[0].passed
                    else {
                        "candidate_sha256": sha256_bytes(
                            canonical_json_bytes(candidate)
                        )
                    }
                ),
                "gates": [gate.to_dict() for gate in gates],
                "replay_verdicts": [
                    _redact_raw_response(verdict.to_dict()) for verdict in verdicts
                ],
                "disposition": disposition,
            }
            if diagnostic_force:
                attempt_record.update(
                    {
                        "evolution_policy": self.evolution_policy,
                        "hard_gate_count": hard_gate_count,
                        "bypassed_gates": list(DIAGNOSTIC_BYPASSED_GATES),
                    }
                )
            candidate_attempts.append(attempt_record)
            if diagnostic_force and not accepted:
                failed_gates = [
                    gate for gate in gates[:hard_gate_count] if not gate.passed
                ]
                feedback = " | ".join(
                    f"{gate.gate}: {gate.detail or 'failed'}" for gate in failed_gates
                )
                rejection_recorder = getattr(
                    self.author, "record_diagnostic_rejection", None
                )
                if callable(rejection_recorder):
                    rejection_recorder(feedback)
                raise ValueError("diagnostic hard admission gate failed: " + feedback)
            if accepted:
                candidate["status"] = "active" if diagnostic_force else "probation"
                candidate["gate_results"] = [gate.to_dict() for gate in gates]
                skills.append(candidate)

        if (
            assignment.experience_index == 30
            and self.evolution_policy == EVOLUTION_POLICY_GATED
        ):
            freeze_attempts.extend(
                _freeze_probation(
                    skills,
                    assignment.experience_index,
                    assignment.assignment_id,
                )
            )

        update_record: dict[str, Any] = {
            "assignment_id": assignment.assignment_id,
            "battle_tag": artifact.battle_tag,
            "artifact_hash": artifact.artifact_hash,
            "episode_id": str(episode["episode_id"]),
            "episode_gates": [gate.to_dict() for gate in episode_gates],
            "candidate_disposition": disposition,
            "experience_index": assignment.experience_index,
        }
        if self.evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE:
            update_record["evolution_policy"] = self.evolution_policy
        updates.append(update_record)
        audit["candidate_attempts"] = candidate_attempts
        audit["guide_attempts"] = guide_attempts
        audit["probation_exposures"] = exposure_attempts
        audit["probation_freezes"] = freeze_attempts
        audit["postbattle_updates"] = updates
        if self.evolution_policy == EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE:
            audit["evolution_policy"] = self.evolution_policy
        author_audit = getattr(self.author, "audit_records", None)
        if callable(author_audit):
            audit["author_records"] = list(author_audit())

        changed = {"episodes"}
        if guides != dict(parent.guides):
            changed.add("guides")
        if skills != list(parent.skills):
            changed.add("skills")
        return ChildDraft(
            episodes=tuple(episodes),
            guides=guides,
            skills=tuple(sorted(skills, key=stable_record_id)),
            audit=audit,
            changed_layers=frozenset(changed),
            episode_id=str(episode["episode_id"]),
            candidate_disposition=disposition,
        )


__all__ = [
    "ArtifactAuthor",
    "DIAGNOSTIC_BYPASSED_GATES",
    "EVOLUTION_POLICIES",
    "EVOLUTION_POLICY_DIAGNOSTIC_FORCE_ACTIVE",
    "EVOLUTION_POLICY_GATED",
    "EvolutionAuthor",
    "GUIDE_CHECKPOINTS",
    "MAX_LINEAGE_CANDIDATES",
    "PostBattleUpdater",
    "StaticReplayJudge",
]
