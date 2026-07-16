"""Durable, identity-pinned LLM authoring for offline evolution.

The live battle process never imports this module. Every model response is
installed durably before JSON parsing, so a crash or parser failure cannot
erase the material that produced a gate decision.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Mapping, Protocol, Sequence

from .artifacts import (
    atomic_write_json,
    canonical_json_bytes,
    read_json,
    sha256_bytes,
    sha256_file,
)
from .models import Assignment, BattleArtifact, ReplayVerdict
from .postbattle import ArtifactAuthor, _single_evidence_decision_id
from .gates import hydrate_mistake_public_evidence, project_source_evidence


class AuthoringError(RuntimeError):
    pass


def canonical_backend_spec(value: str) -> str:
    """Map legacy slash/bare gameplay specs to LangChain provider specs."""

    raw = str(value or "").strip()
    if not raw:
        raise AuthoringError("model backend is required")
    if raw.startswith("ollama/"):
        return "ollama:" + raw.removeprefix("ollama/")
    if raw.startswith("google/"):
        return "google_genai:" + raw.removeprefix("google/")
    if raw.startswith("openai/"):
        return "openai:" + raw.removeprefix("openai/")
    if raw.startswith("openrouter/"):
        return "openrouter:" + raw.removeprefix("openrouter/")
    if ":" in raw:
        return raw
    if "gemini" in raw.lower():
        return f"google_genai:{raw}"
    if raw.lower().startswith("gpt-"):
        return f"openai:{raw}"
    if "/" in raw:
        return f"openrouter:{raw}"
    raise AuthoringError(f"ambiguous model backend: {value!r}")


def backbone_family(value: str) -> str:
    spec = canonical_backend_spec(value).lower()
    provider, model = spec.split(":", 1)
    model = re.sub(r":cloud$", "", model)
    return f"{provider}:{model}"


def assert_same_backbone(author_backend: str, gameplay_backend: str) -> None:
    author_family = backbone_family(author_backend)
    gameplay_family = backbone_family(gameplay_backend)
    if author_family != gameplay_family:
        raise AuthoringError(
            "author/gameplay backbone mismatch: "
            f"{author_family!r} != {gameplay_family!r}"
        )


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    backend: str
    model_version: str
    temperature: float
    prompt_hash: str

    def __post_init__(self) -> None:
        canonical_backend_spec(self.backend)
        if not self.model_version or not self.prompt_hash:
            raise AuthoringError("model_version and prompt_hash are required")
        if not (0.0 <= self.temperature <= 2.0):
            raise AuthoringError("temperature must be between 0 and 2")

    @property
    def canonical_backend(self) -> str:
        return canonical_backend_spec(self.backend)

    @property
    def family(self) -> str:
        return backbone_family(self.backend)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.canonical_backend,
            "backbone_family": self.family,
            "model_version": self.model_version,
            "temperature": self.temperature,
            "prompt_hash": self.prompt_hash,
        }


class JsonTextModel(Protocol):
    def invoke_json(self, system_prompt: str, user_prompt: str) -> str:
        pass


class LangChainJsonTextModel:
    """Lazy adapter around the repository's unified LangChain backend."""

    def __init__(
        self,
        identity: ModelIdentity,
        *,
        max_tokens: int = 4096,
        think: bool | Literal["low", "medium", "high", "max"] = False,
        num_ctx: int = 8192,
    ) -> None:
        from pokechamp.langchain_backend import LangChainBackend

        if max_tokens <= 0:
            raise AuthoringError("author num_predict must be positive")
        if num_ctx <= 0:
            raise AuthoringError("author num_ctx must be positive")
        if think not in (False, True, "low", "medium", "high", "max"):
            raise AuthoringError("invalid Ollama author thinking level")

        is_ollama = identity.canonical_backend.startswith("ollama:")
        effective_think: bool | Literal["low", "medium", "high", "max"] = (
            think if is_ollama else False
        )
        effective_num_ctx = num_ctx if is_ollama else None
        self._backend = LangChainBackend(
            identity.canonical_backend,
            temperature=identity.temperature,
            max_tokens=max_tokens,
            think=effective_think,
            num_ctx=num_ctx,
            # The durable author has always requested JSON. Pin that intent to
            # Ollama's actual native top-level API option as well as the prompt.
            ollama_format="json" if is_ollama else None,
        )
        self._temperature = identity.temperature
        self._max_tokens = max_tokens
        self._request_identity: dict[str, Any] = {
            "think": effective_think,
            "num_ctx": effective_num_ctx,
            "num_predict": max_tokens,
            "format": "json",
        }
        self.last_response_metadata: dict[str, Any] = {}

    @property
    def request_identity(self) -> Mapping[str, Any]:
        """Return settings that must match before a durable response is reused."""

        return dict(self._request_identity)

    def invoke_json(self, system_prompt: str, user_prompt: str) -> str:
        output, _json_flag, _raw = self._backend.get_LLM_action(
            system_prompt,
            user_prompt,
            temperature=self._temperature,
            json_format=True,
            max_tokens=self._max_tokens,
        )
        raw = str(output)
        self.last_response_metadata = dict(self._backend.last_response_metadata or {})
        # Content is duplicated intentionally: raw_response remains the parser
        # input while response_metadata preserves the exact provider envelope.
        self.last_response_metadata["content"] = raw
        self.last_response_metadata["request_options"] = dict(self._request_identity)
        return raw


class DurableResponseStore:
    """Write-once response cache and audit ledger for one assignment."""

    SCHEMA = "pokechamp-evolution-model-response-v1"

    def __init__(self, root: Path | str, identity: ModelIdentity) -> None:
        self.root = Path(root)
        self.identity = identity

    def _validated_record(
        self,
        path: Path,
        *,
        expected_key: str | None = None,
        expected_input_sha256: str | None = None,
        expected_request_identity: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        if not path.is_file() or path.is_symlink():
            raise AuthoringError(f"invalid raw response record: {path}")
        value = read_json(path)
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != self.SCHEMA
            or value.get("identity") != self.identity.to_dict()
            or (expected_key is not None and value.get("key") != expected_key)
            or (
                expected_request_identity is not None
                and value.get("request_identity", {}) != dict(expected_request_identity)
            )
            or (
                expected_input_sha256 is not None
                and value.get("input_sha256") != expected_input_sha256
            )
        ):
            raise AuthoringError(f"durable model response identity mismatch: {path}")
        raw = value.get("raw_response")
        if not isinstance(raw, str) or value.get("raw_response_sha256") != sha256_bytes(
            raw.encode("utf-8")
        ):
            raise AuthoringError(f"durable model response digest mismatch: {path}")
        metadata = value.get("response_metadata")
        metadata_digest = value.get("response_metadata_sha256")
        if metadata is not None or metadata_digest is not None:
            if (
                not isinstance(metadata, Mapping)
                or metadata_digest != sha256_bytes(canonical_json_bytes(metadata))
                or ("content" in metadata and metadata.get("content") != raw)
            ):
                raise AuthoringError(
                    f"durable model response metadata mismatch: {path}"
                )
        return value

    @staticmethod
    def _canonical_model_mapping(
        model: JsonTextModel, attribute: str
    ) -> dict[str, Any]:
        value = getattr(model, attribute, {})
        if callable(value):
            value = value()
        if not isinstance(value, Mapping):
            return {}
        try:
            return json.loads(canonical_json_bytes(dict(value)))
        except (TypeError, ValueError) as exc:
            raise AuthoringError(
                f"model {attribute} must be finite JSON metadata"
            ) from exc

    def get_or_invoke(
        self,
        key: str,
        *,
        system_prompt: str,
        user_prompt: str,
        model: JsonTextModel,
    ) -> str:
        safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in key)
        if not safe:
            raise AuthoringError("empty model-response key")
        path = self.root / f"{safe}.json"
        request_identity = self._canonical_model_mapping(model, "request_identity")
        digest_input: dict[str, Any] = {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
        }
        if request_identity:
            digest_input["request_identity"] = request_identity
        prompt_digest = sha256_bytes(canonical_json_bytes(digest_input))
        if path.exists():
            record = self._validated_record(
                path,
                expected_key=key,
                expected_input_sha256=prompt_digest,
                expected_request_identity=request_identity,
            )
            return record["raw_response"]
        raw = str(model.invoke_json(system_prompt, user_prompt))
        response_metadata = self._canonical_model_mapping(
            model, "last_response_metadata"
        )
        if response_metadata:
            response_metadata["content"] = raw
        record = {
            "schema": self.SCHEMA,
            "key": key,
            "identity": self.identity.to_dict(),
            "input_sha256": prompt_digest,
            "raw_response": raw,
            "raw_response_sha256": sha256_bytes(raw.encode("utf-8")),
        }
        if request_identity:
            record["request_identity"] = request_identity
        if response_metadata:
            record["response_metadata"] = response_metadata
            record["response_metadata_sha256"] = sha256_bytes(
                canonical_json_bytes(response_metadata)
            )
        atomic_write_json(path, record, exclusive=True)
        return raw

    def audit_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        if not self.root.exists():
            return records
        for path in sorted(self.root.glob("*.json")):
            value = self._validated_record(path)
            records.append(
                {
                    "filename": path.name,
                    "sha256": sha256_file(path),
                    "key": str(value.get("key", "")),
                    "identity": dict(value.get("identity", {})),
                    "input_sha256": str(value.get("input_sha256", "")),
                    "raw_response_sha256": str(value.get("raw_response_sha256", "")),
                    "request_identity": dict(value.get("request_identity", {})),
                    "response_metadata_sha256": str(
                        value.get("response_metadata_sha256", "")
                    ),
                }
            )
        return records


def _parse_json_object(raw: str, label: str) -> dict[str, Any]:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON number: {value}")

    try:
        value = json.loads(raw, parse_constant=reject_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise AuthoringError(f"{label} response is not exact JSON") from exc
    if not isinstance(value, dict):
        raise AuthoringError(f"{label} response is not a JSON object")
    return value


def _parse_single_fenced_json_object(
    raw: str, label: str
) -> tuple[dict[str, Any], bool]:
    """Parse exact JSON or one otherwise-empty Markdown JSON fence.

    The registered author remains exact-JSON-only. This narrow adapter is
    reserved for the force-active diagnostic, whose Cloud model can wrap an
    otherwise valid object despite being invoked in JSON mode.
    """

    try:
        return _parse_json_object(raw, label), False
    except AuthoringError as exact_error:
        match = re.fullmatch(
            r"\s*```json[ \t]*\r?\n(?P<body>.*?)\r?\n```[ \t]*\s*",
            raw,
            flags=re.DOTALL,
        )
        if match is None:
            raise exact_error
        return _parse_json_object(match.group("body"), label), True


def _judge_response_types_valid(value: Mapping[str, Any]) -> bool:
    return (
        all(
            type(value.get(key)) is bool
            for key in ("parse_valid", "legal", "helpful", "hard_harm")
        )
        and isinstance(value.get("action_id"), str)
        and isinstance(value.get("detail"), str)
    )


_FORCED_DIAGNOSTIC_TRIGGER_KEYS = (
    "decision_type",
    "opponent_species_prefix",
    "requires_moves",
    "requires_enemy_abilities",
    "min_turn",
    "max_turn",
    "hp_bucket",
    "weather",
    "terrain",
    "requires_legal_actions",
    "requires_any_legal_actions",
    "requires_own_hazards",
    "requires_opponent_hazards",
    "own_hazards_present",
    "opponent_hazards_present",
    "can_tera",
    "tera_used",
    "requires_plan",
    "requires_win_condition",
    "plan_terms",
    "win_condition_terms",
    "requires_own_team_species",
    "requires_any_own_team_species",
    "requires_opponent_team_species",
    "requires_any_opponent_team_species",
)
_FORCED_DIAGNOSTIC_DECISION_TYPES = (
    "lead",
    "normal_move",
    "forced_switch",
    "pivot_reselect",
    "other",
)
_FORCED_DIAGNOSTIC_LEAD_ROSTER_KEYS = (
    "requires_own_team_species",
    "requires_any_own_team_species",
    "requires_opponent_team_species",
    "requires_any_opponent_team_species",
)
_MATCHUP_GUIDE_FIELDS = frozenset(
    {
        "guide_id",
        "matchup_key",
        "battle_format",
        "mechanic_summary",
        "confidence",
        "sample_size",
        "source_episode_ids",
        "experience_index",
        "updated_at",
    }
)


class DurableModelAuthor:
    """LLM critic/consolidator with deterministic episode construction."""

    def __init__(
        self,
        *,
        model: JsonTextModel,
        identity: ModelIdentity,
        response_store: DurableResponseStore,
        require_skill_candidate: bool = False,
        allow_cross_backbone: bool = False,
    ) -> None:
        self.model = model
        self.identity = identity
        self.responses = response_store
        self.require_skill_candidate = bool(require_skill_candidate)
        self.allow_cross_backbone = bool(allow_cross_backbone)
        self.base = ArtifactAuthor()
        self._battle_response: dict[str, Any] | None = None
        self._attempt = 1
        self._diagnostic_normalizations: dict[str, list[str]] = {}
        self._diagnostic_rejection_feedback: str | None = None
        self._diagnostic_feedback_by_attempt: dict[int, str] = {}
        self._parent_context: dict[str, Any] = {}

    def set_parent_context(self, parent: Any) -> None:
        """Expose compact prior lessons only to the force-active author.

        The current battle remains the sole evidence source for a candidate.
        Prior memory is supplied so the stronger diagnostic author can avoid
        emitting another narrow paraphrase and instead fill a reusable policy
        gap. The registered author's request remains byte-for-byte unchanged.
        """

        if not self.require_skill_candidate:
            return
        skills = []
        for skill in getattr(parent, "skills", ()):
            if not isinstance(skill, Mapping) or skill.get("status") not in {
                "active",
                "probation",
            }:
                continue
            skills.append(
                {
                    "skill_id": str(skill.get("skill_id", "")),
                    "category": str(skill.get("category", "")),
                    "status": str(skill.get("status", "")),
                    "trigger": dict(skill.get("trigger", {})),
                    "policy": str(skill.get("policy", skill.get("content", ""))),
                }
            )
        guides = []
        raw_guides = getattr(parent, "guides", {})
        guide_values = raw_guides.values() if isinstance(raw_guides, Mapping) else ()
        for guide in guide_values:
            if not isinstance(guide, Mapping):
                continue
            guides.append(
                {
                    "guide_id": str(guide.get("guide_id", "")),
                    "matchup_key": str(guide.get("matchup_key", "")),
                    "mechanic_summary": str(guide.get("mechanic_summary", "")),
                    "sample_size": int(guide.get("sample_size", 0)),
                }
            )
        self._parent_context = {
            "existing_active_or_probation_skills": sorted(
                skills, key=lambda item: item["skill_id"]
            ),
            "existing_matchup_guides": sorted(
                guides, key=lambda item: (item["matchup_key"], item["guide_id"])
            ),
            "usage_note": (
                "Use prior memory only to avoid duplicate or overly local lessons; "
                "it is not evidence for the new candidate. Ground the candidate "
                "only in its cited current-battle source segment."
            ),
        }

    def set_postrun_attempt(self, attempt: int) -> None:
        if attempt <= 0:
            raise ValueError("postrun attempt must be positive")
        if attempt != self._attempt:
            self._battle_response = None
        self._attempt = attempt

    def assert_gameplay_backbone(self, gameplay_backend: str) -> None:
        if not self.allow_cross_backbone:
            assert_same_backbone(self.identity.backend, gameplay_backend)

    def _invoke_battle(
        self, artifact: BattleArtifact, assignment: Assignment
    ) -> dict[str, Any]:
        if self._battle_response is not None:
            return self._battle_response
        if self.require_skill_candidate:
            system = (
                "You are a Pokemon post-battle critic. Use only the supplied public "
                "states and legal actions. Return exact JSON with keys "
                "segment_annotations (array) and candidate_skill (object). Emit "
                "exactly one candidate_skill object, even when no clear mistake "
                "occurred. Distill one reusable strategic lesson grounded in exactly "
                "one supplied source segment. Its policy must be a transferable "
                "decision rule rather than a recap of this battle. State what public "
                "conditions to compare, what action principle follows, and why. Avoid "
                "one-off species trivia, unsupported mechanics, hidden information, "
                "and details narrower than the typed public trigger. "
                "gameplay_knowledge_context contains the exact public prompts, "
                "team-preview strategy material, model tool requests, and resolved "
                "tool results that were available to the gameplay model. Use it to "
                "check move effects, type matchups, damage, speed, switching cost, "
                "and strategic roles before writing a lesson. Prefer a damage "
                "calculation over unaided internal recollection only when its "
                "evidence_trust.authority is validated_calculation, and first verify "
                "attacker_side, defender_side, attacker, and defender. Its numerical "
                "mechanics may be computed while its scenario premise remains "
                "advisory. In particular, predicted_opponent_move and every listed "
                "scenario_assumption are hypotheses rather than observed facts. "
                "Treat predicted moves and strategy insights as advisory too. Do "
                "not cite this context as a "
                "public_evidence_path; cite the linked battle segment instead. "
                "prior_memory_context is supplied only to identify coverage "
                "and duplication: never cite it as evidence, and prefer a complementary "
                "or more transferable policy over a paraphrase of an existing skill. "
                "The candidate may cite a segment "
                "without a mistake annotation, but its typed trigger must match that "
                "source. Include the cited segment in segment_annotations with high "
                "importance so it is retained; when there is no judgeable mistake, "
                "use empty mistake/correction strings and an empty "
                "public_evidence_paths array. Omit skill_id; the system binds it to "
                "assignment_id. Set supersedes_skill_ids to an empty array. For "
                "candidate_skill, emit only the fields in response_contract. Never "
                "wrap JSON in Markdown fences. The trigger object may contain only "
                "these exact keys: "
                + ", ".join(_FORCED_DIAGNOSTIC_TRIGGER_KEYS)
                + ". Always include decision_type with one of: "
                + ", ".join(_FORCED_DIAGNOSTIC_DECISION_TYPES)
                + ". When no additional public trigger condition is certain, emit "
                'exactly {"decision_type":"<source decision_type>"}; never invent '
                "own_active_species, opponent_active_species, type, category, or "
                "other trigger keys. A lead candidate is the exception to the "
                "decision_type-only recommendation: it must set the top-level "
                "candidate_skill.category field (outside the trigger object) to "
                "lead, set trigger.decision_type to lead, and include at least one "
                "nonempty "
                "pre-decision roster array using one of: "
                + ", ".join(_FORCED_DIAGNOSTIC_LEAD_ROSTER_KEYS)
                + ". Omit content; the system "
                "derives that migration alias from policy. evidence_decision_ids "
                "must be a one-element JSON array, never a scalar string. A lead "
                "policy may use only the preview roster species and displayed "
                "types; do not mention items, abilities, moves, exact stats, speed "
                "tiers, grounded status, or the realized lead. For "
                "every mistake annotation, cite actual_action_id plus at least one "
                "exact first-level field under public_snapshot or "
                "next_public_snapshot in public_evidence_paths; give that segment "
                "high importance so it is retained. Never infer hidden item, "
                "ability, move, or Tera. A team-preview source has decision_type "
                "lead: its candidate must use top-level candidate_skill.category "
                "lead and at least one pre-decision own/opponent roster trigger. "
                "Never put category or the realized "
                "opponent lead, next state, or battle outcome into a lead trigger or "
                "policy; those are retrospective evidence only. Do not emit "
                "counters, gate history, provenance, or experience indices; those "
                "fields are system-owned."
            )
        else:
            # Keep the registered gated author's prompt byte-for-byte stable.
            system = (
                "You are a Pokemon post-battle critic. Use only the supplied public "
                "states and legal actions. Return exact JSON with keys "
                "segment_annotations (array) and candidate_skill (object or null). "
                "At most one candidate, citing exactly one segment that has a nonempty "
                "publicly judgeable mistake and correction. For every such annotation, "
                "cite actual_action_id plus at least one exact first-level field under "
                "public_snapshot or next_public_snapshot in public_evidence_paths; give "
                "that segment high importance so it is retained. Never infer hidden "
                "item, ability, move, "
                "or Tera. A team-preview source has decision_type lead: its candidate "
                "must use category lead and at least one pre-decision own/opponent "
                "roster trigger. Never put the realized opponent lead, next state, or "
                "battle outcome into a lead trigger or policy; those are retrospective "
                "evidence only. Do not emit counters, gate history, provenance, or "
                "experience indices; those fields are system-owned."
            )
        candidate_skill_fields: dict[str, Any] = {
            "skill_id": "string",
            "name": "string",
            "category": "combat, general, or lead",
            "priority": "finite number",
            "confidence": "finite number",
            "status": "candidate",
            "trigger": (
                "non-wildcard typed public trigger object; lead requires "
                "requires_own_team_species and/or requires_opponent_team_species"
            ),
            "policy": "string",
            "content": "same policy string",
            "evidence_decision_ids": ["exactly one annotated segment_id"],
            "supersedes_skill_ids": ["optional existing skill IDs"],
        }
        if self.require_skill_candidate:
            candidate_skill_fields["category"] = (
                "top-level candidate_skill field outside trigger: combat, general, "
                "or lead; must be lead when trigger.decision_type is lead"
            )
            candidate_skill_fields["trigger"] = {
                "type": "object",
                "allowed_keys": list(_FORCED_DIAGNOSTIC_TRIGGER_KEYS),
                "required_keys": ["decision_type"],
                "decision_type_values": list(_FORCED_DIAGNOSTIC_DECISION_TYPES),
                "recommended_when_no_additional_public_condition_is_certain": {
                    "decision_type": "<source decision_type>"
                },
                "lead_requirement": {
                    "decision_type": "lead",
                    "requires_at_least_one_nonempty_roster_key": list(
                        _FORCED_DIAGNOSTIC_LEAD_ROSTER_KEYS
                    ),
                    "roster_source": "pre-decision preview only",
                },
            }
            candidate_skill_fields.pop("content")
            candidate_skill_fields.pop("skill_id")
        battle_payload = artifact.to_dict()
        gameplay_knowledge_context = battle_payload.pop(
            "gameplay_knowledge_context", {}
        )
        if self.require_skill_candidate and (
            not isinstance(gameplay_knowledge_context, Mapping)
            or gameplay_knowledge_context.get("schema")
            != "pokechamp-author-gameplay-knowledge-v1"
            or not gameplay_knowledge_context.get("decision_traces")
        ):
            raise AuthoringError(
                "forced diagnostic author requires gameplay knowledge context"
            )
        request: dict[str, Any] = {
            "assignment": assignment.to_dict(),
            "battle": battle_payload,
            "response_contract": {
                "segment_annotations": [
                    {
                        "segment_id": "string",
                        "mistake": "string",
                        "correction": "string",
                        "public_evidence_paths": [
                            "actual_action_id",
                            "public_snapshot.my_plan",
                        ],
                        "importance": "number",
                    }
                ],
                "candidate_skill": (
                    "required object with these fields"
                    if self.require_skill_candidate
                    else "object with these fields, or null"
                ),
                "candidate_skill_fields": candidate_skill_fields,
            },
        }
        if self.require_skill_candidate:
            request["gameplay_knowledge_context"] = dict(gameplay_knowledge_context)
            request["prior_memory_context"] = dict(self._parent_context)
        if self.require_skill_candidate and self._diagnostic_rejection_feedback:
            request["previous_attempt_rejection"] = self._diagnostic_rejection_feedback
            self._diagnostic_feedback_by_attempt[self._attempt] = (
                self._diagnostic_rejection_feedback
            )
        user = json.dumps(
            request,
            ensure_ascii=False,
            sort_keys=True,
        )
        raw = self.responses.get_or_invoke(
            f"author-battle-attempt-{self._attempt}",
            system_prompt=system,
            user_prompt=user,
            model=self.model,
        )
        if self.require_skill_candidate:
            self._battle_response, fenced = _parse_single_fenced_json_object(
                raw, "author-battle"
            )
            if fenced:
                self._record_diagnostic_normalization(
                    "single_json_markdown_fence_removed"
                )
        else:
            self._battle_response = _parse_json_object(raw, "author-battle")
        return self._battle_response

    def _record_diagnostic_normalization(
        self, name: str, *, response_key: str | None = None
    ) -> None:
        key = response_key or f"author-battle-attempt-{self._attempt}"
        records = self._diagnostic_normalizations.setdefault(key, [])
        if name not in records:
            records.append(name)

    def record_diagnostic_rejection(self, feedback: str) -> None:
        if not self.require_skill_candidate:
            return
        text = " ".join(str(feedback).split())
        if not text:
            raise ValueError("diagnostic rejection feedback cannot be empty")
        self._diagnostic_rejection_feedback = text[:2000]

    def _normalize_required_candidate(
        self, candidate: Mapping[str, Any], assignment: Assignment
    ) -> dict[str, Any]:
        result = dict(candidate)
        result["skill_id"] = f"forced-{assignment.assignment_id}"
        self._record_diagnostic_normalization("skill_id_bound_to_assignment")
        raw_trigger = result.get("trigger")
        if isinstance(raw_trigger, Mapping):
            trigger = dict(raw_trigger)
            aliases = {
                key: trigger[key] for key in ("type", "category") if key in trigger
            }
            if aliases:
                declared = trigger.get("decision_type")
                valid_decision_types = {
                    "lead",
                    "normal_move",
                    "forced_switch",
                    "pivot_reselect",
                    "other",
                }
                if any(
                    not isinstance(value, str) or value not in valid_decision_types
                    for value in aliases.values()
                ):
                    raise AuthoringError(
                        "diagnostic trigger aliases conflict with decision_type"
                    )
                alias_values = set(aliases.values())
                if len(alias_values) != 1:
                    raise AuthoringError(
                        "diagnostic trigger aliases conflict with decision_type"
                    )
                alias_value = next(iter(alias_values))
                if declared is None:
                    trigger["decision_type"] = alias_value
                elif declared == alias_value and declared in valid_decision_types:
                    pass
                else:
                    raise AuthoringError(
                        "diagnostic trigger aliases conflict with decision_type"
                    )
                for key in aliases:
                    trigger.pop(key)
                    self._record_diagnostic_normalization(
                        (
                            f"trigger_alias_{key}_to_decision_type"
                            if declared is None
                            else f"trigger_redundant_alias_{key}_removed"
                        )
                    )
                result["trigger"] = trigger
        evidence_ids = result.get("evidence_decision_ids")
        if isinstance(evidence_ids, str) and evidence_ids:
            result["evidence_decision_ids"] = [evidence_ids]
            self._record_diagnostic_normalization("scalar_evidence_decision_id_wrapped")
        return result

    def _provenance(self, artifact: BattleArtifact) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "format": "pokechamp-memory-v2",
            "model": self.identity.canonical_backend,
            "model_version": self.identity.model_version,
            "temperature": self.identity.temperature,
            "prompt_hash": self.identity.prompt_hash,
            "prompt_algo": "postbattle-critic",
            "source_battle_tag": artifact.battle_tag,
            "source": "evolved",
            "public_info_mask": str(artifact.provenance.get("public_info_mask", "")),
        }

    def build_episode(
        self, artifact: BattleArtifact, assignment: Assignment
    ) -> Mapping[str, Any]:
        response = self._invoke_battle(artifact, assignment)
        annotations = response.get("segment_annotations", ())
        if not isinstance(annotations, Sequence) or isinstance(
            annotations, (str, bytes)
        ):
            raise AuthoringError("segment_annotations must be an array")
        by_id: dict[str, Mapping[str, Any]] = {}
        for item in annotations:
            if (
                not isinstance(item, Mapping)
                or not isinstance(item.get("segment_id"), str)
                or not item["segment_id"]
                or not isinstance(item.get("mistake"), str)
                or not isinstance(item.get("correction"), str)
                or not isinstance(item.get("public_evidence_paths", ()), list)
                or any(
                    not isinstance(path, str) or not path
                    for path in item.get("public_evidence_paths", ())
                )
                or len(set(item.get("public_evidence_paths", ())))
                != len(item.get("public_evidence_paths", ()))
                or isinstance(item.get("importance"), bool)
                or not isinstance(item.get("importance"), (int, float))
                or not math.isfinite(float(item["importance"]))
            ):
                raise AuthoringError("invalid segment annotation")
            segment_id = str(item["segment_id"])
            if segment_id in by_id:
                raise AuthoringError("duplicate segment annotation")
            by_id[segment_id] = item
        known = {str(item.get("segment_id", "")) for item in artifact.decision_segments}
        if set(by_id) - known:
            raise AuthoringError("annotation references unknown public decision")
        # The author sees every public transition, while L4 stores at most three.
        # Carry a valid candidate source into the selector explicitly instead of
        # assuming the model's numeric importance scale exceeds the baseline.
        candidate = response.get("candidate_skill")
        candidate_segment_id = _single_evidence_decision_id(
            candidate,
            allow_scalar=self.require_skill_candidate,
        )
        reserved_segment_id = (
            candidate_segment_id if candidate_segment_id in known else None
        )
        segments: list[dict[str, Any]] = []
        for source in artifact.decision_segments:
            segment = dict(source)
            annotation = by_id.get(str(segment.get("segment_id", "")), {})
            segment["mistake"] = str(annotation.get("mistake", ""))
            segment["correction"] = str(annotation.get("correction", ""))
            if annotation:
                segment["importance"] = float(annotation["importance"])
                try:
                    segment["mistake_public_evidence"] = (
                        hydrate_mistake_public_evidence(
                            segment,
                            tuple(annotation.get("public_evidence_paths", ())),
                        )
                    )
                except ValueError as exc:
                    raise AuthoringError(
                        "invalid segment public evidence paths"
                    ) from exc
            else:
                segment["mistake_public_evidence"] = {}
            segments.append(segment)
        annotated_artifact = replace(artifact, decision_segments=tuple(segments))
        episode = dict(
            self.base.build_episode(
                annotated_artifact,
                assignment,
                reserved_segment_id=reserved_segment_id,
            )
        )
        if reserved_segment_id is not None and reserved_segment_id not in {
            str(segment.get("segment_id", ""))
            for segment in episode.get("decision_segments", ())
            if isinstance(segment, Mapping)
        }:
            raise AuthoringError(
                "candidate evidence decision was not retained in the episode: "
                f"{reserved_segment_id}"
            )
        episode["provenance"] = self._provenance(artifact)
        return episode

    def propose_skill(
        self,
        artifact: BattleArtifact,
        episode: Mapping[str, Any],
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        candidate = self._invoke_battle(artifact, assignment).get("candidate_skill")
        if candidate is None:
            if self.require_skill_candidate:
                raise AuthoringError(
                    "diagnostic force-active author must emit candidate_skill"
                )
            return None
        if not isinstance(candidate, Mapping):
            raise AuthoringError("candidate_skill must be an object or null")
        if self.require_skill_candidate:
            try:
                return self._normalize_required_candidate(candidate, assignment)
            except AuthoringError as exc:
                feedback = f"candidate normalization: {exc}"
                self.record_diagnostic_rejection(feedback)
                raise AuthoringError(feedback) from exc
        return dict(candidate)

    def consolidate_guide(
        self,
        episodes: Sequence[Mapping[str, Any]],
        artifact: BattleArtifact,
        assignment: Assignment,
    ) -> Mapping[str, Any] | None:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for episode in episodes:
            episode_id = str(episode.get("episode_id", ""))
            if not episode_id:
                continue
            segments = [
                segment
                for segment in episode.get("decision_segments", ())
                if isinstance(segment, Mapping)
            ]
            keys = {str(episode.get("matchup_key", ""))}
            keys.update(str(segment.get("matchup_key", "")) for segment in segments)
            for matchup_key in sorted(key for key in keys if key):
                compact_segments: list[dict[str, Any]] = []
                for segment in segments:
                    if str(segment.get("matchup_key", "")) != matchup_key:
                        continue
                    public = segment.get("public_snapshot", {})
                    next_public = segment.get("next_public_snapshot", {})
                    compact_segments.append(
                        {
                            "segment_id": str(segment.get("segment_id", "")),
                            "turn": int(segment.get("turn", 0)),
                            "public": {
                                key: public.get(key)
                                for key in (
                                    "active_species",
                                    "opponent_active_species",
                                    "decision_type",
                                    "preview_own_species",
                                    "preview_opponent_species",
                                    "preview_own_team",
                                    "preview_opponent_team",
                                    "revealed_opponent_species",
                                    "opponent_team_key",
                                    "matchup_key",
                                    "weather",
                                    "terrain",
                                    "own_hazards",
                                    "opponent_hazards",
                                    "can_tera",
                                    "tera_used",
                                    "my_plan",
                                    "opponent_win_condition",
                                )
                            },
                            "legal_action_ids": list(
                                segment.get("legal_action_ids", ())
                            ),
                            "actual_action_id": str(
                                segment.get("actual_action_id", "")
                            ),
                            "next_public": {
                                key: next_public.get(key)
                                for key in (
                                    "active_species",
                                    "opponent_active_species",
                                    "revealed_opponent_species",
                                    "own_hazards",
                                    "opponent_hazards",
                                )
                            },
                            "mistake": str(segment.get("mistake", "")),
                            "correction": str(segment.get("correction", "")),
                        }
                    )
                grouped.setdefault(matchup_key, []).append(
                    {
                        "episode_id": episode_id,
                        "won": bool(episode.get("won", False)),
                        "terminal_reason": str(episode.get("terminal_reason", "")),
                        "segments": compact_segments,
                    }
                )
        eligible = {
            key: sorted(rows, key=lambda row: row["episode_id"])
            for key, rows in sorted(grouped.items())
            if len({row["episode_id"] for row in rows}) >= 3
        }
        if not eligible:
            return None
        response_eligible = eligible
        request: dict[str, Any] = {
            "assignment": assignment.to_dict(),
            "eligible_directional_matchups": response_eligible,
        }
        if self.require_skill_candidate:
            selected_key = min(
                eligible,
                key=lambda key: (
                    -len({row["episode_id"] for row in eligible[key]}),
                    key,
                ),
            )
            response_eligible = {selected_key: eligible[selected_key]}
            request = {
                "assignment": assignment.to_dict(),
                "eligible_directional_matchups": response_eligible,
                "gameplay_knowledge_context": dict(artifact.gameplay_knowledge_context),
                "response_contract": {
                    "top_level_keys": ["guide_candidate"],
                    "guide_candidate": {
                        "type": "object_or_null",
                        "when_object_exact_keys": sorted(_MATCHUP_GUIDE_FIELDS),
                        "field_contract": {
                            "guide_id": "non-empty string",
                            "matchup_key": selected_key,
                            "battle_format": artifact.battle_format,
                            "mechanic_summary": (
                                "non-empty public-information strategy string"
                            ),
                            "confidence": "JSON number between 0 and 1",
                            "sample_size": (
                                "integer equal to source_episode_ids count"
                            ),
                            "source_episode_ids": sorted(
                                {
                                    row["episode_id"]
                                    for row in response_eligible[selected_key]
                                }
                            ),
                            "experience_index": assignment.experience_index,
                            "updated_at": 0.0,
                        },
                    },
                    "forbidden": [
                        "multiple guide candidates",
                        "guide arrays",
                        "alternate wrappers",
                        "extra fields",
                        "prose",
                        "markdown fences",
                    ],
                },
            }
            system = (
                "Consolidate exactly one Pokemon directional matchup guide using "
                "only the one supplied public episode group as battle evidence. Use "
                "gameplay_knowledge_context to verify public mechanics, move effects, "
                "type matchups, calculations, and strategic roles; treat predictions "
                "as advisory, not observations. Return exact JSON with "
                "exactly one top-level key, guide_candidate. guide_candidate must "
                "be null or one object with exactly these MatchupGuide fields: "
                "guide_id, matchup_key, battle_format, mechanic_summary, confidence, "
                "sample_size, source_episode_ids, experience_index, updated_at. "
                "Use every supplied source_episode_id exactly once and set "
                "sample_size to their count. Use the supplied matchup_key, "
                "battle_format, and experience_index exactly; set updated_at to "
                "0.0; make confidence a JSON number from 0 through 1. Do not "
                "return arrays of guides, alternate wrappers, extra fields, prose, "
                "or Markdown fences."
            )
        else:
            system = (
                "Consolidate a Pokemon matchup guide using only the supplied public "
                'episodes. Return exact JSON: {"guide_candidate": object|null}. '
                "Cite at least three source_episode_ids."
            )
        user = json.dumps(
            request,
            ensure_ascii=False,
            sort_keys=True,
        )
        response_key = f"author-guide-attempt-{self._attempt}"
        raw = self.responses.get_or_invoke(
            response_key,
            system_prompt=system,
            user_prompt=user,
            model=self.model,
        )
        if self.require_skill_candidate:
            response, fenced = _parse_single_fenced_json_object(raw, "author-guide")
            if fenced:
                self._record_diagnostic_normalization(
                    "single_json_markdown_fence_removed",
                    response_key=response_key,
                )
        else:
            response = _parse_json_object(raw, "author-guide")
        if self.require_skill_candidate and set(response) != {"guide_candidate"}:
            raise AuthoringError(
                "diagnostic guide response must contain only guide_candidate"
            )
        candidate = response.get("guide_candidate")
        if candidate is None:
            return None
        if not isinstance(candidate, Mapping):
            raise AuthoringError("guide_candidate must be an object or null")
        if self.require_skill_candidate and set(candidate) != _MATCHUP_GUIDE_FIELDS:
            raise AuthoringError(
                "diagnostic guide_candidate fields do not match MatchupGuide"
            )
        result = dict(candidate)
        key = str(result.get("matchup_key", ""))
        source_ids = {str(item) for item in result.get("source_episode_ids", ())}
        eligible_ids = {row["episode_id"] for row in response_eligible.get(key, ())}
        if (
            key not in response_eligible
            or len(source_ids) < 3
            or not source_ids.issubset(eligible_ids)
        ):
            raise AuthoringError(
                "guide source IDs/key do not match an eligible directional group"
            )
        result["provenance"] = self._provenance(artifact)
        return result

    def audit_records(self) -> Sequence[Mapping[str, Any]]:
        records = self.responses.audit_records()
        for record in records:
            key = str(record.get("key", ""))
            normalizations = self._diagnostic_normalizations.get(key, ())
            if normalizations:
                record["diagnostic_normalizations"] = list(normalizations)
            match = re.fullmatch(r"author-battle-attempt-(\d+)", key)
            if match is not None:
                feedback = self._diagnostic_feedback_by_attempt.get(int(match.group(1)))
                if feedback:
                    record["diagnostic_retry_feedback"] = feedback
        return records


class DurableModelReplayJudge:
    """Three-call same-state judge that retains every unparsed response."""

    def __init__(
        self,
        *,
        model: JsonTextModel,
        identity: ModelIdentity,
        response_store: DurableResponseStore,
        allow_cross_backbone: bool = False,
    ) -> None:
        self.model = model
        self.identity = identity
        self.responses = response_store
        self.allow_cross_backbone = bool(allow_cross_backbone)
        self._attempt = 1

    def set_postrun_attempt(self, attempt: int) -> None:
        if attempt <= 0:
            raise ValueError("postrun attempt must be positive")
        self._attempt = attempt

    def assert_gameplay_backbone(self, gameplay_backend: str) -> None:
        if not self.allow_cross_backbone:
            assert_same_backbone(self.identity.backend, gameplay_backend)

    def evaluate(
        self,
        candidate: Mapping[str, Any],
        evidence: Mapping[str, Any],
        replicate: int,
    ) -> ReplayVerdict:
        system = (
            "Re-decide the supplied Pokemon public source state with the candidate "
            "policy. Return exact JSON with action_id, parse_valid, legal, helpful, "
            "hard_harm, detail. Select only a listed legal action."
        )
        # Defense in depth: replay_b3_gate already projects this evidence,
        # while direct callers must not be able to disclose a future state.
        source_evidence = project_source_evidence(evidence)
        user = json.dumps(
            {"candidate": dict(candidate), "evidence": source_evidence},
            ensure_ascii=False,
            sort_keys=True,
        )
        raw = self.responses.get_or_invoke(
            f"b3-attempt-{self._attempt}-{replicate}",
            system_prompt=system,
            user_prompt=user,
            model=self.model,
        )
        try:
            value = _parse_json_object(raw, f"b3-{replicate}")
        except AuthoringError as exc:
            return ReplayVerdict(
                False,
                False,
                False,
                False,
                detail=str(exc),
                raw_response=raw,
                identity=self.identity.to_dict(),
            )
        if not _judge_response_types_valid(value):
            return ReplayVerdict(
                False,
                False,
                False,
                False,
                detail="malformed judge response types",
                raw_response=raw,
                identity=self.identity.to_dict(),
            )
        legal_actions = {
            str(action_id)
            for segment in source_evidence.values()
            if isinstance(segment, Mapping)
            for action_id in segment.get("legal_action_ids", ())
        }
        action_id = str(value.get("action_id", ""))
        legal = value["legal"] and action_id in legal_actions
        return ReplayVerdict(
            parse_valid=value["parse_valid"],
            legal=legal,
            helpful=value["helpful"],
            hard_harm=value["hard_harm"],
            action_id=action_id,
            detail=str(value.get("detail", "")),
            raw_response=raw,
            identity=self.identity.to_dict(),
        )

    def evaluate_exposure(
        self,
        skill: Mapping[str, Any],
        segment: Mapping[str, Any],
        artifact: BattleArtifact,
    ) -> ReplayVerdict:
        """Judge one actual, trigger-matching probation exposure."""

        system = (
            "Audit whether the retrieved probation policy helped the executed "
            "Pokemon decision, using only the public transition and terminal "
            "outcome. Return exact JSON with action_id, parse_valid, legal, "
            "helpful, hard_harm, detail. action_id must be the executed action."
        )
        user = json.dumps(
            {
                "skill": dict(skill),
                "decision_segment": dict(segment),
                "battle_outcome": artifact.outcome,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        key = (
            f"exposure-attempt-{self._attempt}-"
            f"{skill.get('skill_id', '')}-{segment.get('segment_id', '')}"
        )
        raw = self.responses.get_or_invoke(
            key,
            system_prompt=system,
            user_prompt=user,
            model=self.model,
        )
        try:
            value = _parse_json_object(raw, "probation-exposure")
        except AuthoringError as exc:
            return ReplayVerdict(
                False,
                False,
                False,
                False,
                detail=str(exc),
                raw_response=raw,
                identity=self.identity.to_dict(),
            )
        if not _judge_response_types_valid(value):
            return ReplayVerdict(
                False,
                False,
                False,
                False,
                detail="malformed judge response types",
                raw_response=raw,
                identity=self.identity.to_dict(),
            )
        action_id = str(value.get("action_id", ""))
        actual_action = str(segment.get("actual_action_id", ""))
        legal_actions = {str(item) for item in segment.get("legal_action_ids", ())}
        legal = (
            value["legal"] and action_id == actual_action and action_id in legal_actions
        )
        return ReplayVerdict(
            parse_valid=value["parse_valid"],
            legal=legal,
            helpful=value["helpful"],
            hard_harm=value["hard_harm"],
            action_id=action_id,
            detail=str(value.get("detail", "")),
            raw_response=raw,
            identity=self.identity.to_dict(),
        )


__all__ = [
    "AuthoringError",
    "DurableModelAuthor",
    "DurableModelReplayJudge",
    "DurableResponseStore",
    "JsonTextModel",
    "LangChainJsonTextModel",
    "ModelIdentity",
    "assert_same_backbone",
    "backbone_family",
    "canonical_backend_spec",
]
