"""Deterministic candidate gates used by the post-battle updater."""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Protocol, Sequence

from pokechamp.memory.models import BattleMemorySnapshot, Skill, SkillTrigger
from pokechamp.memory.public_info import FORBIDDEN_BATTLE_FIELDS
from pokechamp.memory.validation import assert_snapshot_no_oracle

from .models import GateOutcome, ReplayVerdict


class MechanicsValidator(Protocol):
    def validate_episode(self, episode: Mapping[str, Any]) -> GateOutcome:
        pass

    def validate_guide(self, guide: Mapping[str, Any]) -> GateOutcome:
        pass

    def validate_skill(
        self, candidate: Mapping[str, Any], evidence: Mapping[str, Any]
    ) -> GateOutcome:
        pass


class ReplayJudge(Protocol):
    def evaluate(
        self,
        candidate: Mapping[str, Any],
        evidence: Mapping[str, Any],
        replicate: int,
    ) -> ReplayVerdict:
        pass


class ContradictionDetector(Protocol):
    def conflicts(
        self,
        candidate: Mapping[str, Any],
        existing_skills: Sequence[Mapping[str, Any]],
    ) -> Sequence[str]:
        pass


class AcceptingMechanicsValidator:
    """Explicit test/offline validator; production should inject game checks."""

    def validate_episode(self, episode: Mapping[str, Any]) -> GateOutcome:
        return GateOutcome("mechanics", True, "injected validator accepted episode")

    def validate_guide(self, guide: Mapping[str, Any]) -> GateOutcome:
        return GateOutcome("mechanics", True, "injected validator accepted guide")

    def validate_skill(
        self, candidate: Mapping[str, Any], evidence: Mapping[str, Any]
    ) -> GateOutcome:
        return GateOutcome("mechanics", True, "injected validator accepted skill")


_NEGATION_TOKENS = frozenset({"avoid", "cannot", "dont", "never", "no", "not"})
_CLAIM_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "for",
        "if",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "then",
        "this",
        "to",
        "when",
        "with",
        "you",
        "your",
    }
)


def _normalise_move_name(value: str) -> str:
    return "".join(re.findall(r"[a-z0-9]+", str(value).lower()))


def _mechanic_text_gate(
    text: str, *, trigger: Mapping[str, Any] | None = None
) -> GateOutcome:
    """Validate claims covered by the small audited built-in fact catalog.

    This deliberately is not a general-purpose Pokemon fact oracle.  A claim
    outside the audited Sucker Punch/Rapid Spin/Tera catalog fails closed, so
    production cannot silently substitute :class:`AcceptingMechanicsValidator`.
    """

    lower = " ".join(str(text).lower().split())
    if not lower:
        return GateOutcome("mechanics", True, "no mechanic claim asserted")

    slug = _normalise_move_name(lower)
    if "suckerpunch" in slug:
        bad = (
            ("succeed" in lower or "work" in lower or "hit" in lower)
            and ("status" in lower or "switch" in lower)
            and "fail" not in lower
        ) or any(
            phrase in lower
            for phrase in (
                "cannot use sucker punch next turn",
                "can't use sucker punch next turn",
                "disabled next turn",
                "fails for the rest",
            )
        )
        supported = (
            ("fail" in lower and ("status" in lower or "switch" in lower))
            or ("damaging" in lower and ("selected" in lower or "attack" in lower))
            or ("current turn" in lower and ("reassess" in lower or "again" in lower))
        )
        return GateOutcome(
            "mechanics",
            supported and not bad,
            (
                "audited Sucker Punch rule"
                if supported and not bad
                else "unsupported/incorrect Sucker Punch claim"
            ),
        )

    if "rapidspin" in slug:
        own_side = any(
            phrase in lower
            for phrase in (
                "own side",
                "user's side",
                "users side",
                "your side",
                "our side",
            )
        )
        clears = "clear" in lower or "remove" in lower
        wrong_side = (
            any(
                phrase in lower
                for phrase in (
                    "clear opponent",
                    "remove opponent",
                    "opponent's hazards",
                    "opponents hazards",
                    "hazards you placed",
                )
            )
            and "does not" not in lower
        )
        bypasses_immunity = any(
            phrase in lower
            for phrase in (
                "through ghost",
                "even if immune",
                "when immune",
                "without hitting",
            )
        )
        passed = own_side and clears and not wrong_side and not bypasses_immunity
        return GateOutcome(
            "mechanics",
            passed,
            (
                "audited Rapid Spin rule"
                if passed
                else "unsupported/incorrect Rapid Spin claim"
            ),
        )

    tera_terms = {"tera", "terastallize", "terastallization"}
    if any(re.search(rf"\b{term}\b", lower) for term in tera_terms):
        trigger = dict(trigger or {})
        availability = trigger.get("can_tera") is True
        unused = trigger.get("tera_used") is False
        plan_bound = (
            trigger.get("requires_plan") is True
            or "plan" in lower
            or "preserv" in lower
            or "save" in lower
        )
        unconditional = any(
            phrase in lower
            for phrase in ("always tera", "tera immediately", "must tera", "tera every")
        )
        passed = availability and unused and plan_bound and not unconditional
        return GateOutcome(
            "mechanics",
            passed,
            (
                "audited Tera availability/plan rule"
                if passed
                else "Tera advice requires can_tera=true, tera_used=false, and a plan"
            ),
        )

    unsupported_fact = re.search(
        r"\b(?:always|guarantee(?:d|s)?|immune|immunity|priority|base power|"
        r"removes?|clears?|boosts?|raises?|lowers?|super effective|resists?|"
        r"speed tie|damage roll)\b",
        lower,
    )
    if unsupported_fact:
        return GateOutcome(
            "mechanics",
            False,
            "unsupported concrete mechanic claim outside the audited catalog",
        )
    return GateOutcome(
        "mechanics",
        True,
        "conditional public-state strategy; no concrete mechanic fact asserted",
    )


class BuiltinPokemonMechanicsValidator:
    """Conservative production fallback for the three audited seed mechanics."""

    def validate_episode(self, episode: Mapping[str, Any]) -> GateOutcome:
        claims: list[str] = []
        for segment in episode.get("decision_segments", ()):
            if isinstance(segment, Mapping):
                claims.extend(
                    str(segment.get(key, ""))
                    for key in ("mistake", "correction")
                    if str(segment.get(key, "")).strip()
                )
        if not claims:
            return GateOutcome("mechanics", True, "episode asserts no correction fact")
        results = [_mechanic_text_gate(claim) for claim in claims]
        failures = [item.detail for item in results if not item.passed]
        return GateOutcome(
            "mechanics",
            not failures,
            "; ".join(failures) if failures else "all episode claims are audited",
        )

    def validate_guide(self, guide: Mapping[str, Any]) -> GateOutcome:
        return _mechanic_text_gate(str(guide.get("mechanic_summary", "")))

    def validate_skill(
        self, candidate: Mapping[str, Any], evidence: Mapping[str, Any]
    ) -> GateOutcome:
        return _mechanic_text_gate(
            str(candidate.get("policy", candidate.get("content", ""))),
            trigger=(
                candidate.get("trigger")
                if isinstance(candidate.get("trigger"), Mapping)
                else None
            ),
        )


def _trigger_can_overlap(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    scalar_keys = {
        "decision_type",
        "hp_bucket",
        "weather",
        "terrain",
        "own_hazards_present",
        "opponent_hazards_present",
        "can_tera",
        "tera_used",
    }
    for key in scalar_keys:
        a = left.get(key)
        b = right.get(key)
        if a not in (None, "", -1) and b not in (None, "", -1) and a != b:
            return False
    left_min, left_max = int(left.get("min_turn", -1)), int(left.get("max_turn", -1))
    right_min, right_max = int(right.get("min_turn", -1)), int(
        right.get("max_turn", -1)
    )
    if left_max >= 0 and right_min >= 0 and left_max < right_min:
        return False
    if right_max >= 0 and left_min >= 0 and right_max < left_min:
        return False
    return True


def _clause_claims(policy: str) -> list[tuple[bool, set[str]]]:
    claims: list[tuple[bool, set[str]]] = []
    for clause in re.split(r"[.;!?]+|\bbut\b|\binstead\b", policy.lower()):
        tokens = re.findall(r"[a-z0-9]+", clause)
        negative = any(token in _NEGATION_TOKENS for token in tokens)
        content = {
            token
            for token in tokens
            if token not in _NEGATION_TOKENS and token not in _CLAIM_STOPWORDS
        }
        if content:
            claims.append((negative, content))
    return claims


def _polarity_conflict(left: str, right: str) -> bool:
    for left_negative, left_terms in _clause_claims(left):
        for right_negative, right_terms in _clause_claims(right):
            if left_negative == right_negative:
                continue
            union = left_terms | right_terms
            if union and len(left_terms & right_terms) / len(union) >= 0.6:
                return True
    left_norm, right_norm = normalize_policy(left), normalize_policy(right)
    action_pairs = (
        (("switch",), ("stay", "remain")),
        (
            ("use tera", "spend tera", "tera now"),
            ("save tera", "preserve tera", "hold tera"),
        ),
        (("set hazards",), ("clear hazards", "remove hazards")),
    )
    return any(
        (
            any(term in left_norm for term in first)
            and any(term in right_norm for term in second)
        )
        or (
            any(term in right_norm for term in first)
            and any(term in left_norm for term in second)
        )
        for first, second in action_pairs
    )


class NormalizedContradictionDetector:
    """Reject declared and normalized opposite claims on overlapping states."""

    def conflicts(
        self,
        candidate: Mapping[str, Any],
        existing_skills: Sequence[Mapping[str, Any]],
    ) -> Sequence[str]:
        declared = {str(v) for v in candidate.get("contradicts_skill_ids", ())}
        active = [
            skill
            for skill in existing_skills
            if skill.get("status", "active") not in {"retired", "superseded"}
        ]
        conflicts = declared & {str(skill.get("skill_id", "")) for skill in active}
        candidate_trigger = candidate.get("trigger", {})
        candidate_policy = str(candidate.get("policy", candidate.get("content", "")))
        for skill in active:
            other_trigger = skill.get("trigger", {})
            if not isinstance(candidate_trigger, Mapping) or not isinstance(
                other_trigger, Mapping
            ):
                continue
            if not _trigger_can_overlap(candidate_trigger, other_trigger):
                continue
            other_policy = str(skill.get("policy", skill.get("content", "")))
            if _polarity_conflict(candidate_policy, other_policy):
                conflicts.add(str(skill.get("skill_id", "")))
        return sorted(value for value in conflicts if value)


class ExplicitContradictionDetector(NormalizedContradictionDetector):
    """Backward-compatible name; now includes normalized opposite claims."""


def normalize_policy(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def _flatten_trigger(value: Any, prefix: str = "") -> set[str]:
    tokens: set[str] = set()
    if isinstance(value, Mapping):
        for key in sorted(value):
            child = f"{prefix}.{key}" if prefix else str(key)
            tokens.update(_flatten_trigger(value[key], child))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            tokens.update(_flatten_trigger(item, prefix))
    elif value not in (None, "", -1, False):
        rendered = str(value).lower()
        if prefix in {
            "requires_own_team_species",
            "requires_any_own_team_species",
            "requires_opponent_team_species",
            "requires_any_opponent_team_species",
        }:
            from pokechamp.memory.keys import normalize_species

            rendered = normalize_species(str(value))
        if rendered:
            tokens.add(f"{prefix}={rendered}")
    return tokens


def trigger_jaccard(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
    a = _flatten_trigger(left)
    b = _flatten_trigger(right)
    if not a and not b:
        return 1.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def public_episode_gate(
    episode: Mapping[str, Any], experience_index: int
) -> GateOutcome:
    try:
        forbidden_paths: list[str] = []

        def walk(value: Any, path: str = "") -> None:
            if isinstance(value, Mapping):
                for key, child in value.items():
                    key_string = str(key)
                    child_path = f"{path}.{key_string}" if path else key_string
                    # Battle outcome is public after termination; the other
                    # engine-only fields remain forbidden everywhere.
                    if (
                        (key_string in FORBIDDEN_BATTLE_FIELDS and child_path != "won")
                        or key_string.startswith("oracle_")
                        or key_string.startswith("hidden_")
                        or key_string in {"unrevealed_tera_type", "hidden_moves"}
                    ):
                        forbidden_paths.append(child_path)
                    walk(child, child_path)
            elif isinstance(value, (list, tuple)):
                for index, child in enumerate(value):
                    walk(child, f"{path}[{index}]")
            elif isinstance(value, str) and re.search(
                r"\b(?:oracle_[a-z0-9_]*|hidden_(?:item|ability|moves?)|unrevealed_tera_type)\b",
                value.lower(),
            ):
                forbidden_paths.append(path or "<text>")

        walk(episode)
        if forbidden_paths:
            raise ValueError(f"forbidden public fields/text: {sorted(forbidden_paths)}")
        segments = episode.get("decision_segments", ())
        for segment in segments:
            assert_snapshot_no_oracle(segment.get("public_snapshot"))
            next_snapshot = segment.get("next_public_snapshot")
            if next_snapshot:
                assert_snapshot_no_oracle(next_snapshot)
    except Exception as exc:
        return GateOutcome(
            "public_info", False, str(exc), experience_index=experience_index
        )
    return GateOutcome("public_info", True, experience_index=experience_index)


def episode_schema_gate(
    episode: Mapping[str, Any], experience_index: int
) -> GateOutcome:
    try:
        from pokechamp.memory.models import BattleEpisode

        parsed = BattleEpisode.from_dict(dict(episode))
        if not (1 <= len(parsed.decision_segments) <= 3):
            raise ValueError("episode must retain 1..3 decision segments")
        for segment in parsed.decision_segments:
            if not segment.segment_id or not segment.public_snapshot:
                raise ValueError("segment id/public snapshot missing")
            if segment.matchup_key != str(
                segment.public_snapshot.get("matchup_key", "")
            ):
                raise ValueError("segment/public snapshot matchup key mismatch")
            if not segment.legal_action_ids:
                raise ValueError("segment legal actions missing")
            if not segment.actual_action_id:
                raise ValueError("segment actual action missing")
            if segment.actual_action_id not in segment.legal_action_ids:
                raise ValueError("segment actual action is not legal")
            if not segment.next_public_snapshot:
                raise ValueError("segment next public state missing")
    except Exception as exc:
        return GateOutcome("schema", False, str(exc), experience_index=experience_index)
    return GateOutcome("schema", True, experience_index=experience_index)


def skill_schema_gate(
    candidate: Mapping[str, Any], experience_index: int
) -> GateOutcome:
    try:
        for key in ("skill_id", "name", "category", "policy", "content"):
            if not isinstance(candidate.get(key), str) or not candidate[key].strip():
                raise ValueError(f"{key} must be a nonempty string")
        if candidate.get("status") != "candidate" or not isinstance(
            candidate.get("status"), str
        ):
            raise ValueError("new skill status must be the exact string candidate")
        raw_evidence = candidate.get("evidence_decision_ids")
        if (
            not isinstance(raw_evidence, (list, tuple))
            or len(raw_evidence) != 1
            or not isinstance(raw_evidence[0], str)
            or not raw_evidence[0]
        ):
            raise ValueError(
                "evidence_decision_ids must contain exactly one nonempty string"
            )
        if not isinstance(candidate.get("trigger"), Mapping):
            raise ValueError("typed trigger is required")
        unknown_candidate_fields = sorted(
            set(candidate) - set(Skill.__dataclass_fields__)
        )
        if unknown_candidate_fields:
            raise ValueError(f"unknown candidate fields: {unknown_candidate_fields}")
        if candidate.get("category") not in {"combat", "general", "lead"}:
            raise ValueError("category must be combat, general, or lead")
        if candidate.get("policy") != candidate.get("content"):
            raise ValueError("policy and content must be identical")
        raw_trigger = dict(candidate["trigger"])
        unknown_trigger_fields = sorted(
            set(raw_trigger) - set(SkillTrigger.__dataclass_fields__)
        )
        if unknown_trigger_fields:
            raise ValueError(f"unknown trigger fields: {unknown_trigger_fields}")
        parsed_trigger = SkillTrigger.from_dict(raw_trigger)
        if parsed_trigger._active_count() <= 0:
            raise ValueError("candidate trigger cannot be a global wildcard")
        decision_type = raw_trigger.get("decision_type")
        if decision_type not in {
            None,
            "lead",
            "normal_move",
            "forced_switch",
            "pivot_reselect",
            "other",
        }:
            raise ValueError("trigger decision_type is unsupported")
        is_lead_category = candidate.get("category") == "lead"
        is_lead_trigger = decision_type == "lead"
        if is_lead_category != is_lead_trigger:
            raise ValueError(
                "lead candidate category and trigger decision_type must agree"
            )
        roster_keys = (
            "requires_own_team_species",
            "requires_any_own_team_species",
            "requires_opponent_team_species",
            "requires_any_opponent_team_species",
        )
        has_roster_condition = any(getattr(parsed_trigger, key) for key in roster_keys)
        if has_roster_condition and not is_lead_trigger:
            raise ValueError("roster trigger conditions are lead-only")
        if is_lead_trigger:
            if not has_roster_condition:
                raise ValueError(
                    "lead candidate requires an own/opponent roster condition"
                )
            forbidden_future_keys = {
                "actual_opponent_lead",
                "realized_opponent_lead",
                "opponent_actual_lead",
                "next_public_snapshot",
                "battle_outcome",
                "terminal_reason",
                "won",
            }
            leaked = sorted(forbidden_future_keys & set(raw_trigger))
            if leaked:
                raise ValueError(
                    f"lead trigger uses post-decision information: {leaked}"
                )
            policy = str(candidate.get("policy", candidate.get("content", ""))).lower()
            hindsight_markers = (
                "actual opponent lead",
                "realized opponent lead",
                "realised opponent lead",
                "next public state",
                "battle outcome",
                "because we won",
                "because we lost",
            )
            used_markers = sorted(
                marker for marker in hindsight_markers if marker in policy
            )
            if used_markers:
                raise ValueError(
                    "lead policy uses post-decision information: " f"{used_markers}"
                )
        for key in ("priority", "confidence"):
            value = candidate.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError(f"{key} must be a finite number")
        for key in ("exposure_count", "helpful_count", "hard_harm_count"):
            value = candidate.get(key)
            if type(value) is not int or value != 0:
                raise ValueError(f"new candidate {key} must be the system value 0")
        for key in ("created_experience_index", "updated_experience_index"):
            value = candidate.get(key)
            if type(value) is not int or value != experience_index:
                raise ValueError(
                    f"new candidate {key} must equal the current experience index"
                )
        if (
            type(candidate.get("usage_count")) is not int
            or candidate.get("usage_count") != 0
        ):
            raise ValueError("new candidate usage_count must be the system value 0")
        if (
            type(candidate.get("last_used_turn")) is not int
            or candidate.get("last_used_turn") != -1
        ):
            raise ValueError("new candidate last_used_turn must be the system value -1")
        if candidate.get("superseded_by") is not None:
            raise ValueError(
                "new candidate superseded_by must be the system value null"
            )
        parsed = Skill.from_dict(dict(candidate))
        if not parsed.skill_id or not parsed.policy.strip():
            raise ValueError("skill_id and policy are required")
        if not parsed.evidence_decision_ids:
            raise ValueError("evidence_decision_ids are required")
        if len(parsed.evidence_decision_ids) != 1:
            raise ValueError("candidate must cite exactly one source decision")
    except Exception as exc:
        return GateOutcome("schema", False, str(exc), experience_index=experience_index)
    return GateOutcome("schema", True, experience_index=experience_index)


def source_trigger_gate(
    candidate: Mapping[str, Any],
    evidence_by_id: Mapping[str, Mapping[str, Any]],
    experience_index: int,
) -> GateOutcome:
    evidence_ids = tuple(str(v) for v in candidate.get("evidence_decision_ids", ()))
    try:
        trigger = SkillTrigger.from_dict(dict(candidate.get("trigger", {})))
        matched = []
        for evidence_id in evidence_ids:
            segment = evidence_by_id.get(evidence_id)
            if segment is None:
                raise ValueError(f"unknown evidence decision: {evidence_id}")
            snapshot = BattleMemorySnapshot.from_dict(dict(segment["public_snapshot"]))
            source_is_lead = snapshot.decision_type == "lead"
            candidate_is_lead = candidate.get("category") == "lead"
            trigger_is_lead = trigger.decision_type == "lead"
            if source_is_lead != candidate_is_lead or source_is_lead != trigger_is_lead:
                raise ValueError(
                    "source decision type, candidate category, and trigger "
                    "decision_type disagree"
                )
            ok, _score = trigger.matches(snapshot)
            if ok:
                matched.append(evidence_id)
        if not matched:
            raise ValueError("trigger does not match any source decision")
    except Exception as exc:
        return GateOutcome(
            "source_trigger",
            False,
            str(exc),
            evidence_ids=evidence_ids,
            experience_index=experience_index,
        )
    return GateOutcome(
        "source_trigger",
        True,
        evidence_ids=tuple(matched),
        experience_index=experience_index,
    )


_PUBLIC_EVIDENCE_SCALARS = frozenset(
    {
        "actual_action_id",
        "proposed_action_id",
        "legal_action_ids",
        "battle_outcome",
    }
)
_PUBLIC_EVIDENCE_SNAPSHOTS = frozenset({"public_snapshot", "next_public_snapshot"})


def hydrate_mistake_public_evidence(
    segment: Mapping[str, Any], paths: Sequence[str]
) -> dict[str, Any]:
    """Resolve author-selected paths only from the durable public transition."""

    result: dict[str, Any] = {}
    for path in paths:
        if not isinstance(path, str) or not path or path in result:
            raise ValueError("public evidence paths must be unique nonempty strings")
        if path in _PUBLIC_EVIDENCE_SCALARS:
            if path not in segment:
                raise ValueError(f"public evidence path is missing: {path}")
            result[path] = segment[path]
            continue
        parts = path.split(".")
        if len(parts) != 2 or parts[0] not in _PUBLIC_EVIDENCE_SNAPSHOTS:
            raise ValueError(f"unsupported public evidence path: {path}")
        snapshot = segment.get(parts[0])
        if not isinstance(snapshot, Mapping) or parts[1] not in snapshot:
            raise ValueError(f"public evidence path is missing: {path}")
        # The complete snapshots have already passed ``assert_snapshot_no_oracle``.
        # Selecting only a first-level field avoids author-controlled traversal.
        result[path] = snapshot[parts[1]]
    return dict(sorted(result.items()))


def source_mistake_gate(
    candidate: Mapping[str, Any],
    evidence_by_id: Mapping[str, Mapping[str, Any]],
    experience_index: int,
) -> GateOutcome:
    evidence_ids = tuple(str(v) for v in candidate.get("evidence_decision_ids", ()))
    try:
        if len(evidence_ids) != 1:
            raise ValueError("candidate must cite exactly one source mistake")
        segment = evidence_by_id.get(evidence_ids[0])
        if segment is None:
            raise ValueError("source mistake decision is missing")
        if (
            not str(segment.get("mistake", "")).strip()
            or not str(segment.get("correction", "")).strip()
        ):
            raise ValueError("source decision needs a public mistake and correction")
        evidence = segment.get("mistake_public_evidence")
        if not isinstance(evidence, Mapping):
            raise ValueError("source mistake public evidence must be an object")
        if "actual_action_id" not in evidence:
            raise ValueError("source mistake must cite the executed public action")
        contextual = {
            path
            for path in evidence
            if path == "legal_action_ids"
            or path.startswith("public_snapshot.")
            or path.startswith("next_public_snapshot.")
        }
        if not contextual:
            raise ValueError("source mistake must cite a public state/action context")
        hydrated = hydrate_mistake_public_evidence(segment, tuple(evidence))
        if dict(evidence) != hydrated:
            raise ValueError("source mistake evidence differs from public transition")
    except Exception as exc:
        return GateOutcome(
            "source_mistake",
            False,
            str(exc),
            evidence_ids=evidence_ids,
            experience_index=experience_index,
        )
    return GateOutcome(
        "source_mistake",
        True,
        evidence_ids=evidence_ids,
        experience_index=experience_index,
    )


def duplicate_gate(
    candidate: Mapping[str, Any],
    existing_skills: Sequence[Mapping[str, Any]],
    experience_index: int,
    *,
    jaccard_threshold: float = 0.8,
) -> GateOutcome:
    policy = normalize_policy(
        str(candidate.get("policy", candidate.get("content", "")))
    )
    trigger = candidate.get("trigger", {})
    supersedes = {str(value) for value in candidate.get("supersedes_skill_ids", ())}
    for skill in existing_skills:
        skill_id = str(skill.get("skill_id", ""))
        if str(candidate.get("skill_id", "")) == skill_id:
            return GateOutcome(
                "duplicate",
                False,
                f"skill_id collision with {skill_id}",
                experience_index=experience_index,
            )
        if skill.get("status", "active") not in {"active", "probation"}:
            continue
        if skill_id in supersedes:
            continue
        other_policy = normalize_policy(
            str(skill.get("policy", skill.get("content", "")))
        )
        if policy and policy == other_policy:
            return GateOutcome(
                "duplicate",
                False,
                f"exact policy duplicate of {skill_id}",
                experience_index=experience_index,
            )
        other_trigger = skill.get("trigger", {})
        if (
            isinstance(trigger, Mapping)
            and isinstance(other_trigger, Mapping)
            and trigger_jaccard(trigger, other_trigger) >= jaccard_threshold
            and trigger_jaccard(
                {"policy_tokens": policy.split()},
                {"policy_tokens": other_policy.split()},
            )
            >= jaccard_threshold
        ):
            return GateOutcome(
                "duplicate",
                False,
                f"Jaccard duplicate of {skill_id}",
                experience_index=experience_index,
            )
    return GateOutcome("duplicate", True, experience_index=experience_index)


def contradiction_gate(
    candidate: Mapping[str, Any],
    existing_skills: Sequence[Mapping[str, Any]],
    detector: ContradictionDetector,
    experience_index: int,
) -> GateOutcome:
    conflicts = list(detector.conflicts(candidate, existing_skills))
    return GateOutcome(
        "contradiction",
        not conflicts,
        "" if not conflicts else f"conflicts with {sorted(conflicts)}",
        experience_index=experience_index,
    )


def replay_b3_gate(
    candidate: Mapping[str, Any],
    evidence: Mapping[str, Any],
    judge: ReplayJudge,
    experience_index: int,
) -> tuple[GateOutcome, tuple[ReplayVerdict, ...]]:
    source_evidence = project_source_evidence(evidence)
    verdicts = tuple(judge.evaluate(candidate, source_evidence, i) for i in range(3))
    parse_legal = all(v.parse_valid and v.legal for v in verdicts)
    helpful = sum(v.helpful for v in verdicts)
    hard_harm = sum(v.hard_harm for v in verdicts)
    passed = parse_legal and helpful >= 2 and hard_harm == 0
    detail = f"parse_legal={parse_legal}; helpful={helpful}/3; hard_harm={hard_harm}"
    return (
        GateOutcome("replay_b3", passed, detail, experience_index=experience_index),
        verdicts,
    )


def project_source_evidence(
    evidence: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Return the only evidence a same-state B=3 re-decision may observe.

    Future public state and terminal outcome are valid retrospective labels
    for post-battle authoring and probation exposure grading, but revealing
    them to the re-decision model would turn a replay gate into hindsight.
    The projection deliberately omits proposed/actual actions as well as
    annotations, corrections, next state, and outcome.
    """

    projected: dict[str, dict[str, Any]] = {}
    for evidence_id, segment in sorted(evidence.items()):
        if not isinstance(segment, Mapping):
            continue
        snapshot = segment.get("public_snapshot")
        legal_actions = segment.get("legal_action_ids")
        projected[str(evidence_id)] = {
            "segment_id": str(segment.get("segment_id", evidence_id)),
            "public_snapshot": (
                dict(snapshot) if isinstance(snapshot, Mapping) else {}
            ),
            "legal_action_ids": (
                list(legal_actions) if isinstance(legal_actions, (list, tuple)) else []
            ),
        }
    return projected


__all__ = [
    "AcceptingMechanicsValidator",
    "BuiltinPokemonMechanicsValidator",
    "ContradictionDetector",
    "ExplicitContradictionDetector",
    "MechanicsValidator",
    "NormalizedContradictionDetector",
    "ReplayJudge",
    "contradiction_gate",
    "duplicate_gate",
    "episode_schema_gate",
    "normalize_policy",
    "public_episode_gate",
    "project_source_evidence",
    "replay_b3_gate",
    "skill_schema_gate",
    "source_mistake_gate",
    "source_trigger_gate",
    "hydrate_mistake_public_evidence",
    "trigger_jaccard",
]
