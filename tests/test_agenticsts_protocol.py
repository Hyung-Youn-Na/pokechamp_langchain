"""Focused fake-run tests for the complete AgenticSTS protocol controller."""

from __future__ import annotations

import errno
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest

from pokechamp.memory.evaluation import HARD_FAILURE_FIELDS, build_agenticsts_schedule
from pokechamp.memory.evolution.artifacts import (
    artifact_descriptor,
    canonical_json_bytes,
    sha256_file,
)
from pokechamp.memory.evolution.models import Assignment
from pokechamp.memory.evolution.snapshots import Snapshot, SnapshotRepository
from pokechamp.memory.protocol import (
    AgenticSTSProtocolController,
    Gate0Error,
    JobContext,
    JobExecution,
    ProtocolError,
    ProtocolFrozenArtifacts,
    ProtocolIdentityError,
    ProtocolManifests,
    ProtocolRuntimeConfig,
    REGISTERED_PROCESS_ENVIRONMENT,
    RELIABILITY_BLOCK_ID,
    SubprocessProtocolExecutor,
    _implementation_contract_files,
    _postrun_audit,
    _source_contract_hash,
    holdout_consumption_marker_path,
)
from pokechamp.memory.splits import (
    DYNAMIC_V2_MANIFEST_NAME,
    DYNAMIC_V2_MANIFEST_SHA256,
    DYNAMIC_V2_PACKED_SET_SHA256,
    DYNAMIC_V2_PACKED_SHA256,
    DYNAMIC_V2_TEAM_COUNT,
    SPLIT_COUNTS,
    build_authoring_protected_ledger,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SHOWDOWN_COMMIT = "e64915c0eab066db1d3e732b1280386468dd7415"
SHOWDOWN_RUNTIME_SHA256 = (
    "dfc0c1c8d9468c5dea27a6bdfcf12dfb7e04cde9484190cf10f5c856479d4c9b"
)
AUTHORING_CONTRACT_FILES = ("pokechamp/memory/evolution/authoring.py",)
FREEZE_CONTRACT_FILES = (
    "poke_env/data/download.py",
    "poke_env/player/team_util.py",
    "pokechamp/memory/splits.py",
    "scripts/exp/freeze_agenticsts_splits.py",
    "scripts/exp/select_dynamic_teams.py",
)
PROJECT_AUTHOR_PROMPT_HASH = _source_contract_hash(
    PROJECT_ROOT, AUTHORING_CONTRACT_FILES
)


def test_postrun_audit_counts_exposure_and_s30_dispositions_once(tmp_path):
    assignment_id = "lineage-1-exp-30"
    snapshot = Snapshot(
        snapshot_hash="a" * 64,
        path=tmp_path,
        manifest={"experience_index": 30},
        episodes=(),
        guides={},
        skills=(),
        audit={
            "postbattle_updates": [
                {
                    "assignment_id": assignment_id,
                    "candidate_disposition": "probation",
                }
            ],
            "candidate_attempts": [
                {
                    "assignment_id": assignment_id,
                    "disposition": "probation",
                    "gates": [
                        {"gate": "source_trigger", "passed": True},
                    ],
                    "replay_verdicts": [{"hard_harm": False}],
                }
            ],
            "guide_attempts": [],
            "probation_exposures": [
                {
                    "assignment_id": assignment_id,
                    "disposition": "accepted",
                    "judge": {"hard_harm": False},
                },
                {
                    "assignment_id": "another-assignment",
                    "disposition": "rejected",
                    "judge": {"hard_harm": True},
                },
            ],
            "probation_freezes": [
                {
                    "assignment_id": assignment_id,
                    "disposition": "active",
                    "skill_id": "candidate-1",
                }
            ],
        },
    )

    audit = _postrun_audit(snapshot, assignment_id)

    assert audit["candidate_disposition"] == "probation"
    assert audit["candidate_dispositions"] == {
        "accepted": 1,
        "active": 1,
        "probation": 1,
    }
    assert audit["hard_harm_count"] == 0
    assert audit["trigger_precision"] == 1.0


def test_force_active_postrun_counts_episode_mechanics_without_double_counting(
    tmp_path,
):
    assignment_id = "diagnostic-train-1"
    snapshot = Snapshot(
        snapshot_hash="a" * 64,
        path=tmp_path,
        manifest={"experience_index": 1},
        episodes=(),
        guides={},
        skills=(),
        audit={
            "postbattle_updates": [
                {
                    "assignment_id": assignment_id,
                    "candidate_disposition": "forced_active",
                    "episode_gates": [
                        {"gate": "public_info", "passed": True},
                        {"gate": "schema", "passed": True},
                        {"gate": "mechanics", "passed": False},
                    ],
                }
            ],
            "candidate_attempts": [
                {
                    "assignment_id": assignment_id,
                    "disposition": "forced_active",
                    "gates": [{"gate": "mechanics", "passed": False}],
                    "replay_verdicts": [],
                }
            ],
            "guide_attempts": [
                {
                    "assignment_id": assignment_id,
                    "disposition": "rejected",
                    "gates": [{"gate": "mechanics", "passed": False}],
                }
            ],
            "probation_exposures": [],
            "probation_freezes": [],
        },
    )

    default_audit = _postrun_audit(snapshot, assignment_id)
    diagnostic_audit = _postrun_audit(
        snapshot,
        assignment_id,
        include_episode_mechanics_failures=True,
    )

    assert default_audit["mechanics_validation_failures"] == 2
    assert diagnostic_audit["mechanics_validation_failures"] == 3


def _digest(label: str) -> str:
    import hashlib

    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _pool_record(index: int) -> dict[str, Any]:
    return {
        "pool_index": index,
        "path": f"modern_replays/team-{index:03d}.txt",
        "file_sha256": f"sha256:{_digest(f'file:{index}')}",
        "packed_sha256": f"sha256:{_digest(f'packed:{index}')}",
        "dynamic_score": float(index) / 129.0,
        "dynamic_detail": {"fixture": True},
        "quintile": index // 26 + 1,
    }


def _manifest_team(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        field: record[field]
        for field in (
            "pool_index",
            "path",
            "file_sha256",
            "packed_sha256",
            "dynamic_score",
            "quintile",
        )
    }


def _manifest(
    split: str,
    selected_indices: Mapping[str, Sequence[int]],
    ledger_sha: str,
    pool_sha: str,
    dataset_revision: str,
) -> dict[str, Any]:
    def side(role: str) -> dict[str, Any]:
        selected = [
            _manifest_team(_pool_record(index)) for index in selected_indices[role]
        ]
        return {
            "set": "modern_replays",
            "indices": [team["pool_index"] for team in selected],
            "teams": selected,
            "allocation": {
                "role": role,
                "split": split,
                "per_quintile": SPLIT_COUNTS[split],
                "quintiles": [1, 2, 3, 4, 5],
                "order": "role_then_train_dev_holdout;seeded_shuffle",
            },
        }

    count = SPLIT_COUNTS[split] * 5
    return {
        "version": 3,
        "schema": "pokechamp-fixed-team-manifest-v3",
        "mode": "fixed",
        "immutable": True,
        "battle_format": "gen9ou",
        "split": split,
        "n_battles": count,
        "seed": 20260714,
        "dataset": {
            "set": "modern_replays",
            "revision": dataset_revision,
            "pool_size": 130,
            "pool_ledger_sha256": f"sha256:{pool_sha}",
        },
        "protected_ledger_sha256": f"sha256:{ledger_sha}",
        "player": side("player"),
        "opponent": side("opponent"),
    }


def _artifact_entry(path: Path) -> dict[str, Any]:
    return {"sha256": f"sha256:{sha256_file(path)}", "bytes": path.stat().st_size}


def _fixture(tmp_path: Path) -> dict[str, Any]:
    p0_source = PROJECT_ROOT / "pokechamp" / "memory" / "seed" / "gen9ou-v2"
    p0_audit_path = p0_source / "audit.json"
    p0_audit = json.loads(p0_audit_path.read_text(encoding="utf-8"))
    p0_audit_content_hash = _digest(canonical_json_bytes(p0_audit).decode("utf-8"))
    dynamic_hashes = list(DYNAMIC_V2_PACKED_SHA256)
    node_runtime = {
        "node_executable": "/fixture/bin/node",
        "node_version": "v24.18.0",
        "npm_executable": "/fixture/bin/npm",
        "npm_version": "11.16.0",
        "package_json_sha256": f"sha256:{_digest('fixture-package-json')}",
        "package_lock_sha256": f"sha256:{_digest('fixture-package-lock')}",
        "npm_dependency_tree_sha256": (
            f"sha256:{_digest('fixture-npm-dependency-tree')}"
        ),
    }
    prior_path = tmp_path / "protected.json"
    prior = {
        "schema": "pokechamp-protected-team-ledger-v1",
        "p0_audit": p0_audit["source_team_provenance"]["detail"],
        "protected_packed_sha256": dynamic_hashes,
        "sources": [
            {
                "kind": "p0_team_provenance_audit",
                "name": p0_audit_path.name,
                "audit_sha256": f"sha256:{sha256_file(p0_audit_path)}",
                "audit_content_sha256": f"sha256:{p0_audit_content_hash}",
                "status": p0_audit["source_team_provenance"]["status"],
            },
            {
                "kind": "fixed_team_manifest",
                "name": DYNAMIC_V2_MANIFEST_NAME,
                "manifest_sha256": DYNAMIC_V2_MANIFEST_SHA256,
                "protected_team_count": DYNAMIC_V2_TEAM_COUNT,
                "protected_packed_sha256": dynamic_hashes,
                "protected_packed_set_sha256": DYNAMIC_V2_PACKED_SET_SHA256,
            },
        ],
    }
    _write_json(prior_path, prior)
    prior_sha = sha256_file(prior_path)

    pool_path = tmp_path / "pool-ledger.jsonl"
    pool_path.write_bytes(
        b"".join(
            canonical_json_bytes(_pool_record(index), newline=True)
            for index in range(130)
        )
    )
    pool_sha = sha256_file(pool_path)
    dataset_revision = f"v3@sha256:{pool_sha}"
    selected_indices = {
        split: {role: [] for role in ("player", "opponent")}
        for split in ("train", "dev", "holdout")
    }
    for quintile in range(5):
        cursor = quintile * 26
        for role in ("player", "opponent"):
            for split in ("train", "dev", "holdout"):
                count = SPLIT_COUNTS[split]
                selected_indices[split][role].extend(range(cursor, cursor + count))
                cursor += count
        assert cursor == (quintile + 1) * 26
    manifests = {
        split: _manifest(
            split,
            selected_indices[split],
            prior_sha,
            pool_sha,
            dataset_revision,
        )
        for split in ("train", "dev", "holdout")
    }
    manifest_paths: dict[str, Path] = {}
    for split, manifest in manifests.items():
        path = tmp_path / f"{split}.json"
        _write_json(path, manifest)
        manifest_paths[split] = path
    schedule = build_agenticsts_schedule(
        manifests["train"], manifests["dev"], manifests["holdout"]
    )
    schedule_path = tmp_path / "schedule.json"
    _write_json(schedule_path, schedule)
    authoring = build_authoring_protected_ledger(
        prior,
        {"dev": manifests["dev"], "holdout": manifests["holdout"]},
        prior_ledger_sha256=prior_sha,
    )
    authoring_path = tmp_path / "authoring-protected.json"
    _write_json(authoring_path, authoring)

    selected_hashes = {
        team["packed_sha256"]
        for manifest in manifests.values()
        for role in ("player", "opponent")
        for team in manifest[role]["teams"]
    }
    assert len(selected_hashes) == 130
    legality_path = tmp_path / "showdown-legality.json"
    legality = {
        "schema": "pokechamp-showdown-legality-v1",
        "validator": "vendored-pokemon-showdown-validate-team",
        "pokemon_showdown_commit": SHOWDOWN_COMMIT,
        "pokemon_showdown_runtime_sha256": (f"sha256:{SHOWDOWN_RUNTIME_SHA256}"),
        "node_runtime": node_runtime,
        "battle_format": "gen9ou",
        "status": "passed",
        "teams": {
            digest: {"valid": True, "detail": ""} for digest in sorted(selected_hashes)
        },
    }
    _write_json(legality_path, legality)

    frozen_paths = {
        "pool_ledger.jsonl": pool_path,
        "protected_ledger.json": prior_path,
        "authoring_protected_ledger.json": authoring_path,
        "showdown_legality.json": legality_path,
        "train.manifest.json": manifest_paths["train"],
        "dev.manifest.json": manifest_paths["dev"],
        "holdout.manifest.json": manifest_paths["holdout"],
        "schedule.json": schedule_path,
    }
    artifact_manifest_path = tmp_path / "artifact-manifest.json"
    artifact_manifest = {
        "schema": "pokechamp-agenticsts-frozen-data-v1",
        "immutable": True,
        "battle_format": "gen9ou",
        "set": "modern_replays",
        "dataset_revision": dataset_revision,
        "requested_dataset_revision": "v3",
        "seed": 20260714,
        "pool_size": 130,
        "selected_team_count": 130,
        "selected_unique_team_count": 130,
        "schedule_jobs": 326,
        "showdown_validation": "passed",
        "showdown_build": "node build",
        "pokemon_showdown_commit": SHOWDOWN_COMMIT,
        "pokemon_showdown_runtime_sha256": (f"sha256:{SHOWDOWN_RUNTIME_SHA256}"),
        "node_runtime": node_runtime,
        "freeze_contract": {
            "files": list(FREEZE_CONTRACT_FILES),
            "sha256": (
                "sha256:" + _source_contract_hash(PROJECT_ROOT, FREEZE_CONTRACT_FILES)
            ),
        },
        "artifacts": {
            name: _artifact_entry(path) for name, path in frozen_paths.items()
        },
    }
    _write_json(artifact_manifest_path, artifact_manifest)

    snapshots = SnapshotRepository(tmp_path / "snapshots")
    p0 = snapshots.import_store(
        p0_source,
        lineage_id="P0",
        assignment_id="P0",
    )
    contract_root = tmp_path / "contract-root"
    contract_files = set(_implementation_contract_files(PROJECT_ROOT)) | {
        "pokechamp/agents/react_agent.py",
        "pokechamp/agents/common.py",
        "pokechamp/prompts.py",
        *FREEZE_CONTRACT_FILES,
    }
    for relative in sorted(contract_files):
        source = PROJECT_ROOT / relative
        target = contract_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.hardlink_to(source)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            shutil.copyfile(source, target)
    runtime = ProtocolRuntimeConfig(
        project_root=contract_root,
        script=contract_root / "scripts/battles/local_1v1_langchain.py",
        cwd=contract_root,
        showdown_dir=PROJECT_ROOT / "pokemon-showdown",
        author_prompt_hash=_source_contract_hash(
            contract_root, AUTHORING_CONTRACT_FILES
        ),
    )
    prompt_hash = _source_contract_hash(contract_root, runtime.prompt_contract_files)
    implementation_files = _implementation_contract_files(contract_root)
    environment = {
        "prompt_contract_hash": prompt_hash,
        "implementation_contract_hash": _source_contract_hash(
            contract_root, implementation_files
        ),
        "pokemon_showdown_commit": SHOWDOWN_COMMIT,
        "pokemon_showdown_runtime_sha256": SHOWDOWN_RUNTIME_SHA256,
        "node_runtime": node_runtime,
        "showdown_endpoint": "http://127.0.0.1:8000",
        "showdown_server": {
            "pid": 12345,
            "cwd": str((PROJECT_ROOT / "pokemon-showdown").resolve()),
            "executable": node_runtime["node_executable"],
            "node_environment": {"NODE_OPTIONS": None, "NODE_PATH": None},
            "command": [
                "node",
                "pokemon-showdown",
                "start",
                "--skip-build",
                "--no-security",
            ],
            "started_ns": 1,
            "endpoint": "http://127.0.0.1:8000",
        },
        "ollama_endpoint_mode": "local_client",
        "python_runtime": {
            "executable": str(Path(sys.executable).resolve()),
            "implementation": sys.implementation.name,
            "version": [
                sys.version_info.major,
                sys.version_info.minor,
                sys.version_info.micro,
                sys.version_info.releaselevel,
                sys.version_info.serial,
            ],
            "cache_tag": str(sys.implementation.cache_tag),
        },
        "installed_distributions": ["fixture-package==1.0"],
        "process_environment": dict(REGISTERED_PROCESS_ENVIRONMENT),
    }
    return {
        "root": tmp_path / "protocol",
        "schedule": schedule,
        "schedule_path": schedule_path,
        "manifests": ProtocolManifests(
            manifest_paths["train"],
            manifest_paths["dev"],
            manifest_paths["holdout"],
        ),
        "frozen_artifacts": ProtocolFrozenArtifacts(
            pool_path,
            legality_path,
            artifact_manifest_path,
        ),
        "snapshots": snapshots,
        "p0": p0,
        "prior": prior,
        "prior_path": prior_path,
        "prior_sha": prior_sha,
        "authoring": authoring,
        "authoring_path": authoring_path,
        "runtime": runtime,
        "prompt_hash": prompt_hash,
        "environment": environment,
    }


class _FakeFrozen:
    def __init__(
        self,
        fixture: Mapping[str, Any],
        *,
        bad_gate_job: str = "",
        mutate_store_job: str = "",
    ) -> None:
        self.fixture = fixture
        self.bad_gate_job = bad_gate_job
        self.mutate_store_job = mutate_store_job
        self.single_jobs: list[str] = []
        self.block_calls = 0
        self.events: list[str] = []

    def render(self, context: JobContext) -> Sequence[str]:
        return ["fake-battle", "--N", "1", "--job", str(context.job["job_id"])]

    def render_reliability_block(self, contexts: Sequence[JobContext]) -> Sequence[str]:
        return ["fake-battle", "--N", "10", "--block", RELIABILITY_BLOCK_ID]

    def _execution(self, context: JobContext) -> JobExecution:
        job_id = str(context.job["job_id"])
        probe = context.job_dir / "raw-probe.txt"
        probe.parent.mkdir(parents=True, exist_ok=True)
        if not probe.exists():
            probe.write_text("1\n", encoding="utf-8")
        retry = {
            "first_response_empty": False,
            "retry_attempted": False,
            "retry_count": 0,
            "retry_success": None,
            "attempt_count": 1,
            "empty_response_count": 0,
            "final_response_empty": False,
            "retry_exhausted": False,
            "retry_limit": 3,
            "cloud_gate_enabled": True,
            "cloud_gate_acquired": True,
            "cloud_gate_timed_out": False,
            "cloud_gate_wait_seconds": 0.1,
            "cloud_gate_hold_seconds": 0.2,
        }
        token_ok = job_id != self.bad_gate_job
        store_hash = _digest(f"store:{context.snapshot_hash}")
        store_hash_end = (
            _digest(f"mutated:{context.snapshot_hash}")
            if job_id == self.mutate_store_job
            else store_hash
        )
        artifact_base = (
            context.job_dir / "hydrated-artifacts"
            if context.job.get("stage") == "exp075_n10"
            else context.log_dir
        )
        artifact_paths = {
            "decisions_jsonl": artifact_base / "memory" / "decisions.jsonl",
            "terminal_jsonl": artifact_base / "memory" / "terminal.jsonl",
            "langgraph_llm_log": artifact_base / "langgraph_llm_log.jsonl",
            "langgraph_tool_log": artifact_base / "langgraph_tool_log.jsonl",
            "preview_llm_log": artifact_base / "preview_llm_log.jsonl",
        }
        artifact_descriptors: dict[str, Any] = {"log_dir": str(artifact_base.resolve())}
        for label, path in artifact_paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(b"")
            artifact_descriptors[label] = _descriptor(path)
        return JobExecution(
            envelope={
                "schema": "pokechamp-evolution-battle-result-v1",
                "assignment_id": job_id,
                "config": {
                    "algorithm": self.fixture["runtime"].player_prompt_algo,
                    "backend": self.fixture["runtime"].player_backend,
                    "player_name": self.fixture["runtime"].player_name,
                    "opponent_name": self.fixture["runtime"].opponent_name,
                    "temperature": self.fixture["runtime"].temperature,
                    "max_tokens": self.fixture["runtime"].player_max_tokens,
                    "max_tool_calls": self.fixture["runtime"].max_tool_calls,
                    "enable_llm_lead_selection": self.fixture[
                        "runtime"
                    ].enable_llm_lead_selection,
                    "preview_memory_enabled": True,
                    "battle_format": "gen9ou",
                    "showdown_endpoint": "http://127.0.0.1:8000",
                    "llm_endpoint_mode": "local_client",
                    "seed": context.job["lineage_seed"],
                    "team_manifest": str(context.manifest_path),
                    "team_manifest_hash": context.manifest_hash,
                    "team_offset": context.job["matchup_index"],
                    "memory_mode": context.job["memory_mode"],
                    "memory_layers": context.job["memory_layers"],
                    "memory_store": str(self.fixture["snapshots"].root),
                    "memory_snapshot": context.snapshot_hash,
                    "memory_snapshot_hash": context.snapshot_hash,
                    "memory_store_hash_start": store_hash,
                    "memory_experience_index": context.experience_index,
                    "prompt_contract_hash": self.fixture["prompt_hash"],
                },
                "provenance": {
                    "model": self.fixture["runtime"].player_backend,
                    "model_version": self.fixture["runtime"].player_model_version,
                    "temperature": self.fixture["runtime"].temperature,
                    "prompt_algo": self.fixture["runtime"].player_prompt_algo,
                    "prompt_hash": self.fixture["prompt_hash"],
                },
                "battle": {
                    "battle_tag": f"battle-{job_id}",
                    "finished": True,
                    "outcome": "loss",
                    "memory_snapshot_hash": context.snapshot_hash,
                    "memory_store_hash_start": store_hash,
                    "memory_store_hash_end": store_hash_end,
                    "preview_status": "llm_ok",
                    "preview_retry": retry,
                    "preview_llm_calls": 1,
                    "preview_usage_complete": token_ok,
                    "token_accounting_verified": token_ok,
                    "json_parse_failures": 0,
                    "action_fallbacks": 0,
                    "graph_invocation_errors": 0,
                    "memory_retrieval_errors": 0,
                    "memory_telemetry_errors": 0,
                    "raw_probe": str(probe),
                },
                "artifacts": artifact_descriptors,
            }
        )

    def run(self, context: JobContext) -> JobExecution:
        job_id = str(context.job["job_id"])
        self.single_jobs.append(job_id)
        self.events.append(job_id)
        return self._execution(context)

    def run_reliability_block(
        self, contexts: Sequence[JobContext]
    ) -> Mapping[str, JobExecution]:
        self.block_calls += 1
        self.events.append("gate0-n10")
        return {
            str(context.job["job_id"]): self._execution(context) for context in contexts
        }


class _FakeTraining:
    def __init__(
        self,
        fixture: Mapping[str, Any],
        events: list[str],
        *,
        crash_job: str = "",
    ) -> None:
        self.fixture = fixture
        self.events = events
        self.crash_job = crash_job
        self.crashed = False
        self.jobs: list[str] = []
        self.contexts: list[JobContext] = []

    def render(self, context: JobContext, assignment: Assignment) -> Sequence[str]:
        return [
            "fake-evolve",
            "--N",
            "1",
            "--job",
            assignment.assignment_id,
            "--memory_snapshot",
            assignment.parent_hash,
        ]

    def run(self, context: JobContext, assignment: Assignment) -> JobExecution:
        if assignment.assignment_id == self.crash_job and not self.crashed:
            self.crashed = True
            raise KeyboardInterrupt("simulated process crash")
        self.jobs.append(assignment.assignment_id)
        self.contexts.append(context)
        self.events.append(assignment.assignment_id)
        parent = self.fixture["snapshots"].open(assignment.parent_hash)
        child = self.fixture["snapshots"].publish(
            parent_hash=parent.snapshot_hash,
            experience_index=assignment.experience_index,
            lineage_id=assignment.lineage_id,
            assignment_id=assignment.assignment_id,
            episodes=[
                *parent.episodes,
                {
                    "episode_id": f"episode-{assignment.assignment_id}",
                    "experience_index": assignment.experience_index,
                },
            ],
            guides=parent.guides,
            skills=parent.skills,
            audit=parent.audit,
            allowed_changes=frozenset({"episodes"}),
            require_one_episode=True,
            relationship="lineage_child",
        )
        base = _FakeFrozen(self.fixture)._execution(context)
        return JobExecution(
            envelope=base.envelope,
            child_hash=child.snapshot_hash,
            postrun={
                "completed": True,
                "hidden_leak_count": 0,
                "postrun_failures": 0,
                "hard_harm_count": 0,
                "protected_split_violations": 0,
                "public_validation_failures": 0,
                "mechanics_validation_failures": 0,
                "candidate_disposition": "none",
                "candidate_dispositions": {"none": 1},
                "trigger_precision_numerator": 0,
                "trigger_precision_denominator": 0,
                "trigger_precision": None,
            },
        )


def _normalizer(job: Mapping[str, Any], envelope: Mapping[str, Any]) -> dict[str, Any]:
    battle = dict(envelope["battle"])
    row = dict(job)
    row.update(battle)
    row.update({field: 0 for field in HARD_FAILURE_FIELDS})
    row["preview_memory_enabled"] = envelope["config"]["preview_memory_enabled"]
    row["store_mutation_count"] = int(
        battle["memory_store_hash_start"] != battle["memory_store_hash_end"]
    )
    row.update(
        {
            "memory_snapshot_hash": envelope["config"]["memory_snapshot_hash"],
            "expected_memory_snapshot_hash": job.get("expected_memory_snapshot_hash"),
            "memory_store_hash_start": battle["memory_store_hash_start"],
            "memory_store_hash_end": battle["memory_store_hash_end"],
            "raw_probe_value": int(
                Path(str(battle["raw_probe"])).read_text(encoding="utf-8")
            ),
        }
    )
    return row


def _controller(
    fixture: Mapping[str, Any],
    frozen: _FakeFrozen,
    training: _FakeTraining,
) -> AgenticSTSProtocolController:
    return AgenticSTSProtocolController(
        root=fixture["root"],
        schedule=fixture["schedule"],
        schedule_path=fixture["schedule_path"],
        manifests=fixture["manifests"],
        frozen_artifacts=fixture["frozen_artifacts"],
        snapshots=fixture["snapshots"],
        p0_hash=fixture["p0"].snapshot_hash,
        prior_protected_ledger=fixture["prior"],
        prior_protected_ledger_path=fixture["prior_path"],
        prior_protected_ledger_sha256=fixture["prior_sha"],
        authoring_protected_ledger=fixture["authoring"],
        authoring_protected_ledger_path=fixture["authoring_path"],
        runtime=fixture["runtime"],
        frozen_executor=frozen,
        training_executor=training,
        normalizer=_normalizer,
        environment_probe=lambda: dict(fixture["environment"]),
    )


def test_registered_protocol_rejects_forced_evolution_executor(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    frozen = _FakeFrozen(fixture)
    training = _FakeTraining(fixture, frozen.events)
    training.evolution_policy = "diagnostic_force_active"
    training.require_skill_candidate = True

    with pytest.raises(ProtocolIdentityError, match="diagnostic evolution"):
        _controller(fixture, frozen, training)


def test_registered_protocol_rejects_a_consumed_final_holdout(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    marker = holdout_consumption_marker_path(fixture["manifests"].holdout)
    marker.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ProtocolIdentityError, match="already consumed"):
        _controller(
            fixture,
            _FakeFrozen(fixture),
            _FakeTraining(fixture, []),
        )


def test_registered_protocol_requires_six_candidate_cap(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    frozen = _FakeFrozen(fixture)
    training = _FakeTraining(fixture, frozen.events)
    training.max_lineage_candidates = 30

    with pytest.raises(ProtocolIdentityError, match="six-candidate"):
        _controller(fixture, frozen, training)


def test_complete_protocol_groups_n10_chains_snapshots_and_renders_all_commands(
    tmp_path: Path,
) -> None:
    fixture = _fixture(tmp_path)
    frozen = _FakeFrozen(fixture)
    training = _FakeTraining(fixture, frozen.events)
    controller = _controller(fixture, frozen, training)

    rendered = controller.render_all_commands()
    summary = controller.run()

    assert len(rendered) == 317
    assert "pokechamp/langchain_player.py" in fixture["runtime"].prompt_contract_files
    assert sum(len(record["job_ids"]) for record in rendered) == 326
    assert rendered[1]["job_ids"] == [f"job-{index:04d}" for index in range(2, 12)]
    assert rendered[1]["command"][rendered[1]["command"].index("--N") + 1] == "10"
    assert summary["completed_jobs"] == 326
    assert summary["live_processes"] == 317
    assert frozen.block_calls == 1
    assert frozen.events[:2] == ["job-0001", "gate0-n10"]
    assert training.jobs[0] == "job-0012"
    assert len(training.jobs) == 90
    assert {context.experience_index for context in training.contexts} == set(
        range(1, 31)
    )
    eval_jobs = [
        job_id
        for job_id in frozen.single_jobs
        if int(job_id.removeprefix("job-")) >= 102
    ]
    assert len(eval_jobs) == 225
    rows = [
        json.loads(line)
        for line in controller.normalized_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["job_id"] for row in rows] == [
        f"job-{index:04d}" for index in range(1, 327)
    ]
    assert {row["experience_index"] for row in rows if row["phase"] == "dev"} == {30}
    for lineage in (1, 2, 3):
        s30 = controller._resolve_ref(f"lineage-{lineage}:S30")
        assert s30.experience_index == 30
        assert (
            controller._resolve_ref(f"lineage-{lineage}:S30-l4").experience_index == 30
        )
        assert (
            controller._resolve_ref(f"lineage-{lineage}:S30-l5").experience_index == 30
        )


def test_gate0_failure_is_durable_and_prevents_train(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    frozen = _FakeFrozen(fixture, bad_gate_job="job-0001")
    training = _FakeTraining(fixture, frozen.events)
    controller = _controller(fixture, frozen, training)

    with pytest.raises(Gate0Error, match="reliability failures"):
        controller.run()

    assert training.jobs == []
    assert (
        json.loads((fixture["root"] / "gate0.json").read_text())["status"] == "failed"
    )
    with pytest.raises(ProtocolError, match="failure marker"):
        controller.run()
    assert training.jobs == []


def test_store_mutation_result_fails_before_job_commit(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    frozen = _FakeFrozen(fixture, mutate_store_job="job-0001")
    training = _FakeTraining(fixture, frozen.events)

    with pytest.raises(ProtocolError, match="store mutated"):
        _controller(fixture, frozen, training).run()

    assert training.jobs == []
    assert not (fixture["root"] / "jobs" / "job-0001" / "completion.json").exists()


def test_frozen_schedule_mutation_is_detected_at_job_boundary(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)

    class _MutatingFrozen(_FakeFrozen):
        def run(self, context: JobContext) -> JobExecution:
            execution = super().run(context)
            fixture["schedule_path"].write_text("{}\n", encoding="utf-8")
            return execution

    frozen = _MutatingFrozen(fixture)
    training = _FakeTraining(fixture, frozen.events)

    with pytest.raises(ProtocolIdentityError, match="schedule changed"):
        _controller(fixture, frozen, training).run()

    assert training.jobs == []


def test_showdown_legality_rejection_blocks_controller_admission(
    tmp_path: Path,
) -> None:
    fixture = _fixture(tmp_path)
    legality_path = fixture["frozen_artifacts"].showdown_legality
    legality = json.loads(legality_path.read_text(encoding="utf-8"))
    first_digest = next(iter(legality["teams"]))
    legality["teams"][first_digest] = {
        "valid": False,
        "detail": "fixture rejection",
    }
    _write_json(legality_path, legality)

    frozen = _FakeFrozen(fixture)
    training = _FakeTraining(fixture, frozen.events)
    with pytest.raises(ProtocolIdentityError, match="Showdown rejected"):
        _controller(fixture, frozen, training)

    assert training.jobs == []


def test_crash_resume_skips_prefix_and_revalidates_raw_telemetry(
    tmp_path: Path,
) -> None:
    fixture = _fixture(tmp_path)
    first_frozen = _FakeFrozen(fixture)
    first_training = _FakeTraining(fixture, first_frozen.events, crash_job="job-0015")
    first = _controller(fixture, first_frozen, first_training)
    with pytest.raises(KeyboardInterrupt, match="simulated"):
        first.run()
    assert not (fixture["root"] / "failure.json").exists()

    second_frozen = _FakeFrozen(fixture)
    second_training = _FakeTraining(fixture, second_frozen.events)
    second = _controller(fixture, second_frozen, second_training)
    second.run()
    assert second_frozen.block_calls == 0
    assert second_training.jobs[0] == "job-0015"

    probe = fixture["root"] / "jobs" / "job-0001" / "raw-probe.txt"
    probe.write_text("2\n", encoding="utf-8")
    third = _controller(fixture, _FakeFrozen(fixture), _FakeTraining(fixture, []))
    with pytest.raises(ProtocolIdentityError, match="source telemetry"):
        third.run()


@pytest.mark.parametrize(
    "runner_arg",
    [
        "--player_backend",
        "--player_name=pokechamp2",
        "--max_tokens",
        "--max_tool_calls=9",
        "--enable_llm_lead_selection",
    ],
)
def test_runtime_owned_flags_cannot_be_overridden(runner_arg: str) -> None:
    with pytest.raises(ValueError, match="protocol-owned"):
        ProtocolRuntimeConfig(
            runner_args=(runner_arg,),
            author_prompt_hash=PROJECT_AUTHOR_PROMPT_HASH,
        )


def test_runtime_rejects_an_arbitrary_battle_script(tmp_path: Path) -> None:
    arbitrary = tmp_path / "local_1v1_langchain.py"
    arbitrary.write_text("raise SystemExit(0)\n", encoding="utf-8")

    with pytest.raises(ValueError, match="frozen repository runner"):
        ProtocolRuntimeConfig(
            project_root=PROJECT_ROOT,
            script=arbitrary,
            cwd=PROJECT_ROOT,
            author_prompt_hash=PROJECT_AUTHOR_PROMPT_HASH,
        )


def _descriptor(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return {"path": str(path.resolve()), "exists": True, **artifact_descriptor(raw)}


def test_continuous_block_rejects_unknown_telemetry_before_hydration(
    tmp_path: Path,
) -> None:
    runtime = ProtocolRuntimeConfig(
        project_root=PROJECT_ROOT,
        author_prompt_hash=PROJECT_AUTHOR_PROMPT_HASH,
    )
    executor = SubprocessProtocolExecutor(
        root=tmp_path,
        snapshot_root=tmp_path / "snapshots",
        runtime=runtime,
    )
    paths = executor._block_paths()
    memory = paths.log_dir / "memory"
    memory.mkdir(parents=True)
    tags = [f"battle-{index}" for index in range(10)]
    decisions = [
        {"battle_tag": tag, "turn": 1, "decision_index": 0} for tag in tags
    ] + [{"battle_tag": "contaminating-battle", "turn": 1, "decision_index": 0}]
    files = {
        "decisions_jsonl": (memory / "decisions.jsonl", decisions),
        "terminal_jsonl": (
            memory / "terminal.jsonl",
            [{"battle_tag": tag} for tag in tags],
        ),
        "langgraph_llm_log": (
            paths.log_dir / "langgraph_llm_log.jsonl",
            [
                {
                    "battle_tag": tag,
                    "turn": 1,
                    "decision_index": 0,
                    "llm_call_in_turn": 1,
                }
                for tag in tags
            ],
        ),
        "langgraph_tool_log": (paths.log_dir / "langgraph_tool_log.jsonl", []),
        "preview_llm_log": (
            paths.log_dir / "preview_llm_log.jsonl",
            [{"battle_tag": tag} for tag in tags],
        ),
    }
    descriptors: dict[str, Any] = {"log_dir": str(paths.log_dir.resolve())}
    for label, (path, rows) in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            b"".join(canonical_json_bytes(row, newline=True) for row in rows)
        )
        descriptors[label] = _descriptor(path)
    battles = [
        {
            "battle_index": index,
            "battle_tag": tag,
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "llm_calls": 1,
            "json_parse_failures": 0,
            "action_fallbacks": 0,
            "preview_retry": {"attempt_count": 1},
        }
        for index, tag in enumerate(tags)
    ]
    block = {
        "schema": "pokechamp-reliability-block-result-v1",
        "assignment_id": RELIABILITY_BLOCK_ID,
        "config": {},
        "provenance": {},
        "artifacts": descriptors,
        "battles": battles,
        "summary": {
            "total_prompt_tokens": 10,
            "total_completion_tokens": 10,
            "total_in_turn_llm_calls": 10,
            "total_preview_llm_calls": 10,
            "total_llm_calls_including_preview": 20,
            "preview_first_response_empty": 0,
            "preview_retry_exhausted": 0,
            "preview_retry_attempts": 0,
            "preview_retry_successes": 0,
            "preview_retry_failures": 0,
            "preview_cloud_gate_timeouts": 0,
            "json_parse_failures": 0,
            "action_fallbacks": 0,
            "preview_cloud_gate_wait_seconds": 0.0,
            "preview_cloud_gate_hold_seconds": 0.0,
        },
    }
    contexts = [
        JobContext(
            job={
                "job_id": f"job-{index + 2:04d}",
                "stage": "exp075_n10",
                "matchup_index": index,
                "lineage_seed": 42,
                "memory_mode": "shadow",
                "memory_layers": "both",
            },
            job_dir=tmp_path / "jobs" / f"job-{index + 2:04d}",
            manifest_path=tmp_path / "train.json",
            manifest_hash="sha256:" + "1" * 64,
            snapshot_hash="2" * 64,
            experience_index=0,
            result_path=tmp_path / "unused",
            lifecycle_path=tmp_path / "unused-lifecycle",
            log_dir=tmp_path / "unused-log",
        )
        for index in range(10)
    ]

    with pytest.raises(ProtocolError, match="another battle"):
        executor._hydrate_block(contexts, block)


def test_pre_action_retry_budget_is_initial_plus_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = ProtocolRuntimeConfig(
        project_root=PROJECT_ROOT,
        cwd=PROJECT_ROOT,
        author_prompt_hash=PROJECT_AUTHOR_PROMPT_HASH,
    )
    executor = SubprocessProtocolExecutor(
        root=tmp_path,
        snapshot_root=tmp_path / "snapshots",
        runtime=runtime,
    )
    paths = executor._block_paths()
    attempts: list[int] = []

    def fail_before_start(*args: Any, **kwargs: Any) -> SimpleNamespace:
        attempts.append(1)
        return SimpleNamespace(returncode=75)

    monkeypatch.setattr(subprocess, "run", fail_before_start)
    with pytest.raises(ProtocolError, match="retries exhausted"):
        executor._run_process(
            assignment_id=RELIABILITY_BLOCK_ID,
            command=["fake-runner"],
            paths=paths,
        )

    assert len(attempts) == 4
