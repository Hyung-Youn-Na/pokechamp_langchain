"""N=1 subprocess battle-runner contract for evolution assignments."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from ..evaluation import (
    REGISTERED_LLM_BACKEND,
    REGISTERED_LLM_ENDPOINT_MODE,
    REGISTERED_LLM_PROVIDER_MODEL,
)
from ..keys import (
    action_to_id,
    json_source_action_id,
    normalize_species,
    preview_response_supports_order,
)
from .artifacts import fsync_directory, read_json
from .models import Assignment, BattleArtifact, RunnerPaths
from .snapshots import SnapshotRepository


class RunnerError(RuntimeError):
    pass


class PreActionTransportError(RunnerError):
    pass


class BattleStartedWithoutResultError(RunnerError):
    pass


class RunnerContractError(RunnerError):
    pass


class BattleRunner(Protocol):
    def run(self, assignment: Assignment, paths: RunnerPaths) -> BattleArtifact:
        pass


@dataclass(frozen=True, slots=True)
class SubprocessRunnerConfig:
    snapshot_root: Path
    team_manifest: Path
    script: Path = Path("scripts/battles/local_1v1_langchain.py")
    python: str = sys.executable
    cwd: Path = Path(".")
    timeout_seconds: int = 4 * 60 * 60
    memory_layers: str = "both"
    base_args: tuple[str, ...] = ()
    showdown_port: int | None = None


class SubprocessBattleRunner:
    """Launch one battle and consume runner-owned lifecycle/result artifacts."""

    _RESERVED = frozenset(
        {
            "--N",
            "--team_mode",
            "--team_manifest",
            "--team_offset",
            "--seed",
            "--log_dir",
            "--memory_mode",
            "--memory_layers",
            "--memory_store",
            "--memory_snapshot",
            "--memory_experience_index",
            "--assignment_id",
            "--result_path",
            "--lifecycle_path",
        }
    )

    def __init__(self, config: SubprocessRunnerConfig) -> None:
        self.config = config
        self.snapshots = SnapshotRepository(config.snapshot_root)
        overlap = self._RESERVED & {
            str(token).split("=", 1)[0] for token in config.base_args
        }
        if overlap:
            raise ValueError(
                f"base_args contains orchestrator-owned flags: {sorted(overlap)}"
            )
        if config.memory_layers not in {"none", "l4", "l5", "both"}:
            raise ValueError("invalid memory_layers")
        if config.showdown_port is not None and not (
            isinstance(config.showdown_port, int)
            and not isinstance(config.showdown_port, bool)
            and 1 <= config.showdown_port <= 65535
        ):
            raise ValueError("invalid showdown_port")

    def build_command(self, assignment: Assignment, paths: RunnerPaths) -> list[str]:
        parent = self.snapshots.open(assignment.parent_hash)
        manifest = (
            Path(assignment.manifest_path)
            if assignment.manifest_path
            else self.config.team_manifest
        )
        return [
            self.config.python,
            str(self.config.script),
            *self.config.base_args,
            "--N",
            "1",
            "--team_mode",
            "fixed",
            "--team_manifest",
            str(manifest),
            "--team_offset",
            str(assignment.team_offset),
            "--seed",
            str(assignment.seed),
            "--log_dir",
            str(paths.log_dir),
            "--memory_mode",
            "read_only",
            "--memory_layers",
            self.config.memory_layers,
            "--memory_store",
            str(self.config.snapshot_root),
            "--memory_snapshot",
            parent.snapshot_hash,
            "--memory_experience_index",
            str(assignment.experience_index),
            "--assignment_id",
            assignment.assignment_id,
            "--result_path",
            str(paths.result_path),
            "--lifecycle_path",
            str(paths.lifecycle_path),
        ]

    @staticmethod
    def lifecycle_events(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        events: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as stream:
            for line_number, raw in enumerate(stream, start=1):
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise RunnerContractError(
                        f"invalid lifecycle JSON at {path}:{line_number}: {exc}"
                    ) from exc
                if not isinstance(value, dict) or not value.get("event_type"):
                    raise RunnerContractError(
                        f"invalid lifecycle event at {path}:{line_number}"
                    )
                events.append(value)
        return events

    @classmethod
    def battle_started(cls, path: Path, assignment: Assignment | None = None) -> bool:
        events = cls.lifecycle_events(path)
        if assignment is not None:
            wrong = [
                event
                for event in events
                if event.get("assignment_id") != assignment.assignment_id
            ]
            if wrong:
                raise RunnerContractError("lifecycle assignment mismatch")
        return any(event.get("event_type") == "battle_started" for event in events)

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def _artifact_path(
        cls,
        value: Any,
        *,
        label: str,
        expected: Path,
    ) -> Path:
        path = cls._optional_artifact_path(
            value,
            label=label,
            expected=expected,
            required=True,
        )
        assert path is not None
        return path

    @classmethod
    def _optional_artifact_path(
        cls,
        value: Any,
        *,
        label: str,
        expected: Path,
        required: bool,
    ) -> Path | None:
        if not isinstance(value, Mapping):
            raise RunnerContractError(f"missing {label} artifact descriptor")
        raw_path = value.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise RunnerContractError(f"{label} descriptor has no path")
        path = Path(raw_path)
        if path.resolve(strict=False) != expected.resolve(strict=False):
            raise RunnerContractError(f"{label} path escapes assignment log dir")
        exists = value.get("exists")
        if type(exists) is not bool:
            raise RunnerContractError(f"{label} descriptor exists is malformed")
        if not exists:
            if value.get("bytes") != 0 or value.get("sha256") is not None:
                raise RunnerContractError(f"{label} absent descriptor is malformed")
            if path.exists() or path.is_symlink():
                raise RunnerContractError(f"{label} descriptor says absent")
            if required:
                raise RunnerContractError(f"{label} was not durably recorded")
            return None
        try:
            if path.resolve(strict=True) != expected.resolve(strict=True):
                raise RunnerContractError(f"{label} path escapes assignment log dir")
        except FileNotFoundError as exc:
            raise RunnerContractError(f"missing {label}: {path}") from exc
        if not path.is_file() or path.is_symlink():
            raise RunnerContractError(f"invalid {label}: {path}")
        if type(value.get("bytes")) is not int or value["bytes"] < 0:
            raise RunnerContractError(f"{label} byte count is malformed")
        if value.get("bytes") != path.stat().st_size:
            raise RunnerContractError(f"{label} size mismatch")
        digest = value.get("sha256")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or digest != cls._sha256(path)
        ):
            raise RunnerContractError(f"{label} digest mismatch")
        return path

    @staticmethod
    def _read_jsonl_strict(path: Path) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as stream:
            for line_number, raw in enumerate(stream, start=1):
                if not raw.strip():
                    continue
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise RunnerContractError(
                        f"invalid JSONL at {path}:{line_number}"
                    ) from exc
                if not isinstance(value, dict):
                    raise RunnerContractError(
                        f"non-object JSONL row at {path}:{line_number}"
                    )
                rows.append(value)
        return rows

    @staticmethod
    def _normalise_hash(value: Any) -> str:
        if not isinstance(value, str):
            raise RunnerContractError("SHA-256 digest must be a string")
        digest = value.removeprefix("sha256:")
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise RunnerContractError(f"invalid SHA-256 digest: {value!r}")
        return digest

    @staticmethod
    def _exact_int(value: Any, label: str) -> int:
        if type(value) is not int:
            raise RunnerContractError(f"{label} must be an integer")
        return value

    @staticmethod
    def _string_ids(value: Any, label: str) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)) or any(
            not isinstance(item, str) or not item for item in value
        ):
            raise RunnerContractError(f"{label} must be an array of nonempty strings")
        return tuple(value)

    @staticmethod
    def _decision_identity(row: Mapping[str, Any]) -> tuple[str, int, int] | None:
        tag = row.get("battle_tag")
        turn = row.get("turn")
        index = row.get("decision_index")
        if (
            not isinstance(tag, str)
            or not tag
            or type(turn) is not int
            or turn < 0
            or type(index) is not int
            or index < 0
        ):
            return None
        return tag, turn, index

    @staticmethod
    def _is_deterministic_decision(row: Mapping[str, Any]) -> bool:
        if row.get("fallback_reason") not in {
            "forced_single_switch",
            "single_legal_move",
            "single_legal_action",
        }:
            return False
        if row.get("legal_action_count") != 1 or row.get("legal") is not True:
            return False
        if row.get("parse_valid") is not True or row.get("fallback_used") is not False:
            return False
        actual = row.get("actual_action_id")
        if (
            not isinstance(actual, str)
            or not actual
            or row.get("proposed_action_id") != actual
        ):
            return False
        fingerprint = row.get("snapshot_fingerprint")
        prompt_hash = row.get("prompt_hash")
        if not isinstance(fingerprint, str) or not isinstance(prompt_hash, str):
            return False
        expected = hashlib.sha256(
            ("deterministic-single-action-v1\0" + fingerprint + "\0" + actual).encode(
                "utf-8"
            )
        ).hexdigest()
        return prompt_hash == expected

    @staticmethod
    def _lead_roster_from_preview_prompt(user_prompt: str) -> tuple[str, ...] | None:
        own_marker = "Your Team (choose the best lead):"
        opponent_marker = "Opponent's Team (species/types only - moves/items unknown):"
        start = user_prompt.rfind(own_marker)
        if start < 0:
            return None
        start += len(own_marker)
        end = user_prompt.find(opponent_marker, start)
        if end < 0:
            return None
        indexed_species: dict[str, str] = {}
        for raw_line in user_prompt[start:end].splitlines():
            line = raw_line.strip()
            if (
                len(line) < 4
                or line[0] not in "123456"
                or not line.startswith(f"{line[0]}. ")
            ):
                continue
            species, separator, _details = line[3:].partition(" (")
            canonical = normalize_species(species) if separator else ""
            if not canonical or line[0] in indexed_species:
                return None
            indexed_species[line[0]] = canonical
        if set(indexed_species) != set("123456"):
            return None
        return tuple(indexed_species[str(index)] for index in range(1, 7))

    @classmethod
    def _lead_action_from_preview_prompt(
        cls, user_prompt: str, order: Any
    ) -> str | None:
        if not isinstance(order, str) or len(order) != 6 or set(order) != set("123456"):
            return None
        roster = cls._lead_roster_from_preview_prompt(user_prompt)
        if roster is None:
            return None
        return f"lead:{roster[int(order[0]) - 1]}"

    @classmethod
    def _validate_preview_memory_decision(
        cls,
        *,
        preview: Mapping[str, Any],
        lead_decision: Mapping[str, Any],
        config: Mapping[str, Any],
    ) -> None:
        system_prompt = preview.get("system_prompt")
        user_prompt = preview.get("user_prompt")
        if (
            not isinstance(system_prompt, str)
            or not system_prompt
            or not isinstance(user_prompt, str)
            or not user_prompt
        ):
            raise RunnerContractError("preview system/user prompt is incomplete")
        expected_prompt_hash = hashlib.sha256(
            "\n\0\n".join((system_prompt, user_prompt)).encode("utf-8")
        ).hexdigest()
        memory_decision = preview.get("memory_decision")
        if not isinstance(memory_decision, Mapping):
            raise RunnerContractError("preview memory decision is missing")
        snapshot = lead_decision.get("snapshot")
        if not isinstance(snapshot, Mapping) or not isinstance(
            snapshot.get("available_actions"), list
        ):
            raise RunnerContractError("preview lead snapshot is malformed")
        legal_action_ids = snapshot["available_actions"]
        prompt_roster = cls._lead_roster_from_preview_prompt(user_prompt)
        snapshot_roster = snapshot.get("preview_own_species")
        if (
            prompt_roster is None
            or not isinstance(snapshot_roster, list)
            or prompt_roster
            != tuple(normalize_species(species) for species in snapshot_roster)
        ):
            raise RunnerContractError("preview roster cross-check failed")
        exact_fields = {
            "snapshot_id": lead_decision.get("snapshot_id"),
            "snapshot_fingerprint": lead_decision.get("snapshot_fingerprint"),
            "decision_type": "lead",
            "proposed_action_id": lead_decision.get("proposed_action_id"),
            "actual_action_id": lead_decision.get("actual_action_id"),
            "legal_action_ids": legal_action_ids,
        }
        if any(
            memory_decision.get(field) != expected
            for field, expected in exact_fields.items()
        ):
            raise RunnerContractError("preview memory decision cross-check failed")
        if (
            lead_decision.get("decision_type") != "lead"
            or lead_decision.get("prompt_hash") != expected_prompt_hash
            or memory_decision.get("prompt_hash") != expected_prompt_hash
        ):
            raise RunnerContractError("preview prompt hash cross-check failed")
        actual_action = lead_decision.get("actual_action_id")
        if (
            not isinstance(actual_action, str)
            or not actual_action.startswith("lead:")
            or actual_action != lead_decision.get("proposed_action_id")
            or actual_action not in legal_action_ids
            or any(
                not isinstance(action_id, str) or not action_id.startswith("lead:")
                for action_id in legal_action_ids
            )
        ):
            raise RunnerContractError("preview lead action cross-check failed")
        if (
            cls._lead_action_from_preview_prompt(user_prompt, preview.get("order"))
            != actual_action
        ):
            raise RunnerContractError("preview final order cross-check failed")
        if not preview_response_supports_order(preview, len(prompt_roster)):
            raise RunnerContractError("preview lead action is absent from LLM response")
        memory_telemetry = memory_decision.get("memory_telemetry")
        if not isinstance(memory_telemetry, Mapping):
            raise RunnerContractError("preview memory context is missing")
        telemetry_fields = {
            "snapshot_id": lead_decision.get("snapshot_id"),
            "decision_type": "lead",
            "mode": config.get("memory_mode"),
            "layers": config.get("memory_layers"),
            "injected": config.get("memory_mode") == "read_only",
            "estimated_tokens": lead_decision.get("estimated_tokens"),
            "skill_ids": lead_decision.get("retrieved_skill_ids"),
            "episode_ids": lead_decision.get("retrieved_episode_ids"),
            "guide_id": lead_decision.get("guide_id"),
            "failopen": lead_decision.get("failopen"),
            "l4_episode_count": len(lead_decision.get("retrieved_episode_ids") or ()),
            "l5_skill_count": len(lead_decision.get("retrieved_skill_ids") or ()),
            "guide_hit": lead_decision.get("guide_id") is not None,
        }
        if any(
            memory_telemetry.get(field) != expected
            for field, expected in telemetry_fields.items()
        ):
            raise RunnerContractError("preview memory context cross-check failed")
        retrieved_tokens = memory_telemetry.get("retrieved_estimated_tokens")
        estimated_tokens = memory_telemetry.get("estimated_tokens")
        if (
            type(retrieved_tokens) is not int
            or retrieved_tokens < 0
            or type(estimated_tokens) is not int
            or estimated_tokens < 0
            or retrieved_tokens < estimated_tokens
        ):
            raise RunnerContractError("preview memory token context is malformed")

    @classmethod
    def _validate_prompt_telemetry(
        cls,
        *,
        artifacts: Mapping[str, Any],
        config: Mapping[str, Any],
        battle: Mapping[str, Any],
        battle_tag: str,
        decision_rows: list[dict[str, Any]],
        log_dir: Path,
    ) -> dict[str, Any]:
        claimed_log_dir = artifacts.get("log_dir")
        if not isinstance(claimed_log_dir, str) or Path(claimed_log_dir).resolve(
            strict=False
        ) != log_dir.resolve(strict=False):
            raise RunnerContractError("result artifact log_dir mismatch")

        decisions = {
            identity: row
            for row in decision_rows
            if (identity := cls._decision_identity(row)) is not None
        }
        if len(decisions) != len(decision_rows):
            raise RunnerContractError("decision telemetry identity is malformed")
        nondeterministic = {
            identity: row
            for identity, row in decisions.items()
            if not cls._is_deterministic_decision(row)
        }
        lead_decisions = {
            identity: row
            for identity, row in decisions.items()
            if row.get("decision_type") == "lead"
        }
        in_turn_nondeterministic = {
            identity: row
            for identity, row in nondeterministic.items()
            if row.get("decision_type") != "lead"
        }
        in_turn_decisions = {
            identity: row
            for identity, row in decisions.items()
            if row.get("decision_type") != "lead"
        }
        expected_fallbacks = sum(
            decision.get("fallback_used") is True
            for decision in in_turn_decisions.values()
        )
        fallback_counters = tuple(
            cls._exact_int(battle.get(field), f"battle {field}")
            for field in ("json_parse_failures", "action_fallbacks")
        )
        if any(value < 0 for value in fallback_counters):
            raise RunnerContractError("battle fallback counters cannot be negative")
        if fallback_counters != (expected_fallbacks, expected_fallbacks):
            raise RunnerContractError(
                "battle fallback counters differ from decision telemetry"
            )
        call_semantics = battle.get("llm_call_count_semantics")
        config_call_semantics = config.get("llm_call_count_semantics")
        if call_semantics not in (None, "provider_attempts_v2"):
            raise RunnerContractError("unknown LLM call count semantics")
        if config_call_semantics != call_semantics:
            raise RunnerContractError("LLM call count semantics mismatch")
        provider_attempts_v2 = call_semantics == "provider_attempts_v2"
        graph_fallbacks = {
            identity
            for identity, decision in in_turn_nondeterministic.items()
            if decision.get("fallback_reason") == "graph_invocation_error"
        }
        graph_error_value = battle.get("graph_invocation_errors", 0)
        graph_error_count = cls._exact_int(
            graph_error_value, "battle graph_invocation_errors"
        )
        if graph_error_count < 0 or graph_error_count != len(graph_fallbacks):
            raise RunnerContractError(
                "battle graph invocation counter differs from decision telemetry"
            )
        preview_memory_enabled = config.get("preview_memory_enabled") is True
        if len(lead_decisions) != int(preview_memory_enabled):
            raise RunnerContractError(
                "preview lead decision telemetry cardinality mismatch"
            )

        in_turn_calls = cls._exact_int(battle.get("llm_calls"), "LLM call count")
        if in_turn_calls < 0:
            raise RunnerContractError("LLM call count cannot be negative")
        llm_path = cls._optional_artifact_path(
            artifacts.get("langgraph_llm_log"),
            label="langgraph_llm_log",
            expected=log_dir / "langgraph_llm_log.jsonl",
            required=in_turn_calls > 0,
        )
        llm_rows = cls._read_jsonl_strict(llm_path) if llm_path is not None else []

        by_identity: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
        successful_by_identity: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
        call_ids: set[tuple[tuple[str, int, int], int]] = set()
        legacy_unindexed_error_identities: set[tuple[str, int, int]] = set()
        expected_tools: dict[tuple[str, int, int, str], Mapping[str, Any]] = {}
        seen_tool_call_ids: set[str] = set()
        for row in llm_rows:
            identity = cls._decision_identity(row)
            if identity is None or identity not in in_turn_nondeterministic:
                raise RunnerContractError("LLM telemetry decision identity mismatch")

            status = row.get("llm_call_status")
            if status is None and not provider_attempts_v2:
                status = "error" if "error" in row else "success"
            if status not in {"success", "error"}:
                raise RunnerContractError("LLM call status is malformed")
            has_error = isinstance(row.get("error"), str) and bool(row.get("error"))
            has_error_type = isinstance(row.get("error_type"), str) and bool(
                row.get("error_type")
            )
            if status == "error" and (not has_error or not has_error_type):
                raise RunnerContractError("LLM error telemetry is incomplete")
            if status == "success" and (has_error or has_error_type):
                raise RunnerContractError("LLM success telemetry contains an error")

            call_index_value = row.get("llm_call_in_turn")
            if status == "error" and call_index_value is None:
                if (
                    provider_attempts_v2
                    or identity in legacy_unindexed_error_identities
                ):
                    raise RunnerContractError("LLM error call identity is missing")
                legacy_unindexed_error_identities.add(identity)
            else:
                call_index = cls._exact_int(call_index_value, "LLM call-in-turn index")
                llm_call_key = (identity, call_index)
                if call_index <= 0 or llm_call_key in call_ids:
                    raise RunnerContractError("duplicate/invalid LLM call identity")
                call_ids.add(llm_call_key)

            by_identity.setdefault(identity, []).append(row)
            system_prompt = row.get("system_prompt")
            user_prompt = row.get("user_prompt")
            prompt_is_durable = (
                isinstance(system_prompt, str)
                and isinstance(user_prompt, str)
                and bool(system_prompt or user_prompt)
            )
            if not prompt_is_durable:
                prompts_text = row.get("prompts_text")
                messages_full = row.get("messages_full")
                prompt_is_durable = (
                    isinstance(prompts_text, list)
                    and any(
                        isinstance(prompt, str) and prompt for prompt in prompts_text
                    )
                ) or (
                    isinstance(messages_full, list)
                    and any(
                        isinstance(message, Mapping)
                        and isinstance(message.get("content"), str)
                        and bool(message.get("content"))
                        for message in messages_full
                    )
                )
            if not prompt_is_durable:
                raise RunnerContractError("LLM prompt telemetry is incomplete")

            if status == "error":
                if identity not in graph_fallbacks:
                    raise RunnerContractError(
                        "LLM error telemetry has no graph fallback decision"
                    )
                continue

            response = row.get("llm_response")
            if not isinstance(response, str):
                raise RunnerContractError("LLM response telemetry is incomplete")
            successful_by_identity.setdefault(identity, []).append(row)
            provider = row.get("provider_metadata")
            if (
                not isinstance(provider, Mapping)
                or provider.get("provider_model") != REGISTERED_LLM_PROVIDER_MODEL
                or provider.get("endpoint_mode") != REGISTERED_LLM_ENDPOINT_MODE
            ):
                raise RunnerContractError("LLM provider telemetry mismatch")
            tool_calls = row.get("tool_calls")
            if tool_calls is not None and not isinstance(tool_calls, list):
                raise RunnerContractError("LLM tool_calls telemetry is malformed")
            for call in tool_calls or ():
                if (
                    not isinstance(call, Mapping)
                    or not isinstance(call.get("id"), str)
                    or not call.get("id")
                    or call.get("id") in seen_tool_call_ids
                    or not isinstance(call.get("name"), str)
                    or not call.get("name")
                    or not isinstance(call.get("args"), Mapping)
                ):
                    raise RunnerContractError("LLM tool call is malformed")
                tool_call_id = str(call["id"])
                seen_tool_call_ids.add(tool_call_id)
                expected_tools[(*identity, tool_call_id)] = call

        if provider_attempts_v2:
            observed_calls = len(llm_rows)
        else:
            # Historical callbacks did not index provider errors, while the
            # player counted only graph states that returned successfully.
            # This narrowly supports immutable pre-v2 artifacts such as A33:
            # completed calls inside a failed graph were logged but omitted
            # from the battle counter.
            observed_calls = sum(
                len(rows)
                for identity, rows in successful_by_identity.items()
                if identity not in graph_fallbacks
            )
        if observed_calls != in_turn_calls:
            raise RunnerContractError("LangGraph prompt telemetry cardinality mismatch")

        for identity, decision in in_turn_nondeterministic.items():
            joined = by_identity.get(identity, ())
            if not joined:
                raise RunnerContractError("decision has no durable original prompt")
            prompt_hash = decision.get("prompt_hash")
            if (
                not isinstance(prompt_hash, str)
                or len(prompt_hash) != 64
                or any(character not in "0123456789abcdef" for character in prompt_hash)
            ):
                raise RunnerContractError("decision prompt hash is malformed")
            if (
                not decision.get("raw_action")
                and not decision.get("action_chosen")
                and decision.get("fallback_used") is not True
            ):
                raise RunnerContractError("decision raw action telemetry is missing")
            proposed = decision.get("proposed_action_id")
            raw_action = decision.get("raw_action")
            source_response = decision.get("action_source_response")
            parse_mode = decision.get("action_parse_mode")
            if not isinstance(source_response, str) or not isinstance(parse_mode, str):
                raise RunnerContractError(
                    "decision action source telemetry is malformed"
                )
            durable_responses = {
                str(row.get("llm_response", ""))
                for row in successful_by_identity.get(identity, ())
            }
            if parse_mode in {"json", "prose"}:
                if not source_response or source_response not in durable_responses:
                    raise RunnerContractError(
                        "selected action source is absent from LLM telemetry"
                    )
            elif parse_mode or source_response:
                raise RunnerContractError("decision action source mode is invalid")

            if parse_mode == "json":
                raw_action_id = action_to_id(raw_action)
                if (
                    not isinstance(proposed, str)
                    or not proposed
                    or decision.get("parse_valid") is not True
                    or json_source_action_id(source_response) != proposed
                    or raw_action_id != proposed
                ):
                    raise RunnerContractError(
                        "JSON action source differs from proposed/raw action"
                    )
            elif parse_mode == "prose":
                snapshot = decision.get("snapshot")
                available_actions = (
                    snapshot.get("available_actions", ())
                    if isinstance(snapshot, Mapping)
                    else ()
                )
                actual_action = decision.get("actual_action_id")
                if (
                    proposed is not None
                    or raw_action is not None
                    or decision.get("action_chosen") is not None
                    or decision.get("parse_valid") is not False
                    or decision.get("legal") is not True
                    or decision.get("fallback_used") is not True
                    or decision.get("fallback_reason") != "prose_action_fallback"
                    or actual_action not in available_actions
                ):
                    raise RunnerContractError(
                        "prose action fallback telemetry mismatch"
                    )
            elif (
                proposed is not None
                or raw_action is not None
                or decision.get("action_chosen") is not None
                or decision.get("parse_valid") is not False
                or decision.get("fallback_used") is not True
            ):
                raise RunnerContractError("source-free fallback telemetry mismatch")

        tool_path = cls._optional_artifact_path(
            artifacts.get("langgraph_tool_log"),
            label="langgraph_tool_log",
            expected=log_dir / "langgraph_tool_log.jsonl",
            required=bool(expected_tools),
        )
        tool_rows = cls._read_jsonl_strict(tool_path) if tool_path is not None else []
        disposition_budget = {
            "executed": True,
            "no_data": False,
            "duplicate": False,
            "unknown_tool": False,
            "budget_exceeded": False,
            "execution_error": False,
        }
        observed_tools: dict[tuple[str, int, int, str], Mapping[str, Any]] = {}
        for row in tool_rows:
            if row.get("schema") != "pokechamp-langgraph-tool-resolution-v1":
                raise RunnerContractError("tool resolution schema mismatch")
            identity = cls._decision_identity(row)
            if identity is None or identity not in in_turn_nondeterministic:
                raise RunnerContractError("tool telemetry decision identity mismatch")
            call = row.get("tool_call")
            if not isinstance(call, Mapping):
                raise RunnerContractError("tool resolution call is malformed")
            resolution_call_id = call.get("id")
            name = call.get("tool")
            args = call.get("args")
            if (
                not isinstance(resolution_call_id, str)
                or not resolution_call_id
                or not isinstance(name, str)
                or not name
                or not isinstance(args, Mapping)
            ):
                raise RunnerContractError("tool resolution call is malformed")
            tool_key = (*identity, resolution_call_id)
            expected = expected_tools.get(tool_key)
            if tool_key in observed_tools:
                raise RunnerContractError("duplicate tool resolution identity")
            if (
                expected is None
                or expected.get("name") != name
                or expected.get("args") != args
            ):
                raise RunnerContractError("tool resolution differs from LLM call")
            disposition = row.get("disposition")
            counts_toward_budget = row.get("counts_toward_budget")
            if (
                not isinstance(row.get("tool_result"), str)
                or not row.get("tool_result")
                or disposition not in disposition_budget
                or type(counts_toward_budget) is not bool
                or counts_toward_budget != disposition_budget.get(disposition)
            ):
                raise RunnerContractError("tool resolution telemetry is malformed")
            observed_tools[tool_key] = row
        if set(observed_tools) != set(expected_tools):
            raise RunnerContractError("tool telemetry cardinality mismatch")

        preview_required = config.get("enable_llm_lead_selection") is True
        preview_path = cls._optional_artifact_path(
            artifacts.get("preview_llm_log"),
            label="preview_llm_log",
            expected=log_dir / "preview_llm_log.jsonl",
            required=preview_required,
        )
        preview_rows = (
            cls._read_jsonl_strict(preview_path) if preview_path is not None else []
        )
        if preview_required and len(preview_rows) != 1:
            raise RunnerContractError("preview prompt telemetry cardinality mismatch")
        if len(preview_rows) > 1:
            raise RunnerContractError("duplicate preview prompt telemetry")
        for row in preview_rows:
            retry = battle.get("preview_retry")
            if not isinstance(retry, Mapping):
                raise RunnerContractError("preview retry telemetry is missing")
            attempts = cls._exact_int(
                retry.get("attempt_count"), "preview attempt count"
            )
            usage = row.get("attempt_usage")
            if (
                row.get("battle_tag") != battle_tag
                or row.get("status") != battle.get("preview_status")
                or row.get("attempt_count") != attempts
                or not isinstance(usage, list)
                or len(usage) != attempts
                or usage != retry.get("attempt_usage")
                or not isinstance(row.get("user_prompt"), str)
                or not row.get("user_prompt")
                or not isinstance(row.get("response"), str)
            ):
                raise RunnerContractError("preview prompt telemetry is incomplete")
            for expected_attempt, attempt in enumerate(usage, start=1):
                if (
                    not isinstance(attempt, Mapping)
                    or attempt.get("attempt") != expected_attempt
                ):
                    raise RunnerContractError("preview attempt telemetry is malformed")
                for field in ("prompt_tokens", "completion_tokens"):
                    value = attempt.get(field)
                    if type(value) is not int or value < 0:
                        raise RunnerContractError(
                            "preview token telemetry is malformed"
                        )
                if attempt.get("error_type") is None and (
                    attempt.get("provider_model") != REGISTERED_LLM_PROVIDER_MODEL
                    or attempt.get("endpoint_mode") != REGISTERED_LLM_ENDPOINT_MODE
                ):
                    raise RunnerContractError("preview provider telemetry mismatch")
            if preview_memory_enabled:
                if row.get("status") != "llm_ok":
                    raise RunnerContractError(
                        "preview memory decision requires successful lead selection"
                    )
                cls._validate_preview_memory_decision(
                    preview=row,
                    lead_decision=next(iter(lead_decisions.values())),
                    config=config,
                )
            elif row.get("memory_decision") is not None:
                raise RunnerContractError(
                    "preview memory decision present while marker is disabled"
                )
        if preview_required and (
            battle.get("preview_usage_complete") is not True
            or battle.get("token_accounting_verified") is not True
        ):
            raise RunnerContractError("preview/token telemetry is incomplete")

        return cls._build_gameplay_knowledge_context(
            artifacts=artifacts,
            battle_tag=battle_tag,
            decisions=decisions,
            llm_rows_by_identity=by_identity,
            tool_rows=tool_rows,
            preview_rows=preview_rows,
            provider_attempts_v2=provider_attempts_v2,
        )

    @classmethod
    def _build_gameplay_knowledge_context(
        cls,
        *,
        artifacts: Mapping[str, Any],
        battle_tag: str,
        decisions: Mapping[tuple[str, int, int], Mapping[str, Any]],
        llm_rows_by_identity: Mapping[tuple[str, int, int], list[dict[str, Any]]],
        tool_rows: list[dict[str, Any]],
        preview_rows: list[dict[str, Any]],
        provider_attempts_v2: bool,
    ) -> dict[str, Any]:
        """Build the public knowledge packet supplied to the offline author.

        Prompt/tool telemetry used to be validated and then discarded.  The
        force-active author consequently had less Pokemon knowledge than the
        gameplay model whose decisions it judged.  This packet preserves the
        exact public prompts and resolved tool evidence without exposing
        provider-private thinking metadata.
        """

        tools_by_identity: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
        for row in tool_rows:
            identity = cls._decision_identity(row)
            assert identity is not None
            trust = cls._classify_tool_resolution(row)
            tools_by_identity.setdefault(identity, []).append(
                {
                    "tool_call": dict(row["tool_call"]),
                    "tool_result": str(row["tool_result"]),
                    "disposition": str(row["disposition"]),
                    "counts_toward_budget": bool(row["counts_toward_budget"]),
                    "evidence_trust": trust,
                }
            )

        decision_traces: list[dict[str, Any]] = []
        for identity, decision in sorted(decisions.items()):
            rows = llm_rows_by_identity.get(identity, [])
            prompt_checkpoints: list[dict[str, Any]] = []
            checkpoint_rows = rows[:1]
            if len(rows) > 1:
                checkpoint_rows += rows[-1:]
            seen_prompts: set[str] = set()
            for position, row in zip(("first", "final"), checkpoint_rows):
                checkpoint: dict[str, Any] = {
                    "position": position,
                    "llm_call_in_turn": row.get("llm_call_in_turn"),
                }
                for key in (
                    "system_prompt",
                    "user_prompt",
                    "prompts_text",
                    "messages_full",
                ):
                    if row.get(key) not in (None, "", []):
                        checkpoint[key] = row[key]
                digest = hashlib.sha256(
                    json.dumps(
                        checkpoint,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                if digest not in seen_prompts:
                    seen_prompts.add(digest)
                    prompt_checkpoints.append(checkpoint)

            model_calls: list[dict[str, Any]] = []
            for row in rows:
                status = row.get("llm_call_status")
                if status is None and not provider_attempts_v2:
                    status = "error" if "error" in row else "success"
                call: dict[str, Any] = {
                    "llm_call_in_turn": row.get("llm_call_in_turn"),
                    "status": status,
                }
                for key in ("llm_response", "tool_calls", "error", "error_type"):
                    if key in row and row.get(key) is not None:
                        call[key] = row[key]
                model_calls.append(call)

            turn, decision_index = identity[1], identity[2]
            trace: dict[str, Any] = {
                "segment_id": f"{battle_tag}:{turn}:{decision_index}",
                "turn": turn,
                "decision_index": decision_index,
                "decision_type": str(decision.get("decision_type", "other")),
                "selected_action": {
                    "proposed_action_id": decision.get("proposed_action_id"),
                    "actual_action_id": decision.get("actual_action_id"),
                    "parse_mode": str(decision.get("action_parse_mode", "")),
                    "source_response": str(decision.get("action_source_response", "")),
                },
                "prompt_checkpoints": prompt_checkpoints,
                "model_calls": model_calls,
                "tool_resolutions": tools_by_identity.get(identity, []),
            }
            decision_traces.append(trace)

        preview: dict[str, Any] | None = None
        if preview_rows:
            row = preview_rows[0]
            preview = {
                key: row[key]
                for key in (
                    "status",
                    "order",
                    "system_prompt",
                    "user_prompt",
                    "response",
                    "seed",
                    "critic",
                )
                if key in row and row.get(key) is not None
            }

        source_artifacts: dict[str, Any] = {}
        for key in (
            "langgraph_llm_log",
            "langgraph_tool_log",
            "preview_llm_log",
        ):
            descriptor = artifacts.get(key)
            if isinstance(descriptor, Mapping):
                source_artifacts[key] = {
                    field: descriptor.get(field)
                    for field in ("exists", "sha256", "bytes")
                }

        return {
            "schema": "pokechamp-author-gameplay-knowledge-v1",
            "battle_tag": battle_tag,
            "scope": "public gameplay prompts, model calls, and resolved tools",
            "evidence_policy": {
                "computed_tools": (
                    "Prefer a calculation over unaided model memory only when its "
                    "evidence_trust.authority is validated_calculation. Check its "
                    "attacker/defender direction and scenario assumptions."
                ),
                "advisory_tools": (
                    "Predicted moves, advisory damage scenarios, and strategy "
                    "insights are not observed opponent facts."
                ),
                "citation": (
                    "Use this packet to interpret a source segment, but cite only "
                    "the segment's public evidence paths."
                ),
            },
            "preview": preview,
            "decision_traces": decision_traces,
            "source_artifacts": source_artifacts,
        }

    @staticmethod
    def _classify_tool_resolution(row: Mapping[str, Any]) -> dict[str, Any]:
        """Validate calculator direction before the Author may trust it."""
        call = row.get("tool_call")
        name = call.get("tool") if isinstance(call, Mapping) else None
        if row.get("disposition") != "executed":
            return {"authority": "not_executed"}
        if name != "calculate_damage":
            authority = (
                "advisory"
                if name in {"predict_opponent_moves", "get_strategy_insight"}
                else "recorded_tool_result"
            )
            return {"authority": authority}

        raw_result = row.get("tool_result")
        try:
            result = json.loads(raw_result) if isinstance(raw_result, str) else None
        except json.JSONDecodeError:
            return {"authority": "malformed_result"}
        if not isinstance(result, Mapping):
            return {"authority": "malformed_result"}
        if result.get("schema") != "pokechamp-damage-calculation-v2":
            return {"authority": "legacy_unvalidated_calculation"}
        if result.get("calculation_status") == "error" or result.get("error"):
            return {"authority": "tool_error"}

        args = call.get("args") if isinstance(call, Mapping) else None
        if not isinstance(args, Mapping):
            raise RunnerContractError("damage calculation arguments are malformed")
        expected_attacker_side = args.get("attacker_side", "player")
        expected_defender_side = (
            "opponent" if expected_attacker_side == "player" else "player"
        )
        if (
            expected_attacker_side not in {"player", "opponent"}
            or result.get("calculation_status") != "success"
            or result.get("direction_validated") is not True
            or result.get("attacker_side") != expected_attacker_side
            or result.get("defender_side") != expected_defender_side
        ):
            raise RunnerContractError("damage calculation direction mismatch")

        for arg_name, result_name in (
            ("source_species", "attacker"),
            ("target_species", "defender"),
            ("move_name", "move"),
        ):
            expected_value = args.get(arg_name)
            actual_value = result.get(result_name)
            if expected_value is not None and (
                not isinstance(expected_value, str)
                or not isinstance(actual_value, str)
                or normalize_species(expected_value) != normalize_species(actual_value)
            ):
                raise RunnerContractError(f"damage calculation {result_name} mismatch")

        move_knowledge = result.get("move_knowledge")
        evidence_role = result.get("evidence_role")
        assumptions = result.get("scenario_assumptions")
        if (
            move_knowledge
            not in {
                "known_player_move",
                "confirmed_opponent_move",
                "predicted_opponent_move",
            }
            or evidence_role not in {"computed_current_state", "advisory_scenario"}
            or not isinstance(assumptions, list)
            or any(not isinstance(value, str) for value in assumptions)
        ):
            raise RunnerContractError("damage calculation provenance is malformed")
        return {
            "authority": "validated_calculation",
            "attacker_side": expected_attacker_side,
            "defender_side": expected_defender_side,
            "move_knowledge": move_knowledge,
            "scenario_role": evidence_role,
            "scenario_assumptions": list(assumptions),
        }

    @classmethod
    def _validate_envelope_contract(
        cls, value: Mapping[str, Any], assignment: Assignment
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        if value.get("schema") != "pokechamp-evolution-battle-result-v1":
            raise RunnerContractError("unsupported battle-result schema")
        if value.get("assignment_id") != assignment.assignment_id:
            raise RunnerContractError("result assignment mismatch")
        config = value.get("config")
        battle = value.get("battle")
        if not isinstance(config, Mapping) or not isinstance(battle, Mapping):
            raise RunnerContractError("result config/battle object missing")
        if battle.get("finished") is not True:
            raise RunnerContractError("unresolved battle cannot be learned from")
        if battle.get("memory_store_mutated") is not False:
            raise RunnerContractError("frozen memory store mutation/failure")
        if battle.get("team_integrity_verified") is not True:
            raise RunnerContractError("fixed team integrity was not verified")
        if battle.get("terminal_telemetry_recorded") is not True:
            raise RunnerContractError("terminal public state was not recorded")
        if config.get("memory_mode") != "read_only":
            raise RunnerContractError("evolution battle did not use read-only memory")
        if config.get("enable_llm_lead_selection") is not True:
            raise RunnerContractError("evolution battle disabled LLM lead selection")
        expected_preview_memory = (
            config.get("memory_mode") != "off"
            and config.get("enable_llm_lead_selection") is True
        )
        if (
            type(config.get("preview_memory_enabled")) is not bool
            or config.get("preview_memory_enabled") is not expected_preview_memory
            or expected_preview_memory is not True
        ):
            raise RunnerContractError("evolution preview-memory marker mismatch")
        if config.get("backend") != REGISTERED_LLM_BACKEND:
            raise RunnerContractError("evolution battle backend mismatch")
        if config.get("llm_endpoint_mode") != REGISTERED_LLM_ENDPOINT_MODE:
            raise RunnerContractError("evolution battle LLM endpoint mismatch")
        if cls._exact_int(config.get("team_offset"), "result team offset") != (
            assignment.team_offset
        ):
            raise RunnerContractError("result team offset mismatch")
        if cls._exact_int(config.get("seed"), "result seed") != assignment.seed:
            raise RunnerContractError("result seed mismatch")
        parent = assignment.parent_hash.removeprefix("sha256:")
        if cls._normalise_hash(config.get("memory_snapshot")) != parent:
            raise RunnerContractError("result memory snapshot mismatch")
        if cls._normalise_hash(config.get("memory_snapshot_hash")) != parent:
            raise RunnerContractError("resolved config memory snapshot mismatch")
        if cls._normalise_hash(battle.get("memory_snapshot_hash")) != parent:
            raise RunnerContractError("resolved battle memory snapshot mismatch")
        store_start = str(battle.get("memory_store_hash_start", "") or "")
        store_end = str(battle.get("memory_store_hash_end", "") or "")
        if not store_start or store_start != store_end:
            raise RunnerContractError("memory store start/end hash mismatch")
        if str(config.get("memory_store_hash_start", "") or "") != store_start:
            raise RunnerContractError("config/battle memory store hash mismatch")
        if (
            cls._exact_int(
                config.get("memory_experience_index"),
                "result memory experience index",
            )
            != assignment.experience_index
        ):
            raise RunnerContractError("result memory experience index mismatch")
        if assignment.manifest_hash and cls._normalise_hash(
            config.get("team_manifest_hash")
        ) != cls._normalise_hash(assignment.manifest_hash):
            raise RunnerContractError("result team manifest hash mismatch")
        fingerprint_groups = (
            (
                assignment.player_team_fingerprint,
                battle.get("expected_player_team_fingerprint"),
                battle.get("actual_player_team_fingerprint"),
            ),
            (
                assignment.opponent_team_fingerprint,
                battle.get("expected_opponent_team_fingerprint"),
                battle.get("actual_opponent_team_fingerprint"),
            ),
        )
        for assigned, expected, actual in fingerprint_groups:
            if assigned and (
                cls._normalise_hash(assigned) != cls._normalise_hash(expected)
                or cls._normalise_hash(assigned) != cls._normalise_hash(actual)
            ):
                raise RunnerContractError("result team fingerprint mismatch")
        return config, battle

    @classmethod
    def _from_envelope(
        cls,
        value: Mapping[str, Any],
        path: Path,
        assignment: Assignment,
    ) -> BattleArtifact:
        config, battle = cls._validate_envelope_contract(value, assignment)
        artifacts = value.get("artifacts")
        if not isinstance(artifacts, Mapping):
            raise RunnerContractError("result artifacts object missing")
        expected_memory = path.parent / "battle" / "memory"
        decisions_path = cls._artifact_path(
            artifacts.get("decisions_jsonl"),
            label="decisions_jsonl",
            expected=expected_memory / "decisions.jsonl",
        )
        terminal_path = cls._artifact_path(
            artifacts.get("terminal_jsonl"),
            label="terminal_jsonl",
            expected=expected_memory / "terminal.jsonl",
        )
        battle_tag = str(battle.get("battle_tag", ""))
        if not battle_tag:
            raise RunnerContractError("battle result has no battle_tag")
        all_rows = cls._read_jsonl_strict(decisions_path)
        if any(str(row.get("battle_tag", "")) != battle_tag for row in all_rows):
            raise RunnerContractError("decisions telemetry contains another battle")
        rows = list(all_rows)
        for row in rows:
            cls._exact_int(row.get("turn"), "decision turn")
            cls._exact_int(row.get("decision_index"), "decision index")
        rows.sort(key=lambda row: (row["turn"], row["decision_index"]))
        positions = [(row["turn"], row["decision_index"]) for row in rows]
        if len(positions) != len(set(positions)):
            raise RunnerContractError("duplicate decision telemetry position")
        all_terminal_rows = cls._read_jsonl_strict(terminal_path)
        if any(
            str(row.get("battle_tag", "")) != battle_tag for row in all_terminal_rows
        ):
            raise RunnerContractError("terminal telemetry contains another battle")
        terminal_rows = list(all_terminal_rows)
        if not rows or len(terminal_rows) != 1:
            raise RunnerContractError(
                "battle decision/terminal telemetry is incomplete"
            )
        if terminal_rows[0].get("event_type") != "terminal":
            raise RunnerContractError("terminal telemetry row has the wrong event type")
        memory_summary = battle.get("memory")
        if not isinstance(memory_summary, Mapping) or cls._exact_int(
            memory_summary.get("memory_decisions_total"),
            "memory decision count",
        ) != len(rows):
            raise RunnerContractError("decision telemetry cardinality mismatch")
        error_counts = {
            "memory_failopen_count": memory_summary.get("memory_failopen_count", 0),
            "memory_retrieval_errors": battle.get("memory_retrieval_errors", 0),
            "memory_telemetry_errors": battle.get("memory_telemetry_errors", 0),
        }
        if any(
            cls._exact_int(value, label) != 0 for label, value in error_counts.items()
        ):
            raise RunnerContractError("memory fail-open/telemetry error in battle")
        if any(
            cls._exact_int(row.get("experience_index"), "telemetry experience index")
            != assignment.experience_index
            for row in rows + terminal_rows
        ):
            raise RunnerContractError("telemetry experience index mismatch")
        gameplay_knowledge_context = cls._validate_prompt_telemetry(
            artifacts=artifacts,
            config=config,
            battle=battle,
            battle_tag=battle_tag,
            decision_rows=rows,
            log_dir=expected_memory.parent,
        )
        terminal_snapshot = terminal_rows[0].get("snapshot")
        if not isinstance(terminal_snapshot, Mapping) or not terminal_snapshot:
            raise RunnerContractError("terminal public snapshot missing")
        expected_format = str(config.get("battle_format", ""))
        if (
            str(terminal_rows[0].get("battle_format", "")) != expected_format
            or str(terminal_snapshot.get("battle_format", "")) != expected_format
        ):
            raise RunnerContractError("terminal battle format mismatch")
        terminal_result = terminal_rows[0].get("result")
        if not isinstance(terminal_result, Mapping) or str(
            terminal_result.get("outcome", "")
        ) != str(battle.get("outcome", "")):
            raise RunnerContractError("terminal outcome mismatch")

        from pokechamp.memory.models import BattleMemorySnapshot
        from pokechamp.memory.validation import assert_snapshot_no_oracle

        transitions: list[dict[str, Any]] = []
        skill_exposures: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            snapshot = row.get("snapshot")
            next_snapshot = (
                rows[index + 1].get("snapshot")
                if index + 1 < len(rows)
                else terminal_snapshot
            )
            if not isinstance(snapshot, Mapping) or not isinstance(
                next_snapshot, Mapping
            ):
                raise RunnerContractError("decision transition public snapshot missing")
            try:
                assert_snapshot_no_oracle(dict(snapshot))
                assert_snapshot_no_oracle(dict(next_snapshot))
                parsed = BattleMemorySnapshot.from_dict(dict(snapshot))
                next_parsed = BattleMemorySnapshot.from_dict(dict(next_snapshot))
            except Exception as exc:
                raise RunnerContractError("invalid public decision transition") from exc
            if (
                str(row.get("battle_format", "")) != expected_format
                or row.get("memory_mode") != "read_only"
            ):
                raise RunnerContractError("decision telemetry mode/format mismatch")
            if (
                parsed.battle_format != expected_format
                or next_parsed.battle_format != expected_format
            ):
                raise RunnerContractError("decision battle format mismatch")
            if (
                parsed.battle_tag != battle_tag
                or next_parsed.battle_tag != battle_tag
                or parsed.experience_index != assignment.experience_index
                or next_parsed.experience_index != assignment.experience_index
            ):
                raise RunnerContractError("decision snapshot provenance mismatch")
            legal_ids = tuple(action.action_id for action in parsed.legal_actions)
            actual = str(row.get("actual_action_id", "") or "")
            if not legal_ids or not actual or actual not in legal_ids:
                raise RunnerContractError("decision actual action is absent/illegal")
            proposed = str(row.get("proposed_action_id", "") or "") or None
            importance = 1.0
            if row.get("fallback_used") or row.get("legal") is False:
                importance += 3.0
            if proposed and proposed != actual:
                importance += 2.0
            retrieved_skill_ids = cls._string_ids(
                row.get("retrieved_skill_ids", []), "retrieved_skill_ids"
            )
            cls._string_ids(
                row.get("retrieved_episode_ids", []), "retrieved_episode_ids"
            )
            segment_id = f"{battle_tag}:{row['turn']}:{row['decision_index']}"
            transitions.append(
                {
                    "segment_id": segment_id,
                    "turn": row["turn"],
                    "decision_index": row["decision_index"],
                    "matchup_key": parsed.matchup_key,
                    "public_snapshot": dict(snapshot),
                    "legal_action_ids": list(legal_ids),
                    "proposed_action_id": proposed,
                    "actual_action_id": actual,
                    "next_public_snapshot": dict(next_snapshot),
                    "next_snapshot_fingerprint": next_parsed.fingerprint(),
                    "battle_outcome": str(battle.get("outcome", "")),
                    "mistake": "",
                    "correction": "",
                    "importance": importance,
                }
            )
            skill_exposures.extend(
                {
                    "skill_id": str(skill_id),
                    "segment_id": segment_id,
                    "source": "retrieval_telemetry",
                }
                for skill_id in retrieved_skill_ids
            )
        retrieved_skills = sorted(
            {
                str(skill_id)
                for row in rows
                for skill_id in cls._string_ids(
                    row.get("retrieved_skill_ids", []), "retrieved_skill_ids"
                )
            }
        )
        retrieved_episodes = sorted(
            {
                str(episode_id)
                for row in rows
                for episode_id in cls._string_ids(
                    row.get("retrieved_episode_ids", []), "retrieved_episode_ids"
                )
            }
        )
        provenance = dict(value.get("provenance", {}))
        if provenance.get("model") not in (None, "", config.get("backend")):
            raise RunnerContractError("result provenance/backend mismatch")
        if provenance.get("prompt_algo") not in (
            None,
            "",
            config.get("algorithm"),
        ):
            raise RunnerContractError("result provenance/prompt mismatch")
        provenance.setdefault("model", str(config.get("backend", "")))
        provenance.setdefault("model_version", str(config.get("backend", "")))
        provenance.setdefault("temperature", config.get("temperature"))
        provenance.setdefault(
            "prompt_hash", str(config.get("prompt_contract_hash", ""))
        )
        flattened = {
            "assignment_id": assignment.assignment_id,
            "battle_tag": battle_tag,
            "battle_format": str(config.get("battle_format", "")),
            "outcome": str(battle.get("outcome", "")),
            "turns": int(battle.get("turns", 0)),
            "decision_count": len(rows),
            "decision_segments": transitions,
            "retrieved_skill_ids": retrieved_skills,
            "retrieved_episode_ids": retrieved_episodes,
            "skill_exposures": skill_exposures,
            "gameplay_knowledge_context": gameplay_knowledge_context,
            "provenance": provenance,
            "raw_envelope": dict(value),
        }
        return BattleArtifact.from_mapping(flattened)

    def _base_arg_value(self, flag: str) -> str | None:
        tokens = list(self.config.base_args)
        for index, token in enumerate(tokens):
            if token == flag and index + 1 < len(tokens):
                return str(tokens[index + 1])
            if str(token).startswith(flag + "="):
                return str(token).split("=", 1)[1]
        return None

    def _base_arg_present(self, flag: str) -> bool:
        return any(
            str(token) == flag or str(token).startswith(flag + "=")
            for token in self.config.base_args
        )

    def read_result(self, path: Path, assignment: Assignment) -> BattleArtifact:
        value = read_json(path)
        if not isinstance(value, Mapping):
            raise RunnerContractError(f"runner result is not an object: {path}")
        if value.get("schema") != "pokechamp-evolution-battle-result-v1":
            raise RunnerContractError(
                "subprocess result must use the evolution envelope"
            )
        config = value.get("config", {})
        expected = {
            "backend": self._base_arg_value("--player_backend"),
            "player_name": self._base_arg_value("--player_name"),
            "algorithm": self._base_arg_value("--player_prompt_algo"),
            "opponent_name": self._base_arg_value("--opponent_name"),
            "temperature": self._base_arg_value("--temperature"),
            "max_tokens": self._base_arg_value("--max_tokens"),
            "num_ctx": self._base_arg_value("--num_ctx"),
            "max_tool_calls": self._base_arg_value("--max_tool_calls"),
            "battle_format": self._base_arg_value("--battle_format"),
            "memory_layers": self.config.memory_layers,
        }
        if not isinstance(config, Mapping) or any(
            wanted is not None and str(config.get(key, "")) != wanted
            for key, wanted in expected.items()
        ):
            raise RunnerContractError("result gameplay configuration mismatch")
        if config.get("enable_llm_lead_selection") is not self._base_arg_present(
            "--enable_llm_lead_selection"
        ):
            raise RunnerContractError("result gameplay configuration mismatch")
        expected_preview_memory = self._base_arg_present("--enable_llm_lead_selection")
        if config.get("preview_memory_enabled") is not expected_preview_memory:
            raise RunnerContractError("result preview-memory marker mismatch")
        artifact = self._from_envelope(value, path, assignment)
        if artifact.assignment_id != assignment.assignment_id:
            raise RunnerContractError("runner result assignment mismatch")
        if not artifact.battle_tag:
            raise RunnerContractError("runner result has no battle_tag")
        return artifact

    def run(self, assignment: Assignment, paths: RunnerPaths) -> BattleArtifact:
        paths.assignment_dir.mkdir(parents=True, exist_ok=True)
        paths.log_dir.mkdir(parents=True, exist_ok=True)
        command = self.build_command(assignment, paths)
        environment = None
        if self.config.showdown_port is not None:
            environment = dict(os.environ)
            environment["SHOWDOWN_PORT"] = str(self.config.showdown_port)
        output_path = paths.assignment_dir / "runner.log"
        with output_path.open("ab") as output:
            try:
                completed = subprocess.run(
                    command,
                    cwd=self.config.cwd,
                    env=environment,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=self.config.timeout_seconds,
                    check=False,
                )
                returncode = completed.returncode
            except subprocess.TimeoutExpired as exc:
                returncode = -1
                output.write(f"\nrunner timeout: {exc}\n".encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        fsync_directory(output_path.parent)

        if paths.result_path.is_file():
            # A terminal result remains authoritative even if later cleanup made
            # the subprocess exit non-zero.
            return self.read_result(paths.result_path, assignment)
        if self.battle_started(paths.lifecycle_path, assignment):
            raise BattleStartedWithoutResultError(
                f"battle started but no durable result (exit={returncode})"
            )
        raise PreActionTransportError(
            f"runner failed before battle start (exit={returncode})"
        )


__all__ = [
    "BattleRunner",
    "BattleStartedWithoutResultError",
    "PreActionTransportError",
    "RunnerContractError",
    "RunnerError",
    "SubprocessBattleRunner",
    "SubprocessRunnerConfig",
]
