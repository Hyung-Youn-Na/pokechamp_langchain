"""Auditable scheduling and paired analysis for memory self-evolution.

The primary estimand is the win-risk difference between each lineage's frozen
S30 store (M4) and the common frozen parent P0 (M1) on the same unseen team
pairing.  Battle, turn, retrieval, and decision rows are telemetry; only the
complete 3 lineage x 30 matchup paired cells enter the primary analysis.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
from collections import Counter
from pathlib import Path
from statistics import NormalDist
from typing import Any, Mapping, Sequence

from .config import MEMORY_TOTAL_TOKEN_CEILING
from .keys import (
    action_to_id,
    json_source_action_id,
    normalize_species,
    preview_response_supports_order,
)
from .models import BattleMemorySnapshot
from .validation import assert_snapshot_no_oracle


LINEAGE_SEEDS = (42, 7, 99)
LINEAGE_ROTATIONS = (0, 10, 20)
BOOTSTRAP_SAMPLES = 100_000
BOOTSTRAP_SEED = 20260714
REGISTERED_LLM_BACKEND = "ollama/glm-5.1:cloud"
REGISTERED_LLM_ENDPOINT_MODE = "local_client"
# The local Ollama daemon accepts the ``glm-5.1:cloud`` proxy tag but reports
# the resolved upstream model name in response metadata.  Prompt telemetry
# must audit that observed value, not the direct-API/request tag.
REGISTERED_LLM_PROVIDER_MODEL = "glm-5.1"
EXPECTED_JOB_COUNTS = {
    "reliability": 11,
    "train": 90,
    "dev": 45,
    "holdout": 180,
}

HARD_FAILURE_FIELDS = (
    "hidden_leak_count",
    "store_mutation_count",
    "team_mismatch_count",
    "memory_failopen_count",
    "token_ceiling_violations",
    "postrun_failures",
    "hard_harm_count",
    "protected_split_violations",
    "public_validation_failures",
    "mechanics_validation_failures",
    "prompt_telemetry_failures",
)
AUTHORING_HARD_FAILURE_FIELDS = (
    "hidden_leak_count",
    "postrun_failures",
    "hard_harm_count",
    "protected_split_violations",
    "public_validation_failures",
    "mechanics_validation_failures",
)
REQUIRED_HOLDOUT_FIELDS = {
    "phase",
    "lineage",
    "matchup_id",
    "arm",
    "outcome",
    "finished",
    "prompt_tokens",
    "completion_tokens",
    "llm_calls",
    "elapsed_seconds",
    "json_parse_failures",
    "action_fallbacks",
    "memory_snapshot_hash",
    "preview_memory_enabled",
    *HARD_FAILURE_FIELDS,
}


class EvolutionAnalysisError(ValueError):
    """Artifacts do not prove the pre-registered evaluation contract."""


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _matchup_id(player_hash: str, opponent_hash: str) -> str:
    digest = hashlib.sha256(
        f"{player_hash}>{opponent_hash}".encode("utf-8")
    ).hexdigest()
    return f"matchup:{digest}"


def _manifest_matchups(
    manifest: Mapping[str, Any], expected_split: str, expected_count: int
) -> list[dict[str, Any]]:
    if manifest.get("version") != 3 or manifest.get("immutable") is not True:
        raise EvolutionAnalysisError("schedule requires immutable v3 manifests")
    if manifest.get("split") != expected_split:
        raise EvolutionAnalysisError(
            f"expected {expected_split} manifest, got {manifest.get('split')!r}"
        )
    player = (manifest.get("player") or {}).get("teams") or []
    opponent = (manifest.get("opponent") or {}).get("teams") or []
    if len(player) != expected_count or len(opponent) != expected_count:
        raise EvolutionAnalysisError(
            f"{expected_split} manifest must contain {expected_count} matchups"
        )
    result = []
    for index, (ours, theirs) in enumerate(zip(player, opponent)):
        player_hash = str(ours.get("packed_sha256") or "")
        opponent_hash = str(theirs.get("packed_sha256") or "")
        if not player_hash or not opponent_hash:
            raise EvolutionAnalysisError("manifest team is missing packed SHA")
        result.append(
            {
                "matchup_index": index,
                "matchup_id": _matchup_id(player_hash, opponent_hash),
                "player_team_idx": int(ours["pool_index"]),
                "opponent_team_idx": int(theirs["pool_index"]),
                "player_packed_sha256": player_hash,
                "opponent_packed_sha256": opponent_hash,
            }
        )
    if len({row["matchup_id"] for row in result}) != len(result):
        raise EvolutionAnalysisError("manifest contains duplicate matchup identities")
    return result


def _arm_contract(arm: str, lineage: int | None) -> dict[str, Any]:
    if arm == "M0":
        return {
            "memory_mode": "shadow",
            # Shadow still retrieves and records both P0 layers for mechanism
            # telemetry; the mode, not the layer toggle, suppresses injection.
            "memory_layers": "both",
            "memory_snapshot": "P0",
        }
    if arm == "M1":
        return {
            "memory_mode": "read_only",
            "memory_layers": "both",
            "memory_snapshot": "P0",
        }
    if lineage is None:
        raise EvolutionAnalysisError(f"arm {arm} requires a lineage")
    if arm == "M2":
        snapshot = f"lineage-{lineage}:S30-l4"
    elif arm == "M3":
        snapshot = f"lineage-{lineage}:S30-l5"
    elif arm == "M4":
        snapshot = f"lineage-{lineage}:S30"
    elif arm == "EVOLVE":
        snapshot = f"lineage-{lineage}:previous"
    else:
        raise EvolutionAnalysisError(f"unknown arm: {arm}")
    return {
        "memory_mode": "read_only",
        "memory_layers": "both",
        "memory_snapshot": snapshot,
    }


def build_agenticsts_schedule(
    train_manifest: Mapping[str, Any],
    dev_manifest: Mapping[str, Any],
    holdout_manifest: Mapping[str, Any],
) -> dict[str, Any]:
    """Generate the exact 326 single-battle assignments in execution order."""
    train = _manifest_matchups(train_manifest, "train", 30)
    dev = _manifest_matchups(dev_manifest, "dev", 5)
    holdout = _manifest_matchups(holdout_manifest, "holdout", 30)
    jobs: list[dict[str, Any]] = []

    def add(
        *,
        phase: str,
        stage: str,
        arm: str,
        matchup: Mapping[str, Any],
        lineage: int | None,
        writes_store: bool,
        **extra: Any,
    ) -> None:
        contract = _arm_contract(arm, lineage)
        jobs.append(
            {
                "job_id": f"job-{len(jobs) + 1:04d}",
                "schedule_index": len(jobs),
                "phase": phase,
                "stage": stage,
                "lineage": lineage,
                "lineage_seed": (
                    LINEAGE_SEEDS[lineage - 1] if lineage is not None else 42
                ),
                "arm": arm,
                "writes_store": writes_store,
                **contract,
                **dict(matchup),
                **extra,
            }
        )

    # Reliability is deliberately non-authoring.  N=1 and N=10 are separate
    # blocks, so the first assignment appears twice by design.
    add(
        phase="reliability",
        stage="exp075_n1",
        arm="M0",
        matchup=train[0],
        lineage=None,
        writes_store=False,
        block_position=0,
        experience_index=0,
    )
    for position, matchup in enumerate(train[:10]):
        add(
            phase="reliability",
            stage="exp075_n10",
            arm="M0",
            matchup=matchup,
            lineage=None,
            writes_store=False,
            block_position=position,
            experience_index=0,
        )

    for lineage, (lineage_seed, rotation) in enumerate(
        zip(LINEAGE_SEEDS, LINEAGE_ROTATIONS), start=1
    ):
        rotated = train[rotation:] + train[:rotation]
        for step, matchup in enumerate(rotated, start=1):
            add(
                phase="train",
                stage="evolution",
                arm="EVOLVE",
                matchup=matchup,
                lineage=lineage,
                writes_store=True,
                rotation=rotation,
                experience_index=step,
                parent_snapshot=(
                    "P0" if step == 1 else f"lineage-{lineage}:S{step - 1}"
                ),
                child_snapshot=f"lineage-{lineage}:S{step}",
                checkpoint=step if step in (10, 20, 30) else None,
            )

    for lineage in (1, 2, 3):
        arms = ("M0", "M1", "M2", "M3", "M4") if lineage == 1 else ("M1", "M4")
        for arm in arms:
            for position, matchup in enumerate(dev):
                add(
                    phase="dev",
                    stage="mechanism_diagnostic",
                    arm=arm,
                    matchup=matchup,
                    lineage=lineage,
                    writes_store=False,
                    block_position=position,
                    experience_index=30,
                )

    holdout_orders = {1: ("M1", "M4"), 2: ("M4", "M1"), 3: ("M1", "M4")}
    for lineage in (1, 2, 3):
        for block, arm in enumerate(holdout_orders[lineage], start=1):
            for position, matchup in enumerate(holdout):
                add(
                    phase="holdout",
                    stage="primary",
                    arm=arm,
                    matchup=matchup,
                    lineage=lineage,
                    writes_store=False,
                    arm_block=block,
                    block_position=position,
                    experience_index=30,
                )

    schedule = {
        "schema": "pokechamp-agenticsts-schedule-v1",
        "immutable": True,
        "lineage_seeds": list(LINEAGE_SEEDS),
        "lineage_rotations": list(LINEAGE_ROTATIONS),
        "counts": dict(Counter(job["phase"] for job in jobs)),
        "total_jobs": len(jobs),
        "jobs": jobs,
    }
    validate_schedule(schedule)
    return schedule


def validate_schedule(schedule: Mapping[str, Any]) -> None:
    if schedule.get("schema") != "pokechamp-agenticsts-schedule-v1":
        raise EvolutionAnalysisError("unknown schedule schema")
    jobs = schedule.get("jobs")
    if not isinstance(jobs, list) or len(jobs) != 326:
        raise EvolutionAnalysisError("schedule must contain exactly 326 jobs")
    ids = [job.get("job_id") for job in jobs]
    if ids != [f"job-{index:04d}" for index in range(1, 327)]:
        raise EvolutionAnalysisError("schedule job IDs/order are not canonical")
    counts = dict(Counter(job.get("phase") for job in jobs))
    if counts != EXPECTED_JOB_COUNTS or schedule.get("counts") != counts:
        raise EvolutionAnalysisError(f"schedule phase counts differ: {counts}")
    if schedule.get("total_jobs") != 326:
        raise EvolutionAnalysisError("schedule total_jobs must be 326")
    if any(
        job.get("writes_store") for job in jobs if job["phase"] in {"dev", "holdout"}
    ):
        raise EvolutionAnalysisError("DEV/HOLDOUT jobs must never write a store")
    if any(not job.get("writes_store") for job in jobs if job["phase"] == "train"):
        raise EvolutionAnalysisError("every TRAIN job must publish its child store")
    if any(
        job.get("experience_index") != 0
        for job in jobs
        if job["phase"] == "reliability"
    ):
        raise EvolutionAnalysisError("reliability jobs must read P0 at experience 0")
    if any(
        job.get("experience_index") != 30
        for job in jobs
        if job["phase"] in {"dev", "holdout"}
    ):
        raise EvolutionAnalysisError("frozen DEV/HOLDOUT jobs must use experience 30")
    for lineage, rotation in enumerate(LINEAGE_ROTATIONS, start=1):
        train_jobs = [
            job for job in jobs if job["phase"] == "train" and job["lineage"] == lineage
        ]
        if len(train_jobs) != 30 or [
            job["experience_index"] for job in train_jobs
        ] != list(range(1, 31)):
            raise EvolutionAnalysisError(f"lineage {lineage} TRAIN chain is incomplete")
        if {job["rotation"] for job in train_jobs} != {rotation}:
            raise EvolutionAnalysisError(f"lineage {lineage} rotation differs")


def exact_mcnemar_p(b: int, c: int) -> float:
    """Two-sided exact binomial McNemar p-value for discordant pairs."""
    if b < 0 or c < 0:
        raise ValueError("discordant counts must be non-negative")
    total = b + c
    if total == 0:
        return 1.0
    tail = sum(math.comb(total, value) for value in range(min(b, c) + 1)) / (2**total)
    return min(1.0, 2.0 * tail)


def _percentile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("cannot take a percentile of an empty sample")
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def two_way_cluster_bootstrap(
    effect_matrix: Sequence[Sequence[float]],
    *,
    samples: int = BOOTSTRAP_SAMPLES,
    seed: int = BOOTSTRAP_SEED,
    scale: float = 100.0,
) -> dict[str, Any]:
    """Independently resample lineage and matchup IDs, then their Cartesian cells."""
    rows = len(effect_matrix)
    columns = len(effect_matrix[0]) if rows else 0
    if rows < 2 or columns < 2 or any(len(row) != columns for row in effect_matrix):
        raise ValueError("two-way bootstrap requires a rectangular >=2x2 matrix")
    if samples <= 0:
        raise ValueError("bootstrap samples must be positive")
    if any(not math.isfinite(float(value)) for row in effect_matrix for value in row):
        raise ValueError("effect matrix values must be finite")
    point = statistics.fmean(value for row in effect_matrix for value in row)
    rng = random.Random(seed)
    estimates: list[float] = []
    for _ in range(samples):
        sampled_rows = [rng.randrange(rows) for _ in range(rows)]
        sampled_columns = [rng.randrange(columns) for _ in range(columns)]
        estimate = statistics.fmean(
            effect_matrix[row][column]
            for row in sampled_rows
            for column in sampled_columns
        )
        estimates.append(scale * estimate)
    return {
        "effect": scale * point,
        "ci95": [_percentile(estimates, 0.025), _percentile(estimates, 0.975)],
        "samples": samples,
        "seed": seed,
        "method": "independent-lineage-and-matchup-cartesian-percentile-bootstrap",
    }


def _numeric(row: Mapping[str, Any], field: str) -> float:
    value = row.get(field)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise EvolutionAnalysisError(f"{field} must be numeric")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise EvolutionAnalysisError(f"{field} must be finite and non-negative")
    return number


def _counter(row: Mapping[str, Any], field: str) -> int:
    value = row.get(field)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise EvolutionAnalysisError(f"{field} must be a non-negative integer")
    return value


def _required_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise EvolutionAnalysisError(f"runner envelope {field} must be an object")
    return value


def _optional_counter(source: Mapping[str, Any], field: str) -> int | None:
    if field not in source:
        return None
    return _counter(source, field)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact_path(
    artifacts: Mapping[str, Any], label: str, *, required: bool
) -> Path | None:
    """Resolve and verify a runner artifact descriptor (legacy strings allowed)."""
    value = artifacts.get(label)
    descriptor: Mapping[str, Any] | None = None
    claimed_exists: bool | None = None
    if isinstance(value, str) and value:
        path = Path(value)
    elif isinstance(value, Mapping):
        descriptor = value
        raw_path = value.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise EvolutionAnalysisError(f"{label} descriptor has no path")
        path = Path(raw_path)
        exists = value.get("exists")
        if not isinstance(exists, bool):
            raise EvolutionAnalysisError(f"{label} descriptor has invalid exists")
        claimed_exists = exists
    else:
        if required:
            raise EvolutionAnalysisError(f"runner artifacts has no {label}")
        return None

    log_dir = artifacts.get("log_dir")
    if not isinstance(log_dir, str) or not log_dir:
        raise EvolutionAnalysisError("runner artifacts has no log_dir")
    relative_paths = {
        "decisions_jsonl": Path("memory/decisions.jsonl"),
        "terminal_jsonl": Path("memory/terminal.jsonl"),
        "langgraph_llm_log": Path("langgraph_llm_log.jsonl"),
        "langgraph_tool_log": Path("langgraph_tool_log.jsonl"),
        "preview_llm_log": Path("preview_llm_log.jsonl"),
    }
    if label not in relative_paths:
        raise EvolutionAnalysisError(f"unknown runner artifact: {label}")
    expected = Path(log_dir) / relative_paths[label]
    if path.resolve(strict=False) != expected.resolve(strict=False):
        raise EvolutionAnalysisError(f"{label} path escapes runner log directory")
    if claimed_exists is False:
        if descriptor is None:
            raise AssertionError("absent claim requires a descriptor")
        if descriptor.get("sha256") is not None or descriptor.get("bytes") != 0:
            raise EvolutionAnalysisError(f"{label} absent descriptor has digest/bytes")
        if path.exists():
            raise EvolutionAnalysisError(
                f"{label} descriptor says absent but file exists"
            )
        if required:
            raise EvolutionAnalysisError(f"required {label} was not recorded")
        return None
    if not path.is_file() or path.is_symlink():
        raise EvolutionAnalysisError(f"invalid/missing {label}: {path}")
    if descriptor is not None:
        size = descriptor.get("bytes")
        digest = descriptor.get("sha256")
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or size != path.stat().st_size
        ):
            raise EvolutionAnalysisError(f"{label} descriptor size mismatch")
        normalized = str(digest or "").lower().removeprefix("sha256:")
        if (
            len(normalized) != 64
            or any(char not in "0123456789abcdef" for char in normalized)
            or normalized != _sha256_file(path)
        ):
            raise EvolutionAnalysisError(f"{label} descriptor digest mismatch")
    return path


def _read_jsonl_strict(path: Path, label: str) -> list[Mapping[str, Any]]:
    rows: list[Mapping[str, Any]] = []
    try:
        for line_number, raw in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not raw.strip():
                continue
            value = json.loads(raw)
            if not isinstance(value, Mapping):
                raise EvolutionAnalysisError(
                    f"{label} row is not an object: {path}:{line_number}"
                )
            rows.append(value)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvolutionAnalysisError(f"cannot read {label} {path}: {exc}") from exc
    return rows


def _validate_decision_action_contract(
    row: Mapping[str, Any], snapshot: BattleMemorySnapshot
) -> None:
    """Recompute action legality from the durable public snapshot.

    The booleans written by gameplay are telemetry, not authority.  Promotion
    analysis independently reconstructs the canonical action IDs and rejects
    a row whose proposal/execution/fallback claims do not agree with them.
    """

    identity_fields = {
        "battle_tag": snapshot.battle_tag,
        "battle_format": snapshot.battle_format,
        "turn": snapshot.turn,
        "decision_index": snapshot.decision_index,
        "decision_type": snapshot.decision_type,
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_fingerprint": snapshot.fingerprint(),
    }
    for field, expected in identity_fields.items():
        if row.get(field) != expected:
            raise EvolutionAnalysisError(
                f"decision telemetry {field} differs from its public snapshot"
            )

    legal_actions = tuple(snapshot.available_actions)
    legal_set = set(legal_actions)
    if not legal_actions or len(legal_set) != len(legal_actions):
        raise EvolutionAnalysisError(
            "decision telemetry snapshot has an invalid legal action set"
        )
    legal_count = row.get("legal_action_count")
    if (
        not isinstance(legal_count, int)
        or isinstance(legal_count, bool)
        or legal_count != len(legal_actions)
    ):
        raise EvolutionAnalysisError(
            "decision telemetry legal action count differs from public snapshot"
        )

    proposed = row.get("proposed_action_id")
    if proposed is not None and (not isinstance(proposed, str) or not proposed):
        raise EvolutionAnalysisError(
            "decision telemetry proposed action ID must be null or non-empty"
        )
    actual = row.get("actual_action_id")
    if not isinstance(actual, str) or not actual or actual not in legal_set:
        raise EvolutionAnalysisError(
            "decision telemetry executed action is not legal in public snapshot"
        )

    for field in ("parse_valid", "legal", "fallback_used"):
        if not isinstance(row.get(field), bool):
            raise EvolutionAnalysisError(
                f"decision telemetry {field} must be an explicit boolean"
            )
    if row.get("action_parse_mode") == "prose":
        if (
            proposed is not None
            or row.get("raw_action") is not None
            or row.get("action_chosen") is not None
            or row["parse_valid"] is not False
            or row["legal"] is not True
            or row["fallback_used"] is not True
            or row.get("fallback_reason") != "prose_action_fallback"
        ):
            raise EvolutionAnalysisError(
                "decision prose fallback fields are inconsistent"
            )
        return
    proposal_parsed = proposed is not None
    proposal_legal = proposal_parsed and proposed in legal_set
    if row["parse_valid"] is not proposal_parsed:
        raise EvolutionAnalysisError(
            "decision telemetry parse validity differs from proposed action"
        )
    if row["legal"] is not proposal_legal:
        raise EvolutionAnalysisError(
            "decision telemetry proposal legality differs from public snapshot"
        )

    fallback_used = row["fallback_used"]
    if fallback_used is proposal_legal:
        raise EvolutionAnalysisError(
            "decision telemetry fallback state differs from proposal legality"
        )
    if fallback_used:
        reason = row.get("fallback_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise EvolutionAnalysisError(
                "decision telemetry fallback is missing its reason"
            )
    elif proposed != actual:
        raise EvolutionAnalysisError(
            "decision telemetry changed a legal action without a fallback"
        )


def _decision_telemetry_audit(
    battle: Mapping[str, Any], artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    """Audit content-addressed N=1 decision and terminal telemetry."""
    memory = battle.get("memory")
    if not isinstance(memory, Mapping):
        raise EvolutionAnalysisError("runner battle memory summary must be an object")
    expected_rows = _optional_counter(memory, "memory_decisions_total")
    if expected_rows is None:
        raise EvolutionAnalysisError("runner memory summary has no decision count")

    path = _artifact_path(artifacts, "decisions_jsonl", required=True)
    rows = _read_jsonl_strict(path, "decision telemetry") if path is not None else []

    if len(rows) != expected_rows:
        raise EvolutionAnalysisError(
            "runner memory decision count differs from decisions.jsonl"
        )
    battle_tag = battle.get("battle_tag")
    if any(row.get("battle_tag") != battle_tag for row in rows):
        raise EvolutionAnalysisError(
            "decision telemetry battle tag differs from result"
        )
    identities = [
        (row.get("battle_tag"), row.get("turn"), row.get("decision_index"))
        for row in rows
    ]
    if len(identities) != len(set(identities)):
        raise EvolutionAnalysisError("duplicate decision telemetry identity")

    hidden_leaks = 0
    token_violations = 0
    action_changes = 0
    for row in rows:
        raw_snapshot = row.get("snapshot")
        if not isinstance(raw_snapshot, dict):
            hidden_leaks += 1
        else:
            try:
                assert_snapshot_no_oracle(raw_snapshot)
            except Exception:
                hidden_leaks += 1
            else:
                try:
                    snapshot = BattleMemorySnapshot.from_dict(raw_snapshot)
                except Exception as exc:
                    raise EvolutionAnalysisError(
                        "decision telemetry contains an invalid public snapshot"
                    ) from exc
                _validate_decision_action_contract(row, snapshot)
        next_snapshot = row.get("next_public_snapshot")
        if next_snapshot is not None:
            try:
                assert_snapshot_no_oracle(next_snapshot)
            except Exception:
                hidden_leaks += 1

        tokens = row.get("estimated_tokens")
        if (
            not isinstance(tokens, int)
            or isinstance(tokens, bool)
            or tokens < 0
            or tokens > MEMORY_TOTAL_TOKEN_CEILING
        ):
            token_violations += 1
        proposed = row.get("proposed_action_id")
        actual = row.get("actual_action_id")
        if proposed and actual and proposed != actual:
            action_changes += 1

    if battle.get("terminal_telemetry_recorded") is not True:
        raise EvolutionAnalysisError("terminal telemetry was not durably recorded")
    terminal_path = _artifact_path(artifacts, "terminal_jsonl", required=True)
    assert terminal_path is not None
    terminal_rows = _read_jsonl_strict(terminal_path, "terminal telemetry")
    matching_terminal = [
        row for row in terminal_rows if row.get("battle_tag") == battle_tag
    ]
    if len(terminal_rows) != 1 or len(matching_terminal) != 1:
        raise EvolutionAnalysisError(
            "terminal telemetry must contain exactly one row for the battle"
        )
    terminal = matching_terminal[0]
    terminal_snapshot = terminal.get("snapshot")
    if not isinstance(terminal_snapshot, dict):
        hidden_leaks += 1
    else:
        try:
            assert_snapshot_no_oracle(terminal_snapshot)
        except Exception:
            hidden_leaks += 1
    result = terminal.get("result")
    if not isinstance(result, Mapping) or result.get("outcome") != battle.get(
        "outcome"
    ):
        raise EvolutionAnalysisError("terminal telemetry outcome differs from result")
    return {
        "hidden_leak_count": hidden_leaks,
        "token_ceiling_violations": token_violations,
        "action_changes": action_changes,
        "decision_rows": rows,
    }


def _is_deterministic_decision(row: Mapping[str, Any]) -> bool:
    """Recognize the audited single-action fast path without trusting a flag."""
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


def _decision_identity(row: Mapping[str, Any]) -> tuple[str, int, int] | None:
    tag = row.get("battle_tag")
    turn = row.get("turn")
    index = row.get("decision_index")
    if (
        not isinstance(tag, str)
        or not tag
        or not isinstance(turn, int)
        or isinstance(turn, bool)
        or not isinstance(index, int)
        or isinstance(index, bool)
        or turn < 0
        or index < 0
    ):
        return None
    return tag, turn, index


def _lead_roster_from_preview_prompt(user_prompt: str) -> tuple[str, ...] | None:
    """Recover the ordered canonical own roster from the actual prompt."""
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


def _lead_action_from_preview_prompt(user_prompt: str, order: Any) -> str | None:
    """Resolve the first order digit against the durable own-roster prompt."""
    if not isinstance(order, str) or len(order) != 6 or set(order) != set("123456"):
        return None
    roster = _lead_roster_from_preview_prompt(user_prompt)
    if roster is None:
        return None
    return f"lead:{roster[int(order[0]) - 1]}"


def _preview_memory_crosscheck_failures(
    preview: Mapping[str, Any],
    lead_decision: Mapping[str, Any],
    config: Mapping[str, Any],
) -> int:
    """Cross-check the preview request, selected lead, and memory telemetry."""
    failures = 0
    system_prompt = preview.get("system_prompt")
    user_prompt = preview.get("user_prompt")
    if (
        not isinstance(system_prompt, str)
        or not system_prompt
        or not isinstance(user_prompt, str)
        or not user_prompt
    ):
        return 1
    expected_prompt_hash = hashlib.sha256(
        "\n\0\n".join((system_prompt, user_prompt)).encode("utf-8")
    ).hexdigest()
    memory_decision = preview.get("memory_decision")
    if not isinstance(memory_decision, Mapping):
        return failures + 1

    snapshot = lead_decision.get("snapshot")
    if not isinstance(snapshot, Mapping):
        return failures + 1
    legal_action_ids = snapshot.get("available_actions")
    if not isinstance(legal_action_ids, list):
        return failures + 1
    prompt_roster = _lead_roster_from_preview_prompt(user_prompt)
    snapshot_roster = snapshot.get("preview_own_species")
    if (
        prompt_roster is None
        or not isinstance(snapshot_roster, list)
        or prompt_roster
        != tuple(normalize_species(species) for species in snapshot_roster)
    ):
        failures += 1

    exact_fields = {
        "snapshot_id": lead_decision.get("snapshot_id"),
        "snapshot_fingerprint": lead_decision.get("snapshot_fingerprint"),
        "decision_type": "lead",
        "prompt_hash": lead_decision.get("prompt_hash"),
        "proposed_action_id": lead_decision.get("proposed_action_id"),
        "actual_action_id": lead_decision.get("actual_action_id"),
        "legal_action_ids": legal_action_ids,
    }
    failures += sum(
        memory_decision.get(field) != expected
        for field, expected in exact_fields.items()
    )
    if (
        lead_decision.get("decision_type") != "lead"
        or lead_decision.get("prompt_hash") != expected_prompt_hash
        or memory_decision.get("prompt_hash") != expected_prompt_hash
    ):
        failures += 1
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
        failures += 1
    if (
        _lead_action_from_preview_prompt(user_prompt, preview.get("order"))
        != actual_action
    ):
        failures += 1
    if not preview_response_supports_order(preview, len(prompt_roster or ())):
        failures += 1

    memory_telemetry = memory_decision.get("memory_telemetry")
    if not isinstance(memory_telemetry, Mapping):
        return failures + 1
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
    failures += sum(
        memory_telemetry.get(field) != expected
        for field, expected in telemetry_fields.items()
    )
    retrieved_tokens = memory_telemetry.get("retrieved_estimated_tokens")
    estimated_tokens = memory_telemetry.get("estimated_tokens")
    if (
        type(retrieved_tokens) is not int
        or retrieved_tokens < 0
        or type(estimated_tokens) is not int
        or estimated_tokens < 0
        or retrieved_tokens < estimated_tokens
    ):
        failures += 1
    return failures


def _prompt_telemetry_audit(
    battle: Mapping[str, Any],
    artifacts: Mapping[str, Any],
    decision_rows: Sequence[Mapping[str, Any]],
    *,
    provider_model: str,
    endpoint_mode: str,
    preview_memory_enabled: bool,
    config: Mapping[str, Any],
) -> dict[str, int]:
    """Join durable prompts/responses/tools to every LLM-authored decision."""
    failures = 0
    identities = {
        identity: row
        for row in decision_rows
        if (identity := _decision_identity(row)) is not None
    }
    nondeterministic = {
        identity: row
        for identity, row in identities.items()
        if not _is_deterministic_decision(row)
    }
    lead_decisions = {
        identity: row
        for identity, row in identities.items()
        if row.get("decision_type") == "lead"
    }
    in_turn_nondeterministic = {
        identity: row
        for identity, row in nondeterministic.items()
        if row.get("decision_type") != "lead"
    }
    in_turn_decisions = {
        identity: row
        for identity, row in identities.items()
        if row.get("decision_type") != "lead"
    }
    expected_fallbacks = sum(
        decision.get("fallback_used") is True for decision in in_turn_decisions.values()
    )
    fallback_counters = tuple(
        battle.get(field) for field in ("json_parse_failures", "action_fallbacks")
    )
    if any(
        type(value) is not int or value < 0  # noqa: E721 - reject bool explicitly
        for value in fallback_counters
    ):
        failures += 1
    elif fallback_counters != (expected_fallbacks, expected_fallbacks):
        failures += 1
    call_semantics = battle.get("llm_call_count_semantics")
    config_call_semantics = config.get("llm_call_count_semantics")
    if call_semantics not in (None, "provider_attempts_v2"):
        failures += 1
    if config_call_semantics != call_semantics:
        failures += 1
    provider_attempts_v2 = call_semantics == "provider_attempts_v2"
    graph_fallbacks = {
        identity
        for identity, decision in in_turn_nondeterministic.items()
        if decision.get("fallback_reason") == "graph_invocation_error"
    }
    graph_error_count = battle.get("graph_invocation_errors", 0)
    if (
        type(graph_error_count) is not int
        or graph_error_count < 0
        or graph_error_count != len(graph_fallbacks)
    ):
        failures += 1
    if len(lead_decisions) != int(preview_memory_enabled):
        failures += 1
    battle_tag = battle.get("battle_tag")

    for label in (
        "langgraph_llm_log",
        "langgraph_tool_log",
        "preview_llm_log",
    ):
        if not isinstance(artifacts.get(label), Mapping):
            failures += 1

    llm_path = _artifact_path(artifacts, "langgraph_llm_log", required=False)
    llm_rows = (
        _read_jsonl_strict(llm_path, "LangGraph LLM telemetry")
        if llm_path is not None
        else []
    )
    in_turn_calls = _counter(battle, "llm_calls")
    if in_turn_calls > 0 and llm_path is None:
        failures += 1

    llm_by_identity: dict[tuple[str, int, int], list[Mapping[str, Any]]] = {}
    successful_by_identity: dict[tuple[str, int, int], list[Mapping[str, Any]]] = {}
    llm_call_ids: set[tuple[tuple[str, int, int], int]] = set()
    legacy_unindexed_error_identities: set[tuple[str, int, int]] = set()
    for row in llm_rows:
        identity = _decision_identity(row)
        if identity is None or identity not in in_turn_nondeterministic:
            failures += 1
            continue
        llm_by_identity.setdefault(identity, []).append(row)

        status = row.get("llm_call_status")
        if status is None and not provider_attempts_v2:
            status = "error" if "error" in row else "success"
        if status not in {"success", "error"}:
            failures += 1
            continue
        has_error = isinstance(row.get("error"), str) and bool(row.get("error"))
        has_error_type = isinstance(row.get("error_type"), str) and bool(
            row.get("error_type")
        )
        if status == "error" and (not has_error or not has_error_type):
            failures += 1
        if status == "success" and (has_error or has_error_type):
            failures += 1

        call_index = row.get("llm_call_in_turn")
        if status == "error" and call_index is None:
            if provider_attempts_v2 or identity in legacy_unindexed_error_identities:
                failures += 1
            else:
                legacy_unindexed_error_identities.add(identity)
        elif (
            not isinstance(call_index, int)
            or isinstance(call_index, bool)
            or call_index <= 0
            or (identity, call_index) in llm_call_ids
        ):
            failures += 1
        else:
            llm_call_ids.add((identity, call_index))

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
                and any(isinstance(prompt, str) and prompt for prompt in prompts_text)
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
            failures += 1

        if status == "error":
            if identity not in graph_fallbacks:
                failures += 1
            continue

        response = row.get("llm_response")
        if not isinstance(response, str):
            failures += 1
        successful_by_identity.setdefault(identity, []).append(row)
        provider = row.get("provider_metadata")
        if (
            not isinstance(provider, Mapping)
            or provider.get("provider_model") != provider_model
            or provider.get("endpoint_mode") != endpoint_mode
        ):
            failures += 1

    if provider_attempts_v2:
        observed_calls = len(llm_rows)
    else:
        observed_calls = sum(
            len(rows)
            for identity, rows in successful_by_identity.items()
            if identity not in graph_fallbacks
        )
    if observed_calls != in_turn_calls:
        failures += 1

    for identity, decision in in_turn_nondeterministic.items():
        prompt_hash = decision.get("prompt_hash")
        if (
            not isinstance(prompt_hash, str)
            or len(prompt_hash) != 64
            or any(char not in "0123456789abcdef" for char in prompt_hash.lower())
        ):
            failures += 1
        joined = llm_by_identity.get(identity, [])
        if not joined:
            failures += 1
            continue
        actual = decision.get("actual_action_id")
        if not isinstance(actual, str) or not actual:
            failures += 1
        proposed = decision.get("proposed_action_id")
        raw_action = decision.get("raw_action")
        source_response = decision.get("action_source_response")
        parse_mode = decision.get("action_parse_mode")
        if not isinstance(source_response, str) or not isinstance(parse_mode, str):
            failures += 1
            continue
        durable_responses = {
            str(row.get("llm_response", ""))
            for row in successful_by_identity.get(identity, ())
        }
        if parse_mode in {"json", "prose"}:
            if not source_response or source_response not in durable_responses:
                failures += 1
        elif parse_mode or source_response:
            failures += 1

        if parse_mode == "json":
            if (
                not isinstance(proposed, str)
                or not proposed
                or decision.get("parse_valid") is not True
                or json_source_action_id(source_response) != proposed
                or action_to_id(raw_action) != proposed
            ):
                failures += 1
        elif parse_mode == "prose":
            snapshot = decision.get("snapshot")
            available_actions = (
                snapshot.get("available_actions", ())
                if isinstance(snapshot, Mapping)
                else ()
            )
            if (
                proposed is not None
                or raw_action is not None
                or decision.get("action_chosen") is not None
                or decision.get("parse_valid") is not False
                or decision.get("legal") is not True
                or decision.get("fallback_used") is not True
                or decision.get("fallback_reason") != "prose_action_fallback"
                or actual not in available_actions
            ):
                failures += 1
        elif (
            proposed is not None
            or raw_action is not None
            or decision.get("action_chosen") is not None
            or decision.get("parse_valid") is not False
            or decision.get("fallback_used") is not True
        ):
            failures += 1

    expected_tool_calls: dict[tuple[str, int, int, str], Mapping[str, Any]] = {}
    seen_tool_call_ids: set[str] = set()
    for identity, rows in successful_by_identity.items():
        for row in rows:
            tool_calls = row.get("tool_calls")
            if tool_calls is not None and not isinstance(tool_calls, list):
                failures += 1
                continue
            for call in tool_calls or ():
                if not isinstance(call, Mapping):
                    failures += 1
                    continue
                call_id = call.get("id")
                name = call.get("name")
                args = call.get("args")
                if (
                    not isinstance(call_id, str)
                    or not call_id
                    or call_id in seen_tool_call_ids
                    or not isinstance(name, str)
                    or not name
                    or not isinstance(args, Mapping)
                ):
                    failures += 1
                    continue
                seen_tool_call_ids.add(call_id)
                expected_tool_calls[(*identity, call_id)] = call

    tool_path = _artifact_path(artifacts, "langgraph_tool_log", required=False)
    tool_rows = (
        _read_jsonl_strict(tool_path, "LangGraph tool telemetry")
        if tool_path is not None
        else []
    )
    if expected_tool_calls and tool_path is None:
        failures += 1

    disposition_budget = {
        "executed": True,
        "no_data": False,
        "duplicate": False,
        "unknown_tool": False,
        "budget_exceeded": False,
        "execution_error": False,
    }
    observed_tool_calls: dict[tuple[str, int, int, str], Mapping[str, Any]] = {}
    for row in tool_rows:
        if row.get("schema") != "pokechamp-langgraph-tool-resolution-v1":
            failures += 1
            continue
        identity = _decision_identity(row)
        if identity is None or identity not in in_turn_nondeterministic:
            failures += 1
            continue
        call = row.get("tool_call")
        if not isinstance(call, Mapping):
            failures += 1
            continue
        call_id = call.get("id")
        name = call.get("tool")
        args = call.get("args")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(name, str)
            or not name
            or not isinstance(args, Mapping)
        ):
            failures += 1
            continue
        key = (*identity, call_id)
        if key in observed_tool_calls:
            failures += 1
            continue
        expected = expected_tool_calls.get(key)
        if (
            expected is None
            or expected.get("name") != name
            or expected.get("args") != args
        ):
            failures += 1
            continue
        result = row.get("tool_result")
        disposition = row.get("disposition")
        counts_toward_budget = row.get("counts_toward_budget")
        if (
            not isinstance(result, str)
            or not result
            or disposition not in disposition_budget
            or type(counts_toward_budget) is not bool
            or counts_toward_budget != disposition_budget.get(disposition)
        ):
            failures += 1
            continue
        observed_tool_calls[key] = row
    if set(observed_tool_calls) != set(expected_tool_calls):
        failures += 1

    preview_path = _artifact_path(artifacts, "preview_llm_log", required=False)
    preview_rows = (
        _read_jsonl_strict(preview_path, "preview LLM telemetry")
        if preview_path is not None
        else []
    )
    if preview_path is None:
        failures += 1
    if len(preview_rows) != 1:
        failures += 1
    preview_retry = battle.get("preview_retry")
    preview_attempts = (
        _optional_counter(preview_retry, "attempt_count")
        if isinstance(preview_retry, Mapping)
        else None
    )
    preview_prompt_tokens = 0
    preview_completion_tokens = 0
    for row in preview_rows:
        if row.get("battle_tag") != battle_tag:
            failures += 1
        if row.get("status") != battle.get("preview_status"):
            failures += 1
        if row.get("attempt_count") != preview_attempts:
            failures += 1
        attempt_usage = row.get("attempt_usage")
        if (
            not isinstance(attempt_usage, list)
            or preview_attempts is None
            or len(attempt_usage) != preview_attempts
            or (
                isinstance(preview_retry, Mapping)
                and attempt_usage != preview_retry.get("attempt_usage")
            )
        ):
            failures += 1
            attempt_usage = []
        for expected_attempt, attempt in enumerate(attempt_usage, start=1):
            if (
                not isinstance(attempt, Mapping)
                or attempt.get("attempt") != expected_attempt
            ):
                failures += 1
                continue
            for field in ("prompt_tokens", "completion_tokens"):
                value = attempt.get(field)
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    failures += 1
            if attempt.get("error_type") is None and (
                attempt.get("provider_model") != provider_model
                or attempt.get("endpoint_mode") != endpoint_mode
            ):
                failures += 1
            if isinstance(attempt.get("prompt_tokens"), int) and not isinstance(
                attempt.get("prompt_tokens"), bool
            ):
                preview_prompt_tokens += max(0, attempt["prompt_tokens"])
            if isinstance(attempt.get("completion_tokens"), int) and not isinstance(
                attempt.get("completion_tokens"), bool
            ):
                preview_completion_tokens += max(0, attempt["completion_tokens"])
        if not isinstance(row.get("user_prompt"), str) or not row.get("user_prompt"):
            failures += 1
        if not isinstance(row.get("response"), str):
            failures += 1
        if row.get("status") == "llm_ok":
            preview_user_prompt = row.get("user_prompt")
            prompt_roster = (
                _lead_roster_from_preview_prompt(preview_user_prompt)
                if isinstance(preview_user_prompt, str)
                else None
            )
            if prompt_roster is None or not preview_response_supports_order(
                row, len(prompt_roster)
            ):
                failures += 1
        if preview_memory_enabled and len(lead_decisions) == 1:
            if row.get("status") != "llm_ok":
                failures += 1
            failures += _preview_memory_crosscheck_failures(
                row, next(iter(lead_decisions.values())), config
            )
    if battle.get("preview_usage_complete") is not True:
        failures += 1
    if battle.get("preview_prompt_tokens") != preview_prompt_tokens:
        failures += 1
    if battle.get("preview_completion_tokens") != preview_completion_tokens:
        failures += 1
    if battle.get("token_accounting_verified") is not True:
        failures += 1
    return {
        "prompt_telemetry_failures": failures,
        "langgraph_prompt_records": len(llm_rows),
        "langgraph_tool_records": len(tool_rows),
        "preview_prompt_records": len(preview_rows),
        "nondeterministic_decisions": len(nondeterministic),
    }


def normalize_runner_result(
    job: Mapping[str, Any], envelope: Mapping[str, Any]
) -> dict[str, Any]:
    """Join one frozen schedule job to its committed N=1 runner envelope.

    The battle runner deliberately writes a nested ``config+battle+artifacts``
    result.  The analyzer consumes one flat row per assignment.  This function
    is the single audited bridge between those contracts: it verifies the
    assignment/config, preserves the schedule's pairing identity, flattens
    battle and memory metrics, and derives every hard-failure counter.

    Gameplay cannot prove that a TRAIN postrun later succeeded.  Therefore
    every authoring hard counter must be explicit in ``postrun``/
    ``hard_failures``; a bare ``completed=true`` never certifies a child.
    """
    if envelope.get("schema") != "pokechamp-evolution-battle-result-v1":
        raise EvolutionAnalysisError("unknown runner result envelope schema")
    job_id = job.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise EvolutionAnalysisError("schedule job has no job_id")
    if envelope.get("assignment_id") != job_id:
        raise EvolutionAnalysisError("runner result assignment differs from schedule")

    config = _required_mapping(envelope.get("config"), "config")
    battle = _required_mapping(envelope.get("battle"), "battle")
    artifacts = _required_mapping(envelope.get("artifacts"), "artifacts")

    if config.get("backend") != REGISTERED_LLM_BACKEND:
        raise EvolutionAnalysisError(
            "runner backend differs from the registered local-client contract"
        )
    if config.get("llm_endpoint_mode") != REGISTERED_LLM_ENDPOINT_MODE:
        raise EvolutionAnalysisError(
            "runner LLM endpoint differs from the registered local-client contract"
        )

    if config.get("enable_llm_lead_selection") is not True:
        raise EvolutionAnalysisError(
            "runner disabled the registered LLM lead-selection contract"
        )
    preview_memory_enabled = (
        config.get("memory_mode") != "off"
        and config.get("enable_llm_lead_selection") is True
    )
    if (
        type(config.get("preview_memory_enabled")) is not bool
        or config.get("preview_memory_enabled") is not preview_memory_enabled
        or preview_memory_enabled is not True
    ):
        raise EvolutionAnalysisError(
            "runner preview-memory marker differs from the registered contract"
        )

    for field in ("memory_mode", "memory_layers"):
        if config.get(field) != job.get(field):
            raise EvolutionAnalysisError(
                f"runner config {field} differs from schedule job"
            )
    if config.get("seed") != job.get("lineage_seed"):
        raise EvolutionAnalysisError("runner seed differs from schedule job")
    if config.get("team_offset") != job.get("matchup_index"):
        raise EvolutionAnalysisError("runner team offset differs from schedule job")
    if job.get("experience_index") is not None and config.get(
        "memory_experience_index"
    ) != job.get("experience_index"):
        raise EvolutionAnalysisError(
            "runner memory experience index differs from schedule job"
        )

    snapshot_hashes = {
        value
        for value in (
            config.get("memory_snapshot_hash"),
            battle.get("memory_snapshot_hash"),
        )
        if isinstance(value, str) and value
    }
    if len(snapshot_hashes) != 1:
        raise EvolutionAnalysisError("runner snapshot hashes are missing or disagree")
    snapshot_hash = next(iter(snapshot_hashes))

    store_start_values = {
        value
        for value in (
            config.get("memory_store_hash_start"),
            battle.get("memory_store_hash_start"),
        )
        if isinstance(value, str) and value
    }
    if len(store_start_values) != 1:
        raise EvolutionAnalysisError(
            "runner start store hashes are missing or disagree"
        )
    store_start = next(iter(store_start_values))
    store_end = battle.get("memory_store_hash_end")
    if not isinstance(store_end, str) or not store_end:
        raise EvolutionAnalysisError("runner end store hash is missing")

    expected_team_fields = (
        (
            "player",
            "player_team_idx",
            "player_packed_sha256",
            "expected_player_team_fingerprint",
            "actual_player_team_fingerprint",
        ),
        (
            "opponent",
            "opponent_team_idx",
            "opponent_packed_sha256",
            "expected_opponent_team_fingerprint",
            "actual_opponent_team_fingerprint",
        ),
    )
    team_mismatch = config.get("team_offset") != job.get("matchup_index")
    for (
        _,
        index_field,
        job_hash_field,
        expected_field,
        actual_field,
    ) in expected_team_fields:
        expected_hash = job.get(job_hash_field)
        team_mismatch = team_mismatch or battle.get(index_field) != job.get(index_field)
        team_mismatch = team_mismatch or battle.get(expected_field) != expected_hash
        team_mismatch = team_mismatch or battle.get(actual_field) != expected_hash
    rejections = 0
    for field in ("player_team_rejections", "opponent_team_rejections"):
        value = battle.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            team_mismatch = True
        else:
            rejections += value
    team_mismatch = (
        team_mismatch
        or rejections > 0
        or battle.get("team_integrity_verified") is not True
    )

    memory = _required_mapping(battle.get("memory"), "battle.memory")
    memory_failopen = _optional_counter(memory, "memory_failopen_count")
    if memory_failopen is None:
        raise EvolutionAnalysisError("runner memory summary has no fail-open count")
    for field in ("memory_retrieval_errors", "memory_telemetry_errors"):
        memory_failopen += _counter(battle, field)
    telemetry_audit = _decision_telemetry_audit(battle, artifacts)
    prompt_audit = _prompt_telemetry_audit(
        battle,
        artifacts,
        telemetry_audit["decision_rows"],
        provider_model=REGISTERED_LLM_PROVIDER_MODEL,
        endpoint_mode=REGISTERED_LLM_ENDPOINT_MODE,
        preview_memory_enabled=preview_memory_enabled,
        config=config,
    )

    explicit_sources = [
        source
        for source in (
            envelope.get("hard_failures"),
            envelope.get("audit"),
            envelope.get("postrun"),
        )
        if isinstance(source, Mapping)
    ]

    def explicit(field: str) -> int | None:
        values = [
            value
            for source in explicit_sources
            if (value := _optional_counter(source, field)) is not None
        ]
        return max(values) if values else None

    postrun = envelope.get("postrun")
    writable = bool(job.get("writes_store"))
    authoring_audit_complete = (not writable) or all(
        explicit(field) is not None for field in AUTHORING_HARD_FAILURE_FIELDS
    )

    def authoring_counter(field: str) -> int:
        value = explicit(field)
        if value is not None:
            return value
        # Unknown authoring state is a hard failure, not an inferred zero.
        return int(writable)

    derived_hard = {
        "hidden_leak_count": max(
            telemetry_audit["hidden_leak_count"],
            authoring_counter("hidden_leak_count"),
        ),
        "store_mutation_count": int(
            battle.get("memory_store_mutated") is not False
            or bool(battle.get("memory_store_verification_error"))
            or store_start != store_end
        ),
        "team_mismatch_count": int(team_mismatch),
        "memory_failopen_count": memory_failopen,
        # ``estimated_tokens`` is the injected size and is deliberately zero
        # for M0 shadow decisions.  The service summary separately audits the
        # retrieved (but not injected) context, so both sources are required
        # to enforce the 600-token contract in every arm.
        "token_ceiling_violations": max(
            telemetry_audit["token_ceiling_violations"],
            _optional_counter(memory, "token_ceiling_violations") or 0,
        ),
        "postrun_failures": authoring_counter("postrun_failures"),
        "hard_harm_count": max(
            _optional_counter(memory, "hard_harm_count") or 0,
            authoring_counter("hard_harm_count"),
        ),
        # Matching both scheduled content fingerprints proves that this runner
        # used the already-protected/frozen split selected by the scheduler.
        "protected_split_violations": max(
            int(team_mismatch), authoring_counter("protected_split_violations")
        ),
        "public_validation_failures": authoring_counter("public_validation_failures"),
        "mechanics_validation_failures": authoring_counter(
            "mechanics_validation_failures"
        ),
        "prompt_telemetry_failures": prompt_audit["prompt_telemetry_failures"],
    }
    hard_failures = {
        field: max(derived_hard[field], explicit(field) or 0)
        for field in HARD_FAILURE_FIELDS
    }

    in_turn_llm_calls = _counter(battle, "llm_calls")
    preview_retry = battle.get("preview_retry")
    if preview_retry is None:
        preview_attempts = 0
    elif isinstance(preview_retry, Mapping):
        preview_attempts = _optional_counter(preview_retry, "attempt_count") or 0
    else:
        raise EvolutionAnalysisError("runner preview_retry must be an object")
    llm_calls_total = in_turn_llm_calls + preview_attempts

    row = dict(job)
    row.update(dict(battle))
    for field, value in memory.items():
        row.setdefault(str(field), value)
    row.update(hard_failures)
    row.update(
        {
            "job_id": job_id,
            "phase": job.get("phase"),
            "arm": job.get("arm"),
            "lineage": job.get("lineage"),
            "matchup_id": job.get("matchup_id"),
            "memory_snapshot_ref": job.get("memory_snapshot"),
            "memory_snapshot_hash": snapshot_hash,
            "memory_store_hash_start": store_start,
            "memory_store_hash_end": store_end,
            "action_changes": telemetry_audit["action_changes"],
            "langgraph_prompt_records": prompt_audit["langgraph_prompt_records"],
            "langgraph_tool_records": prompt_audit["langgraph_tool_records"],
            "preview_prompt_records": prompt_audit["preview_prompt_records"],
            "preview_memory_enabled": preview_memory_enabled,
            "nondeterministic_decisions": prompt_audit["nondeterministic_decisions"],
            "llm_call_count_semantics": (
                battle.get("llm_call_count_semantics")
                or "legacy_graph_state_successes_v1"
            ),
            "in_turn_llm_calls": in_turn_llm_calls,
            "preview_llm_calls": preview_attempts,
            "llm_calls_total": llm_calls_total,
            # The promotion cost gate is explicitly total calls.  Retain the
            # historical runner value above under ``in_turn_llm_calls``.
            "llm_calls": llm_calls_total,
            "result_committed_at": envelope.get("committed_at"),
            "runner_config": dict(config),
            "artifacts": dict(artifacts),
            "postrun_audit_complete": authoring_audit_complete,
        }
    )
    expected_snapshot = job.get(
        "expected_memory_snapshot_hash", job.get("resolved_memory_snapshot_hash")
    )
    if expected_snapshot is not None:
        row["expected_memory_snapshot_hash"] = expected_snapshot
    postrun_mapping = postrun if isinstance(postrun, Mapping) else {}
    for field in (
        "candidate_disposition",
        "candidate_dispositions",
        "trigger_precision",
        "trigger_precision_numerator",
        "trigger_precision_denominator",
    ):
        if field in postrun_mapping:
            row[field] = postrun_mapping[field]
    return row


def _outcome(row: Mapping[str, Any]) -> int:
    if row.get("finished") is not True:
        raise EvolutionAnalysisError("unresolved battle remains in the denominator")
    outcome = row.get("outcome")
    if outcome == "win":
        return 1
    if outcome in {"loss", "tie"}:
        return 0
    raise EvolutionAnalysisError(f"invalid/unresolved outcome: {outcome!r}")


def _memory_store_hashes(row: Mapping[str, Any]) -> tuple[Any, Any]:
    """Accept current runner names and the earlier normalized aliases."""
    start = row.get("memory_store_hash_start", row.get("store_hash_before"))
    end = row.get("memory_store_hash_end", row.get("store_hash_after"))
    return start, end


def _validate_holdout_row(row: Mapping[str, Any]) -> None:
    missing = REQUIRED_HOLDOUT_FIELDS - set(row)
    if missing:
        raise EvolutionAnalysisError(f"holdout row missing fields: {sorted(missing)}")
    if row.get("phase") != "holdout" or row.get("arm") not in {"M1", "M4"}:
        raise EvolutionAnalysisError("primary rows must be HOLDOUT M1/M4")
    if row.get("lineage") not in {1, 2, 3}:
        raise EvolutionAnalysisError("holdout lineage must be 1, 2, or 3")
    if row.get("preview_memory_enabled") is not True:
        raise EvolutionAnalysisError("holdout preview-memory contract is disabled")
    if not isinstance(row.get("matchup_id"), str) or not row["matchup_id"]:
        raise EvolutionAnalysisError("holdout matchup_id is missing")
    _outcome(row)
    for field in (
        "prompt_tokens",
        "completion_tokens",
        "elapsed_seconds",
    ):
        _numeric(row, field)
    for field in (
        "llm_calls",
        "json_parse_failures",
        "action_fallbacks",
        *HARD_FAILURE_FIELDS,
    ):
        _counter(row, field)
    snapshot = row.get("memory_snapshot_hash")
    before, after = _memory_store_hashes(row)
    if not all(isinstance(value, str) and value for value in (snapshot, before, after)):
        raise EvolutionAnalysisError("holdout store hashes must be non-empty strings")
    # Snapshot-object hashes include immutable descriptors; start/end are core
    # store hashes.  These are separate hash domains and must not be compared.
    if before != after:
        raise EvolutionAnalysisError("holdout memory store hash changed")
    requested = row.get("expected_memory_snapshot_hash")
    if requested is not None and requested != snapshot:
        raise EvolutionAnalysisError("actual memory snapshot differs from expected arm")


def validate_results_against_schedule(
    records: Sequence[Mapping[str, Any]], schedule: Mapping[str, Any]
) -> None:
    """Require one terminal result for every planned assignment and no eval write."""
    validate_schedule(schedule)
    jobs = {job["job_id"]: job for job in schedule["jobs"]}
    rows: dict[str, Mapping[str, Any]] = {}
    for row in records:
        job_id = row.get("job_id")
        if not isinstance(job_id, str) or job_id not in jobs or job_id in rows:
            raise EvolutionAnalysisError(
                f"missing/duplicate/unknown job result: {job_id}"
            )
        rows[job_id] = row
    if set(rows) != set(jobs):
        missing = sorted(set(jobs) - set(rows))
        raise EvolutionAnalysisError(f"schedule results incomplete: {missing[:5]}")
    for job_id, job in jobs.items():
        row = rows[job_id]
        if row.get("preview_memory_enabled") is not True:
            raise EvolutionAnalysisError(
                f"{job_id} did not record the registered preview-memory contract"
            )
        for field in ("phase", "arm", "lineage", "matchup_id"):
            if row.get(field) != job.get(field):
                raise EvolutionAnalysisError(
                    f"{job_id} differs from schedule field {field}"
                )
        _outcome(row)
        if job["phase"] in {"dev", "holdout"}:
            if job.get("writes_store") is not False:
                raise EvolutionAnalysisError(f"{job_id} scheduled an eval write")
            start, end = _memory_store_hashes(row)
            if not start or start != end:
                raise EvolutionAnalysisError(f"{job_id} mutated a frozen eval store")


def _paired_metric(
    cells: Sequence[Mapping[str, Any]], field: str
) -> dict[str, float] | None:
    values = [
        (_optional_metric(cell["M1"], field), _optional_metric(cell["M4"], field))
        for cell in cells
    ]
    if any(baseline is None or evolved is None for baseline, evolved in values):
        return None
    baseline = statistics.fmean(value[0] for value in values if value[0] is not None)
    evolved = statistics.fmean(value[1] for value in values if value[1] is not None)
    relative = 0.0 if baseline == 0 else 100.0 * (evolved - baseline) / baseline
    return {
        "M1_mean": baseline,
        "M4_mean": evolved,
        "paired_mean_delta": evolved - baseline,
        "relative_delta_pct": relative,
    }


def _optional_metric(row: Mapping[str, Any], field: str) -> float | None:
    value = row.get(field)
    if value is None:
        memory = row.get("memory")
        if isinstance(memory, Mapping):
            value = memory.get(field)
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise EvolutionAnalysisError(f"{field} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise EvolutionAnalysisError(f"{field} must be finite")
    return number


def _candidate_dispositions(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for row in records:
        raw_counts = row.get("candidate_dispositions")
        if isinstance(raw_counts, Mapping):
            for name, value in raw_counts.items():
                if isinstance(name, str) and type(value) is int and value >= 0:
                    counts[name] += value
            continue
        disposition = row.get("candidate_disposition")
        if isinstance(disposition, str) and disposition:
            counts[disposition] += 1
    return dict(sorted(counts.items()))


def _variance_components(matrix: Sequence[Sequence[float]]) -> dict[str, float]:
    rows = len(matrix)
    columns = len(matrix[0])
    grand = statistics.fmean(value for row in matrix for value in row)
    row_means = [statistics.fmean(row) for row in matrix]
    column_means = [
        statistics.fmean(matrix[row][column] for row in range(rows))
        for column in range(columns)
    ]
    ss_row = columns * sum((value - grand) ** 2 for value in row_means)
    ss_column = rows * sum((value - grand) ** 2 for value in column_means)
    ss_error = sum(
        (matrix[row][column] - row_means[row] - column_means[column] + grand) ** 2
        for row in range(rows)
        for column in range(columns)
    )
    ms_row = ss_row / (rows - 1)
    ms_column = ss_column / (columns - 1)
    ms_error = ss_error / ((rows - 1) * (columns - 1))
    return {
        "lineage": max(0.0, (ms_row - ms_error) / columns),
        "matchup": max(0.0, (ms_column - ms_error) / rows),
        "residual": max(0.0, ms_error),
    }


def estimate_followup_sample(
    effect_matrix: Sequence[Sequence[float]],
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    minimum_effect: float = 0.10,
) -> dict[str, Any]:
    """Pilot sizing using discordance plus two-way ANOVA variance components."""
    rows = len(effect_matrix)
    columns = len(effect_matrix[0])
    flat = [value for row in effect_matrix for value in row]
    observed = abs(statistics.fmean(flat))
    effect = max(observed, minimum_effect)
    discordance = statistics.fmean(abs(value) for value in flat)
    z = NormalDist().inv_cdf(1 - alpha / 2) + NormalDist().inv_cdf(power)
    paired_variance = max(discordance - effect**2, 1e-12)
    naive_cells = math.ceil((z**2) * paired_variance / (effect**2))
    components = _variance_components(effect_matrix)

    best: tuple[int, int, int] | None = None
    for lineages in range(max(4, rows), 201):
        for matchups in range(columns, 1001):
            variance = (
                components["lineage"] / lineages
                + components["matchup"] / matchups
                + components["residual"] / (lineages * matchups)
            )
            if variance <= 0 or effect / math.sqrt(variance) >= z:
                candidate = (lineages * matchups, lineages, matchups)
                if best is None or candidate < best:
                    best = candidate
                break
    return {
        "alpha": alpha,
        "power": power,
        "observed_abs_delta": observed,
        "effect_used": effect,
        "effect_floor_reason": (
            "promotion-threshold floor"
            if observed < minimum_effect
            else "observed pilot"
        ),
        "discordance_rate": discordance,
        "lineage_delta_variance": (
            statistics.variance(statistics.fmean(row) for row in effect_matrix)
            if rows > 1
            else 0.0
        ),
        "variance_components": components,
        "naive_independent_paired_cells": naive_cells,
        "two_way_recommendation": (
            {
                "lineages": best[1],
                "matchups": best[2],
                "paired_cells": best[0],
                "live_battles_for_M1_M4": 2 * best[0],
            }
            if best is not None
            else None
        ),
        "warning": (
            "R=3 gives an unstable lineage variance estimate; re-estimate "
            "after expansion."
        ),
    }


def analyze_agenticsts_evolution(
    records: Sequence[Mapping[str, Any]],
    *,
    bootstrap_samples: int = BOOTSTRAP_SAMPLES,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    max_token_regression_pct: float = 5.0,
    max_call_regression_pct: float = 5.0,
    max_time_regression_pct: float = 10.0,
    expected_p0_hash: str | None = None,
    expected_s30_hashes: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """Validate and analyze exactly 90 paired M4-M1 HOLDOUT cells."""
    holdout = [row for row in records if row.get("phase") == "holdout"]
    if len(holdout) != 180:
        raise EvolutionAnalysisError(
            f"expected 180 HOLDOUT arm rows, found {len(holdout)}"
        )
    for row in holdout:
        _validate_holdout_row(row)

    indexed: dict[tuple[int, str], dict[str, Mapping[str, Any]]] = {}
    for row in holdout:
        key = (int(row["lineage"]), str(row["matchup_id"]))
        arms = indexed.setdefault(key, {})
        arm = str(row["arm"])
        if arm in arms:
            raise EvolutionAnalysisError(f"duplicate HOLDOUT arm for {key}: {arm}")
        arms[arm] = row
    if len(indexed) != 90 or any(
        set(arms) != {"M1", "M4"} for arms in indexed.values()
    ):
        raise EvolutionAnalysisError("HOLDOUT must contain 90 complete M1/M4 pairs")

    matchup_sets = {
        lineage: {matchup for (lin, matchup) in indexed if lin == lineage}
        for lineage in (1, 2, 3)
    }
    if any(len(values) != 30 for values in matchup_sets.values()) or not (
        matchup_sets[1] == matchup_sets[2] == matchup_sets[3]
    ):
        raise EvolutionAnalysisError("lineages do not share the same 30 matchups")
    matchups = sorted(matchup_sets[1])

    # Frozen P0 is common; S30 is constant within each lineage.  Null evolution
    # may legitimately give two lineages the same S30 hash, so cross-lineage
    # uniqueness is not required.
    p0_hashes = {str(arms["M1"]["memory_snapshot_hash"]) for arms in indexed.values()}
    if len(p0_hashes) != 1:
        raise EvolutionAnalysisError("M1 does not use one common frozen P0")
    actual_p0_hash = next(iter(p0_hashes))
    if expected_p0_hash is not None and actual_p0_hash != expected_p0_hash:
        raise EvolutionAnalysisError("M1 snapshot hash differs from expected P0")
    lineage_s30 = {}
    for lineage in (1, 2, 3):
        hashes = {
            str(indexed[(lineage, matchup)]["M4"]["memory_snapshot_hash"])
            for matchup in matchups
        }
        if len(hashes) != 1:
            raise EvolutionAnalysisError(f"lineage {lineage} S30 changed in HOLDOUT")
        lineage_s30[lineage] = hashes.pop()
        if expected_s30_hashes is not None:
            expected = expected_s30_hashes.get(lineage)
            if expected is None or lineage_s30[lineage] != expected:
                raise EvolutionAnalysisError(
                    f"lineage {lineage} snapshot hash differs from expected S30"
                )

    cells: list[dict[str, Any]] = []
    effect_matrix: list[list[int]] = []
    per_lineage: list[dict[str, Any]] = []
    for lineage in (1, 2, 3):
        effects = []
        m1_wins = m4_wins = m4_gain = m4_harm = 0
        for matchup in matchups:
            arms = indexed[(lineage, matchup)]
            m1 = _outcome(arms["M1"])
            m4 = _outcome(arms["M4"])
            effect = m4 - m1
            effects.append(effect)
            m1_wins += m1
            m4_wins += m4
            m4_gain += m4 == 1 and m1 == 0
            m4_harm += m4 == 0 and m1 == 1
            cells.append(
                {
                    "lineage": lineage,
                    "matchup_id": matchup,
                    "M1_won": m1,
                    "M4_won": m4,
                    "effect": effect,
                    "M1": arms["M1"],
                    "M4": arms["M4"],
                }
            )
        effect_matrix.append(effects)
        per_lineage.append(
            {
                "lineage": lineage,
                "seed": LINEAGE_SEEDS[lineage - 1],
                "n_pairs": 30,
                "M1_wins": m1_wins,
                "M4_wins": m4_wins,
                "M4_win_M1_nonwin": m4_gain,
                "M4_nonwin_M1_win": m4_harm,
                "delta_pp": 100.0 * statistics.fmean(effects),
                "mcnemar_exact_p": exact_mcnemar_p(m4_gain, m4_harm),
                "S30_hash": lineage_s30[lineage],
            }
        )

    bootstrap = two_way_cluster_bootstrap(
        effect_matrix,
        samples=bootstrap_samples,
        seed=bootstrap_seed,
    )
    delta_pp = bootstrap["effect"]
    ci_low, ci_high = bootstrap["ci95"]

    metrics: dict[str, Any] = {}
    for field in (
        "own_survivors",
        "opponent_survivors",
        "survivor_difference",
        "turns",
        "json_parse_failures",
        "action_fallbacks",
        "prompt_tokens",
        "completion_tokens",
        "llm_calls",
        "elapsed_seconds",
        "memory_l4_hit_rate",
        "memory_l5_hit_rate",
        "memory_avg_retrieval_latency_ms",
        "action_changes",
        "trigger_precision",
    ):
        summary = _paired_metric(cells, field)
        if summary is not None:
            metrics[field] = summary
    total_token_cells = []
    for cell in cells:
        baseline = _numeric(cell["M1"], "prompt_tokens") + _numeric(
            cell["M1"], "completion_tokens"
        )
        evolved = _numeric(cell["M4"], "prompt_tokens") + _numeric(
            cell["M4"], "completion_tokens"
        )
        total_token_cells.append((baseline, evolved))
    m1_tokens = statistics.fmean(pair[0] for pair in total_token_cells)
    m4_tokens = statistics.fmean(pair[1] for pair in total_token_cells)
    token_relative = (
        0.0 if m1_tokens == 0 else 100 * (m4_tokens - m1_tokens) / m1_tokens
    )
    metrics["total_tokens"] = {
        "M1_mean": m1_tokens,
        "M4_mean": m4_tokens,
        "paired_mean_delta": m4_tokens - m1_tokens,
        "relative_delta_pct": token_relative,
    }

    hard_totals = {
        field: sum(_counter(row, field) for row in records)
        for field in HARD_FAILURE_FIELDS
    }
    hard_gate = all(value == 0 for value in hard_totals.values())
    all_lineages_nonnegative = all(row["delta_pp"] >= 0 for row in per_lineage)
    token_gate = token_relative <= max_token_regression_pct
    call_gate = metrics["llm_calls"]["relative_delta_pct"] <= max_call_regression_pct
    time_gate = (
        metrics["elapsed_seconds"]["relative_delta_pct"] <= max_time_regression_pct
    )
    parse_gate = metrics["json_parse_failures"]["paired_mean_delta"] <= 0
    fallback_gate = metrics["action_fallbacks"]["paired_mean_delta"] <= 0
    promotion = (
        delta_pp >= 10.0
        and all_lineages_nonnegative
        and ci_low > 0
        and hard_gate
        and token_gate
        and call_gate
        and time_gate
        and parse_gate
        and fallback_gate
    )
    followup = estimate_followup_sample(effect_matrix)
    return {
        "schema": "pokechamp-agenticsts-analysis-v1",
        "validation": {
            "status": "passed",
            "holdout_arm_rows": len(holdout),
            "paired_cells": len(cells),
            "lineages": 3,
            "matchups": 30,
            "ties_counted_as_nonwins": True,
        },
        "primary": {
            "estimand": "M4_minus_M1_win_risk_difference",
            "delta_pp": delta_pp,
            "two_way_cluster_bootstrap_ci95_pp": [ci_low, ci_high],
            "bootstrap_samples": bootstrap_samples,
            "bootstrap_seed": bootstrap_seed,
            "bootstrap_method": bootstrap["method"],
        },
        "per_lineage": per_lineage,
        "paired_cells": [
            {key: value for key, value in cell.items() if key not in {"M1", "M4"}}
            for cell in cells
        ],
        "secondary": metrics,
        "candidate_dispositions": _candidate_dispositions(records),
        "hard_failure_totals": hard_totals,
        "gates": {
            "aggregate_delta_at_least_10pp": delta_pp >= 10.0,
            "all_lineages_nonnegative": all_lineages_nonnegative,
            "bootstrap_lower_bound_positive": ci_low > 0,
            "hard_failures_zero": hard_gate,
            "tokens_within_5pct": token_gate,
            "calls_within_5pct": call_gate,
            "elapsed_within_10pct": time_gate,
            "parse_failures_nonworse": parse_gate,
            "action_fallbacks_nonworse": fallback_gate,
            "promotion": promotion,
            "decision": "promote" if promotion else "experimental_default_off",
        },
        "followup_sample_estimate": followup,
        "snapshot_hashes": {
            "P0": actual_p0_hash,
            "S30_by_lineage": lineage_s30,
        },
    }


def load_result_records(path: Path) -> list[dict[str, Any]]:
    """Load normalized results from JSONL, a JSON list, or ``{"results": [...]}``."""
    records: Any
    try:
        if path.suffix == ".jsonl":
            records = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        else:
            value = json.loads(path.read_text(encoding="utf-8"))
            records = value.get("results") if isinstance(value, dict) else value
    except (OSError, json.JSONDecodeError) as exc:
        raise EvolutionAnalysisError(f"cannot read results {path}: {exc}") from exc
    if not isinstance(records, list) or not all(
        isinstance(row, dict) for row in records
    ):
        raise EvolutionAnalysisError("result artifact must contain a list of objects")
    return [dict(row) for row in records]


__all__ = [
    "BOOTSTRAP_SAMPLES",
    "BOOTSTRAP_SEED",
    "AUTHORING_HARD_FAILURE_FIELDS",
    "EvolutionAnalysisError",
    "EXPECTED_JOB_COUNTS",
    "HARD_FAILURE_FIELDS",
    "LINEAGE_ROTATIONS",
    "LINEAGE_SEEDS",
    "analyze_agenticsts_evolution",
    "build_agenticsts_schedule",
    "estimate_followup_sample",
    "exact_mcnemar_p",
    "load_result_records",
    "normalize_runner_result",
    "two_way_cluster_bootstrap",
    "validate_results_against_schedule",
    "validate_schedule",
]
